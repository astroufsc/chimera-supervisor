# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Checklist condition catalog.

Every condition is a small dataclass parsed from a mapping like::

    - condition: time
      after: sunset
      offset: -2h

Conditions are pure: ``evaluate(ctx, memory)`` reads instruments through the
:class:`~chimera_supervisor.core.context.Context` (the dome and telescope
conditions read only its snapshot, ``ctx.snapshot``, and the time, sun and
night conditions take the snapshot's time and the context's sun) and returns
a :class:`Result`; the only state they may keep between evaluations is the
single timestamp held in the :class:`MemorySlot` the engine hands them (used
by ``for:`` duration thresholds).
"""

import abc
import datetime
import math
import re
from dataclasses import dataclass
from typing import Any, ClassVar, NamedTuple, Protocol

from chimera_supervisor.core import weather
from chimera_supervisor.core.context import Context, naive_utc
from chimera_supervisor.core.durations import format_duration, parse_duration
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.flags import (
    ROLE_FLAGS,
    STATE_CONDITIONS,
    InstrumentOperationFlag,
)
from chimera_supervisor.core.parsing import (
    as_bool,
    as_choice,
    as_float,
    as_int,
    as_str,
    check_keys,
    one_of,
)
from chimera_supervisor.core.sun import Night, SiteSun


class Result(NamedTuple):
    #: True (pass), False (fail) or None (unknown)
    passed: bool | None
    message: str


class MemorySlot(Protocol):
    """One persisted timestamp per condition instance (see engine)."""

    def get(self) -> datetime.datetime | None: ...

    def set(self, value: datetime.datetime | None) -> None: ...


class TransientMemory:
    """In-memory MemorySlot (tests, and conditions that don't persist)."""

    def __init__(self) -> None:
        self._value: datetime.datetime | None = None

    def get(self) -> datetime.datetime | None:
        return self._value

    def set(self, value: datetime.datetime | None) -> None:
        self._value = value


_REGISTRY: dict[str, type["Condition"]] = {}


def condition_kinds() -> list[str]:
    return sorted(_REGISTRY)


def parse_condition(cfg: object, source: str) -> "Condition":
    """Build a condition from one entry of a ``conditions:`` list."""
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"condition entry must be a mapping, got {cfg!r}", source=source
        )
    if "condition" not in cfg:
        raise ConfigError(
            f"condition entry missing 'condition:' key: {cfg!r}", source=source
        )
    kind = str(cfg["condition"]).strip().lower()
    try:
        cls = _REGISTRY[kind]
    except KeyError:
        raise ConfigError(
            f"unknown condition {kind!r}; available: {condition_kinds()}", source=source
        ) from None
    return cls._from_config(cfg, source)


class Condition(abc.ABC):
    """Base class; subclasses register themselves under their ``kind``."""

    kind: ClassVar[str]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if kind:
            _REGISTRY[kind] = cls

    @classmethod
    @abc.abstractmethod
    def _from_config(cls, cfg: dict, source: str) -> "Condition": ...

    @abc.abstractmethod
    def to_config(self) -> dict:
        """Inverse of ``parse_condition`` (used by the migration tool)."""

    @abc.abstractmethod
    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result: ...

    def reset(self, memory: MemorySlot) -> None:
        """Drop any timing state this condition keeps in ``memory``.

        The engine calls this on every condition it SKIPS because an earlier
        one in the same item already failed.  Stateless conditions do
        nothing; a ``for:`` condition forgets its streak, so a debounce can
        never accumulate while the item is gated shut upstream.  The weather
        conditions also call it on a tick without fresh data.
        """
        return None


# --------------------------------------------------------------------------
# time
# --------------------------------------------------------------------------

_TIME_REFERENCES = {
    "sunset",
    "sunset_twilight_begin",
    "sunset_twilight_end",
    "sunrise",
    "sunrise_twilight_begin",
    "sunrise_twilight_end",
}
#: a clock time names its zone: "08:30 UT" or "05:30 local"
_CLOCK = re.compile(
    r"^(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)\s+(?P<zone>ut|local)$", re.IGNORECASE
)
_BARE_CLOCK = re.compile(r"^\d{1,2}:\d{2}$")


def _clock_time(noon: datetime.datetime, clock: re.Match) -> datetime.datetime:
    """The one instant with the clock time of ``clock`` in the 24 h from
    ``noon``, as naive UTC.

    ``local`` is the host's time zone, the one the chimera Site's
    localtime() reports. Python reads a naive datetime as host time, so the
    offset is the one in force at that time of that date.
    """
    hour, minute = int(clock["h"]), int(clock["m"])
    local = clock["zone"].lower() == "local"
    start = noon
    if local:
        start = noon.replace(tzinfo=datetime.UTC).astimezone().replace(tzinfo=None)
    instant = start.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if instant < start:
        instant += datetime.timedelta(days=1)
    if local:
        return naive_utc(instant.astimezone(datetime.UTC))
    return instant


_NO_COORDINATES = (
    "the site's coordinates are unknown: the supervisor could not read them "
    "from the site"
)


def _sun(
    ctx: Context,
) -> tuple[datetime.datetime | None, SiteSun | None, str | None]:
    """The cycle time and the sun at the site, as ``(time, sun, None)``, or
    ``(None, None, reason)`` when a condition on the sun is unknown.

    The time is the one of the snapshot, so the time, sun and night
    conditions of a cycle see the same instant, and the sun is computed in
    the supervisor, so neither asks the site.
    """
    if ctx.snapshot is None:
        return None, None, "no snapshot in this cycle, so no cycle time"
    if ctx.sun is None:
        return None, None, _NO_COORDINATES
    return ctx.snapshot.time, ctx.sun, None


@dataclass(frozen=True)
class TimeCondition(Condition):
    """True when now is before/after a solar event (or a clock time in UT or
    local time) plus an offset, e.g. ``after: sunset, offset: -2h`` = "within
    two hours of sunset or later".

    Every reference is an event of the night under way, which runs from one
    local mean noon to the next (see ``_reference_time``)."""

    kind: ClassVar[str] = "time"

    when: str  # "after" | "before"
    reference: str  # one of _TIME_REFERENCES, "HH:MM UT" or "HH:MM local"
    offset: datetime.timedelta = datetime.timedelta(0)

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "TimeCondition":
        check_keys(
            cfg,
            kind="condition: time",
            source=source,
            allowed={"condition", "after", "before", "offset"},
        )
        when = one_of(cfg, {"after", "before"}, kind="condition: time", source=source)
        raw = str(cfg[when]).strip()
        reference = raw.lower()
        clock = _CLOCK.match(raw)
        if clock:
            zone = "UT" if clock["zone"].lower() == "ut" else "local"
            reference = f"{int(clock['h']):02d}:{clock['m']} {zone}"
        elif _BARE_CLOCK.match(raw):
            raise ConfigError(
                f"condition: time: {when}: a clock time names its zone: write "
                f'"{raw} UT" or "{raw} local", got {cfg[when]!r}',
                source=source,
            )
        elif reference not in _TIME_REFERENCES:
            raise ConfigError(
                f"condition: time: {when}: expected one of {sorted(_TIME_REFERENCES)} "
                f'or a clock time such as "08:30 UT" or "05:30 local", '
                f"got {cfg[when]!r}",
                source=source,
            )
        offset = datetime.timedelta(0)
        if "offset" in cfg:
            try:
                offset = parse_duration(cfg["offset"], default_unit="h")
            except ValueError as e:
                raise ConfigError(
                    f"condition: time: offset: {e}", source=source
                ) from None
        return cls(when=when, reference=reference, offset=offset)

    def to_config(self) -> dict:
        out: dict = {"condition": self.kind, self.when: self.reference}
        if self.offset:
            out["offset"] = format_duration(self.offset)
        return out

    def _reference_time(self, night: Night) -> datetime.datetime:
        """The reference in the night under way, in naive UTC.

        The night under way runs from the last local mean noon to the next.
        Each solar reference is the first such event after that noon: the
        evening events of the night that follows it, and the morning events
        that end that night. A clock time is the one instant with that time
        in the 24 h from that noon.
        """
        clock = _CLOCK.match(self.reference)
        if clock:
            return _clock_time(night.noon, clock)
        return getattr(night, self.reference)

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        now, sun, unknown = _sun(ctx)
        if unknown is not None:
            return Result(None, unknown)
        reference = self._reference_time(sun.night(now)) + self.offset
        if self.when == "after":
            passed = now > reference
        else:
            passed = now < reference
        # word it from the comparison actually performed: describing a
        # `before:` reference as "still in the future" while the condition
        # passed read as a contradiction in the operator log and in
        # check_complete events.
        state = f"{self.when} it" if passed else f"not {self.when} it yet"
        return Result(
            passed,
            f"reference time {self.reference}{format_duration(self.offset) if self.offset else ''}"
            f" ({reference}): {state}; now {now}",
        )


@dataclass(frozen=True)
class SunCondition(Condition):
    """``above:`` or ``below:`` a sun altitude in degrees: the altitude of
    the sun's centre with refraction, computed in the supervisor from the
    site's coordinates (see core.sun)."""

    kind: ClassVar[str] = "sun"

    above: float | None = None
    below: float | None = None

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "SunCondition":
        label = "condition: sun"
        check_keys(
            cfg, kind=label, source=source, allowed={"condition", "above", "below"}
        )
        which = one_of(cfg, {"above", "below"}, kind=label, source=source)
        limit = as_float(cfg[which], kind=label, key=which, source=source)
        if not -90 <= limit <= 90:
            raise ConfigError(
                f"{label}: {which}: an altitude in degrees from -90 to 90, got {limit:g}",
                source=source,
            )
        return cls(**{which: limit})

    def to_config(self) -> dict:
        if self.above is not None:
            return {"condition": self.kind, "above": self.above}
        return {"condition": self.kind, "below": self.below}

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        now, sun, unknown = _sun(ctx)
        if unknown is not None:
            return Result(None, unknown)
        altitude = sun.altitude(now)
        if self.above is not None:
            which, limit, passed = "above", self.above, altitude > self.above
        else:
            which, limit, passed = "below", self.below, altitude < self.below
        state = which if passed else f"not {which}"
        return Result(passed, f"sun altitude {altitude:.1f} deg is {state} {limit:g}")


@dataclass(frozen=True)
class NightCondition(Condition):
    """``half: evening`` or ``half: morning`` of the night under way.

    The night's date changes at local mean noon. The evening runs from that
    noon to the middle of the night, half way between its sunset and the
    next sunrise; the morning runs from there to the next local noon.
    """

    kind: ClassVar[str] = "night"

    half: str  # "evening" | "morning"

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "NightCondition":
        label = "condition: night"
        check_keys(
            cfg,
            kind=label,
            source=source,
            allowed={"condition", "half"},
            required={"half"},
        )
        half = as_choice(
            cfg["half"], {"evening", "morning"}, kind=label, key="half", source=source
        )
        return cls(half=half)

    def to_config(self) -> dict:
        return {"condition": self.kind, "half": self.half}

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        now, sun, unknown = _sun(ctx)
        if unknown is not None:
            return Result(None, unknown)
        night = sun.night(now)
        half = "evening" if now < night.midpoint else "morning"
        return Result(
            half == self.half,
            f"the {half} of the night from sunset {night.sunset:%Y-%m-%d %H:%M} "
            f"to sunrise {night.sunrise:%Y-%m-%d %H:%M} UT, middle at "
            f"{night.midpoint:%H:%M} UT; now {now:%Y-%m-%d %H:%M} UT",
        )


# --------------------------------------------------------------------------
# dome / telescope / weather station health
# --------------------------------------------------------------------------


def _read(ctx: Context, role: str, key: str) -> tuple[Any, str | None]:
    """The value ``key`` of the first instrument of ``role`` in the snapshot
    of the cycle, as ``(value, None)``, or ``(None, reason)`` when it is
    unknown.  Raises ``RoleUnavailableError`` when the role has no
    instrument."""
    if ctx.snapshot is None:
        return None, "no snapshot of the instruments in this cycle"
    reading = ctx.snapshot.require(role)[key]
    return reading.value, reading.error


@dataclass(frozen=True)
class DomeCondition(Condition):
    """``slit: open|closed`` or ``flap: open|closed``."""

    kind: ClassVar[str] = "dome"

    part: str  # "slit" | "flap"
    state: str  # "open" | "closed"

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "DomeCondition":
        check_keys(
            cfg,
            kind="condition: dome",
            source=source,
            allowed={"condition", "slit", "flap"},
        )
        part = one_of(cfg, {"slit", "flap"}, kind="condition: dome", source=source)
        state = as_choice(
            cfg[part],
            {"open", "closed"},
            kind="condition: dome",
            key=part,
            source=source,
        )
        return cls(part=part, state=state)

    def to_config(self) -> dict:
        return {"condition": self.kind, self.part: self.state}

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        is_open, error = _read(ctx, "domes", f"{self.part}_open")
        if error is not None:
            return Result(None, f"dome {self.part} is unknown: {error}")
        passed = is_open if self.state == "open" else not is_open
        return Result(passed, f"dome {self.part} is {'open' if is_open else 'closed'}")


#: telescope state -> (snapshot key, the value that passes)
_TELESCOPE_STATES = {
    "parked": ("parked", True),
    "unparked": ("parked", False),
    "cover_open": ("cover_open", True),
    "cover_closed": ("cover_open", False),
    "slewing": ("slewing", True),
    "not_slewing": ("slewing", False),
    "tracking": ("tracking", True),
    "not_tracking": ("tracking", False),
}

#: the sensors that the M1 states compare
_M1_SENSORS = ("TM1", "FrontRing")


@dataclass(frozen=True)
class TelescopeCondition(Condition):
    """Telescope state, e.g. ``state: parked`` / ``state: not_tracking``.

    ``m1_warmer_than_front_ring`` / ``m1_cooler_than_front_ring`` compare the
    primary-mirror and front-ring temperature sensors (Astelco-style
    ``get_sensors()``).
    """

    kind: ClassVar[str] = "telescope"

    state: str

    _STATES: ClassVar[set[str]] = set(_TELESCOPE_STATES) | {
        "m1_warmer_than_front_ring",
        "m1_cooler_than_front_ring",
    }

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "TelescopeCondition":
        check_keys(
            cfg,
            kind="condition: telescope",
            source=source,
            allowed={"condition", "state"},
            required={"state"},
        )
        state = as_choice(
            cfg["state"],
            cls._STATES,
            kind="condition: telescope",
            key="state",
            source=source,
        )
        return cls(state=state)

    def to_config(self) -> dict:
        return {"condition": self.kind, "state": self.state}

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        if self.state in _TELESCOPE_STATES:
            key, wanted = _TELESCOPE_STATES[self.state]
            value, error = _read(ctx, "telescopes", key)
            if error is not None:
                return Result(None, f"telescope {key} is unknown: {error}")
            passed = value == wanted
            return Result(passed, f"telescope state check '{self.state}': {passed}")
        sensors, error = _read(ctx, "telescopes", "sensors")
        if error is not None:
            return Result(None, f"telescope sensors are unknown: {error}")
        missing = [name for name in _M1_SENSORS if name not in sensors]
        if missing:
            return Result(None, f"telescope has no sensor {', '.join(missing)}")
        delta = sensors["TM1"] - sensors["FrontRing"]
        if math.isnan(delta):
            return Result(None, "M1 - FrontRing temperature difference is NaN")
        if self.state == "m1_warmer_than_front_ring":
            passed = delta > 0
        else:
            passed = delta < 0
        return Result(passed, f"M1 - FrontRing temperature difference: {delta:+.2f} C")


@dataclass(frozen=True)
class WeatherStationCondition(Condition):
    """Health of one weather station: ``state: ok`` (fresh data) or
    ``state: stale`` (no fresh data, see core.weather)."""

    kind: ClassVar[str] = "weather_station"

    station: int
    state: str  # "ok" | "stale"

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "WeatherStationCondition":
        check_keys(
            cfg,
            kind="condition: weather_station",
            source=source,
            allowed={"condition", "station", "state"},
        )
        station = as_int(
            cfg.get("station", 0),
            kind="condition: weather_station",
            key="station",
            source=source,
        )
        state = as_choice(
            cfg.get("state", "ok"),
            {"ok", "stale"},
            kind="condition: weather_station",
            key="state",
            source=source,
        )
        return cls(station=station, state=state)

    def to_config(self) -> dict:
        return {"condition": self.kind, "station": self.station, "state": self.state}

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        snapshot = ctx.snapshot
        if snapshot is None:
            return Result(None, "no snapshot of the instruments in this cycle")
        stations = snapshot.weather_stations
        if 0 <= self.station < len(stations):
            problem = weather.station_problem(
                stations[self.station], snapshot.time, ctx.max_weather_age
            )
        else:
            problem = "not configured"
        passed = (problem is None) == (self.state == "ok")
        return Result(
            passed,
            f"weather station {self.station} data is "
            f"{'fresh' if problem is None else f'not fresh: {problem}'}",
        )


# --------------------------------------------------------------------------
# weather thresholds
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WeatherThresholdCondition(Condition):
    """Common machinery for the weather threshold conditions.

    Exactly one of ``above:`` / ``below:`` sets the comparison.  With
    ``for: <duration>`` the comparison must hold continuously for that long;
    after passing, the timer restarts.

    The comparison takes the unsafe extreme of the fresh values of every
    station (see core.weather), so a close fires on any station and a
    release needs them all.  A quantity with no unsafe direction reads the
    one station that the ``station:`` key names.  With no fresh value the
    result is unknown, and a ``for:`` streak is forgotten.
    """

    #: also the name of the quantity in core.weather
    kind: ClassVar[str] = ""
    quantity: ClassVar[str] = ""
    unit: ClassVar[str] = ""
    #: the unsafe extreme: "highest" or "lowest"; None reads one station
    worst: ClassVar[str | None] = "highest"

    above: float | None = None
    below: float | None = None
    duration: datetime.timedelta | None = None
    station: int | None = None

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "WeatherThresholdCondition":
        label = f"condition: {cls.kind}"
        one_station = set() if cls.worst else {"station"}
        check_keys(
            cfg,
            kind=label,
            source=source,
            allowed={"condition", "above", "below", "for"} | one_station,
            required=one_station,
        )
        which = one_of(cfg, {"above", "below"}, kind=label, source=source)
        threshold = as_float(cfg[which], kind=label, key=which, source=source)
        duration = None
        if "for" in cfg:
            try:
                duration = parse_duration(cfg["for"], default_unit="h")
            except ValueError as e:
                raise ConfigError(f"{label}: for: {e}", source=source) from None
        station = None
        if one_station:
            station = as_int(cfg["station"], kind=label, key="station", source=source)
        return cls(
            above=threshold if which == "above" else None,
            below=threshold if which == "below" else None,
            duration=duration,
            station=station,
        )

    def to_config(self) -> dict:
        out: dict = {"condition": self.kind}
        if self.station is not None:
            out["station"] = self.station
        if self.above is not None:
            out["above"] = self.above
        if self.below is not None:
            out["below"] = self.below
        if self.duration is not None:
            out["for"] = format_duration(self.duration)
        return out

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        found, reasons = weather.fresh_values(ctx, self.kind, self.station)
        if not found:
            self.reset(memory)
            return Result(None, f"no fresh {self.quantity}: {'; '.join(reasons)}")
        pick = min if self.worst == "lowest" else max
        index, measured = pick(found, key=lambda pair: pair[1])
        source = f"station {index}"
        if len(found) > 1:
            source += f", the {self.worst} of {len(found)}"

        if self.above is not None:
            holds = measured > self.above
            comparison = f"{self.quantity} {measured:.2f}{self.unit} ({source}) above {self.above:.2f}{self.unit}"
        else:
            holds = measured < self.below
            comparison = f"{self.quantity} {measured:.2f}{self.unit} ({source}) below {self.below:.2f}{self.unit}"
        if not holds:
            comparison = comparison.replace(" above ", " not above ").replace(
                " below ", " not below "
            )

        if self.duration is None:
            return Result(holds, comparison)

        now = ctx.utcnow()
        if not holds:
            memory.set(now)
            return Result(False, comparison)
        since = memory.get()
        if since is None:
            memory.set(now)
            return Result(
                False, f"{comparison}; started timing {format_duration(self.duration)}"
            )
        elapsed = now - since
        if elapsed >= self.duration:
            memory.set(now)  # restart the timer after a successful pass
            return Result(True, f"{comparison} for {format_duration(elapsed)}")
        return Result(
            False,
            f"{comparison} for {format_duration(elapsed)}"
            f" (< {format_duration(self.duration)})",
        )

    def reset(self, memory: MemorySlot) -> None:
        # A `for:` behind a failing sibling is never evaluated, so its streak
        # would keep aging while the item is gated shut and the debounce would
        # be spent the instant the gate opened (opd-40 2026-07-25: a 30 m
        # transparency debounce fired ~1 min after the sky went bad, carrying
        # a 6 h old timestamp). Forget the streak instead.
        if self.duration is not None:
            memory.set(None)


class HumidityCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "humidity"
    quantity: ClassVar[str] = "humidity"
    unit: ClassVar[str] = "%"


class TemperatureCondition(WeatherThresholdCondition):
    """Temperature has no unsafe direction, so it reads one station."""

    kind: ClassVar[str] = "temperature"
    quantity: ClassVar[str] = "temperature"
    unit: ClassVar[str] = " C"
    worst: ClassVar[str | None] = None


class WindSpeedCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "wind_speed"
    quantity: ClassVar[str] = "wind speed"
    unit: ClassVar[str] = " m/s"


class TransparencyCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "transparency"
    quantity: ClassVar[str] = "sky transparency"
    unit: ClassVar[str] = "%"
    worst: ClassVar[str | None] = "lowest"


class DewPointCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "dew_point"
    quantity: ClassVar[str] = "dew point"
    unit: ClassVar[str] = " C"


class DewGapCondition(WeatherThresholdCondition):
    """Gap between ambient temperature and dew point (T - T_dew), in Celsius.
    ``below: 4`` means "within 4 degrees of condensation"."""

    kind: ClassVar[str] = "dew_gap"
    quantity: ClassVar[str] = "temperature-dew point gap"
    unit: ClassVar[str] = " C"
    worst: ClassVar[str | None] = "lowest"


@dataclass(frozen=True)
class RainCondition(Condition):
    """``state: raining`` (default) or ``dry``.  It rains when any fresh
    station says so, and it is dry when every fresh station says so.
    ``for:`` requires the state to hold that long.  With no fresh answer
    the result is unknown, and a ``for:`` streak is forgotten."""

    kind: ClassVar[str] = "rain"

    state: str = "raining"  # "raining" | "dry"
    duration: datetime.timedelta | None = None

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "RainCondition":
        label = "condition: rain"
        check_keys(
            cfg, kind=label, source=source, allowed={"condition", "state", "for"}
        )
        state = as_choice(
            cfg.get("state", "raining"),
            {"raining", "dry"},
            kind=label,
            key="state",
            source=source,
        )
        duration = None
        if "for" in cfg:
            try:
                duration = parse_duration(cfg["for"], default_unit="h")
            except ValueError as e:
                raise ConfigError(f"{label}: for: {e}", source=source) from None
        return cls(state=state, duration=duration)

    def to_config(self) -> dict:
        out: dict = {"condition": self.kind, "state": self.state}
        if self.duration is not None:
            out["for"] = format_duration(self.duration)
        return out

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        found, reasons = weather.fresh_values(ctx, "rain")
        if not found:
            self.reset(memory)
            return Result(None, f"no fresh rain data: {'; '.join(reasons)}")

        wet = [str(index) for index, raining in found if raining]
        holds = bool(wet) == (self.state == "raining")
        if wet:
            observed = f"raining at station {', '.join(wet)}"
        else:
            observed = f"dry at {len(found)} station(s)"

        if self.duration is None:
            return Result(holds, f"it is {observed}")

        now = ctx.utcnow()
        if not holds:
            memory.set(now)
            return Result(False, f"it is {observed}")
        since = memory.get()
        if since is None:
            memory.set(now)
            return Result(
                False,
                f"it is {observed}; started timing {format_duration(self.duration)}",
            )
        elapsed = now - since
        if elapsed >= self.duration:
            memory.set(now)  # restart the timer after a successful pass
            return Result(True, f"{observed} for {format_duration(elapsed)}")
        return Result(
            False,
            f"{observed} for {format_duration(elapsed)}"
            f" (< {format_duration(self.duration)})",
        )

    def reset(self, memory: MemorySlot) -> None:
        # see WeatherThresholdCondition.reset
        if self.duration is not None:
            memory.set(None)


# --------------------------------------------------------------------------
# scheduler and robobs, as read in the snapshot
# --------------------------------------------------------------------------

#: the values of the chimera scheduler's State enum
#: (chimera.controllers.scheduler.states.State)
SCHEDULER_STATES = ("OFF", "START", "IDLE", "BUSY", "STOP", "STOPPING", "SHUTDOWN")


@dataclass(frozen=True)
class SchedulerCondition(Condition):
    """``state:`` a scheduler state or a list of states; passes while the
    first scheduler is in one of them."""

    kind: ClassVar[str] = "scheduler"

    states: tuple[str, ...]

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "SchedulerCondition":
        label = "condition: scheduler"
        check_keys(
            cfg,
            kind=label,
            source=source,
            allowed={"condition", "state"},
            required={"state"},
        )
        raw = cfg["state"]
        values = raw if isinstance(raw, list) else [raw]
        if not values:
            raise ConfigError(f"{label}: state: the list is empty", source=source)
        states = []
        for value in values:
            # YAML reads a bare ``off`` as false
            state = "OFF" if value is False else str(value).strip().upper()
            if state not in SCHEDULER_STATES:
                raise ConfigError(
                    f"{label}: state: expected one of "
                    f"{[s.lower() for s in SCHEDULER_STATES]}, got {value!r}",
                    source=source,
                )
            states.append(state)
        return cls(states=tuple(states))

    def to_config(self) -> dict:
        states = [state.lower() for state in self.states]
        return {
            "condition": self.kind,
            "state": states[0] if len(states) == 1 else states,
        }

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        value, error = _read(ctx, "schedulers", "state")
        if error is not None:
            return Result(None, f"scheduler state is unknown: {error}")
        state = str(value).upper()
        return Result(state in self.states, f"scheduler is {state}")


@dataclass(frozen=True)
class RobObsCondition(Condition):
    """``running: true|false``, from ``is_running()`` of the first robobs."""

    kind: ClassVar[str] = "robobs"

    running: bool

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "RobObsCondition":
        label = "condition: robobs"
        check_keys(
            cfg,
            kind=label,
            source=source,
            allowed={"condition", "running"},
            required={"running"},
        )
        return cls(
            running=as_bool(cfg["running"], kind=label, key="running", source=source)
        )

    def to_config(self) -> dict:
        return {"condition": self.kind, "running": self.running}

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        value, error = _read(ctx, "robobs", "running")
        if error is not None:
            return Result(None, f"robobs state is unknown: {error}")
        running = bool(value)
        return Result(
            running == self.running,
            f"robobs is {'running' if running else 'not running'}",
        )


# --------------------------------------------------------------------------
# flags and operator interaction
# --------------------------------------------------------------------------


#: role flags that ``is:``/``is_not:`` may test for a lock key
_KEY_TEST_FLAGS = ("site", "dome", "camera")


def _check_role_flag_test(instrument: str, test: str, value: str, source: str) -> None:
    """Refuse an ``is:``/``is_not:`` test of a role flag that would test a
    state, and name the condition to use instead."""
    use = STATE_CONDITIONS.get(instrument)
    if instrument not in _KEY_TEST_FLAGS:
        raise ConfigError(
            f"condition: flag: the {instrument} flag holds no state, so it "
            f"has no {test}: test; use {use} for its state, or "
            "locked_with_key: for a lock key",
            source=source,
        )
    if value not in ("ready", "lock"):
        hint = f"; use {use} for its state" if use else ""
        raise ConfigError(
            f"condition: flag: the {instrument} flag holds only lock keys, so "
            f"{test}: takes only ready (no key held) or lock (a key held), "
            f"got {value!r}{hint}",
            source=source,
        )


@dataclass(frozen=True)
class FlagCondition(Condition):
    """Instrument operation flag test: ``is:``/``is_not:`` a flag name,
    ``locked_with_key:``/``not_locked_with_key:`` a lock key, or
    ``locked_with_any:`` a list of lock keys, of which at least one is held.

    A role flag holds only lock keys.  On ``site``, ``dome`` and ``camera``,
    ``is:``/``is_not:`` take only ``ready`` (no key held) and ``lock`` (a
    key held).  On the other role flags they are refused: the condition on
    the live state of the instrument replaces them.
    """

    kind: ClassVar[str] = "flag"

    instrument: str
    # "is" | "is_not" | "locked_with_key" | "not_locked_with_key" |
    # "locked_with_any"
    test: str
    value: str | tuple[str, ...]  # a tuple of keys for locked_with_any

    _TESTS: ClassVar[set[str]] = {
        "is",
        "is_not",
        "locked_with_key",
        "not_locked_with_key",
        "locked_with_any",
    }

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "FlagCondition":
        check_keys(
            cfg,
            kind="condition: flag",
            source=source,
            allowed={"condition", "instrument"} | cls._TESTS,
            required={"instrument"},
        )
        test = one_of(cfg, cls._TESTS, kind="condition: flag", source=source)
        if test in ("is", "is_not"):
            try:
                value = InstrumentOperationFlag.parse(cfg[test]).value
            except (ValueError, IndexError):
                raise ConfigError(
                    f"condition: flag: unknown instrument flag {cfg[test]!r}",
                    source=source,
                ) from None
        elif test == "locked_with_any":
            keys = cfg[test]
            if (
                not isinstance(keys, list)
                or not keys
                or not all(isinstance(key, str) for key in keys)
            ):
                raise ConfigError(
                    "condition: flag: locked_with_any: expected a non-empty list"
                    f" of lock keys, got {keys!r}",
                    source=source,
                )
            value = tuple(keys)
        else:
            value = as_str(cfg[test], kind="condition: flag", key=test, source=source)
        instrument = as_str(
            cfg["instrument"], kind="condition: flag", key="instrument", source=source
        )
        if test in ("is", "is_not") and instrument in ROLE_FLAGS:
            _check_role_flag_test(instrument, test, value, source)
        return cls(instrument=instrument, test=test, value=value)

    def to_config(self) -> dict:
        return {
            "condition": self.kind,
            "instrument": self.instrument,
            self.test: list(self.value)
            if isinstance(self.value, tuple)
            else self.value,
        }

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        flags = ctx.flags
        if self.test in ("is", "is_not"):
            current = flags.get_flag(self.instrument)
            wanted = InstrumentOperationFlag.parse(self.value)
            passed = (current == wanted) if self.test == "is" else (current != wanted)
            return Result(passed, f"{self.instrument} flag is {current}")
        if self.test == "locked_with_any":
            held = [key for key in self.value if flags.has_key(self.instrument, key)]
            if held:
                return Result(
                    True,
                    f"{self.instrument} is locked with "
                    + ", ".join(repr(key) for key in held),
                )
            return Result(
                False,
                f"{self.instrument} is not locked with any of "
                + ", ".join(repr(key) for key in self.value),
            )
        locked = flags.has_key(self.instrument, self.value)
        passed = locked if self.test == "locked_with_key" else not locked
        return Result(
            passed,
            f"{self.instrument} is {'locked' if locked else 'not locked'}"
            f" with key {self.value!r}",
        )


@dataclass(frozen=True)
class AskOperatorCondition(Condition):
    """Ask the operator (via the notifier) and pass only on a positive answer.
    Times out to "no"."""

    kind: ClassVar[str] = "ask_operator"

    question: str
    timeout: datetime.timedelta = datetime.timedelta(seconds=60)

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "AskOperatorCondition":
        check_keys(
            cfg,
            kind="condition: ask_operator",
            source=source,
            allowed={"condition", "question", "timeout"},
            required={"question"},
        )
        timeout = datetime.timedelta(seconds=60)
        if "timeout" in cfg:
            try:
                timeout = parse_duration(cfg["timeout"], default_unit="s")
            except ValueError as e:
                raise ConfigError(
                    f"condition: ask_operator: timeout: {e}", source=source
                ) from None
        question = as_str(
            cfg["question"],
            kind="condition: ask_operator",
            key="question",
            source=source,
        )
        return cls(question=question, timeout=timeout)

    def to_config(self) -> dict:
        return {
            "condition": self.kind,
            "question": self.question,
            "timeout": format_duration(self.timeout),
        }

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        answer = ctx.notifier.ask(self.question, self.timeout)
        passed = str(answer).strip().upper() in {"OK", "YES", "Y"}
        return Result(passed, f"operator answered {answer!r}")
