# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The controller pings each configured role at start and on reload."""

import threading

import pytest

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

LOCATIONS = {
    "site": ["/Site/obs"],
    "telescope": ["/FakeTelescope/tel"],
    "dome": ["/FakeDome/dome"],
    "weatherstations": ["/WS/a", "/WS/b"],
}


class _SignalingNotifier(RecordingNotifier):
    def __init__(self):
        super().__init__()
        self.sent = threading.Event()

    def broadcast(self, message: str) -> None:
        super().broadcast(message)
        self.sent.set()


class _Pinger:
    """A proxy that only answers ping(); ``answer`` may be an exception."""

    def __init__(self, answer, timeouts):
        self._answer = answer
        self._timeouts = timeouts

    def ping(self, timeout=5.0):
        self._timeouts.append(timeout)
        if isinstance(self._answer, Exception):
            raise self._answer
        if callable(self._answer):
            return self._answer()
        return self._answer


def make(answers=None):
    """A Supervisor whose roles answer the ping as ``answers`` says."""
    answers = answers or {}
    sup = Supervisor()
    sup._locations = {role: list(locs) for role, locs in LOCATIONS.items()}
    sup.notifier = _SignalingNotifier()
    sup.timeouts = []
    sup.get_proxy = lambda location=None: _Pinger(
        answers.get(location, True), sup.timeouts
    )
    return sup


def test_a_configured_role_that_does_not_answer_is_broadcast():
    sup = make({"/FakeDome/dome": False, "/WS/b": RuntimeError("bus is dead")})

    sup._broadcast_silent_roles()

    assert sup.notifier.messages == [
        "supervisor role(s) configured but NOT answering: "
        "dome (/FakeDome/dome), weatherstations (/WS/b)"
    ]
    # one short ping per configured location
    assert sup.timeouts == [Supervisor._PING_TIMEOUT] * 5
    assert Supervisor._PING_TIMEOUT <= 5


def test_nothing_is_broadcast_when_every_role_answers():
    sup = make()
    sup._broadcast_silent_roles()
    assert sup.notifier.messages == []


def test_the_ping_runs_on_its_own_thread():
    started, release = threading.Event(), threading.Event()

    def slow_no_answer():
        started.set()
        release.wait(5)
        return False

    sup = make({"/FakeDome/dome": slow_no_answer})

    sup._ping_roles()  # returns while the dome ping still waits
    assert started.wait(5)
    assert sup.notifier.messages == []

    release.set()
    assert sup.notifier.sent.wait(5)
    assert "dome (/FakeDome/dome)" in sup.notifier.messages[0]


def test_the_first_control_tick_pings_the_roles():
    sup = make()
    sup.store = StateStore(":memory:")
    sup.engine = Engine(ctx=Context(), store=sup.store)
    pings = []
    sup._ping_roles = lambda: pings.append(True)

    sup.control()
    assert pings == [True]
    sup.control()  # later ticks do not ping again
    assert pings == [True]


@pytest.fixture
def checklist_dir(tmp_path):
    (tmp_path / "items.yaml").write_text(
        "checklist:\n  park_it:\n    responses:\n      - action: telescope\n"
        "        do: park\n"
    )
    return tmp_path


def test_a_reload_pings_the_roles_once_the_bus_serves(checklist_dir):
    sup = make()
    sup["checklist_dir"] = str(checklist_dir)
    sup.store = StateStore(":memory:")
    sup.engine = Engine(ctx=Context(), store=sup.store)
    pings = []
    sup._ping_roles = lambda: pings.append(True)

    # the reload in __start__ comes before the bus serves: no ping
    assert "1 item(s)" in sup.reload_checklist()
    assert pings == []

    sup._events_connected = True
    assert "1 item(s)" in sup.reload_checklist()
    assert pings == [True]
