# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""A day at a site: a fake clock steps through 24 h over fakes that behave
like a quiet observatory.  Each step runs one cycle of the controller's
safety loop and then one turn of its main loop, on the driver's thread: the
responses that the safety loop hands off, and then a cycle of the other
items.  The safety rules of the checklist run in shadow mode.

The site is :class:`EphemSite`: it gives the controller the clock and the
coordinates, from which the conditions compute the sun, and it computes the
events and the altitudes of the timeline with ephem as the core ``Site``
does.  The rest of the observatory is the fakes of ``tests/fakes.py`` with a
few rules that the real controller and instruments supply:

- the flags start as after a first start: no role holds a lock key, and
  the weather station flags are UNSET;
- the snapshots of both loops read the same fakes that take the commands;
- the weather is fine all day, and every station has fresh data;
- a queue loaded with ``configure_scheduler`` keeps the scheduler busy for
  :data:`QUEUE_TIME`; robobs keeps it busy while robobs is on, and a stop
  of either makes it idle at once.  The scheduler reports ``BUSY``, or
  ``OFF`` when it is idle as the core scheduler does once it finds nothing
  to run, and robobs reports whether it runs;
- the camera does not expose;
- ``run_script`` and the file reading of ``configure_scheduler`` are stubs
  that succeed, and photos and messages go to a ``RecordingNotifier``.

:func:`run_day` returns the timeline: which items ran their responses, and
when, and each change of the action that the safety rules choose or of the
reasons that hold.
"""

import contextlib
import datetime
import math
import pathlib
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

import ephem

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core import actions
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.engine import Engine, Observer
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import (
    FakeCamera,
    FakeDome,
    FakeStartStop,
    FakeSwitch,
    FakeTelescope,
    FakeWeatherStation,
)

#: one cycle of each loop per step.  A minute is between the cycle periods
#: that the sites configure for the main loop (50 s and 200 s), it resolves
#: the time offsets of the site checklists, which are in minutes, and it
#: keeps a day at 1440 steps.
STEP = datetime.timedelta(seconds=60)
DAY = datetime.timedelta(hours=24)
#: how long the scheduler runs a queue loaded by configure_scheduler
QUEUE_TIME = datetime.timedelta(minutes=30)

UTC = datetime.UTC


@dataclass(frozen=True)
class SiteSpec:
    latitude: float  # degrees, north positive
    longitude: float  # degrees, east positive
    altitude: float  # metres
    stations: int  # weather stations configured


# ----------------------------------------------------------------------
# the sun
# ----------------------------------------------------------------------


def _to_datetime(date: ephem.Date) -> datetime.datetime:
    # whole seconds, aware UTC: what the core Site returns
    return datetime.datetime(*(int(t) for t in date.tuple()), tzinfo=UTC)


class EphemSite:
    """Sun times from ephem, with the method names and the meaning of the
    core ``Site``, on a clock that the test sets.

    It has its own ``ephem.Sun()``, so no other caller can move the body
    while it computes.  An event depends only on the date it is asked for,
    so events are cached: a day of cycles asks the same few questions many
    times.
    """

    def __init__(
        self,
        spec: SiteSpec,
        ut: datetime.datetime,
        night: float = -18.0,
        twilight: float = -12.0,
    ):
        self.spec = spec
        self.start = self.now = ut
        self._horizons = {"night": night, "twilight": twilight}
        self._sun = ephem.Sun()
        self._events: dict[tuple, datetime.datetime] = {}

    def ut(self) -> datetime.datetime:
        return self.now

    def latitude_in_degs(self) -> float:
        return self.spec.latitude

    def longitude_in_degs(self) -> float:
        return self.spec.longitude

    def altitude_in_m(self) -> float:
        return self.spec.altitude

    def __getitem__(self, key: str) -> Any:
        """The configuration that the controller reads: a clock that the
        test sets is a simulated clock."""
        return {
            "time_speedup": 1.0,
            "time_start": self.start.isoformat(sep=" "),
            "horizon": dict(self._horizons),
        }[key]

    def _observer(self, date) -> ephem.Observer:
        observer = ephem.Observer()
        observer.lat = str(self.spec.latitude)
        observer.long = str(self.spec.longitude)
        observer.elev = self.spec.altitude
        observer.date = date
        observer.epoch = "2000/1/1 00:00:00"
        return observer

    def _event(self, rising: bool, horizon: str | None, date) -> datetime.datetime:
        date = date or self.ut()
        key = (rising, horizon, date)
        if key not in self._events:
            observer = self._observer(date)
            if horizon is not None:
                # twilight: geometric altitude of the centre, at sea level
                observer.elev = 0
                observer.horizon = math.radians(self._horizons[horizon])
            find = observer.next_rising if rising else observer.next_setting
            self._events[key] = _to_datetime(find(self._sun))
        return self._events[key]

    def sunrise(self, date=None):
        return self._event(True, None, date)

    def sunset(self, date=None):
        return self._event(False, None, date)

    def sunset_twilight_begin(self, date=None):
        return self._event(False, "twilight", date)

    def sunset_twilight_end(self, date=None):
        return self._event(False, "night", date)

    def sunrise_twilight_begin(self, date=None):
        return self._event(True, "night", date)

    def sunrise_twilight_end(self, date=None):
        return self._event(True, "twilight", date)

    def _sun_at(self, date) -> ephem.Sun:
        self._sun.compute(self._observer(date or self.ut()))
        return self._sun

    def sun_altitude(self, date=None) -> float:
        return math.degrees(self._sun_at(date).alt)

    def sun_azimuth(self, date=None) -> float:
        return math.degrees(self._sun_at(date).az)


# ----------------------------------------------------------------------
# the instruments
# ----------------------------------------------------------------------


class DayRobobs(FakeStartStop):
    """While robobs is on it keeps the scheduler busy, and it empties the
    scheduler's queue when it stops."""

    def __init__(self):
        super().__init__()
        self.on = False
        self.scheduler: DayScheduler | None = None

    def is_running(self):
        return self.on

    def start(self):
        super().start()
        self.on = True
        self.scheduler.update()

    def stop(self):
        super().stop()
        self.on = False
        self.scheduler.queue_ends = None
        self.scheduler.update()


class DayScheduler(FakeStartStop):
    """Busy while it runs a loaded queue or while robobs is on."""

    def __init__(self, robobs: DayRobobs, clock):
        super().__init__()
        self.robobs = robobs
        self.clock = clock
        self.queue_ends: datetime.datetime | None = None
        self.busy = False

    def state(self):
        return "BUSY" if self.busy else "OFF"

    def start(self):
        super().start()
        self.queue_ends = self.clock() + QUEUE_TIME
        self.update()

    def stop(self):
        super().stop()
        self.queue_ends = None
        self.update()

    def update(self) -> None:
        if self.queue_ends is not None and self.clock() >= self.queue_ends:
            self.queue_ends = None
        self.busy = self.robobs.on or self.queue_ends is not None


@dataclass
class Observatory:
    """The fakes of one site, by their chimera location."""

    spec: SiteSpec
    start: datetime.datetime
    store: StateStore = field(default_factory=lambda: StateStore(":memory:"))

    def __post_init__(self):
        self.site = EphemSite(self.spec, self.start)
        self.dome = FakeDome()
        self.telescope = FakeTelescope()
        self.camera = FakeCamera()
        # a mirror that kept the day's heat
        self.telescope.sensors = [("TM1", 14.0), ("FrontRing", 12.0)]
        self.stations = [
            FakeWeatherStation(ut=self.start) for _ in range(self.spec.stations)
        ]
        self.robobs = DayRobobs()
        self.scheduler = DayScheduler(self.robobs, self.site.ut)
        self.robobs.scheduler = self.scheduler
        self.switches: dict[str, FakeSwitch] = {}
        self.notifier = RecordingNotifier()
        self.instruments: dict[str, Any] = {
            "/Site/0": self.site,
            "/Telescope/0": self.telescope,
            "/Camera/0": self.camera,
            "/Dome/0": self.dome,
            "/Scheduler/0": self.scheduler,
            "/RobObs/0": self.robobs,
        }
        for index, station in enumerate(self.stations):
            self.instruments[f"/WeatherStation/{index}"] = station
        #: the controller's role -> the locations of its instruments
        self.locations = {
            "site": ["/Site/0"],
            "telescope": ["/Telescope/0"],
            "camera": ["/Camera/0"],
            "dome": ["/Dome/0"],
            "scheduler": ["/Scheduler/0"],
            "robobs": ["/RobObs/0"],
            "weatherstations": [
                f"/WeatherStation/{index}" for index in range(self.spec.stations)
            ],
        }
        for role in ("site", "telescope", "camera", "dome", "scheduler", "robobs"):
            self.store.register_instrument(role)
        names = ["weatherstations"]
        if self.spec.stations > 1:
            names = [f"weatherstations_{i + 1:02d}" for i in range(self.spec.stations)]
        for name in names:
            self.store.register_instrument(name)

    def get_proxy(self, location: str) -> Any:
        """The fake at ``location``; any other location is a switch."""
        if location in self.instruments:
            return self.instruments[location]
        return self.switches.setdefault(location, FakeSwitch())

    def set_time(self, now: datetime.datetime) -> None:
        self.site.now = now
        for station in self.stations:
            station._ut = now
        self.scheduler.update()


# ----------------------------------------------------------------------
# the driver
# ----------------------------------------------------------------------


def _describe(action: actions.Action) -> str:
    config = action.to_config()
    return " ".join(str(config[key]) for key in ("action", "do") if key in config)


def _stubs():
    stack = contextlib.ExitStack()
    stack.enter_context(
        mock.patch.object(actions.RunScriptAction, "execute", lambda self, ctx: None)
    )
    stack.enter_context(
        mock.patch.object(actions, "_load_scheduler_programs", lambda *args: 1)
    )
    return stack


@dataclass
class _Run:
    """Consecutive cycles in which one item fired with the same failures."""

    item: str
    failed: tuple[str, ...]
    first: datetime.datetime
    last: datetime.datetime
    count: int = 1


def _supervisor(
    observatory: Observatory, directory: pathlib.Path, observer: Observer
) -> Supervisor:
    """The controller over the fakes, with its two engines and the
    checklist of ``directory``, but without its threads: the driver runs the
    cycles of its loops itself."""
    supervisor = Supervisor()
    supervisor["checklist_dir"] = str(directory)
    supervisor["safety_rules"] = "shadow"
    supervisor.store = observatory.store
    supervisor.notifier = observatory.notifier
    supervisor._locations = observatory.locations
    supervisor.get_proxy = observatory.get_proxy
    supervisor.engine = Engine(
        ctx=Context(),
        store=supervisor.store,
        observer=observer,
        log=supervisor.log,
        safety=False,
        response_deadline=float(supervisor["response_deadline"]),
    )
    supervisor._setup_loops()
    # no loop runs, so no heartbeat file is written
    supervisor._main_loop.heartbeat = supervisor._safety_loop.heartbeat = None
    # what the first control() tick does: the coordinates, and the clock of
    # the site, which the driver sets
    assert supervisor._read_site()
    message = supervisor.reload_checklist()
    assert message.startswith("checklist loaded"), message
    return supervisor


def run_day(
    spec: SiteSpec,
    directory: pathlib.Path,
    date: datetime.date,
    utc_offset: int,
) -> str:
    """Step from local noon of ``date`` through 24 h over the checklist of
    ``directory`` and return the timeline.

    ``utc_offset`` is the site's local time minus UT, in hours.  It only
    labels the timeline: the engines work in UT.
    """
    local = datetime.timezone(datetime.timedelta(hours=utc_offset))
    start = datetime.datetime.combine(date, datetime.time(12), local).astimezone(UTC)
    observatory = Observatory(spec, start)

    fired: dict[str, list[str]] = {}
    observer = Observer(
        response_begin=lambda item, action: fired.setdefault(item.name, []),
        response_complete=lambda item, action, ok: (
            None if ok else fired[item.name].append(_describe(action))
        ),
    )

    runs: list[_Run] = []
    open_runs: dict[str, _Run] = {}
    chosen = None
    with _stubs():
        supervisor = _supervisor(observatory, directory, observer)
        for step in range(DAY // STEP):
            now = start + step * STEP
            observatory.set_time(now)
            fired.clear()
            supervisor._safety_cycle()
            rules = _rules(supervisor)
            # what control() does on each tick
            supervisor._trigger.set()
            supervisor._main_cycle()
            for name, failed in fired.items():
                previous = open_runs.get(name)
                if (
                    previous is not None
                    and previous.last == now - STEP
                    and previous.failed == tuple(failed)
                ):
                    previous.last = now
                    previous.count += 1
                    continue
                run = _Run(name, tuple(failed), now, now)
                runs.append(run)
                open_runs[name] = run
            if rules is not None and rules != chosen:
                chosen = rules
                runs.append(_Run(rules, (), now, now))

    return _render(observatory.site, start, local, runs)


def _rules(supervisor: Supervisor) -> str | None:
    """The action that the safety rules chose in the last safety cycle,
    with the reasons and holds that hold, or None without rules."""
    runner = supervisor._rules
    if runner is None or runner.decision is None:
        return None
    decision = runner.decision
    names = f" ({', '.join(decision.names)})" if decision.names else ""
    return f"safety rules: {decision.action}{names}"


def _render(site: EphemSite, start, local, runs: list[_Run]) -> str:
    def stamp(moment: datetime.datetime) -> str:
        return f"{moment:%m-%d %H:%M} UT  {moment.astimezone(local):%m-%d %H:%M} local"

    def sun(moment: datetime.datetime) -> str:
        return f"sun {site.sun_altitude(moment):+6.1f}"

    offset = local.utcoffset(None) // datetime.timedelta(hours=1)
    lines = [
        f"# 24 h from {stamp(start)} (UT{offset:+d}), "
        f"one cycle of each loop every {STEP.seconds} s",
    ]
    for label, event in (
        ("sunset", site.sunset),
        ("sunset_twilight_begin", site.sunset_twilight_begin),
        ("sunset_twilight_end", site.sunset_twilight_end),
        ("sunrise_twilight_begin", site.sunrise_twilight_begin),
        ("sunrise_twilight_end", site.sunrise_twilight_end),
        ("sunrise", site.sunrise),
    ):
        lines.append(f"# {label:<23} {stamp(event(start))}")
    for run in runs:
        text = f"{stamp(run.first)}  {sun(run.first)}  {run.item}"
        if run.count > 1:
            text += f"  every cycle to {run.last:%m-%d %H:%M} UT ({run.count} cycles)"
        if run.failed:
            text += "  failed: " + ", ".join(run.failed)
        lines.append(text)
    return "\n".join(lines) + "\n"
