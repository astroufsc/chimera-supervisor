# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The safety loop and the main loop of the controller, over the fakes."""

import logging
import threading
import time

import pytest
from chimera.controllers.scheduler.status import SchedulerStatus

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import (
    FakeDome,
    FakeSite,
    FakeSwitch,
    FakeTelescope,
    FakeWeatherStation,
    SlowClosingDome,
    SlowDome,
)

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
    function that loads a checklist and gives the supervisor.  With
    ``loops=False`` the loops do not run, and a test calls their cycles."""
    instruments = {
        "/Site/0": FakeSite(),
        "/Dome/0": FakeDome(),
        "/Telescope/0": FakeTelescope(),
        "/Weather/0": FakeWeatherStation(),
        "/Fan/slow": SlowSwitch(),
    }
    supervisors = []

    def start(document, loops=True):
        (tmp_path / "checklist.yaml").write_text(document)
        supervisor = Supervisor()
        supervisor["checklist_dir"] = str(tmp_path)
        supervisor["safety_period"] = 0.02
        supervisor["heartbeat_file"] = str(tmp_path / "supervisor_heartbeat")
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
            response_deadline=5.0,
        )
        supervisor._setup_loops()
        # what the first control() tick does
        assert supervisor._read_site()
        supervisor.reload_checklist()
        supervisor._safety_loop.restart_delay = 0.01
        if loops:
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
        # logged after the cycle of the close ends
        assert wait_for(
            lambda: "safety loop runs again" in [r.getMessage() for r in caplog.records]
        )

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
    # the notify runs on the safety loop, and the photo after it on a thread
    # of the main loop
    assert threads.index(("closed for rain", "supervisor-safety")) < threads.index(
        ("http://camera/dome.jpg", "supervisor-main-send_photo")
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


def test_the_safety_snapshot_reads_the_scheduler_and_robobs_when_needed(
    observatory,
):
    supervisor = observatory(
        CLOSE_ON_RAIN
        + """
stop_robobs_at_dawn:
  safety: true
  conditions:
    - condition: scheduler
      state: busy
    - condition: robobs
      running: true
  responses:
    - action: robobs
      do: stop
"""
    )
    assert sorted(supervisor.safety_engine.ctx.readers) == [
        "domes",
        "robobs",
        "schedulers",
        "weather_stations",
    ]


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


SLOW_PROCEDURE = """
slow_procedure:
  responses:
    - action: fan
      do: switch_on
      fan: /Fan/slow
quick_procedure:
  responses:
    - action: notify
      message: quick
on_scheduler_error:
  responses:
    - action: notify
      message: scheduler error hook
"""


def test_a_run_of_a_slow_procedure_answers_at_once(observatory):
    supervisor = observatory(SLOW_PROCEDURE)
    fan = observatory.instruments["/Fan/slow"]

    started = time.monotonic()
    assert supervisor.run_action("slow_procedure") is True
    assert time.monotonic() - started < 1
    assert fan.entered.wait(3)
    assert supervisor.run_action("no_such_item") is False

    fan.release.set()
    assert wait_for(
        lambda: "'slow_procedure' finished." in supervisor.notifier.messages
    )


def test_a_hook_during_a_slow_procedure_is_queued(observatory):
    supervisor = observatory(SLOW_PROCEDURE)
    fan = observatory.instruments["/Fan/slow"]
    supervisor.run_action("slow_procedure")
    assert fan.entered.wait(3)

    supervisor._watch_program_complete(None, SchedulerStatus.ERROR, "lost guide star")
    time.sleep(0.1)
    assert "scheduler error hook" not in supervisor.notifier.messages

    fan.release.set()
    assert wait_for(lambda: "scheduler error hook" in supervisor.notifier.messages)
    messages = supervisor.notifier.messages
    assert messages.index("'slow_procedure' finished.") < messages.index(
        "scheduler error hook"
    )
    # the hook runs on the main loop, after the procedure
    assert ("scheduler error hook", "supervisor-main-notify") in (
        supervisor.notifier.threads
    )


def test_a_response_past_its_deadline_is_alerted_and_the_main_loop_goes_on(
    observatory, caplog
):
    supervisor = observatory(SLOW_PROCEDURE)
    supervisor.engine.response_deadline = 0.2
    fan = observatory.instruments["/Fan/slow"]
    messages = supervisor.notifier.messages

    with caplog.at_level(logging.INFO, logger=supervisor.log.name):
        supervisor.run_action("slow_procedure")
        supervisor.run_action("quick_procedure")
        assert wait_for(lambda: "'quick_procedure' finished." in messages)
        assert (
            "[slow_procedure] response fan did not end within 0.2 s: it counts as "
            "failed and runs on in the background"
        ) in messages
        assert messages.index("'slow_procedure' FAILED.") < messages.index("quick")

        # while the late run goes on, the same response does not start again
        supervisor.run_action("slow_procedure")
        assert wait_for(lambda: messages.count("'slow_procedure' FAILED.") == 2)
        assert fan.calls == []

        fan.release.set()
        assert wait_for(lambda: fan.calls == ["switch_on"])
        assert wait_for(
            lambda: any(
                "[slow_procedure] response fan ended" in r.getMessage()
                and "after its deadline" in r.getMessage()
                for r in caplog.records
            )
        )
    logged = [r.getMessage() for r in caplog.records]
    assert (
        "[slow_procedure] response fan failed: an earlier run passed its deadline "
        "and still runs"
    ) in logged


def test_a_safety_close_waits_for_the_dome_command_of_a_procedure(observatory, caplog):
    dome = observatory.instruments["/Dome/0"] = SlowDome()
    supervisor = observatory(
        CLOSE_ON_RAIN
        + """
open_dome:
  responses:
    - action: dome
      do: open_slit
"""
    )
    try:
        supervisor.run_action("open_dome")
        assert dome.moving.wait(3)
        with caplog.at_level(logging.INFO, logger=supervisor.log.name):
            observatory.instruments["/Weather/0"].values["raining"] = True
            # the safety loop sees rain on the open slit, and its close waits
            # for the open that runs on the main loop
            assert wait_for(
                lambda: any(
                    r.getMessage().startswith("[close_on_rain] conditions passed")
                    for r in caplog.records
                )
            )
            time.sleep(0.2)
        assert dome.calls == ["open_slit"]
    finally:
        dome.release.set()
    assert wait_for(lambda: dome.calls == ["open_slit", "close_slit"])
    assert wait_for(lambda: "'open_dome' finished." in supervisor.notifier.messages)


CLOSE_WHILE_LOCKED = """
lock_on_rain:
  safety: true
  conditions:
    - condition: rain
      state: raining
  responses:
    - action: dome
      do: close_slit
    - action: lock
      instrument: dome
      key: rain
close_while_locked_dome:
  run: always
  safety: true
  conditions:
    - condition: flag
      instrument: dome
      locked_with_any: [rain]
    - condition: dome
      slit: open
  responses:
    - action: dome
      do: close_slit
"""


def test_a_close_that_takes_several_safety_periods_is_sent_and_announced_once(
    observatory, caplog
):
    dome = observatory.instruments["/Dome/0"] = SlowClosingDome()
    supervisor = observatory(CLOSE_WHILE_LOCKED)
    messages = supervisor.notifier.messages

    with caplog.at_level(logging.INFO, logger=supervisor.log.name):
        # the snapshots read the slit open before the rain starts
        dome.slit_open = True
        time.sleep(0.1)
        observatory.instruments["/Weather/0"].values["raining"] = True
        assert dome.moving.wait(3)
        # the close takes ten safety periods
        time.sleep(0.2)
        dome.release.set()
        assert wait_for(lambda: supervisor.store.has_key("dome", "rain"))
        # later cycles read the slit closed
        time.sleep(0.2)

    # close_while_locked_dome comes after the lock in the same cycle, with
    # the snapshot of the open slit: its close reads the slit closed
    logged = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith("[close_while_locked_dome] conditions passed") for m in logged
    )
    assert "close dome slit: it reads closed, so no command is sent" in logged
    assert dome.calls == ["close_slit"]
    assert messages.count("Closing dome slit...") == 1


def test_each_loop_writes_its_heartbeat(observatory, tmp_path):
    observatory(CLOSE_ON_RAIN).wakeup()
    for loop in ("safety", "main"):
        heartbeat = tmp_path / f"supervisor_heartbeat.{loop}"
        assert wait_for(heartbeat.exists)
        assert wait_for(lambda: int(heartbeat.read_text().split()[1]) >= 1)


def test_the_main_heartbeat_gives_the_deadline_of_the_response_that_runs(
    observatory, tmp_path
):
    supervisor = observatory(SLOW_PROCEDURE)
    fan = observatory.instruments["/Fan/slow"]
    heartbeat = tmp_path / "supervisor_heartbeat.main"

    supervisor.run_action("slow_procedure")
    assert fan.entered.wait(3)
    # the time that the response started, the good cycles, the deadline
    assert len(heartbeat.read_text().split()) == 3
    assert heartbeat.read_text().split()[2] == "5"

    fan.release.set()
    assert wait_for(lambda: len(heartbeat.read_text().split()) == 2)


def test_the_safety_heartbeat_allows_for_a_command_that_runs(observatory, tmp_path):
    dome = observatory.instruments["/Dome/0"] = SlowClosingDome()
    observatory(CLOSE_ON_RAIN)
    heartbeat = tmp_path / "supervisor_heartbeat.safety"

    try:
        rain_on_an_open_dome(observatory.instruments)
        assert dome.moving.wait(3)
        # the time that the close started, the good cycles, the bound of a
        # command: proxy_timeout
        assert heartbeat.read_text().split()[2] == "300"
    finally:
        dome.release.set()
    assert wait_for(lambda: len(heartbeat.read_text().split()) == 2)


class WatchedLock:
    """A reentrant lock that sets ``waiting`` when a thread starts to wait
    for it in a ``with`` block."""

    def __init__(self):
        self._lock = threading.RLock()
        self.waiting = threading.Event()

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.waiting.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


def stop_while_waiting(supervisor, lock_name, cycle):
    """Run ``cycle`` on a thread while the test holds the lock
    ``lock_name``.  Stop the checklist when the thread waits for the lock,
    and wait for the thread to end."""
    lock = WatchedLock()
    setattr(supervisor, lock_name, lock)
    with lock:  # a reload, a job or a cycle holds the lock
        lock.waiting.clear()
        thread = threading.Thread(target=cycle)
        thread.start()
        assert lock.waiting.wait(3)  # the thread passed its first test
        supervisor.stop_checklist()
    thread.join(3)


def test_a_stop_while_the_main_loop_waits_for_its_lock_runs_no_cycle(observatory):
    supervisor = observatory(SLOW_FANS, loops=False)
    cycles = []
    supervisor.engine.run_cycle = lambda: cycles.append("main")
    supervisor._trigger.set()

    stop_while_waiting(supervisor, "_cycle_lock", supervisor._main_cycle)

    assert cycles == []


def test_a_stop_while_the_safety_loop_waits_for_its_lock_runs_no_cycle(
    observatory,
):
    supervisor = observatory(CLOSE_ON_RAIN, loops=False)
    cycles = []
    supervisor.safety_engine.run_cycle = lambda: cycles.append("safety")

    stop_while_waiting(supervisor, "_safety_lock", supervisor._safety_cycle)

    assert cycles == []


def record_evaluated(engine):
    """Record the names of the items that ``engine`` evaluates, instead of
    evaluating them."""
    evaluated = []
    engine.evaluate_item = lambda item: evaluated.append(item.name)
    return evaluated


def stop_just_before_the_cycle(supervisor, engine):
    """Stop the checklist when ``engine.run_cycle()`` is called: after the
    loop decided to run the cycle, before the cycle starts."""
    run_cycle = engine.run_cycle

    def stop_then_run_cycle():
        supervisor.stop_checklist()
        run_cycle()

    engine.run_cycle = stop_then_run_cycle


def test_a_stop_after_the_main_loop_decided_to_run_ends_the_cycle(observatory):
    supervisor = observatory(SLOW_FANS, loops=False)
    evaluated = record_evaluated(supervisor.engine)
    stop_just_before_the_cycle(supervisor, supervisor.engine)
    supervisor._trigger.set()

    supervisor._main_cycle()

    assert evaluated == []


def test_a_stop_after_the_safety_loop_decided_to_run_ends_the_cycle(observatory):
    supervisor = observatory(CLOSE_ON_RAIN, loops=False)
    evaluated = record_evaluated(supervisor.safety_engine)
    stop_just_before_the_cycle(supervisor, supervisor.safety_engine)

    supervisor._safety_cycle()

    assert evaluated == []


def test_an_abort_while_the_checklist_runs_does_not_block_the_next_cycles(
    observatory,
):
    supervisor = observatory(CLOSE_ON_RAIN + SLOW_FANS, loops=False)
    main = record_evaluated(supervisor.engine)
    safety = record_evaluated(supervisor.safety_engine)
    supervisor.engine.abort()  # aborts that are not a stop
    supervisor.safety_engine.abort()
    supervisor._trigger.set()

    supervisor._main_cycle()
    supervisor._safety_cycle()

    assert main == ["fans_on"]
    assert safety == ["close_on_rain"]


def test_responses_handed_off_before_a_stop_do_not_run_after_a_main_cycle(
    observatory,
):
    document = (
        CLOSE_ON_RAIN
        + """
    - action: send_photo
      url: http://camera/dome.jpg
"""
    )
    supervisor = observatory(document, loops=False)
    rain_on_an_open_dome(observatory.instruments)
    supervisor._trigger.set()

    # the main loop waits for its lock, and meanwhile the safety loop hands
    # the photo off and the checklist is stopped
    lock = WatchedLock()
    supervisor._cycle_lock = lock
    with lock:
        lock.waiting.clear()
        thread = threading.Thread(target=supervisor._main_cycle)
        thread.start()
        assert lock.waiting.wait(3)
        supervisor._safety_cycle()  # closes the slit and hands the photo off
        supervisor.stop_checklist()
    thread.join(3)
    supervisor._run_jobs()

    assert observatory.instruments["/Dome/0"].calls == ["close_slit"]
    assert supervisor.notifier.photos == []


def test_responses_handed_off_before_a_stop_do_not_run_after_it(observatory):
    document = (
        CLOSE_ON_RAIN
        + """
    - action: send_photo
      url: http://camera/dome.jpg
"""
    )
    supervisor = observatory(document, loops=False)
    rain_on_an_open_dome(observatory.instruments)
    supervisor._safety_cycle()  # closes the slit and hands the photo off
    assert observatory.instruments["/Dome/0"].calls == ["close_slit"]

    supervisor.stop_checklist()
    supervisor._run_jobs()
    assert supervisor.notifier.photos == []

    # after a start, the stop that the main engine saw does not stay
    supervisor.start_checklist()
    item = supervisor.engine.item("close_on_rain")
    supervisor._hand_off(item, item.responses[1:])
    supervisor._run_jobs()
    assert supervisor.notifier.photos == [("http://camera/dome.jpg", "")]


def test_a_hook_queued_before_a_stop_is_skipped(observatory, caplog):
    supervisor = observatory(SLOW_PROCEDURE, loops=False)
    supervisor._watch_program_complete(None, SchedulerStatus.ERROR, "lost guide star")
    supervisor.stop_checklist()

    with caplog.at_level(logging.WARNING, logger=supervisor.log.name):
        supervisor._run_jobs()

    assert "scheduler error hook" not in supervisor.notifier.messages
    assert "hook 'on_scheduler_error' skipped: the checklist is stopped" in [
        r.getMessage() for r in caplog.records
    ]


def test_a_hook_of_an_inactive_item_is_skipped(observatory, caplog):
    supervisor = observatory(SLOW_PROCEDURE, loops=False)
    supervisor.deactivate("on_scheduler_error")
    supervisor._watch_program_complete(None, SchedulerStatus.ERROR, "lost guide star")

    with caplog.at_level(logging.WARNING, logger=supervisor.log.name):
        supervisor._run_jobs()

    assert "scheduler error hook" not in supervisor.notifier.messages
    assert "hook 'on_scheduler_error' skipped: the item is inactive" in [
        r.getMessage() for r in caplog.records
    ]


def test_a_run_by_name_works_while_the_checklist_is_stopped(observatory):
    supervisor = observatory(SLOW_PROCEDURE, loops=False)
    supervisor.stop_checklist()

    assert supervisor.run_action("quick_procedure") is True
    supervisor._run_jobs()

    assert "quick" in supervisor.notifier.messages
    assert "'quick_procedure' finished." in supervisor.notifier.messages


#: ``1min`` is not a duration, so the file fails to load
BAD_DURATION = """
slow_script:
  responses:
    - action: run_script
      path: /bin/true
      timeout: 1min
"""


def test_a_start_with_a_failed_file_runs_no_item_on_either_loop(observatory, tmp_path):
    (tmp_path / "weather.yaml").write_text(BAD_DURATION)
    supervisor = observatory(CLOSE_ON_RAIN + SLOW_FANS, loops=False)
    supervisor._load_checklist(at_start=True)
    main = record_evaluated(supervisor.engine)
    safety = record_evaluated(supervisor.safety_engine)
    supervisor._trigger.set()

    supervisor._main_cycle()
    supervisor._safety_cycle()

    assert (main, safety) == ([], [])

    (tmp_path / "weather.yaml").unlink()
    assert supervisor.reload_checklist().startswith("checklist loaded")
    supervisor._trigger.set()
    supervisor._main_cycle()
    supervisor._safety_cycle()

    assert (main, safety) == (["fans_on"], ["close_on_rain"])
