# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""A day at a site: a fake clock steps through 24 h, one engine cycle per
step, over fakes that behave like a quiet observatory.

The sun comes from :class:`EphemSite`, which computes it with ephem from the
site coordinates.  The rest of the observatory is the fakes of
``tests/fakes.py`` with a few rules that the real controller and instruments
supply:

- the flags start as after a first start and the operator's bootstrap:
  every role READY, the weather station flags UNSET;
- the snapshot at the start of each cycle reads the same fakes that take
  the commands;
- the weather is fine all day, and every station has fresh data;
- a parked or unparked telescope sets the telescope and dome flags, and the
  scheduler's state sets the scheduler flag, as the controller's event
  watchers do;
- a queue loaded with ``configure_scheduler`` keeps the scheduler busy for
  :data:`QUEUE_TIME`; robobs keeps it busy while robobs is on, and a stop
  of either makes it idle at once;
- ``run_script`` and the file reading of ``configure_scheduler`` are stubs
  that succeed, and photos and messages go to a ``RecordingNotifier``.

:func:`run_day` returns the timeline: which items ran their responses, and
when.
"""

import contextlib
import datetime
import math
from dataclasses import dataclass, field
from unittest import mock

import ephem

from chimera_supervisor.core import actions
from chimera_supervisor.core.checklist import ChecklistItem
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.engine import Engine, Observer
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import (
    FakeDome,
    FakeStartStop,
    FakeSwitch,
    FakeTelescope,
    FakeWeatherStation,
)

#: one engine cycle per step.  A minute is between the cycle periods that
#: the sites configure (50 s and 200 s), it resolves the time offsets of the
#: site checklists, which are in minutes, and it keeps a day at 1440 cycles.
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
        self.now = ut
        self._horizons = {"night": night, "twilight": twilight}
        self._sun = ephem.Sun()
        self._events: dict[tuple, datetime.datetime] = {}

    def ut(self) -> datetime.datetime:
        return self.now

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


def _set_flag(store: StateStore, instrument: str, flag: Flag) -> None:
    # the controller's event watchers ignore a refused change (a lock)
    with contextlib.suppress(Exception):
        store.set_flag(instrument, flag)


class DayTelescope(FakeTelescope):
    """Parking and unparking set the flags as the controller's telescope
    event watchers do."""

    def __init__(self, store: StateStore):
        super().__init__()
        self.store = store

    def park(self):
        super().park()
        _set_flag(self.store, "telescope", Flag.CLOSE)
        _set_flag(self.store, "dome", Flag.CLOSE)

    def unpark(self):
        super().unpark()
        _set_flag(self.store, "telescope", Flag.READY)
        _set_flag(self.store, "dome", Flag.READY)


class DayRobobs(FakeStartStop):
    """While robobs is on it keeps the scheduler busy, and it empties the
    scheduler's queue when it stops."""

    def __init__(self):
        super().__init__()
        self.on = False
        self.scheduler: DayScheduler | None = None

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
    """Busy while it runs a loaded queue or while robobs is on.  Each change
    of state sets the scheduler flag, as the controller's state watcher
    does."""

    def __init__(self, store: StateStore, robobs: DayRobobs, clock):
        super().__init__()
        self.store = store
        self.robobs = robobs
        self.clock = clock
        self.queue_ends: datetime.datetime | None = None
        self.busy = False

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
        busy = self.robobs.on or self.queue_ends is not None
        if busy != self.busy:
            self.busy = busy
            _set_flag(self.store, "scheduler", Flag.OPERATING if busy else Flag.READY)


@dataclass
class Observatory:
    """The fakes of one site and the context over them."""

    spec: SiteSpec
    start: datetime.datetime
    store: StateStore = field(default_factory=lambda: StateStore(":memory:"))

    def __post_init__(self):
        self.site = EphemSite(self.spec, self.start)
        self.dome = FakeDome()
        self.telescope = DayTelescope(self.store)
        # a mirror that kept the day's heat
        self.telescope.sensors = [("TM1", 14.0), ("FrontRing", 12.0)]
        self.stations = [
            FakeWeatherStation(ut=self.start) for _ in range(self.spec.stations)
        ]
        self.robobs = DayRobobs()
        self.scheduler = DayScheduler(self.store, self.robobs, self.site.ut)
        self.robobs.scheduler = self.scheduler
        self.switches: dict[str, FakeSwitch] = {}
        self.notifier = RecordingNotifier()
        roles = {
            "telescopes": [self.telescope],
            "domes": [self.dome],
            "weather_stations": self.stations,
            "schedulers": [self.scheduler],
            "robobs": [self.robobs],
        }
        self.ctx = Context(
            site=self.site,
            **roles,
            # the snapshot reads the same fakes that take the commands
            readers=roles,
            flags=self.store,
            notifier=self.notifier,
            resolve=self._resolve,
        )
        for role in ("site", "telescope", "camera", "dome", "scheduler", "robobs"):
            self.store.register_instrument(role)
            self.store.set_flag(role, Flag.READY)
        names = ["weatherstations"]
        if self.spec.stations > 1:
            names = [f"weatherstations_{i + 1:02d}" for i in range(self.spec.stations)]
        for name in names:
            self.store.register_instrument(name)

    def _resolve(self, location: str) -> FakeSwitch:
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


def run_day(
    spec: SiteSpec,
    items: list[ChecklistItem],
    date: datetime.date,
    utc_offset: int,
) -> str:
    """Step from local noon of ``date`` through 24 h and return the timeline.

    ``utc_offset`` is the site's local time minus UT, in hours.  It only
    labels the timeline: the engine works in UT.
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
    engine = Engine(ctx=observatory.ctx, store=observatory.store, observer=observer)
    engine.load(items)

    runs: list[_Run] = []
    open_runs: dict[str, _Run] = {}
    with _stubs():
        for step in range(DAY // STEP):
            now = start + step * STEP
            observatory.set_time(now)
            fired.clear()
            engine.run_cycle()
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

    return _render(observatory.site, start, local, runs)


def _render(site: EphemSite, start, local, runs: list[_Run]) -> str:
    def stamp(moment: datetime.datetime) -> str:
        return f"{moment:%m-%d %H:%M} UT  {moment.astimezone(local):%m-%d %H:%M} local"

    def sun(moment: datetime.datetime) -> str:
        return f"sun {site.sun_altitude(moment):+6.1f}"

    offset = local.utcoffset(None) // datetime.timedelta(hours=1)
    lines = [
        f"# 24 h from {stamp(start)} (UT{offset:+d}), one cycle every {STEP.seconds} s",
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
