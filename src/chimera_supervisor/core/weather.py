# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The weather values of a cycle, taken from the stations in the snapshot.

The weather conditions use only the fresh values.  A station is fresh when
its time stamp is younger than ``ctx.max_weather_age`` and at most
:data:`FUTURE_TOLERANCE` ahead of the cycle time.  A value counts only when
its read worked and it is inside the valid range of its quantity
(:data:`RANGES`).  Each station gives the quantities that
``ctx.weather_quantities`` lists for it, or every quantity when it is not
listed.
"""

import datetime
import logging
from typing import Any

from chimera_supervisor.core.context import Context
from chimera_supervisor.core.snapshot import Readings

#: the quantities that a station can give, by their key in the snapshot
QUANTITIES = (
    "humidity",
    "temperature",
    "dew_point",
    "wind_speed",
    "transparency",
    "rain",
)

#: the valid range of each number, both ends included: humidity and
#: transparency in percent, temperatures in Celsius, wind speed in m/s
RANGES = {
    "humidity": (0.0, 100.0),
    "temperature": (-60.0, 60.0),
    "dew_point": (-80.0, 60.0),
    "wind_speed": (0.0, 75.0),
    "transparency": (0.0, 100.0),
}

#: how far ahead of the cycle time a station time stamp may be
FUTURE_TOLERANCE = datetime.timedelta(minutes=2)


def gives(ctx: Context, index: int, quantity: str) -> bool:
    """Whether station ``index`` gives ``quantity``.  ``dew_gap`` needs
    both the temperature and the dew point of the station."""
    listed = ctx.weather_quantities.get(index)
    if listed is None:
        return True
    if quantity == "dew_gap":
        return {"temperature", "dew_point"} <= listed
    return quantity in listed


def station_problem(
    station: Readings, now: datetime.datetime, max_age: datetime.timedelta
) -> str | None:
    """Why the values of ``station`` are not fresh at ``now``, or None.
    The text stays the same while the problem lasts."""
    stamp = station["measured_at"]
    if stamp.unknown:
        return f"no time stamp ({stamp.error})"
    if stamp.value - now > FUTURE_TOLERANCE:
        return "time stamp in the future"
    if now - stamp.value >= max_age:
        return "stale"
    return None


def _out_of_range(quantity: str, value: float) -> str | None:
    low, high = RANGES[quantity]
    if low <= value <= high:
        return None
    return f"outside {low:g} to {high:g}"


def _value(station: Readings, quantity: str) -> tuple[Any, str | None]:
    """A value of a fresh station, as ``(value, None)``, or ``(None,
    reason)`` when it does not count."""
    if quantity == "dew_gap":
        temperature, error = _value(station, "temperature")
        if error is None:
            dew_point, error = _value(station, "dew_point")
        if error is not None:
            return None, error
        return temperature - dew_point, None
    reading = station[quantity]
    if reading.unknown:
        return None, f"{quantity} unknown ({reading.error})"
    if quantity in RANGES:
        problem = _out_of_range(quantity, reading.value)
        if problem is not None:
            return None, f"{quantity} {problem}"
    return reading.value, None


def fresh_values(
    ctx: Context, quantity: str, station: int | None = None
) -> tuple[list[tuple[int, Any]], list[str]]:
    """The fresh values of ``quantity`` as ``(station index, value)``, and
    the reason of each station that has none.  ``station`` limits the
    search to that station."""
    snapshot = ctx.snapshot
    if snapshot is None:
        return [], ["no snapshot of the instruments in this cycle"]
    stations = snapshot.weather_stations
    if station is not None and not 0 <= station < len(stations):
        return [], [f"no weather station {station}"]
    found, reasons = [], []
    for index in range(len(stations)) if station is None else (station,):
        if gives(ctx, index, quantity):
            problem = station_problem(
                stations[index], snapshot.time, ctx.max_weather_age
            )
            if problem is None:
                value, problem = _value(stations[index], quantity)
        else:
            problem = f"does not give {quantity}"
        if problem is None:
            found.append((index, value))
        else:
            reasons.append(f"station {index}: {problem}")
    return found, reasons or ["no weather station"]


class StationLog:
    """Logs each station, or value of a station, that the weather
    conditions set aside: when the problem starts or changes, and once when
    it ends, not on every cycle.  A failed read is not logged again here,
    because the snapshot logs it."""

    def __init__(self, log: logging.Logger):
        self.log = log
        self._problems: dict[str, str] = {}

    def update(self, ctx: Context) -> None:
        snapshot = ctx.snapshot
        if snapshot is None:
            return
        #: name -> (problem, what to log, or None when the snapshot logs it)
        problems: dict[str, tuple[str, str | None]] = {}
        for index, station in enumerate(snapshot.weather_stations):
            name = f"weather station {index}"
            stamp = station["measured_at"]
            problem = station_problem(station, snapshot.time, ctx.max_weather_age)
            if problem is not None:
                problems[name] = (
                    problem,
                    None
                    if stamp.unknown
                    else f"{name} is not used: {problem} (measured at "
                    f"{stamp.value}, cycle time {snapshot.time})",
                )
                continue
            for quantity in RANGES:
                reading = station[quantity]
                if reading.unknown or not gives(ctx, index, quantity):
                    continue
                problem = _out_of_range(quantity, reading.value)
                if problem is not None:
                    problems[f"{name} {quantity}"] = (
                        problem,
                        f"{name} {quantity} is not used: {reading.value:g} is {problem}",
                    )
        for name, (problem, text) in problems.items():
            if text is not None and self._problems.get(name) != problem:
                self.log.warning("weather: %s", text)
        for name in sorted(self._problems.keys() - problems.keys()):
            self.log.info("weather: %s is used again", name)
        self._problems = {name: problem for name, (problem, _) in problems.items()}
