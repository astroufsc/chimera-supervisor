# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The safety rules in each safety cycle, with a fake clock."""

import dataclasses
import datetime
import logging
import threading

import pytest
import yaml

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core import rules, safety_rules, snapshot
from chimera_supervisor.core.actions import (
    CameraAction,
    NotifyAction,
    RobObsAction,
    SchedulerAction,
    TelescopeAction,
)
from chimera_supervisor.core.checklist import ChecklistItem
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import (
    FakeDome,
    FakeSite,
    FakeStartStop,
    FakeSwitch,
    FakeWeatherStation,
    make_context,
)


def section(text: str) -> rules.Rules:
    """The section of ``text``.  A section that names no stop group names
    ``stop_observing``."""
    cfg = yaml.safe_load(text)["safety"]
    cfg.setdefault("stop", "stop_observing")
    return rules.parse_section(cfg, "test")


def stop_observing() -> ChecklistItem:
    return ChecklistItem(
        "stop_observing",
        responses=[
            RobObsAction("stop"),
            SchedulerAction("stop"),
            TelescopeAction("stop_tracking"),
            CameraAction("abort_exposure"),
        ],
    )


T0 = datetime.datetime(2026, 7, 6, 3, 0, 0)
SAFE = {
    "humidity": 50.0,
    "temperature": 15.0,
    "dew_point": 5.0,
    "wind_speed": 5.0,
    "transparency": 90.0,
    "rain": False,
}


class FakeSun:
    def __init__(self, altitude=-30.0):
        self.alt = altitude

    def altitude(self, when):
        return self.alt


class Cycles:
    """A tracker over a context whose snapshot the test writes, at a time
    that the test moves (the fake clock)."""

    def __init__(self, text, **context):
        self.ctx = make_context(**context)
        self.ctx.sun = FakeSun()
        self.time = T0
        self.tracker = safety_rules.Tracker(section(text))
        #: what the snapshot reads from robobs
        self.robobs_running = False

    def run(self, minutes=0.0, slit=True, stale=False, **values):
        """Move the clock, write a snapshot with ``values`` (None: a failed
        read), and decide."""
        self.time += datetime.timedelta(minutes=minutes)
        t = self.time
        stamp = t - datetime.timedelta(hours=1) if stale else t
        station = {"measured_at": snapshot.Reading(stamp, None, t)}
        for key, value in {**SAFE, **values}.items():
            station[key] = (
                snapshot.Reading(None, "no answer within 5 s", t)
                if value is None
                else snapshot.Reading(value, None, t)
            )
        dome = {"slit_open": snapshot.Reading(slit, None, t)}
        robobs = {"running": snapshot.Reading(self.robobs_running, None, t)}
        self.ctx.snapshot = snapshot.Snapshot(
            time=t, domes=(dome,), weather_stations=(station,), robobs=(robobs,)
        )
        return self.tracker.decide(self.ctx)


@pytest.mark.parametrize(
    ("rule", "unsafe", "action"),
    [
        ("humidity: {close_above: 98}", {"humidity": 99.0}, "close"),
        ("wind: {close_above: 16}", {"wind_speed": 17.0}, "close"),
        ("dew_point: {close_above: 10}", {"dew_point": 11.0}, "close"),
        ("dew_gap: {close_below: 2}", {"temperature": 10.0, "dew_point": 9.0}, "close"),
        (
            "transparency: {close_below: 30, action: stop}",
            {"transparency": 20.0},
            "stop",
        ),
        ("rain: {close_when: raining}", {"rain": True}, "close"),
        ("sun: {close_above: 0}", {"sun": 5.0}, "close"),
    ],
)
def test_each_reason_starts_and_ends(rule, unsafe, action):
    cycles = Cycles(f"safety:\n  {rule}\n")
    name = rule.split(":")[0]
    assert cycles.run().action == "open-allowed"
    if "sun" in unsafe:
        cycles.ctx.sun.alt = unsafe.pop("sun")
    decision = cycles.run(1, **unsafe)
    assert (decision.action, decision.names) == (action, (name,))
    cycles.ctx.sun.alt = -30.0
    assert cycles.run(1).action == "open-allowed"


def test_the_unsafe_extreme_of_the_stations():
    cycles = Cycles("safety:\n  humidity: {close_above: 98}\n")
    cycles.run()
    wet = dict(cycles.ctx.snapshot.weather_stations[0])
    wet["humidity"] = snapshot.Reading(99.0, None, T0)
    cycles.ctx.snapshot = dataclasses.replace(
        cycles.ctx.snapshot,
        weather_stations=(cycles.ctx.snapshot.weather_stations[0], wet),
    )
    decision = cycles.tracker.decide(cycles.ctx)
    assert decision.texts == ("humidity: 99.00 at station 1 above 98",)


def test_a_reason_ends_only_after_reopen_after_below_reopen_below():
    cycles = Cycles(
        "safety:\n  humidity: {close_above: 98, reopen_below: 97, reopen_after: 15m}\n"
    )
    steps = [
        (0, 99.0, "99.00 at station 0 above 98"),
        (5, 97.5, "97.50 at station 0, not below 97 yet"),
        (5, 96.0, "96.00 at station 0 below 97 for 0s of 15m"),
        (10, 96.5, "96.50 at station 0 below 97 for 10m of 15m"),
        # back above reopen_below: the time starts again
        (2, 97.2, "97.20 at station 0, not below 97 yet"),
        (1, 96.0, "96.00 at station 0 below 97 for 0s of 15m"),
        (14, 96.0, "96.00 at station 0 below 97 for 14m of 15m"),
    ]
    for minutes, humidity, text in steps:
        decision = cycles.run(minutes, humidity=humidity)
        assert decision.texts == (f"humidity: {text}",)
        assert decision.action == "close"
    assert cycles.run(1, humidity=96.0).action == "open-allowed"
    # between the limits, a reason that does not hold does not start
    assert cycles.run(1, humidity=97.9).action == "open-allowed"
    assert cycles.run(1, humidity=98.1).action == "close"


def test_rain_ends_after_it_is_dry_for_reopen_after():
    cycles = Cycles("safety:\n  rain: {close_when: raining, reopen_after: 30m}\n")
    assert cycles.run(rain=True).texts == ("rain: raining at station 0",)
    assert cycles.run(10).texts == ("rain: dry at 1 station(s) for 0s of 30m",)
    assert cycles.run(29).action == "close"
    assert cycles.run(1).action == "open-allowed"


def test_unknown_data_holds_and_says_so():
    cycles = Cycles(
        "safety:\n"
        "  humidity: {close_above: 98, reopen_below: 97, reopen_after: 15m}\n"
        "  rain: {close_when: raining}\n"
        "  sun: {close_above: 0}\n"
    )
    cycles.run(humidity=99.0)
    cycles.run(1, humidity=90.0)
    cycles.run(10, humidity=90.0)

    decision = cycles.run(1, stale=True)
    assert decision.action == "close"
    assert decision.texts == (
        "humidity: unknown, counts as holding (station 0: stale)",
        "rain: unknown, counts as holding (station 0: stale)",
    )
    # the time below reopen_below starts again after the gap
    assert cycles.run(1).texts == (
        "humidity: 50.00 at station 0 below 97 for 0s of 15m",
    )
    assert cycles.run(1, rain=None).texts[1:] == (
        "rain: unknown, counts as holding (station 0: rain unknown "
        "(no answer within 5 s))",
    )

    cycles.ctx.sun = None
    assert "sun: unknown, counts as holding (the site's coordinates are unknown)" in (
        cycles.run(1).texts
    )
    cycles.ctx.snapshot = None
    decision = cycles.tracker.decide(cycles.ctx)
    assert decision.names == ("humidity", "rain", "sun")
    assert all("no snapshot of the instruments" in text for text in decision.texts)


def test_a_new_tracker_starts_each_reason_as_holding():
    text = (
        "safety:\n  humidity: {close_above: 98, reopen_below: 97, reopen_after: 15m}\n"
    )
    cycles = Cycles(text)
    assert cycles.run().action == "close"
    assert cycles.run(15).action == "open-allowed"

    # the same rule after a reload keeps its state
    cycles.tracker = safety_rules.Tracker(section(text), previous=cycles.tracker)
    assert cycles.run(1).action == "open-allowed"
    # a changed rule starts again
    changed = text.replace("15m", "20m")
    cycles.tracker = safety_rules.Tracker(section(changed), previous=cycles.tracker)
    assert cycles.run(1).action == "close"


def test_the_operator_holds():
    cycles = Cycles(
        "safety:\n"
        "  transparency: {close_below: 30, action: stop}\n"
        "  wind: {close_above: 16}\n"
    )
    flags = cycles.ctx.flags
    assert cycles.run().action == "open-allowed"

    flags.lock("dome", "manual")
    decision = cycles.run(1)
    assert (decision.action, decision.texts) == (
        "keep",
        ("manual: the dome has this lock key",),
    )
    # manual keeps the dome open when a stop reason holds
    assert cycles.run(1, transparency=10.0).action == "keep"
    # a reason that closes still closes
    assert cycles.run(1, transparency=10.0, wind_speed=20.0).action == "close"
    flags.unlock("dome", "manual")
    assert cycles.run(1, transparency=10.0).action == "stop"

    flags.lock("dome", "operator")
    assert cycles.run(1).names == ("operator",)
    assert cycles.run(1).action == "close"
    flags.unlock("dome", "operator")
    assert cycles.run(1).action == "open-allowed"


def test_holds_that_cannot_be_read_count_as_holding():
    class BrokenStore:
        def has_key(self, instrument, key):
            raise OSError("disk I/O error")

    cycles = Cycles("safety: {}\n")
    cycles.ctx.flags = BrokenStore()
    decision = cycles.run()
    assert decision.action == "close"
    assert decision.texts == (
        "operator: unknown, counts as holding (OSError('disk I/O error'))",
        "manual: unknown, counts as holding (OSError('disk I/O error'))",
    )


def test_shadow_logs_one_line_per_change(caplog):
    cycles = Cycles("safety:\n  humidity: {close_above: 98}\n")
    log = logging.getLogger("test.rules")
    runner = safety_rules.Runner(cycles.tracker.rules, "shadow", log)
    runner.tracker = cycles.tracker

    def cycle(ran=(), slit=True, **values):
        cycles.run(1, slit=slit, **values)
        with caplog.at_level(logging.INFO, logger="test.rules"):
            caplog.clear()
            runner.cycle(cycles.ctx, list(ran))
        return [record.getMessage() for record in caplog.records]

    assert cycle() == [
        "safety rules (shadow): open-allowed; holding: nothing; dome slit: open; "
        "safety items run: none"
    ]
    assert cycle() == []
    assert cycle(humidity=99.0) == [
        "safety rules (shadow): close; holding: humidity: 99.00 at station 0 above "
        "98; dome slit: open; safety items run: none"
    ]
    assert cycle(humidity=99.5) == []
    assert cycle(["close_on_humidity"], humidity=99.5) == [
        "safety rules (shadow): close; holding: humidity: 99.50 at station 0 above "
        "98; dome slit: open; safety items run: close_on_humidity"
    ]
    assert cycle(humidity=99.5, slit=False) == [
        "safety rules (shadow): close; holding: humidity: 99.50 at station 0 above "
        "98; dome slit: closed; safety items run: none"
    ]
    assert cycle(slit=False) == [
        "safety rules (shadow): open-allowed; holding: nothing; dome slit: closed; "
        "safety items run: none"
    ]


def test_shadow_mode_in_the_safety_cycle(tmp_path, caplog):
    document = (
        "safety:\n  humidity: {close_above: 98}\n"
        "close_on_humidity:\n  safety: true\n  conditions:\n"
        "    - condition: humidity\n      above: 98\n"
        "    - condition: dome\n      slit: open\n"
        "  responses:\n    - action: notify\n      message: humid\n"
    )
    with caplog.at_level(logging.INFO):
        supervisor, instruments = supervisor_over_fakes(tmp_path, document, "shadow")
        instruments["/Weather/0"].values["humidity"] = 99.0
        instruments["/Dome/0"].slit_open = True
        caplog.clear()
        supervisor._safety_cycle()

    assert supervisor.notifier.messages == ["humid"]
    assert [
        r.getMessage() for r in caplog.records if "safety rules" in r.getMessage()
    ] == [
        "safety rules (shadow): close; holding: humidity: 99.00 at station 0 above "
        "98; dome slit: open; safety items run: close_on_humidity"
    ]
    # shadow mode only logs
    assert instruments["/Dome/0"].calls == []


def test_safety_rules_off_runs_no_rules(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        supervisor, _ = supervisor_over_fakes(
            tmp_path, "safety:\n  humidity: {close_above: 98}\n", "off"
        )
    assert supervisor._rules is None
    assert any(
        "not used: safety_rules is off" in r.getMessage() for r in caplog.records
    )


def test_an_unknown_safety_rules_mode_does_not_start(tmp_path):
    with pytest.raises(ConfigError, match="safety_rules: expected one of off, shadow"):
        supervisor_over_fakes(tmp_path, "", "on")


class StuckDome(FakeDome):
    """A dome whose close fails ``failures`` times."""

    def __init__(self, failures):
        super().__init__()
        self.slit_open = True
        self.failures = failures

    def close_slit(self):
        self.calls.append("close_slit")
        if self.failures:
            self.failures -= 1
            raise TimeoutError("no answer within 300 s")
        self.slit_open = False


def acting(text, dome=None):
    """Cycles over a runner in act mode, with the stop group
    stop_observing, which an engine over the same context runs."""
    cycles = Cycles(text)
    if dome is not None:
        cycles.ctx.domes = [dome]
    engine = Engine(ctx=cycles.ctx, store=cycles.ctx.flags)
    runner = safety_rules.Runner(
        cycles.tracker.rules,
        "act",
        logging.getLogger("t"),
        stop=stop_observing(),
        run=engine.run_responses,
    )
    runner.tracker = cycles.tracker

    def cycle(minutes=1.0, slit=True, **values):
        cycles.run(minutes, slit=slit, **values)
        return runner.cycle(cycles.ctx, [])

    return cycles.ctx, cycle


def test_a_failed_close_runs_again_until_the_dome_reads_closed():
    dome = StuckDome(failures=3)
    ctx, cycle = acting("safety:\n  humidity: {close_above: 98}\n", dome)
    humid = {"humidity": 99.0}

    tries = []
    for _ in range(9):
        cycle(**humid)
        tries.append(len(dome.calls))
    # the backoff waits 1, 2 and then 4 cycles after the failures.  After
    # the fourth try worked, the snapshot still reads the slit open, so the
    # close runs again, but it reads the slit closed and sends nothing
    assert tries == [1, 2, 2, 3, 3, 3, 3, 4, 4]
    assert dome.failures == 0
    cycle(slit=False, **humid)
    assert len(dome.calls) == 4

    assert ctx.notifier.messages[0] == (
        "safety rules: close: humidity: 99.00 at station 0 above 98"
    )
    alerts = [m for m in ctx.notifier.messages if "could not close" in m]
    assert alerts == [
        "safety rules: could not close the dome (dome 1: could not close dome "
        "slit: no answer within 300 s); the close runs again after a backoff "
        "while a reason to close holds"
    ]
    assert (
        "safety rules: the close of the dome worked again (failed tries before: 3)"
        in (ctx.notifier.messages)
    )
    # the observing stopped once
    assert ctx.robobs[0].calls == ["stop"] and ctx.schedulers[0].calls == ["stop"]


def test_the_backoff_waits_at_most_ten_minutes():
    dome = StuckDome(failures=10)
    _, cycle = acting("safety:\n  humidity: {close_above: 98}\n", dome)
    for _ in range(8):
        cycle(humidity=99.0)
    assert len(dome.calls) == 4
    # the fifth try would wait 8 cycles, but 10 minutes have passed
    cycle(10, humidity=99.0)
    assert len(dome.calls) == 5


def test_a_stop_reason_keeps_the_dome_open():
    ctx, cycle = acting(
        "safety:\n"
        "  transparency: {close_below: 30, action: stop}\n"
        "  wind: {close_above: 16}\n"
    )
    dome = ctx.domes[0]
    dome.slit_open = True
    cycle()
    assert ctx.notifier.messages == ["safety rules: open-allowed"]
    ctx.notifier.messages.clear()

    cycle(transparency=10.0)
    cycle(transparency=10.0)
    assert dome.calls == []
    assert ctx.robobs[0].calls == ["stop"]
    assert ctx.notifier.messages[0] == (
        "safety rules: stop: transparency: 10.00 at station 0 below 30"
    )

    # a reason that closes closes the dome, and the observing is already
    # stopped
    cycle(transparency=10.0, wind_speed=20.0)
    assert dome.calls == ["close_slit"]
    assert ctx.robobs[0].calls == ["stop"]


def test_manual_keeps_the_dome_as_it_is():
    ctx, cycle = acting("safety:\n  transparency: {close_below: 30, action: stop}\n")
    ctx.flags.lock("dome", "manual")
    cycle(transparency=10.0)
    cycle(transparency=10.0)
    assert ctx.domes[0].calls == [] and ctx.robobs[0].calls == []
    assert ctx.notifier.messages == [
        "safety rules: keep: transparency: 10.00 at station 0 below 30; manual: "
        "the dome has this lock key"
    ]


def test_act_mode_in_the_safety_cycle(tmp_path):
    supervisor, instruments = supervisor_over_fakes(
        tmp_path, "safety:\n  humidity: {close_above: 98}\n", "act"
    )
    instruments["/Dome/0"].slit_open = True
    supervisor._safety_cycle()
    assert instruments["/Dome/0"].calls == []

    instruments["/Weather/0"].values["humidity"] = 99.0
    supervisor._safety_cycle()
    assert instruments["/Dome/0"].calls == ["close_slit"]
    supervisor._safety_cycle()
    assert instruments["/Dome/0"].calls == ["close_slit"]


def test_a_start_with_a_failed_file_runs_no_rules(tmp_path):
    # ``1min`` is not a duration, so this file fails to load
    (tmp_path / "weather.yaml").write_text(
        "slow_script:\n  responses:\n    - action: run_script\n"
        "      path: /bin/true\n      timeout: 1min\n"
    )
    supervisor, instruments = supervisor_over_fakes(
        tmp_path, "safety:\n  humidity: {close_above: 98}\n", "act"
    )
    supervisor._load_checklist(at_start=True)
    instruments["/Dome/0"].slit_open = True
    instruments["/Weather/0"].values["humidity"] = 99.0
    supervisor._safety_cycle()
    assert supervisor._rules is None
    assert instruments["/Dome/0"].calls == []

    (tmp_path / "weather.yaml").unlink()
    supervisor.reload_checklist()
    supervisor._safety_cycle()
    assert instruments["/Dome/0"].calls == ["close_slit"]


CLOSE_DOWN = """
safety:
  stop: stop_observing
  close: close_down
  humidity: {close_above: 98}
checklist:
  close_down:
    menu: false
    responses:
      - action: fan
        do: switch_off
        fan: /Fan/0
      - action: dome
        do: close_slit
  stop_observing:
    menu: false
    responses:
      - action: robobs
        do: stop
"""


def test_act_mode_runs_the_stop_and_the_close_group_once(tmp_path):
    supervisor, instruments = supervisor_over_fakes(tmp_path, CLOSE_DOWN, "act")
    fan, dome, robobs = (instruments[n] for n in ("/Fan/0", "/Dome/0", "/RobObs/0"))
    dome.slit_open = True
    fan.on = True
    instruments["/Weather/0"].values["humidity"] = 99.0

    supervisor._safety_cycle()
    # the safety loop stops the observing and closes the slit, and the fan
    # waits for the main loop
    assert robobs.calls == ["stop"]
    assert dome.calls == ["close_slit"]
    assert fan.calls == []
    supervisor._run_jobs()
    assert fan.calls == ["switch_off"]

    supervisor._safety_cycle()
    supervisor._run_jobs()
    assert robobs.calls == ["stop"]
    assert dome.calls == ["close_slit"]
    assert fan.calls == ["switch_off"]


def test_the_close_of_the_rules_waits_for_the_command_that_runs():
    ctx, cycle = acting("safety:\n  humidity: {close_above: 98}\n")
    ctx.domes[0].slit_open = True
    running, release = threading.Event(), threading.Event()

    def slew():
        with ctx.commands.hold():
            running.set()
            release.wait(5)

    command = threading.Thread(target=slew)
    command.start()
    running.wait(5)
    rules = threading.Thread(target=cycle, kwargs={"humidity": 99.0})
    rules.start()
    rules.join(0.2)
    # the close waits for the command that runs
    assert rules.is_alive() and ctx.domes[0].calls == []
    release.set()
    rules.join(5)
    command.join(5)
    assert ctx.domes[0].calls == ["close_slit"]


def test_the_close_goes_before_the_commands_that_wait():
    order = []

    class OrderedDome(FakeDome):
        def close_slit(self):
            order.append("close_slit")
            super().close_slit()

    dome = OrderedDome()
    dome.slit_open = True
    ctx, cycle = acting("safety:\n  humidity: {close_above: 98}\n", dome)
    running, release = threading.Event(), threading.Event()

    def slew():
        with ctx.commands.hold():
            running.set()
            release.wait(5)

    def track():
        with ctx.commands.hold():
            order.append("track")

    command = threading.Thread(target=slew)
    command.start()
    running.wait(5)
    waiting = threading.Thread(target=track)
    waiting.start()
    rules = threading.Thread(target=cycle, kwargs={"humidity": 99.0})
    rules.start()
    rules.join(0.2)
    release.set()
    for thread in (rules, waiting, command):
        thread.join(5)
    assert order == ["close_slit", "track"]


def test_the_heartbeat_allows_for_the_stop_and_the_close():
    text = "safety:\n  humidity: {close_above: 98}\n"
    cycles = Cycles(text)
    ctx = cycles.ctx
    ctx.domes[0].slit_open = True
    beats = []

    def beat():
        beats.append(ctx.robobs[0].calls + ctx.domes[0].calls)

    # as the safety engine, which runs the group, beats before each response
    engine = Engine(
        ctx=ctx,
        store=ctx.flags,
        response_started=lambda seconds: beat(),
        response_bound=300.0,
    )
    runner = safety_rules.Runner(
        cycles.tracker.rules,
        "act",
        logging.getLogger("t"),
        beat=beat,
        stop=stop_observing(),
        run=engine.run_responses,
    )
    runner.tracker = cycles.tracker
    cycles.run(humidity=99.0)
    runner.cycle(ctx, [])
    # one beat before each response of the stop group, and one before the
    # close of the slit
    assert beats == [[], ["stop"], ["stop"], ["stop"], ["stop"]]
    assert ctx.domes[0].calls == ["close_slit"]


def test_an_error_in_the_rules_does_not_stop_the_safety_items(tmp_path, caplog):
    document = (
        "safety:\n  humidity: {close_above: 98}\n"
        "humid:\n  safety: true\n  run: always\n  conditions:\n"
        "    - condition: humidity\n      above: 98\n"
        "  responses:\n    - action: notify\n      message: humid\n"
    )
    supervisor, instruments = supervisor_over_fakes(tmp_path, document, "shadow")
    instruments["/Weather/0"].values["humidity"] = 99.0

    def broken(ctx):
        raise RuntimeError("broken rule")

    supervisor._rules.tracker.decide = broken
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            supervisor._safety_cycle()
    assert supervisor.notifier.messages == ["humid"] * 3
    assert supervisor._rules.decision is None
    failures = [r for r in caplog.records if "the cycle failed" in r.getMessage()]
    assert len(failures) == 1


OPEN = """
safety:
  humidity: {close_above: 98}
  open:
    procedure: open_dome_at_sunset
    sun_below: -10
    before_dawn: 1h
    conditions:
      - condition: robobs
        running: false
"""


class RisingSun:
    """A sun that rises 10 degrees an hour from -40 at T0: it crosses -10
    at T0 + 3 h."""

    def altitude(self, when):
        return -40.0 + 10.0 * (when - T0) / datetime.timedelta(hours=1)


def opening(mode="act"):
    """Cycles over a runner with an ``open:`` key, whose hand-offs the test
    reads."""
    cycles = Cycles(OPEN)
    cycles.ctx.sun = RisingSun()
    procedure = ChecklistItem("open_dome_at_sunset", responses=[NotifyAction("open")])
    handed = []
    runner = safety_rules.Runner(
        cycles.tracker.rules,
        mode,
        logging.getLogger("test.open"),
        procedure=procedure,
        hand_off=lambda item, responses: handed.append(item.name),
    )
    runner.tracker = cycles.tracker

    def cycle(minutes=1.0, **values):
        cycles.run(minutes, slit=False, **values)
        runner.cycle(cycles.ctx, [])

    return cycles, cycle, handed


def test_the_open_procedure_runs_once_after_the_last_reason_ends(caplog):
    cycles, cycle, handed = opening()
    ctx = cycles.ctx
    cycle(humidity=99.0)
    cycle(humidity=99.0)
    assert handed == []

    cycle()
    assert handed == ["open_dome_at_sunset"]
    assert ctx.notifier.messages[-1] == (
        "safety rules: no reason holds; running the open procedure open_dome_at_sunset"
    )
    cycle()
    cycle()
    assert handed == ["open_dome_at_sunset"]

    # a reason that starts and ends again opens again
    cycle(humidity=99.0)
    cycle()
    assert handed == ["open_dome_at_sunset"] * 2


def test_no_open_without_a_night_long_enough(caplog):
    cycles, cycle, handed = opening()
    ctx = cycles.ctx
    with caplog.at_level(logging.INFO, logger="test.open"):
        # T0 + 2 h 1 m: the sun is at -19.8, and it rises above -10 in 59 m
        cycle(121)
        cycle()
    assert handed == []
    assert [
        r.getMessage() for r in caplog.records if "does not open" in r.getMessage()
    ] == [
        "safety rules (act): the dome does not open yet: less than 1h before the "
        "sun rises above -10 deg"
    ]
    cycle(60)
    assert handed == []
    ctx.sun = None
    cycle()
    assert handed == []


def test_no_open_until_the_conditions_pass(caplog):
    cycles, cycle, handed = opening()
    cycles.robobs_running = True
    with caplog.at_level(logging.INFO, logger="test.open"):
        cycle()
        cycle()
    assert handed == []
    assert [
        r.getMessage() for r in caplog.records if "does not open" in r.getMessage()
    ] == [
        "safety rules (act): the dome does not open yet: condition robobs is "
        "false: robobs is running"
    ]
    cycles.robobs_running = False
    cycle()
    assert handed == ["open_dome_at_sunset"]


def test_a_condition_that_fails_after_the_open_does_not_open_again():
    cycles, cycle, handed = opening()
    cycle()
    assert handed == ["open_dome_at_sunset"]
    # the procedure started robobs, and robobs stops later in the night
    cycles.robobs_running = True
    cycle()
    cycles.robobs_running = False
    cycle()
    assert handed == ["open_dome_at_sunset"]
    # a reason that starts and ends arms the open again
    cycle(humidity=99.0)
    cycle()
    assert handed == ["open_dome_at_sunset"] * 2


def test_manual_and_operator_block_the_open():
    cycles, cycle, handed = opening()
    ctx = cycles.ctx
    ctx.flags.lock("dome", "manual")
    cycle()
    ctx.flags.unlock("dome", "manual")
    ctx.flags.lock("dome", "operator")
    cycle()
    assert handed == []
    ctx.flags.unlock("dome", "operator")
    cycle()
    assert handed == ["open_dome_at_sunset"]


def test_shadow_mode_only_logs_the_open(caplog):
    _, cycle, handed = opening("shadow")
    with caplog.at_level(logging.INFO, logger="test.open"):
        cycle()
        cycle()
    assert handed == []
    assert [
        r.getMessage() for r in caplog.records if "open procedure" in r.getMessage()
    ] == ["safety rules (shadow): would run the open procedure open_dome_at_sunset"]


def test_the_open_procedure_runs_on_the_main_loop(tmp_path):
    document = OPEN + (
        "open_dome_at_sunset:\n  responses:\n    - action: dome\n      do: open_slit\n"
    )
    supervisor, instruments = supervisor_over_fakes(tmp_path, document, "act")
    # the open's robobs condition makes the safety snapshot read robobs
    assert supervisor.safety_engine.ctx.readers["robobs"] == [instruments["/RobObs/0"]]
    instruments["/RobObs/0"].running = True
    supervisor._safety_cycle()
    supervisor._run_jobs()
    assert instruments["/Dome/0"].calls == []

    instruments["/RobObs/0"].running = False
    supervisor._safety_cycle()
    assert instruments["/Dome/0"].calls == []
    supervisor._run_jobs()
    assert instruments["/Dome/0"].calls == ["open_slit"]


def test_without_an_open_the_safety_snapshot_does_not_read_robobs(tmp_path):
    supervisor, _ = supervisor_over_fakes(
        tmp_path, "safety:\n  humidity: {close_above: 98}\n", "shadow"
    )
    assert "robobs" not in supervisor.safety_engine.ctx.readers


#: a stop group, for a document whose section names none
STOP_GROUP = (
    "stop_observing:\n  menu: false\n  responses:\n"
    "    - action: robobs\n      do: stop\n"
)


def supervisor_over_fakes(tmp_path, document, mode):
    """A Supervisor over the fakes with its checklist loaded, and no loop
    running: the test runs the cycles.  A safety section that names no stop
    group gets STOP_GROUP."""
    instruments = {
        "/Site/0": FakeSite(),
        "/Dome/0": FakeDome(),
        "/Weather/0": FakeWeatherStation(),
        "/RobObs/0": FakeStartStop(),
        "/Fan/0": FakeSwitch(),
    }
    if "safety:" in document and "stop:" not in document:
        document = document.replace("safety:\n", "safety:\n  stop: stop_observing\n")
        document += STOP_GROUP
    (tmp_path / "checklist.yaml").write_text(document)
    supervisor = Supervisor()
    supervisor["checklist_dir"] = str(tmp_path)
    supervisor["safety_rules"] = mode
    supervisor.store = StateStore(":memory:")
    supervisor.notifier = RecordingNotifier()
    supervisor._locations = {
        "site": ["/Site/0"],
        "dome": ["/Dome/0"],
        "weatherstations": ["/Weather/0"],
        "robobs": ["/RobObs/0"],
    }
    supervisor.get_proxy = instruments.__getitem__
    # the stations stamp the fake site's clock
    supervisor._simulated_clock = True
    supervisor._site_sun = FakeSun()
    for name in ("site", "dome", "weatherstations", "robobs"):
        supervisor.store.register_instrument(name)
    supervisor.engine = Engine(
        ctx=supervisor._build_context(),
        store=supervisor.store,
        log=supervisor.log,
        safety=False,
    )
    supervisor._setup_loops()
    supervisor.reload_checklist()
    return supervisor, instruments
