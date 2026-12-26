# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The controller pings each configured role at start and on reload."""

import random
import threading

import pytest
from chimera.core.bus import Bus
from chimera.core.chimeraobject import ChimeraObject
from chimera.core.exceptions import BusDeadException, ChimeraObjectException
from chimera.core.manager import Manager
from chimera.core.state import State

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
    """A proxy that only answers ping_state(); ``answer`` may be an exception
    or a function."""

    def __init__(self, answer, timeouts):
        self._answer = answer
        self._timeouts = timeouts

    def ping_state(self, timeout=5.0):
        self._timeouts.append(timeout)
        if isinstance(self._answer, Exception):
            raise self._answer
        if callable(self._answer):
            return self._answer()
        return self._answer


def make(answers=None):
    """A Supervisor whose roles answer the ping as ``answers`` says; the key
    None is the supervisor itself."""
    answers = answers or {}
    sup = Supervisor()
    sup._locations = {role: list(locs) for role, locs in LOCATIONS.items()}
    sup._BUS_POLL = 0.01
    sup.notifier = _SignalingNotifier()
    sup.timeouts = []
    sup.get_proxy = lambda location=None: _Pinger(
        answers.get(location, State.RUNNING), sup.timeouts
    )
    return sup


def test_a_configured_role_that_is_not_running_is_broadcast():
    sup = make(
        {
            "/FakeDome/dome": State.STOPPED,
            "/WS/a": None,
            "/WS/b": RuntimeError("bus is dead"),
        }
    )

    sup._broadcast_down_roles()

    assert sup.notifier.messages == [
        "supervisor role(s) configured but NOT running: "
        "dome (/FakeDome/dome: STOPPED), weatherstations (/WS/a: no answer), "
        "weatherstations (/WS/b: no answer)"
    ]
    # one short ping per configured location, and one to the own bus
    assert sup.timeouts == [Supervisor._PING_TIMEOUT] * 6
    assert Supervisor._PING_TIMEOUT <= 5


def test_nothing_is_broadcast_when_every_role_is_running():
    sup = make()
    sup._broadcast_down_roles()
    assert sup.notifier.messages == []


def test_the_roles_are_pinged_at_the_same_time():
    # each ping waits for the other one: one after the other, both would fail
    both = threading.Barrier(2, timeout=5)

    def answer():
        both.wait()
        return State.RUNNING

    sup = make({"/WS/a": answer, "/WS/b": answer})
    sup._broadcast_down_roles()
    assert sup.notifier.messages == []


def test_the_roles_are_pinged_only_when_the_bus_serves():
    looks = iter([None, None, State.RUNNING])
    served = threading.Event()

    def own_bus():
        state = next(looks)
        if state is not None:
            served.set()
        return state

    def dome():
        return State.RUNNING if served.is_set() else None

    sup = make({None: own_bus, "/FakeDome/dome": dome})
    sup._broadcast_down_roles()
    assert served.is_set()
    assert sup.notifier.messages == []


def test_a_dead_bus_ends_the_wait():
    sup = make({None: BusDeadException("bus is dead"), "/FakeDome/dome": None})
    sup._broadcast_down_roles()
    assert sup.notifier.messages == []


def test_a_shutdown_ends_the_wait_for_the_bus():
    sup = make({None: None, "/FakeDome/dome": None})
    sup._shutdown.set()
    sup._broadcast_down_roles()
    assert sup.notifier.messages == []


def test_the_ping_runs_on_its_own_thread():
    started, release = threading.Event(), threading.Event()

    def slow_no_answer():
        started.set()
        release.wait(5)
        return None

    sup = make({"/FakeDome/dome": slow_no_answer})

    sup._ping_roles()  # returns while the dome ping still waits
    assert started.wait(5)
    assert sup.notifier.messages == []

    release.set()
    assert sup.notifier.sent.wait(5)
    assert "dome (/FakeDome/dome: no answer)" in sup.notifier.messages[0]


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
    directory = tmp_path / "checklist"
    directory.mkdir()
    (directory / "items.yaml").write_text(
        "checklist:\n  park_it:\n    responses:\n      - action: telescope\n"
        "        do: park\n"
    )
    return directory


def test_a_reload_pings_the_roles_after_the_first_tick(checklist_dir):
    sup = make()
    sup["checklist_dir"] = str(checklist_dir)
    sup.store = StateStore(":memory:")
    sup.engine = Engine(ctx=Context(), store=sup.store)
    pings = []
    sup._ping_roles = lambda: pings.append(True)

    # the reload in __start__ leaves the ping to the first tick
    assert "1 item(s)" in sup.reload_checklist()
    assert pings == []

    sup._events_connected = True
    assert "1 item(s)" in sup.reload_checklist()
    assert pings == [True]


class _Instrument(ChimeraObject):
    pass


class _BrokenInstrument(ChimeraObject):
    def __start__(self):
        raise RuntimeError("no hardware")


def test_the_roles_of_a_real_manager(checklist_dir, tmp_path):
    """A failed start and a wrong location are reported; a running object and
    a role that is None are not."""
    bus = Bus(f"tcp://127.0.0.1:{random.randint(20000, 60000)}")
    manager = Manager(bus)
    serving = threading.Thread(target=bus.run_forever, daemon=True)
    serving.start()
    try:
        manager.add_class(_Instrument, "tel")
        with pytest.raises(ChimeraObjectException):
            manager.add_class(_BrokenInstrument, "dome")
        manager.add_class(
            Supervisor,
            "main",
            {
                "site": None,
                "telescope": "/_Instrument/tel",
                "dome": "/_BrokenInstrument/dome",
                "camera": None,
                "weatherstations": "/_Instrument/typo",
                "checklist_dir": str(checklist_dir),
                "state_db": str(tmp_path / "state.db"),
            },
            start=False,
        )
        sup = manager.resources.get("/Supervisor/main").instance
        sup._setup_notifier = lambda: setattr(sup, "notifier", _SignalingNotifier())
        manager.start("/Supervisor/main")

        assert sup.notifier.sent.wait(10)
        assert sup.notifier.messages == [
            "supervisor role(s) configured but NOT running: "
            "dome (/_BrokenInstrument/dome: STOPPED), "
            "weatherstations (/_Instrument/typo: no answer)"
        ]
    finally:
        manager.shutdown()
        bus.shutdown()
        serving.join(10)
