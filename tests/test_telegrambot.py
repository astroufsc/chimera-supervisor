# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""TelegramNotifier with a fake Telegram application: nothing it does may
block the caller, and the bot comes back after a failure."""

import asyncio
import logging
import threading
import time

import pytest
import telegram.error

from chimera_supervisor import telegrambot
from chimera_supervisor.telegrambot import TelegramNotifier

CHATS = [11, 22]


class FakeBot:
    def __init__(self):
        self.sent: list[tuple] = []
        #: send_photo waits for this, to stand for a slow Telegram
        self.photo_gate = threading.Event()
        self.photo_gate.set()

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append(("text", chat_id, text))

    async def send_photo(self, chat_id, photo, caption=None):
        while not self.photo_gate.is_set():
            await asyncio.sleep(0.01)
        self.sent.append(("photo", chat_id, photo, caption))


class FakeUpdater:
    def __init__(self):
        self.polling = False

    async def start_polling(self):
        self.polling = True

    async def stop(self):
        self.polling = False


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

    def make(app):
        notifier = TelegramNotifier(
            token="123456:fake",
            broadcast_ids=CHATS,
            listen_ids=[],
            log=logging.getLogger("test.telegrambot"),
        )
        notifier._app = app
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
