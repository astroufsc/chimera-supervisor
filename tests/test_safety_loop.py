# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The safety loop and the main loop of the controller, over the fakes."""

import logging
import threading
import time

import pytest

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import FakeDome, FakeSite, FakeSwitch, FakeTelescope, FakeWeatherStation

CLOSE_ON_RAIN = """
close_on_rain:
  safety: true
  conditions:
    - condition: rain
      state: raining
    - condition: dome
      slit: open
  responses:
    - action: dome
      do: close_slit
"""

SLOW_FANS = """
fans_on:
  run: always
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: fan
      do: switch_on
      fan: /Fan/slow
"""


class SlowSwitch(FakeSwitch):
    """A fan whose switch_on blocks until the test releases it."""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def switch_on(self):
        self.entered.set()
        self.release.wait(10)
        return super().switch_on()


class ThreadNotifier(RecordingNotifier):
    """Records the thread of each broadcast and photo."""

    def __init__(self):
        super().__init__()
        self.threads: list[tuple[str, str]] = []

    def broadcast(self, message):
        self.threads.append((message, threading.current_thread().name))
        super().broadcast(message)

    def broadcast_photo(self, url, message=""):
        self.threads.append((url, threading.current_thread().name))
        super().broadcast_photo(url, message)


@pytest.fixture
def observatory(tmp_path):
    """A Supervisor over the fakes, with both loops running: yields a
    function that loads a checklist and gives the supervisor."""
    instruments = {
        "/Site/0": FakeSite(),
        "/Dome/0": FakeDome(),
        "/Telescope/0": FakeTelescope(),
        "/Weather/0": FakeWeatherStation(),
        "/Fan/slow": SlowSwitch(),
    }
    supervisors = []

    def start(document):
        (tmp_path / "checklist.yaml").write_text(document)
        supervisor = Supervisor()
        supervisor["checklist_dir"] = str(tmp_path)
        supervisor["safety_period"] = 0.02
        supervisor.store = StateStore(":memory:")
        supervisor.notifier = ThreadNotifier()
        supervisor._locations = {
            "site": ["/Site/0"],
            "dome": ["/Dome/0"],
            "telescope": ["/Telescope/0"],
            "weatherstations": ["/Weather/0"],
        }
        supervisor.get_proxy = instruments.__getitem__
        for name in ("site", "dome", "telescope", "weatherstations"):
            supervisor.store.register_instrument(name)
        supervisor.engine = Engine(
            ctx=supervisor._build_context(),
            store=supervisor.store,
            log=supervisor.log,
            safety=False,
        )
        supervisor._setup_loops()
        supervisor.reload_checklist()
        supervisor._safety_loop.restart_delay = 0.01
        supervisor._main_loop.start()
        supervisor._safety_loop.start()
        supervisors.append(supervisor)
        return supervisor

    start.instruments = instruments
    yield start

    instruments["/Fan/slow"].release.set()
    for supervisor in supervisors:
        supervisor.__stop__()


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def rain_on_an_open_dome(instruments):
    instruments["/Weather/0"].values["raining"] = True
    instruments["/Dome/0"].slit_open = True


def test_a_slow_procedure_does_not_delay_a_safety_close(observatory):
    supervisor = observatory(CLOSE_ON_RAIN + SLOW_FANS)
    dome, fan = observatory.instruments["/Dome/0"], observatory.instruments["/Fan/slow"]
    supervisor.wakeup()
    assert fan.entered.wait(3)

    rain_on_an_open_dome(observatory.instruments)

    assert wait_for(lambda: dome.calls == ["close_slit"])
    # the main loop still waits for the fan
    assert not fan.release.is_set() and fan.calls == []


def test_the_safety_loop_starts_again_after_a_crash(observatory, caplog):
    supervisor = observatory(CLOSE_ON_RAIN)
    engine = supervisor.safety_engine
    run_cycle = engine.run_cycle
    calls = []

    def crash_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        run_cycle()

    with caplog.at_level(logging.INFO, logger=supervisor.log.name):
        supervisor._safety_loop.stop()
        engine.run_cycle = crash_once
        supervisor._safety_loop.start()
        rain_on_an_open_dome(observatory.instruments)

        assert wait_for(lambda: observatory.instruments["/Dome/0"].calls)

    assert (
        "supervisor: the safety loop crashed (RuntimeError: boom); "
        "it starts again in 0.01 s"
    ) in supervisor.notifier.messages
    logged = [r.getMessage() for r in caplog.records]
    assert "safety loop started, every 0.02 s" in logged
    assert "safety loop stopped" in logged
    assert "safety loop crashed; it starts again in 0.01 s" in logged
    assert "safety loop runs again" in logged


def test_photos_of_a_safety_item_reach_the_main_loop(observatory):
    document = (
        CLOSE_ON_RAIN
        + """
    - action: send_photo
      url: http://camera/dome.jpg
    - action: notify
      message: closed for rain
"""
    )
    supervisor = observatory(document)
    rain_on_an_open_dome(observatory.instruments)

    assert wait_for(lambda: supervisor.notifier.photos)
    assert observatory.instruments["/Dome/0"].calls == ["close_slit"]
    threads = supervisor.notifier.threads
    # the notify runs on the safety loop, and the photo after it on the main
    assert threads.index(("closed for rain", "supervisor-safety")) < threads.index(
        ("http://camera/dome.jpg", "supervisor-main")
    )


def test_each_loop_keeps_the_retries_and_first_sight_of_its_items(observatory):
    document = (
        CLOSE_ON_RAIN
        + """
evening:
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: notify
      message: evening
"""
    )
    supervisor = observatory(document)
    dome = observatory.instruments["/Dome/0"]

    def stuck():
        dome.calls.append("close_slit")
        raise TimeoutError("no answer")

    dome.close_slit = stuck
    supervisor.wakeup()
    rain_on_an_open_dome(observatory.instruments)

    retries = supervisor.safety_engine._retries
    assert wait_for(
        lambda: "close_on_rain" in retries and retries["close_on_rain"].failures >= 2
    )
    assert supervisor.engine._retries == {}
    # first sight of a normal item records its status without firing
    assert wait_for(lambda: supervisor.store.item_status("evening") is True)
    assert "evening" not in supervisor.notifier.messages


def test_the_safety_snapshot_reads_the_telescopes_only_when_needed(observatory):
    supervisor = observatory(CLOSE_ON_RAIN)
    ctx = supervisor.safety_engine.ctx
    assert sorted(ctx.readers) == ["domes", "weather_stations"]
    assert ctx.read_timeout == 5.0
    assert ctx.domes is supervisor.engine.ctx.domes

    supervisor = observatory(
        CLOSE_ON_RAIN
        + """
park_at_dawn:
  safety: true
  conditions:
    - condition: telescope
      state: unparked
  responses:
    - action: telescope
      do: park
"""
    )
    assert sorted(supervisor.safety_engine.ctx.readers) == [
        "domes",
        "telescopes",
        "weather_stations",
    ]
