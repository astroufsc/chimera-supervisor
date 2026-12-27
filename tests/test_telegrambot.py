# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""TelegramNotifier with a fake Telegram application, or with a real
python-telegram-bot application that talks to a fake Bot API: nothing it
does may block the caller, and the bot comes back after a failure."""

import asyncio
import base64
import datetime
import http.server
import json
import logging
import threading
import time

import pytest
import telegram.error
import telegram.ext
import telegram.request

from chimera_supervisor import telegrambot
from chimera_supervisor.telegrambot import TelegramNotifier

CHATS = [11, 22]
TOKEN = "123456:SECRET-TOKEN"


class FakeBot:
    def __init__(self):
        self.sent: list[tuple] = []
        #: send_photo waits for this, to stand for a slow Telegram
        self.photo_gate = threading.Event()
        self.photo_gate.set()
        #: numbers (from 1) of the send calls that Telegram refuses with a 429
        self.flooded: set[int] = set()
        self.calls = 0

    def _flood_control(self):
        self.calls += 1
        if self.calls in self.flooded:
            raise telegram.error.RetryAfter(datetime.timedelta(seconds=0.2))

    async def send_message(self, chat_id, text, reply_markup=None):
        self._flood_control()
        if len(text) > 4096:
            raise telegram.error.BadRequest("Message is too long")
        self.sent.append(("text", chat_id, text))

    async def send_photo(self, chat_id, photo, caption=None):
        while not self.photo_gate.is_set():
            await asyncio.sleep(0.01)
        self._flood_control()
        if caption is not None and len(caption) > 1024:
            raise telegram.error.BadRequest("Message caption is too long")
        self.sent.append(("photo", chat_id, photo, caption))


class FakeUpdater:
    def __init__(self):
        self.polling = False
        self.task = None

    async def start_polling(self):
        self.polling = True
        self.task = asyncio.create_task(
            asyncio.Event().wait(), name=telegrambot._POLLING_TASK
        )

    async def stop(self):
        self.polling = False
        self.task.cancel()


class FakeApplication:
    """Fails to initialize ``failures`` times, as when Telegram does not
    answer, then works."""

    def __init__(self, failures=0):
        self.bot = FakeBot()
        self.updater = FakeUpdater()
        self.failures = failures
        self.attempts = 0

    async def initialize(self):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise telegram.error.NetworkError("Telegram does not answer")

    async def start(self):
        pass

    async def stop(self):
        pass

    async def shutdown(self):
        pass


class FakeBotApi(telegram.request.BaseRequest):
    """A fake Telegram Bot API that answers the requests of a real
    python-telegram-bot application."""

    def __init__(self):
        #: HTTP status of every answer; 401 is how Telegram rejects a token
        self.status = 200
        #: what the next getUpdates returns
        self.updates: list[dict] = []
        #: the Bot API methods called, in order
        self.calls: list[str] = []
        #: (chat id, text) of each sendMessage
        self.sent: list[tuple[int, str]] = []
        #: the buttons of each sendMessage that has them
        self.buttons: list[list[str]] = []
        #: seconds of retry_after for each of the next sendMessage calls
        #: that Telegram refuses with 429
        self.flood: list[int] = []

    @property
    def read_timeout(self):
        return 1.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **timeouts):
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append(endpoint)
        if self.status != 200:
            answer = {"ok": False, "error_code": self.status, "description": "no"}
            return self.status, json.dumps(answer).encode()
        parameters = request_data.parameters if request_data else {}
        result = True
        if endpoint == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Bot", "username": "bot"}
        elif endpoint == "getUpdates":
            await asyncio.sleep(0.01)
            result, self.updates = self.updates, []
        elif endpoint == "sendMessage" and self.flood:
            retry_after = self.flood.pop(0)
            answer = {
                "ok": False,
                "error_code": 429,
                "description": f"Too Many Requests: retry after {retry_after}",
                "parameters": {"retry_after": retry_after},
            }
            return 429, json.dumps(answer).encode()
        elif endpoint == "sendMessage" and len(parameters["text"]) > 4096:
            answer = {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message is too long",
            }
            return 400, json.dumps(answer).encode()
        elif endpoint == "sendMessage":
            chat_id, text = parameters["chat_id"], parameters["text"]
            self.sent.append((chat_id, text))
            if "reply_markup" in parameters:
                rows = parameters["reply_markup"]["inline_keyboard"]
                self.buttons.append([b["callback_data"] for row in rows for b in row])
            result = {
                "message_id": len(self.sent),
                "date": int(time.time()),
                "chat": {"id": chat_id, "type": "private"},
                "text": text,
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def polls(self) -> int:
        return self.calls.count("getUpdates")


def command(update_id: int, text: str, age: datetime.timedelta) -> dict:
    """An update with the command ``text``, sent ``age`` ago from CHATS[0]."""
    name = text.split()[0]
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(time.time() - age.total_seconds()),
            "chat": {"id": CHATS[0], "type": "private"},
            "from": {"id": CHATS[0], "is_bot": False, "first_name": "Operator"},
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(name)}],
        },
    }


def button_press(update_id: int, data: str) -> dict:
    """An update for a press of the button with ``data``, in CHATS[0]."""
    return {
        "update_id": update_id,
        "callback_query": {
            "id": str(update_id),
            "from": {"id": CHATS[0], "is_bot": False, "first_name": "Operator"},
            "chat_instance": "1",
            "data": data,
            "message": {
                "message_id": 1,
                "date": int(time.time()),
                "chat": {"id": CHATS[0], "type": "private"},
                "text": "question",
            },
        },
    }


class FakeSupervisor:
    def __init__(self):
        self.ran: list[str] = []

    def manual_items(self):
        return ["open_telescope"]

    def menu_items(self):
        return ["open_telescope"]

    def run_action(self, name):
        self.ran.append(name)
        return True


@pytest.fixture
def bot_api(monkeypatch):
    """Make every TelegramNotifier talk to a fake Bot API."""
    api = FakeBotApi()

    def builder():
        return telegram.ext.ApplicationBuilder().request(api).get_updates_request(api)

    monkeypatch.setattr(telegram.ext.Application, "builder", staticmethod(builder))
    return api


class CameraHandler(http.server.BaseHTTPRequestHandler):
    """Serves /cam.jpg; with ``server.credentials`` set, only to a request
    with those credentials in a basic Authorization header."""

    def do_GET(self):  # noqa: N802
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        credentials = self.server.credentials
        if credentials is not None:
            expected = "Basic " + base64.b64encode(credentials.encode()).decode()
            if self.headers.get("Authorization") != expected:
                self.send_error(401)
                return
        if self.path.split("?")[0] != "/cam.jpg":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(b"camera jpeg")))
        self.end_headers()
        self.wfile.write(b"camera jpeg")

    def log_message(self, *args):
        pass


@pytest.fixture
def camera():
    """A camera on the local network: an HTTP server on 127.0.0.1."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CameraHandler)
    server.credentials = None
    server.requests = []
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


class RecordingEvent(threading.Event):
    """A stop event whose timed waits return at once and are recorded, so
    the restart delays can be read without waiting them out."""

    def __init__(self):
        super().__init__()
        self.delays: list[float] = []

    def wait(self, timeout=None):
        if timeout is None:
            return super().wait()
        self.delays.append(timeout)
        return self.is_set()


@pytest.fixture
def make_notifier():
    made = []

    def make(app=None, **options):
        """A notifier with the fake application ``app``, or with a real
        application when ``app`` is None."""
        options = {
            "token": TOKEN,
            "broadcast_ids": CHATS,
            "listen_ids": [],
            "log": logging.getLogger("test.telegrambot"),
        } | options
        notifier = TelegramNotifier(**options)
        if app is not None:
            notifier._app = app
            notifier._build_app = lambda: app
        made.append(notifier)
        return notifier

    yield make
    for notifier in made:
        notifier.stop()


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_broadcast_photo_returns_while_telegram_is_slow(make_notifier, tmp_path):
    photo = tmp_path / "allsky.jpg"
    photo.write_bytes(b"jpeg bytes")
    app = FakeApplication()
    app.bot.photo_gate.clear()
    notifier = make_notifier(app)
    notifier.start()
    assert wait_for(lambda: app.updater.polling)

    caller = threading.Thread(
        target=notifier.broadcast_photo, args=(str(photo), "all-sky now"), daemon=True
    )
    caller.start()
    caller.join(timeout=1.0)
    assert not caller.is_alive(), "broadcast_photo blocked its caller"

    app.bot.photo_gate.set()
    assert wait_for(lambda: len(app.bot.sent) == len(CHATS))
    assert app.bot.sent == [
        ("photo", chat, b"jpeg bytes", "all-sky now") for chat in CHATS
    ]


def test_photos_and_texts_go_out_in_order(make_notifier, tmp_path):
    photo = tmp_path / "plan.png"
    photo.write_bytes(b"png bytes")
    app = FakeApplication()
    notifier = make_notifier(app)

    # queued before the bot runs: nothing is lost and nothing blocks
    notifier.broadcast("closing")
    notifier.broadcast_photo(str(photo), "the plan")
    notifier.broadcast_photo(str(tmp_path / "missing.png"), "no plot yet")
    notifier.start()

    assert wait_for(lambda: len(app.bot.sent) == 3 * len(CHATS))
    assert [entry[0] for entry in app.bot.sent] == ["text"] * 2 + ["photo"] * 2 + [
        "text"
    ] * 2
    assert app.bot.sent[-1] == ("text", CHATS[-1], "no plot yet")


def test_the_bot_restarts_after_failed_starts(make_notifier, monkeypatch, caplog):
    monkeypatch.setattr(telegrambot, "_MAX_RESTART_DELAY", 20.0, raising=False)
    app = FakeApplication(failures=4)
    notifier = make_notifier(app)
    notifier._stopping = RecordingEvent()

    notifier.broadcast("held while the bot is down")
    with caplog.at_level(logging.DEBUG, logger="test.telegrambot"):
        notifier.start()
        assert wait_for(lambda: app.updater.polling)
        assert wait_for(lambda: len(app.bot.sent) == len(CHATS))

    assert app.attempts == 5
    # 5 s, doubling, up to the maximum
    assert notifier._stopping.delays == [5.0, 10.0, 20.0, 20.0]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, "one error per row of failures"
    assert any("after 4 failed attempt(s)" in r.getMessage() for r in caplog.records)
    assert app.bot.sent[0] == ("text", CHATS[0], "held while the bot is down")


def test_ask_answers_no_at_once_while_the_bot_is_down(make_notifier, monkeypatch):
    import datetime

    monkeypatch.setattr(telegrambot, "_RESTART_DELAY", 60.0, raising=False)
    app = FakeApplication(failures=1)
    notifier = make_notifier(app)
    notifier._listen_ids = [11]
    notifier.start()
    assert wait_for(lambda: app.attempts == 1)

    started = time.monotonic()
    assert notifier.ask("open?", datetime.timedelta(seconds=30)) == "no"
    assert time.monotonic() - started < 1.0


def test_a_command_sent_during_an_outage_does_not_run(make_notifier, bot_api):
    supervisor = FakeSupervisor()
    bot_api.updates = [command(1, "/run open_telescope", datetime.timedelta(hours=5))]
    notifier = make_notifier(supervisor=supervisor)
    notifier.start()

    assert wait_for(lambda: bot_api.sent)
    chat, text = bot_api.sent[0]
    assert chat == CHATS[0]
    assert text.startswith("/run open_telescope was sent at ")
    assert "too old and did not run" in text
    assert supervisor.ran == []

    # a command sent a few seconds ago runs
    bot_api.updates = [command(2, "/run open_telescope", datetime.timedelta(seconds=5))]
    assert wait_for(lambda: supervisor.ran == ["open_telescope"])


def test_the_bot_restarts_when_polling_dies_after_a_good_start(
    make_notifier, bot_api, monkeypatch, caplog
):
    monkeypatch.setattr(telegrambot, "_RESTART_DELAY", 0.05)
    supervisor = FakeSupervisor()
    notifier = make_notifier(supervisor=supervisor)
    with caplog.at_level(logging.DEBUG, logger="test.telegrambot"):
        notifier.start()
        assert wait_for(lambda: notifier._running.is_set() and bot_api.polls() > 3)

        # Telegram answers 401 for a while: the polling task of
        # python-telegram-bot ends, and the bot must start again
        bot_api.status = 401
        assert wait_for(lambda: not notifier._running.is_set()), "crash not seen"
        assert wait_for(lambda: bot_api.calls.count("getMe") >= 3)
        bot_api.status = 200

        assert wait_for(notifier._running.is_set), "the bot did not start again"
        # it polls again: a command sent now runs
        bot_api.updates = [command(1, "/run open_telescope", datetime.timedelta())]
        assert wait_for(lambda: supervisor.ran == ["open_telescope"])
        notifier.broadcast("back")
        assert wait_for(lambda: [t for _, t in bot_api.sent].count("back") == 2)

    ours = [r for r in caplog.records if r.name == "test.telegrambot"]
    assert len([r for r in ours if r.levelno >= logging.ERROR]) == 1
    assert any("failed attempt(s)" in r.getMessage() for r in ours)


def test_a_rejected_token_does_not_reach_the_log(
    make_notifier, bot_api, monkeypatch, caplog
):
    monkeypatch.setattr(telegrambot, "_RESTART_DELAY", 0.01)
    bot_api.status = 401
    notifier = make_notifier()
    with caplog.at_level(logging.DEBUG, logger="test.telegrambot"):
        notifier.start()
        assert wait_for(lambda: bot_api.calls.count("getMe") >= 3)
        notifier.stop()

    # what the supervisor's log handler would write, tracebacks included
    ours = [r for r in caplog.records if r.name == "test.telegrambot"]
    assert all("SECRET" not in caplog.handler.format(r) for r in ours)
    errors = [r for r in ours if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "InvalidToken" in errors[0].getMessage()


def test_a_message_refused_with_429_goes_out_after_the_wait(make_notifier, tmp_path):
    photo = tmp_path / "allsky.jpg"
    photo.write_bytes(b"jpeg bytes")
    app = FakeApplication()
    # the second text to the second chat, and the photo to the second chat
    app.bot.flooded = {4, 9}
    notifier = make_notifier(app)
    for text in ("one", "two", "three"):
        notifier.broadcast(text)
    notifier.broadcast_photo(str(photo), "all-sky now")
    started = time.monotonic()
    notifier.start()

    assert wait_for(lambda: len(app.bot.sent) == 4 * len(CHATS))
    assert time.monotonic() - started >= 0.4, "it did not wait as Telegram asked"
    assert app.bot.sent == [
        ("text", chat, text) for text in ("one", "two", "three") for chat in CHATS
    ] + [("photo", chat, b"jpeg bytes", "all-sky now") for chat in CHATS]


def test_the_text_of_a_failed_photo_keeps_its_place(make_notifier, camera):
    app = FakeApplication()
    notifier = make_notifier(app)
    notifier.broadcast_photo(f"{camera.url}/missing.jpg", "the dome")
    notifier.broadcast("later")
    notifier.start()

    assert wait_for(lambda: len(app.bot.sent) == 2 * len(CHATS))
    texts = [entry[2] for entry in app.bot.sent]
    assert texts == [
        f"Could not fetch photo from {camera.url}/missing.jpg\nthe dome"
    ] * len(CHATS) + ["later"] * len(CHATS)


def test_a_late_message_shows_when_it_was_queued(make_notifier, monkeypatch, tmp_path):
    now = datetime.datetime(2026, 1, 2, 21, 4, 30, tzinfo=datetime.UTC)
    clock = [now]
    monkeypatch.setattr(telegrambot, "_utcnow", lambda: clock[0])
    photo = tmp_path / "dome.jpg"
    photo.write_bytes(b"jpeg bytes")
    app = FakeApplication()
    notifier = make_notifier(app)

    # queued while Telegram is out of reach, sent half an hour later
    notifier.broadcast("Opening dome slit...")
    notifier.broadcast_photo(str(photo))
    clock[0] = now + datetime.timedelta(minutes=30)
    notifier.start()
    assert wait_for(lambda: len(app.bot.sent) == 2 * len(CHATS))

    # sent at once
    notifier.broadcast("Closing dome slit...")
    assert wait_for(lambda: len(app.bot.sent) == 3 * len(CHATS))

    assert [entry[-1] for entry in app.bot.sent[:: len(CHATS)]] == [
        "Opening dome slit... (queued 21:04 UTC)",
        "(queued 21:04 UTC)",
        "Closing dome slit...",
    ]


def test_a_local_photo_is_read_when_it_is_queued(make_notifier, tmp_path):
    photo = tmp_path / "snapshot.jpg"
    app = FakeApplication()
    notifier = make_notifier(app)

    # a checklist that writes each snapshot to the same file
    photo.write_bytes(b"OLD")
    notifier.broadcast_photo(str(photo), "old")
    photo.write_bytes(b"NEW")
    notifier.broadcast_photo(f"file://{photo}", "new")
    notifier.start()

    assert wait_for(lambda: len(app.bot.sent) == 2 * len(CHATS))
    assert [entry[2:] for entry in app.bot.sent[:: len(CHATS)]] == [
        (b"OLD", "old"),
        (b"NEW", "new"),
    ]


def ask_in_thread(notifier, question, seconds=1):
    answers = []
    timeout = datetime.timedelta(seconds=seconds)
    asker = threading.Thread(
        target=lambda: answers.append(notifier.ask(question, timeout)), daemon=True
    )
    asker.start()
    return asker, answers


def test_a_question_comes_after_the_photo_it_is_about(make_notifier, tmp_path):
    photo = tmp_path / "dome.jpg"
    photo.write_bytes(b"jpeg bytes")
    app = FakeApplication()
    app.bot.photo_gate.clear()  # a photo that takes a while to upload
    notifier = make_notifier(app, listen_ids=[CHATS[0]])
    notifier.start()
    assert wait_for(notifier._running.is_set)

    notifier.broadcast_photo(str(photo), "the dome")
    asker, answers = ask_in_thread(notifier, "Open the dome?")
    time.sleep(0.3)
    assert app.bot.sent == [], "the question went out before the photo"

    app.bot.photo_gate.set()
    asker.join(timeout=5)
    assert [entry[0] for entry in app.bot.sent] == ["photo", "photo", "text"]
    assert app.bot.sent[-1] == ("text", CHATS[0], "[waiting 1s] Open the dome?")
    assert answers == ["no"]


def test_a_question_waits_for_earlier_messages_only_up_to_a_limit(
    make_notifier, monkeypatch, tmp_path
):
    monkeypatch.setattr(telegrambot, "_ASK_QUEUE_WAIT", 0.2, raising=False)
    photo = tmp_path / "dome.jpg"
    photo.write_bytes(b"jpeg bytes")
    app = FakeApplication()
    app.bot.photo_gate.clear()  # a photo that does not go out
    notifier = make_notifier(app, listen_ids=[CHATS[0]])
    notifier.start()
    assert wait_for(notifier._running.is_set)

    notifier.broadcast_photo(str(photo), "the dome")
    asker, answers = ask_in_thread(notifier, "Open the dome?")
    assert wait_for(lambda: app.bot.sent, timeout=1.0)
    assert app.bot.sent == [("text", CHATS[0], "[waiting 1s] Open the dome?")]
    app.bot.photo_gate.set()
    asker.join(timeout=5)


def with_credentials(url: str) -> str:
    return url.replace("http://", "http://astro:s3cret%20word@")


def test_a_photo_url_with_credentials_uses_basic_auth(make_notifier, camera):
    camera.credentials = "astro:s3cret word"
    app = FakeApplication()
    notifier = make_notifier(app)
    notifier.broadcast_photo(with_credentials(f"{camera.url}/cam.jpg?size=big"), "cam")
    notifier.start()

    assert wait_for(lambda: len(app.bot.sent) == len(CHATS))
    assert app.bot.sent == [("photo", chat, b"camera jpeg", "cam") for chat in CHATS]
    assert camera.requests[0][0] == "/cam.jpg?size=big"


def test_a_failed_photo_url_shows_no_credentials(make_notifier, camera, caplog):
    camera.credentials = "astro:s3cret word"
    app = FakeApplication()
    notifier = make_notifier(app)
    url = with_credentials(f"{camera.url}/missing.jpg?session=abc123")
    with caplog.at_level(logging.DEBUG, logger="test.telegrambot"):
        notifier.broadcast_photo(url, "cam")
        notifier.start()
        assert wait_for(lambda: len(app.bot.sent) == len(CHATS))

    text = f"Could not fetch photo from {camera.url}/missing.jpg\ncam"
    assert app.bot.sent == [("text", chat, text) for chat in CHATS]
    for secret in ("s3cret", "abc123"):
        assert secret not in caplog.text


def test_a_question_refused_with_429_is_asked_again(make_notifier, bot_api):
    notifier = make_notifier(listen_ids=[CHATS[0]])
    notifier.start()
    assert wait_for(notifier._running.is_set)

    bot_api.flood = [1]  # Telegram refuses the question once
    started = time.monotonic()
    asker, answers = ask_in_thread(notifier, "Open the dome?", 10)
    assert wait_for(lambda: bot_api.buttons), "the question was not asked again"
    assert time.monotonic() - started >= 1.0, "it did not wait as Telegram asked"
    assert bot_api.sent == [(CHATS[0], "[waiting 10s] Open the dome?")]

    yes = next(data for data in bot_api.buttons[0] if data.endswith(":yes"))
    bot_api.updates = [button_press(1, yes)]
    asker.join(timeout=5)
    assert answers == ["yes"]


def test_a_retry_of_a_question_ends_with_the_timeout_of_the_question(
    make_notifier, bot_api
):
    notifier = make_notifier(listen_ids=[CHATS[0]])
    notifier.start()
    assert wait_for(notifier._running.is_set)

    bot_api.flood = [30]  # Telegram asks for a wait longer than the timeout
    started = time.monotonic()
    asker, answers = ask_in_thread(notifier, "Open the dome?", 1)
    asker.join(timeout=5)
    assert answers == ["no"]
    assert time.monotonic() - started < 3.0
    assert bot_api.sent == []


def test_a_long_text_is_cut_to_what_telegram_accepts():
    assert telegrambot._clip("x" * 4096) == "x" * 4096
    assert telegrambot._clip("x" * 5000) == "x" * 4093 + "..."
    assert telegrambot._clip("x" * 2000, 1024) == "x" * 1021 + "..."


def test_a_long_broadcast_and_a_long_caption_go_out_cut(make_notifier, tmp_path):
    photo = tmp_path / "allsky.jpg"
    photo.write_bytes(b"jpeg bytes")
    app = FakeApplication()
    notifier = make_notifier(app)
    notifier.start()

    notifier.broadcast("x" * 5000)
    notifier.broadcast_photo(str(photo), "y" * 2000)

    assert wait_for(lambda: len(app.bot.sent) == 2 * len(CHATS))
    texts = [entry[2] for entry in app.bot.sent if entry[0] == "text"]
    captions = [entry[3] for entry in app.bot.sent if entry[0] == "photo"]
    assert texts == ["x" * 4093 + "..."] * len(CHATS)
    assert captions == ["y" * 1021 + "..."] * len(CHATS)


def test_a_long_answer_to_a_command_goes_out_cut(make_notifier, bot_api):
    supervisor = FakeSupervisor()
    supervisor.reload_checklist = lambda: "checklist reload FAILED\n" + "x" * 5000
    bot_api.updates = [command(1, "/reload", datetime.timedelta(seconds=5))]
    notifier = make_notifier(supervisor=supervisor)
    notifier.start()

    assert wait_for(lambda: bot_api.sent)
    [(chat, text)] = bot_api.sent
    assert chat == CHATS[0]
    assert len(text) == 4096
    assert text.startswith("checklist reload FAILED")
    assert text.endswith("...")
