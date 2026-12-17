# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The ``safety:`` section of a checklist: the reasons to keep the dome
closed, one rule for each weather limit and for the sun.

A checklist file may have a ``safety:`` mapping at its top level, next to
its items.  The key ``stop:`` names the group (see core.checklist) that
stops the observing, and the optional key ``close:`` the group that closes
the observatory; the other keys name reasons, and the value of each says
when the reason starts and when it ends::

    safety:
      stop: stop_observing
      close: close_down
      humidity: {close_above: 98, reopen_below: 97, reopen_after: 15m}
      wind:     {close_above: 16, reopen_below: 13, reopen_after: 1h}
      rain:     {close_when: raining, reopen_after: 30m}
      sun:      {close_above: 0}

A reason starts when its value passes the ``close_`` limit.  It ends when
the value has stayed past the ``reopen_`` limit for ``reopen_after``.  With
no ``reopen_`` limit the ``close_`` limit is used, and with no
``reopen_after`` the reason ends at once.  ``action: close`` (the default)
closes the dome while the reason holds; ``action: stop`` only stops the
observing and keeps the dome open.

The key ``open:`` says when the rules may open the dome, and with which
checklist item::

    safety:
      open:
        procedure: open_dome_at_sunset
        sun_below: 0
        before_dawn: 1h
        conditions:
          - condition: robobs
            running: false
"""

import datetime
import re
from dataclasses import dataclass

from chimera_supervisor.core import weather
from chimera_supervisor.core.conditions import Condition, parse_condition
from chimera_supervisor.core.durations import parse_duration
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.parsing import as_choice, as_float, as_str, check_keys

#: the top-level key of the section in a checklist file
SECTION = "safety"

#: reason -> (the quantity that it reads, the side of the limit that is
#: unsafe).  The quantities are those of core.weather, and "sun" is the
#: altitude of the sun in degrees.  Rain has no limit: it reads raining or
#: dry.
REASONS: dict[str, tuple[str, str | None]] = {
    "humidity": ("humidity", "above"),
    "wind": ("wind_speed", "above"),
    "dew_point": ("dew_point", "above"),
    "dew_gap": ("dew_gap", "below"),
    "transparency": ("transparency", "below"),
    "rain": ("rain", None),
    "sun": ("sun", "above"),
}

#: what a reason does while it holds
ACTIONS = {"close", "stop"}

#: the keys of the section that are not reasons
KEYS = {"stop", "close", "open"}


@dataclass(frozen=True)
class Reason:
    """One rule of the ``safety:`` section."""

    #: the key in the section, one of REASONS
    name: str
    #: the limit past which the reason starts; None for rain
    close: float | None = None
    #: the limit that the value must pass for the reason to end; None for
    #: rain
    reopen: float | None = None
    #: how long the value must stay past ``reopen`` before the reason ends
    reopen_after: datetime.timedelta = datetime.timedelta(0)
    #: "close": close the dome; "stop": stop the observing, keep the dome
    action: str = "close"

    @property
    def quantity(self) -> str:
        return REASONS[self.name][0]

    @property
    def unsafe(self) -> str | None:
        """ "above" or "below": the unsafe side of the limits."""
        return REASONS[self.name][1]


@dataclass(frozen=True)
class Rules:
    """The parsed ``safety:`` section."""

    reasons: tuple[Reason, ...] = ()
    #: the file that has the section
    source: str = ""
    #: when the rules open the dome; None: they never open it
    open: "Open | None" = None
    #: the group that the rules run when the action changes to stop or
    #: close
    stop: str | None = None
    #: the group that the rules also run when the action changes to close;
    #: None: they only close the slit
    close: str | None = None


@dataclass(frozen=True)
class Open:
    """The ``open:`` key of the section: the rules run the checklist item
    ``procedure`` when no reason holds, the sun is below ``sun_below`` and
    stays below it for ``before_dawn``, and every condition passes."""

    procedure: str
    #: degrees
    sun_below: float
    before_dawn: datetime.timedelta = datetime.timedelta(hours=1)
    conditions: tuple[Condition, ...] = ()


def _duration(value: object, *, kind: str, key: str, source: str) -> datetime.timedelta:
    """A duration that names its unit, as ``15m`` or ``1h30m``."""
    if not isinstance(value, str) or not re.search(r"[hms]", value, re.IGNORECASE):
        raise ConfigError(
            f"{kind}: {key}: expected a duration with its unit, for example "
            f"15m or 1h, got {value!r}",
            source=source,
        )
    try:
        duration = parse_duration(value)
    except ValueError as e:
        raise ConfigError(f"{kind}: {key}: {e}", source=source) from None
    if duration < datetime.timedelta(0):
        raise ConfigError(f"{kind}: {key}: must not be negative", source=source)
    return duration


def _limit(name: str, value: object, *, kind: str, key: str, source: str) -> float:
    """A limit of reason ``name``, inside the valid range of its value."""
    limit = as_float(value, kind=kind, key=key, source=source)
    quantity = REASONS[name][0]
    low, high = (
        (-90.0, 90.0)
        if quantity == "sun"
        else weather.RANGES.get(quantity, (-float("inf"), float("inf")))
    )
    if not low <= limit <= high:
        raise ConfigError(
            f"{kind}: {key}: {limit:g} is outside {low:g} to {high:g}", source=source
        )
    return limit


def parse_reason(name: str, cfg: object, source: str) -> Reason:
    kind = f"{SECTION}: {name}"
    if name not in REASONS:
        raise ConfigError(
            f"{SECTION}: unknown reason {name!r}; known: {sorted(REASONS)}",
            source=source,
        )
    if not isinstance(cfg, dict):
        raise ConfigError(f"{kind}: expected a mapping, got {cfg!r}", source=source)
    unsafe = REASONS[name][1]
    close = reopen = None
    if unsafe is None:
        check_keys(
            cfg,
            kind=kind,
            source=source,
            allowed={"close_when", "reopen_after", "action"},
            required={"close_when"},
        )
        as_choice(
            cfg["close_when"], {"raining"}, kind=kind, key="close_when", source=source
        )
    else:
        start = f"close_{unsafe}"
        end = "reopen_below" if unsafe == "above" else "reopen_above"
        check_keys(
            cfg,
            kind=kind,
            source=source,
            allowed={start, end, "reopen_after", "action"},
            required={start},
        )
        close = _limit(name, cfg[start], kind=kind, key=start, source=source)
        reopen = close
        if end in cfg:
            reopen = _limit(name, cfg[end], kind=kind, key=end, source=source)
            if (reopen >= close) if unsafe == "above" else (reopen <= close):
                raise ConfigError(
                    f"{kind}: {end} ({reopen:g}) must be {end[len('reopen_') :]} "
                    f"{start} ({close:g})",
                    source=source,
                )
    reopen_after = datetime.timedelta(0)
    if "reopen_after" in cfg:
        reopen_after = _duration(
            cfg["reopen_after"], kind=kind, key="reopen_after", source=source
        )
    action = as_choice(
        cfg.get("action", "close"), ACTIONS, kind=kind, key="action", source=source
    )
    return Reason(
        name=name, close=close, reopen=reopen, reopen_after=reopen_after, action=action
    )


def parse_section(cfg: object, source: str) -> Rules:
    """Parse the value of a ``safety:`` key."""
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"{SECTION}: expected a mapping of reasons, got {cfg!r}", source=source
        )
    if "stop" not in cfg:
        raise ConfigError(
            f"{SECTION}: missing 'stop:', the group that stops the observing",
            source=source,
        )
    return Rules(
        reasons=tuple(
            parse_reason(str(name), value, source)
            for name, value in cfg.items()
            if name not in KEYS
        ),
        source=source,
        open=parse_open(cfg["open"], source) if "open" in cfg else None,
        stop=as_str(cfg["stop"], kind=SECTION, key="stop", source=source),
        close=(
            as_str(cfg["close"], kind=SECTION, key="close", source=source)
            if "close" in cfg
            else None
        ),
    )


def parse_open(cfg: object, source: str) -> Open:
    kind = f"{SECTION}: open"
    if not isinstance(cfg, dict):
        raise ConfigError(f"{kind}: expected a mapping, got {cfg!r}", source=source)
    check_keys(
        cfg,
        kind=kind,
        source=source,
        allowed={"procedure", "sun_below", "before_dawn", "conditions"},
        required={"procedure", "sun_below"},
    )
    sun_below = _limit(
        "sun", cfg["sun_below"], kind=kind, key="sun_below", source=source
    )
    before_dawn = _duration(
        cfg.get("before_dawn", "1h"), kind=kind, key="before_dawn", source=source
    )
    conditions = cfg.get("conditions") or []
    if not isinstance(conditions, list):
        raise ConfigError(f"{kind}: conditions: expected a list", source=source)
    parsed = tuple(parse_condition(c, f"{source}: {kind}") for c in conditions)
    for condition in parsed:
        # the conditions run on the safety loop, which must not wait for an
        # answer of the operator
        if condition.kind == "ask_operator":
            raise ConfigError(f"{kind}: conditions: no ask_operator", source=source)
    return Open(
        procedure=as_str(cfg["procedure"], kind=kind, key="procedure", source=source),
        sun_below=sun_below,
        before_dawn=before_dawn,
        conditions=parsed,
    )


def read_section(doc: object, source: str) -> Rules | None:
    """The ``safety:`` section of a loaded checklist document, or None when
    it has none."""
    if not isinstance(doc, dict) or SECTION not in doc:
        return None
    return parse_section(doc[SECTION], source)
