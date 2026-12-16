# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Checklist condition catalog.

Every condition is a small dataclass parsed from a mapping like::

    - condition: time
      after: sunset
      offset: -2h

Conditions are pure: ``evaluate(ctx, memory)`` reads instruments through the
:class:`~chimera_supervisor.core.context.Context` and returns a
:class:`Result`; the only state they may keep between evaluations is the
single timestamp held in the :class:`MemorySlot` the engine hands them
(used by ``for:`` duration thresholds).
"""

import abc
import datetime
import math
import re
from dataclasses import dataclass
from typing import Any, ClassVar, NamedTuple, Protocol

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
        never accumulate while the item is gated shut upstream.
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
_HHMM = re.compile(r"^(?P<h>\d{1,2}):(?P<m>\d{2})$")


@dataclass(frozen=True)
class TimeCondition(Condition):
    """True when now is before/after a solar event (or fixed UT time) plus an
    offset, e.g. ``after: sunset, offset: -2h`` = "within two hours of sunset
    or later"."""

    kind: ClassVar[str] = "time"

    when: str  # "after" | "before"
    reference: str  # one of _TIME_REFERENCES or "HH:MM" (UT)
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
        reference = str(cfg[when]).strip().lower()
        if reference not in _TIME_REFERENCES and not _HHMM.match(reference):
            raise ConfigError(
                f"condition: time: {when}: expected one of {sorted(_TIME_REFERENCES)} "
                f'or "HH:MM" (UT), got {cfg[when]!r}',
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

    def _reference_time(self, ctx: Context) -> datetime.datetime:
        site = ctx.site
        now = ctx.utcnow()
        match = _HHMM.match(self.reference)
        if match:
            return now.replace(
                hour=int(match["h"]), minute=int(match["m"]), second=0, microsecond=0
            )
        if self.reference == "sunset_twilight_end":
            # computed from the sunset instant, as the legacy TimeHandler did
            sunset = naive_utc(site.sunset(now.date()))
            reference = naive_utc(site.sunset_twilight_end(sunset))
        else:
            reference = naive_utc(getattr(site, self.reference)(now.date()))

        # The site returns the NEXT occurrence of the event, so once the UTC
        # date rolls over an EVENING reference jumps to tomorrow's - and a
        # condition like `after: sunset` can never be true again for the
        # night already under way. Seen 2026-07-22: open_dome_at_sunset went
        # false at midnight, so a night interrupted after that could not be
        # resumed and the dome stayed shut. Morning references are exempt:
        # during the night the coming sunrise is genuinely ahead of us, and
        # rolling one back would fire lock_dome_on_sunrise in the afternoon.
        # After sunrise an evening condition is false until 12 h before its
        # event, as in legacy's TimeHandler: `after:` keeps the coming event,
        # `before:` the rolled-back one, which has passed.
        if (
            self.reference.startswith("sunset")
            and reference - now > datetime.timedelta(hours=12)
            and (self.when == "before" or now < naive_utc(site.sunrise(now.date())))
        ):
            reference -= datetime.timedelta(days=1)
        # The mirror wrap: MORNING references resolve from today's midnight,
        # so for the whole evening the "coming" sunrise is this MORNING's -
        # 14 h stale - and `before: sunrise_twilight_begin` is false for the
        # night just starting (2026-07-23: start_robobs could never fire
        # after dusk). Once this morning's event is >12 h behind, the night
        # under way runs toward tomorrow's: roll it forward. The afternoon
        # (<12 h) keeps today's, so lock_dome_on_sunrise stays latched.
        if self.reference.startswith(
            "sunrise"
        ) and now - reference > datetime.timedelta(hours=12):
            reference += datetime.timedelta(days=1)
        return reference

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        now = ctx.utcnow()
        reference = self._reference_time(ctx) + self.offset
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


# --------------------------------------------------------------------------
# dome / telescope / weather station health
# --------------------------------------------------------------------------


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
        dome = ctx.require("domes")
        is_open = dome.is_slit_open() if self.part == "slit" else dome.is_flap_open()
        passed = is_open if self.state == "open" else not is_open
        return Result(passed, f"dome {self.part} is {'open' if is_open else 'closed'}")


_TELESCOPE_STATES = {
    "parked": lambda tel: tel.is_parked(),
    "unparked": lambda tel: not tel.is_parked(),
    "cover_open": lambda tel: tel.is_cover_open(),
    "cover_closed": lambda tel: not tel.is_cover_open(),
    "slewing": lambda tel: tel.is_slewing(),
    "not_slewing": lambda tel: not tel.is_slewing(),
    "tracking": lambda tel: tel.is_tracking(),
    "not_tracking": lambda tel: not tel.is_tracking(),
}


def _m1_front_ring_delta(tel: Any) -> float:
    sensors = dict((info[0], info[1]) for info in tel.get_sensors())
    return sensors["TM1"] - sensors["FrontRing"]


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
        tel = ctx.require("telescopes")
        if self.state in _TELESCOPE_STATES:
            passed = bool(_TELESCOPE_STATES[self.state](tel))
            return Result(passed, f"telescope state check '{self.state}': {passed}")
        delta = _m1_front_ring_delta(tel)
        if self.state == "m1_warmer_than_front_ring":
            passed = delta > 0
        else:
            passed = delta < 0
        return Result(passed, f"M1 - FrontRing temperature difference: {delta:+.2f} C")


def _last_measurement(ws: Any) -> datetime.datetime | None:
    """Return the station's last measurement time as naive UTC, or None."""
    try:
        stamp = ws.get_last_measurement_time()
    except Exception:
        return None
    if stamp is None:
        return None
    if isinstance(stamp, datetime.datetime):
        return naive_utc(stamp)
    try:
        return naive_utc(datetime.datetime.fromisoformat(str(stamp)))
    except ValueError:
        return None


def _is_fresh(ws: Any, ctx: Context) -> bool:
    last = _last_measurement(ws)
    if last is None:
        return False
    # the SITE clock, like every other time comparison in this module: with
    # the host clock, a simulated or offset site reads every station
    # permanently stale, and the fail-safe branches then hold the dome shut
    # all night (bare thresholds -> True, `for:` thresholds -> False).
    now = ctx.utcnow()
    return now - last < ctx.max_weather_age


@dataclass(frozen=True)
class WeatherStationCondition(Condition):
    """Health of one weather station: ``state: ok`` (fresh data) or
    ``state: stale`` (no fresh data)."""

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
        try:
            ws = ctx.weather_stations[self.station]
            fresh = _is_fresh(ws, ctx)
        except Exception:
            fresh = False
        passed = fresh if self.state == "ok" else not fresh
        return Result(
            passed,
            f"weather station {self.station} data is "
            f"{'fresh' if fresh else 'stale or unavailable'}",
        )


# --------------------------------------------------------------------------
# weather thresholds
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WeatherThresholdCondition(Condition):
    """Common machinery for the weather threshold conditions.

    Exactly one of ``above:`` / ``below:`` sets the comparison.  With
    ``for: <duration>`` the comparison must hold continuously for that long
    (tracked across restarts); after passing, the timer restarts.

    Fail-safe rule when no station has fresh data (same as legacy behavior):
    a bare threshold passes (assume the weather is bad), a ``for:`` threshold
    fails (never e.g. reopen the dome based on stale data).
    """

    kind: ClassVar[str] = ""
    quantity: ClassVar[str] = ""
    unit: ClassVar[str] = ""

    above: float | None = None
    below: float | None = None
    duration: datetime.timedelta | None = None

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "WeatherThresholdCondition":
        label = f"condition: {cls.kind}"
        check_keys(
            cfg,
            kind=label,
            source=source,
            allowed={"condition", "above", "below", "for"},
        )
        which = one_of(cfg, {"above", "below"}, kind=label, source=source)
        threshold = as_float(cfg[which], kind=label, key=which, source=source)
        duration = None
        if "for" in cfg:
            try:
                duration = parse_duration(cfg["for"], default_unit="h")
            except ValueError as e:
                raise ConfigError(f"{label}: for: {e}", source=source) from None
        return cls(
            above=threshold if which == "above" else None,
            below=threshold if which == "below" else None,
            duration=duration,
        )

    def to_config(self) -> dict:
        out: dict = {"condition": self.kind}
        if self.above is not None:
            out["above"] = self.above
        if self.below is not None:
            out["below"] = self.below
        if self.duration is not None:
            out["for"] = format_duration(self.duration)
        return out

    def _read(self, ws: Any) -> float:
        """Read the measured quantity from one station (may raise)."""
        raise NotImplementedError

    def _read_first_fresh(self, ctx: Context) -> float | None:
        for ws in ctx.weather_stations:
            try:
                if _is_fresh(ws, ctx):
                    value = float(self._read(ws))
                    # NaN is the chimera convention for "this station does not
                    # measure this quantity" - skip it, never compare with it
                    # (NaN comparisons are silently false).
                    if math.isnan(value):
                        continue
                    return value
            except Exception:
                continue
        return None

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        measured = self._read_first_fresh(ctx)
        if measured is None:
            if self.duration is None:
                return Result(
                    True, f"no fresh {self.quantity} data — assuming unsafe (fail-safe)"
                )
            return Result(False, f"no fresh {self.quantity} data — holding (fail-safe)")

        if self.above is not None:
            holds = measured > self.above
            comparison = f"{self.quantity} {measured:.2f}{self.unit} above {self.above:.2f}{self.unit}"
        else:
            holds = measured < self.below
            comparison = f"{self.quantity} {measured:.2f}{self.unit} below {self.below:.2f}{self.unit}"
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

    def _read(self, ws: Any) -> float:
        return ws.humidity()


class TemperatureCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "temperature"
    quantity: ClassVar[str] = "temperature"
    unit: ClassVar[str] = " C"

    def _read(self, ws: Any) -> float:
        return ws.temperature()


class WindSpeedCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "wind_speed"
    quantity: ClassVar[str] = "wind speed"
    unit: ClassVar[str] = " m/s"

    def _read(self, ws: Any) -> float:
        return ws.wind_speed()


class TransparencyCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "transparency"
    quantity: ClassVar[str] = "sky transparency"
    unit: ClassVar[str] = "%"

    def _read(self, ws: Any) -> float:
        return ws.sky_transparency()


class DewPointCondition(WeatherThresholdCondition):
    kind: ClassVar[str] = "dew_point"
    quantity: ClassVar[str] = "dew point"
    unit: ClassVar[str] = " C"

    def _read(self, ws: Any) -> float:
        return ws.dew_point()


class DewGapCondition(WeatherThresholdCondition):
    """Gap between ambient temperature and dew point (T - T_dew), in Celsius.
    ``below: 4`` means "within 4 degrees of condensation"."""

    kind: ClassVar[str] = "dew_gap"
    quantity: ClassVar[str] = "temperature-dew point gap"
    unit: ClassVar[str] = " C"

    def _read(self, ws: Any) -> float:
        return ws.temperature() - ws.dew_point()


@dataclass(frozen=True)
class RainCondition(Condition):
    """``state: raining`` (default) or ``dry``, from the first fresh station
    implementing ``is_raining()``.  ``for:`` requires the state to hold that
    long.  With no answer the unsafe reading wins: ``raining`` passes and
    ``dry`` fails."""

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

    def _read_first_fresh(self, ctx: Context) -> bool | None:
        for ws in ctx.weather_stations:
            try:
                if not _is_fresh(ws, ctx):
                    continue
                value = ws.is_raining()
            except Exception:
                # no rain sensor here; a later station may have one
                continue
            if value is not None:
                return bool(value)
        return None

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        raining = self._read_first_fresh(ctx)
        if raining is None:
            unsafe = self.state == "raining"
            return Result(
                unsafe,
                "no fresh rain data — assuming "
                + (
                    "raining (fail-safe)"
                    if unsafe
                    else "raining, so not dry (fail-safe)"
                ),
            )

        holds = raining if self.state == "raining" else not raining
        observed = "raining" if raining else "dry"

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


def _live_value(ctx: Context, role: str, key: str) -> tuple[Any, str | None]:
    """The value of ``key`` for the first instrument of ``role`` in this
    cycle's snapshot, and the reason when it is unknown."""
    if ctx.snapshot is None:
        return None, "no snapshot of the instruments in this cycle"
    reading = ctx.snapshot.require(role)[key]
    return reading.value, reading.error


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
        value, error = _live_value(ctx, "schedulers", "state")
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
        value, error = _live_value(ctx, "robobs", "running")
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
    """Instrument operation flag test: ``is:``/``is_not:`` a flag name, or
    ``locked_with_key:``/``not_locked_with_key:`` a lock key.

    A role flag holds only lock keys.  On ``site``, ``dome`` and ``camera``,
    ``is:``/``is_not:`` take only ``ready`` (no key held) and ``lock`` (a
    key held).  On the other role flags they are refused: the condition on
    the live state of the instrument replaces them.
    """

    kind: ClassVar[str] = "flag"

    instrument: str
    test: str  # "is" | "is_not" | "locked_with_key" | "not_locked_with_key"
    value: str

    _TESTS: ClassVar[set[str]] = {
        "is",
        "is_not",
        "locked_with_key",
        "not_locked_with_key",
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
            self.test: self.value,
        }

    def evaluate(self, ctx: Context, memory: MemorySlot) -> Result:
        flags = ctx.flags
        if self.test in ("is", "is_not"):
            current = flags.get_flag(self.instrument)
            wanted = InstrumentOperationFlag.parse(self.value)
            passed = (current == wanted) if self.test == "is" else (current != wanted)
            return Result(passed, f"{self.instrument} flag is {current}")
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
