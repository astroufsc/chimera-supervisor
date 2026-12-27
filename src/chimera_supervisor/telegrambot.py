# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Telegram transport for the operator interface.

This module contains *only* Telegram-specific plumbing.  What the commands
do lives in :class:`~chimera_supervisor.operator.OperatorCommands`; what the
checklist can say to the operator is the
:class:`~chimera_supervisor.core.context.Notifier` protocol.  A Slack (or
any other chat) integration reimplements this file, nothing else.

Runs python-telegram-bot (v21+, asyncio) on its own event loop in a daemon
thread so the rest of the supervisor stays synchronous.
"""

import asyncio
import base64
import contextlib
import dataclasses
import datetime
import ipaddress
import logging
import queue
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
import uuid

import telegram
import telegram.error
import telegram.ext

from chimera_supervisor.operator import OperatorCommands, Reply, SupervisorPort

_COMMANDS = ("list", "run", "info", "lock", "unlock", "reload", "help")

#: bound on queued operator broadcasts (drop-oldest beyond this)
_OUTBOX_SIZE = 200

#: seconds before the first restart of a bot that failed; each further
#: failure in a row doubles it, up to the maximum
_RESTART_DELAY = 5.0
_MAX_RESTART_DELAY = 300.0

#: a command older than this when the bot receives it does not run: Telegram
#: keeps the updates that the bot could not fetch, so after an outage it
#: delivers the commands that were sent meanwhile
_MAX_COMMAND_AGE = datetime.timedelta(minutes=2)

#: a broadcast that goes out later than this after it was queued shows its
#: queue time, so that a message held through an outage does not read as news
_LATE_AFTER = datetime.timedelta(minutes=1)

#: seconds that ask() waits for the broadcasts queued before the question,
#: so that a question comes after the photo or message that it is about
_ASK_QUEUE_WAIT = 30.0


def _clip(
    text: str, limit: int = telegram.constants.MessageLimit.MAX_TEXT_LENGTH
) -> str:
    """Cut a text to the longest one that Telegram accepts: Telegram refuses
    a longer text, and the message is then lost.  The log keeps the full
    text."""
    return text if len(text) <= limit else text[: limit - 3] + "..."

#: the name that python-telegram-bot gives the task that polls Telegram
_POLLING_TASK = "Updater:start_polling:polling_task"


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _public_url(url: str) -> str:
    """``url`` without its user info and query string, which can hold
    credentials: the form that texts and log lines show."""
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


@dataclasses.dataclass(frozen=True)
class _Outgoing:
    """A queued broadcast: a text, or a photo with the text as its caption.

    The photo is the content of a local file, read when it was queued, or a
    URL that the sender fetches."""

    text: str
    photo: bytes | str | None
    queued: datetime.datetime
    #: its number in the order of queuing, from 1
    number: int


class TelegramNotifier:
    """Notifier + operator commands over Telegram."""

    def __init__(
        self,
        token: str,
        broadcast_ids: list[int],
        listen_ids: list[int],
        supervisor: SupervisorPort | None = None,
        log: logging.Logger | None = None,
        verify_ssl: bool = True,
    ):
        self.log = log or logging.getLogger(__name__)
        self._broadcast_ids = list(broadcast_ids)
        self._listen_ids = list(listen_ids)
        # when False, send_photo skips TLS verification for every https host,
        # not just private ones — for observatories whose public-IP webcams
        # still serve self-signed certificates
        self._verify_ssl = verify_ssl
        self._commands = (
            OperatorCommands(supervisor) if supervisor is not None else None
        )
        self._pending: dict[str, _PendingQuestion] = {}

        self._token = token
        self._app = self._build_app()

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="telegram-bot", daemon=True
        )
        # broadcasts are queued and delivered off the engine thread, so a
        # slow or unreachable Telegram can never hold up the safety loop
        self._outbox: queue.Queue[_Outgoing] = queue.Queue(maxsize=_OUTBOX_SIZE)
        self._stopping = threading.Event()
        # set while the bot runs; the outbox waits for it
        self._running = threading.Event()
        # numbers of the last broadcast queued and of the last one that the
        # sender is done with; ask() waits on the condition for the sender
        self._progress = threading.Condition()
        self._last_queued = 0
        self._last_done = 0
        self._sender = threading.Thread(
            target=self._drain_outbox, name="telegram-outbox", daemon=True
        )

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def _build_app(self) -> telegram.ext.Application:
        app = telegram.ext.Application.builder().token(self._token).build()
        for name in _COMMANDS:
            app.add_handler(
                telegram.ext.CommandHandler(name, self._make_command_handler(name))
            )
        app.add_handler(telegram.ext.CallbackQueryHandler(self._on_button))
        # catch-all last: anything not matched above (/start, plain text) lands
        # here so new users learn their id and how to request access.
        app.add_handler(
            telegram.ext.MessageHandler(telegram.ext.filters.ALL, self._on_message)
        )
        return app

    def start(self) -> None:
        self._thread.start()
        self._sender.start()

    def _run_loop(self) -> None:
        """Run the bot until :meth:`stop`; restart it after a failure.

        A failed start (Telegram does not answer) or the end of polling
        tears the bot down and starts a new one after a delay that doubles
        with each failure in a row.  Only the first failure of a row is
        logged as an error, so an outage does not flood the log.
        """
        asyncio.set_event_loop(self._loop)
        delay = _RESTART_DELAY
        failures = 0
        while not self._stopping.is_set():
            try:
                polling = self._loop.run_until_complete(self._startup())
                if failures:
                    self.log.info(
                        "telegram bot started after %d failed attempt(s)", failures
                    )
                failures, delay = 0, _RESTART_DELAY
                self._running.set()
                self._serve(polling)
            except Exception as error:
                if not self._stopping.is_set():
                    failures += 1
                    self._log_failure(error, failures, delay)
            finally:
                self._running.clear()
            with contextlib.suppress(Exception):
                self._loop.run_until_complete(self._teardown())
            if failures:
                self._stopping.wait(delay)
                delay = min(2 * delay, _MAX_RESTART_DELAY)
                # python-telegram-bot cannot poll again with an application
                # whose polling task ended in an error, so start a new one
                self._app = self._build_app()

    def _log_failure(self, error: Exception, failures: int, delay: float) -> None:
        """Log a failure of the bot: the first of a row as an error, the
        others at debug level."""
        # the message of InvalidToken contains the bot token: log its type only
        exc_info = None if isinstance(error, telegram.error.InvalidToken) else error
        if failures == 1:
            self.log.error(
                "telegram bot failed (%s); restarting it in %.0f s "
                "(logged once until it runs again)",
                type(error).__name__,
                delay,
                exc_info=exc_info,
            )
        else:
            self.log.debug(
                "telegram bot failed again (%s, %d in a row)",
                type(error).__name__,
                failures,
                exc_info=exc_info,
            )

    async def _startup(self) -> asyncio.Task:
        """Start the bot and return the task that polls Telegram."""
        await self._app.initialize()
        await self._app.updater.start_polling()
        polling = next(
            (task for task in asyncio.all_tasks() if task.get_name() == _POLLING_TASK),
            None,
        )
        if polling is None:
            raise RuntimeError(f"found no task {_POLLING_TASK!r} after start_polling()")
        await self._app.start()
        self.log.info(
            "telegram bot polling (broadcast: %s, listen: %s)",
            self._broadcast_ids,
            self._listen_ids,
        )
        return polling

    def _serve(self, polling: asyncio.Task) -> None:
        """Run the bot loop until :meth:`stop` stops it or polling ends.

        Polling runs in a task of its own, and an error that ends it (a 401
        answer, for example) does not leave ``run_forever()``.  So the end of
        the task stops the loop too, and raises as a failure of the bot.
        """

        def stop_loop(_task: asyncio.Task) -> None:
            self._loop.stop()

        polling.add_done_callback(stop_loop)
        try:
            self._loop.run_forever()
        finally:
            polling.remove_done_callback(stop_loop)
        if self._stopping.is_set():
            return
        if polling.done() and not polling.cancelled() and polling.exception():
            raise polling.exception()
        raise RuntimeError("telegram polling stopped")

    async def _teardown(self) -> None:
        """Stop and shut down the bot, also after a partial start, so that
        the next start begins clean."""
        for step in (self._app.updater.stop, self._app.stop, self._app.shutdown):
            with contextlib.suppress(Exception):
                await step()

    def stop(self) -> None:
        self._stopping.set()
        if self._sender.is_alive():
            self._sender.join(timeout=5)
        if not self._thread.is_alive():
            return
        # the bot thread tears the bot down once its loop stops
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)

    def _submit(self, coroutine, timeout: float = 30.0):
        """Run a coroutine on the bot loop from a foreign thread."""
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result(timeout=timeout)

    # ------------------------------------------------------------------
    # Notifier protocol
    # ------------------------------------------------------------------

    def broadcast(self, message: str) -> None:
        """Queue a message for the operator chats and return immediately.

        NEVER blocks: this is called from the engine thread inside actions,
        and it used to wait up to 30 s per chat id.  With three chats and
        Telegram unreachable a single notify stalled the checklist cycle for
        90 s — a close-down list that broadcasts at every step could stall
        for minutes, during exactly the weather that triggered the close.
        ``ask()`` genuinely needs an answer and keeps its own blocking path.
        """
        self._enqueue(str(message))

    def broadcast_photo(self, url: str, message: str = "") -> None:
        """Queue a photo (a URL or a local path) with ``message`` as its
        caption, and return immediately, like :meth:`broadcast`.

        A local file is read here, so that the photo shows the file as it
        is now, also when the file is written again before the queue sends
        it.  A URL is fetched when the photo is sent.
        """
        url, message = str(url), str(message)
        if urllib.parse.urlparse(url).scheme not in ("", "file"):
            self._enqueue(message, url)
            return
        try:
            photo = self._read_photo(url)
        except FileNotFoundError:
            # a plot that has not been rendered yet is routine, not a fault:
            # `make_queue` sends last night's plan first, and on a night with
            # no history that file does not exist. Fall back to the text.
            self.log.info(
                "photo %s does not exist (yet); sending text only", _public_url(url)
            )
            if message:
                self._enqueue(message)
            return
        except Exception:
            self.log.exception("could not read photo %s", _public_url(url))
            self._enqueue(f"Could not fetch photo from {_public_url(url)}\n{message}")
            return
        self._enqueue(message, photo)

    def _enqueue(self, text: str, photo: bytes | str | None = None) -> None:
        # under the lock, so that the queue holds the broadcasts in the
        # order of their numbers
        with self._progress:
            self._last_queued += 1
            outgoing = _Outgoing(text, photo, _utcnow(), self._last_queued)
            try:
                self._outbox.put_nowait(outgoing)
            except queue.Full:
                # drop the OLDEST: during an outage the newest state of the
                # observatory is the one worth delivering
                with contextlib.suppress(queue.Empty):
                    dropped = self._outbox.get_nowait()
                    self.log.warning(
                        "telegram outbox full; dropped %r", dropped.text[:80]
                    )
                with contextlib.suppress(queue.Full):
                    self._outbox.put_nowait(outgoing)

    def _drain_outbox(self) -> None:
        """Deliver queued broadcasts; runs on its own thread, never the
        engine's.  While the bot is down the broadcasts wait in the queue."""
        while not self._stopping.is_set():
            if not self._running.wait(timeout=1.0):
                continue
            try:
                outgoing = self._outbox.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._deliver(outgoing)
            finally:
                with self._progress:
                    self._last_done = outgoing.number
                    self._progress.notify_all()

    def _deliver(self, outgoing: _Outgoing) -> None:
        text = outgoing.text
        if _utcnow() - outgoing.queued > _LATE_AFTER:
            stamp = f"(queued {outgoing.queued:%H:%M} UTC)"
            text = f"{text} {stamp}" if text else stamp
        if outgoing.photo is not None:
            self._send_photo(outgoing.photo, text)
        else:
            self._send_text(text)

    def _send_text(self, text: str) -> None:
        for chat_id in self._broadcast_ids:
            self._send("send_message", chat_id, text=text)

    def _send(
        self,
        method: str,
        chat_id: int,
        timeout: float = 30.0,
        deadline: float | None = None,
        wake: threading.Event | None = None,
        **kwargs,
    ):
        """Call the bot ``method`` for one chat; return its result, or None
        when it fails.

        When Telegram refuses with 429 (flood control, as after an outage
        when the whole queue goes out), wait as long as it asks and send the
        same message again: a dropped message would be one of the newest.
        The wait ends early when ``wake`` is set, by default when the
        notifier stops.  With a ``deadline`` (a ``time.monotonic()`` value),
        a message that could only go out again after it is given up.
        """
        wake = wake if wake is not None else self._stopping
        if kwargs.get("text") is not None:
            kwargs["text"] = _clip(kwargs["text"])
        if kwargs.get("caption") is not None:
            kwargs["caption"] = _clip(
                kwargs["caption"], telegram.constants.MessageLimit.CAPTION_LENGTH
            )
        while True:
            try:
                call = getattr(self._app.bot, method)(chat_id=chat_id, **kwargs)
                return self._submit(call, timeout=timeout)
            except telegram.error.RetryAfter as error:
                # an int, or a timedelta when PTB_TIMEDELTA is set
                wait = error.retry_after
                if isinstance(wait, datetime.timedelta):
                    wait = wait.total_seconds()
                if deadline is not None and time.monotonic() + wait >= deadline:
                    self.log.warning(
                        "telegram flood control: no time left to send to %s again",
                        chat_id,
                    )
                    return None
                self.log.warning(
                    "telegram flood control: sending to %s again in %.0f s",
                    chat_id,
                    wait,
                )
                if wake.wait(wait):
                    return None
            except Exception:
                self.log.exception("could not send to %s", chat_id)
                return None

    def _send_photo(self, photo: bytes | str, message: str) -> None:
        if isinstance(photo, str):
            # observatory cameras live on the local network, so fetch the
            # image here and upload the bytes (Telegram's servers can't reach
            # the URL).  The text sent instead of a photo goes out from here,
            # not through the queue, so that it keeps the place of the photo.
            url = photo
            try:
                photo = self._fetch_photo(url)
            except Exception:
                self.log.exception("could not fetch photo from %s", _public_url(url))
                self._send_text(
                    f"Could not fetch photo from {_public_url(url)}\n{message}"
                )
                return
        for chat_id in self._broadcast_ids:
            self._send(
                "send_photo",
                chat_id,
                timeout=60,
                photo=photo,
                caption=message or None,
            )

    @staticmethod
    def _is_private_host(host: str) -> bool:
        """True for a host that resolves only to private/link-local/loopback
        addresses — the self-signed observatory feeds this bot exists for."""
        if not host:
            return True  # no host at all: a local path
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
        return bool(addresses) and all(
            address.is_private or address.is_loopback or address.is_link_local
            for address in addresses
        )

    @staticmethod
    def _read_photo(url: str) -> bytes:
        """Read a local photo: an absolute or relative path, or a ``file://``
        URL.  urlopen rejects a bare path for lacking a scheme, which is
        what the locally rendered plots always are."""
        parsed = urllib.parse.urlparse(url)
        path = urllib.request.url2pathname(parsed.path) if parsed.scheme else url
        with open(path, "rb") as fp:
            return fp.read()

    def _fetch_photo(self, url: str) -> bytes:
        """Fetch a photo over HTTP(S).

        urlopen() does not accept a user and password in the URL, so they
        go in a basic Authorization header, which a redirect does not pass
        on to another host.
        """
        parsed = urllib.parse.urlparse(url)
        request = urllib.request.Request(url)
        if parsed.scheme in ("http", "https") and parsed.username is not None:
            host = parsed.netloc.rpartition("@")[2]
            request = urllib.request.Request(parsed._replace(netloc=host).geturl())
            credentials = ":".join(
                urllib.parse.unquote(part or "")
                for part in (parsed.username, parsed.password)
            )
            token = base64.b64encode(credentials.encode()).decode("ascii")
            request.add_unredirected_header("Authorization", f"Basic {token}")
        # Certificate verification is bypassed for hosts on the local network
        # (always) and for every host when verify_ssl is off (observatories
        # whose external self-signed feeds would otherwise fail). By default
        # only private hosts are trusted, so a send_photo pointed at a public
        # endpoint keeps its TLS authentication.
        insecure = not self._verify_ssl or self._is_private_host(
            parsed.hostname or ""
        )
        if parsed.scheme == "https" and insecure:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            self.log.debug("photo host %s: TLS not verified", parsed.hostname)
        else:
            context = None
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            return response.read()

    def ask(self, question: str, timeout: datetime.timedelta) -> str:
        """Ask the listeners a yes/no question with inline buttons; the first
        answer from an authorized chat wins.  Times out to "no".

        The question first waits, at most ``_ASK_QUEUE_WAIT`` seconds, for
        the broadcasts queued before it.  When Telegram refuses the question
        with 429, it goes out again after the wait that Telegram asks for,
        and that wait counts against ``timeout``."""
        if not self._listen_ids or not self._running.is_set():
            return "no"
        self._wait_for_outbox(_ASK_QUEUE_WAIT)

        pending = _PendingQuestion(question)
        self._pending[pending.token] = pending
        seconds = max(1.0, timeout.total_seconds())
        keyboard = telegram.InlineKeyboardMarkup(
            [
                [
                    telegram.InlineKeyboardButton(
                        "Yes", callback_data=f"ask:{pending.token}:yes"
                    ),
                    telegram.InlineKeyboardButton(
                        "No", callback_data=f"ask:{pending.token}:no"
                    ),
                ]
            ]
        )
        # sending, and waiting after a 429, count against the timeout, so
        # that a question never holds its caller longer than ``timeout``
        deadline = time.monotonic() + seconds
        for chat_id in self._listen_ids:
            if pending.event.is_set() or time.monotonic() >= deadline:
                break  # answered already, or no time left to answer
            message = self._send(
                "send_message",
                chat_id,
                deadline=deadline,
                wake=pending.event,
                text=f"[waiting {seconds:.0f}s] {question}",
                reply_markup=keyboard,
            )
            if message is not None:
                pending.messages.append(message)

        pending.event.wait(max(0.0, deadline - time.monotonic()))
        self._pending.pop(pending.token, None)

        if pending.answer is None:
            self._edit_pending(pending, f"{question} (timed out)")
            return "no"
        return pending.answer

    def _wait_for_outbox(self, limit: float) -> None:
        """Wait until the sender is done with the broadcasts queued so far,
        at most ``limit`` seconds."""
        with self._progress:
            last = self._last_queued
            if not self._progress.wait_for(
                lambda: self._last_done >= last, timeout=limit
            ):
                self.log.warning(
                    "asking before %d queued broadcast(s) went out",
                    last - self._last_done,
                )

    # ------------------------------------------------------------------
    # telegram handlers (run on the bot loop)
    # ------------------------------------------------------------------

    def _authorized(self, update: telegram.Update) -> bool:
        chat = update.effective_chat
        allowed = set(self._listen_ids) | set(self._broadcast_ids)
        if chat is not None and chat.id in allowed:
            return True
        self.log.warning(
            "ignoring message from unauthorized chat %s", chat.id if chat else "?"
        )
        return False

    async def _reply_unauthorized(self, update: telegram.Update) -> None:
        chat = update.effective_chat
        if chat is None:
            return
        try:
            await self._app.bot.send_message(
                chat_id=chat.id,
                text=(
                    "This bot is restricted to authorized operators.\n"
                    f"Your Telegram ID is {chat.id}.\n"
                    "Send this ID to the observatory staff and wait for approval."
                ),
            )
        except Exception:
            self.log.debug(
                "could not answer unauthorized chat %s", chat.id, exc_info=True
            )

    async def _on_message(self, update: telegram.Update, context) -> None:
        if not self._authorized(update):
            await self._reply_unauthorized(update)

    def _make_command_handler(self, name: str):
        async def handler(update: telegram.Update, context) -> None:
            if not self._authorized(update):
                await self._reply_unauthorized(update)
                return
            if self._commands is None:
                return
            if await self._refuse_if_stale(update, name):
                return
            reply = await asyncio.to_thread(
                self._commands.handle, name, list(context.args or [])
            )
            await self._send_reply(update.effective_chat.id, reply)

        return handler

    async def _refuse_if_stale(self, update: telegram.Update, name: str) -> bool:
        """Tell the chat that a command older than ``_MAX_COMMAND_AGE`` did
        not run, and return True for such a command."""
        message = update.effective_message
        if message is None or _utcnow() - message.date <= _MAX_COMMAND_AGE:
            return False
        sent = f"{message.date.astimezone(datetime.UTC):%H:%M} UTC"
        command = message.text or f"/{name}"
        self.log.warning("did not run %r: sent at %s, too old", command, sent)
        try:
            await self._app.bot.send_message(
                chat_id=update.effective_chat.id,
                text=_clip(
                    f"{command} was sent at {sent}. It is too old and did not "
                    "run. Send it again if it is still needed."
                ),
            )
        except Exception:
            self.log.debug("could not answer a command that is too old", exc_info=True)
        return True

    async def _send_reply(self, chat_id: int, reply: Reply) -> None:
        markup = None
        if reply.buttons:
            markup = telegram.InlineKeyboardMarkup(
                [
                    [telegram.InlineKeyboardButton(label, callback_data=f"cmd:{value}")]
                    for label, value in reply.buttons
                ]
            )
        await self._app.bot.send_message(
            chat_id=chat_id, text=_clip(reply.text), reply_markup=markup
        )

    async def _on_button(self, update: telegram.Update, context) -> None:
        query = update.callback_query
        await query.answer()
        if not self._authorized(update):
            return
        data = query.data or ""

        if data.startswith("cmd:"):
            if self._commands is None:
                return
            await query.edit_message_text("Working...")
            reply = await asyncio.to_thread(
                self._commands.handle_button, data[len("cmd:") :]
            )
            await query.edit_message_text(_clip(reply.text))
            return

        if data.startswith("ask:"):
            _, token, answer = data.split(":", 2)
            pending = self._pending.get(token)
            if pending is None:
                await query.edit_message_text("(question expired)")
                return
            user = update.effective_user
            who = (
                (user.username or user.first_name or "operator") if user else "operator"
            )
            pending.answer = answer
            pending.event.set()
            self._loop.create_task(
                self._edit_pending_async(
                    pending, f"{pending.question}\nAnswered {answer!r} by {who}"
                )
            )

    def _edit_pending(self, pending: "_PendingQuestion", text: str) -> None:
        try:
            self._submit(self._edit_pending_async(pending, text))
        except Exception:
            self.log.debug("could not edit question message", exc_info=True)

    async def _edit_pending_async(self, pending: "_PendingQuestion", text: str) -> None:
        for message in pending.messages:
            try:
                await self._app.bot.edit_message_text(
                    text=_clip(text),
                    chat_id=message.chat_id,
                    message_id=message.message_id,
                )
            except Exception:
                pass


class _PendingQuestion:
    def __init__(self, question: str):
        self.token = uuid.uuid4().hex[:12]
        self.question = question
        self.event = threading.Event()
        self.answer: str | None = None
        self.messages: list[telegram.Message] = []
