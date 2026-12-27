# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""One reading of the instruments per cycle.

At the start of each cycle the engine reads every configured role once into
a :class:`Snapshot`.  Each value is a :class:`Reading`: the value, the time
it was read, and the error when the read failed or did not answer in time
(then the value is unknown).

The reads go through the reader proxies of the context (``ctx.readers``),
which have the short ``read_timeout``, never through the proxies that send
commands.  Each instrument is read on its own thread, its values one after
the other in the order of :data:`READS`, so a slow instrument delays only
its own values and gets one request at a time.  A snapshot waits at most
``read_timeout`` for all of them; a value not read by then is unknown.  An
instrument whose read from an earlier snapshot is still running is not
asked again, and all its values are unknown.

To read a new value, add a line to :data:`READS`: the key, and a function
that takes the reader proxy and returns the value.  A read that raises
gives an unknown value, so the function also checks the answer.
"""

import datetime
import enum
import logging
import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from chimera_supervisor.core.exceptions import RoleUnavailableError


@dataclass(frozen=True)
class Reading:
    """One value read from one instrument."""

    #: what the instrument answered (None when unknown)
    value: Any
    #: why the value is unknown: the read raised or did not answer in time
    error: str | None
    #: when the read ended, on the clock of the snapshot (naive UTC)
    read_at: datetime.datetime

    @property
    def unknown(self) -> bool:
        return self.error is not None


#: the readings of one instrument, by key (see READS)
Readings = Mapping[str, Reading]


@dataclass(frozen=True)
class Snapshot:
    """The instruments as read at the start of one cycle.

    Each role holds one :data:`Readings` per configured instrument, in the
    order of the controller configuration.  A role that is not configured,
    or whose proxies did not resolve, is empty.
    """

    #: the cycle time (naive UTC on the site clock)
    time: datetime.datetime
    #: seconds the reads took
    duration: float = 0.0
    telescopes: tuple[Readings, ...] = ()
    domes: tuple[Readings, ...] = ()
    weather_stations: tuple[Readings, ...] = ()
    schedulers: tuple[Readings, ...] = ()
    robobs: tuple[Readings, ...] = ()

    def require(self, role: str) -> Readings:
        """The readings of the first instrument of ``role``, or raise
        ``RoleUnavailableError`` when the role has none."""
        instances = getattr(self, role)
        if not instances:
            raise RoleUnavailableError(
                f"no instrument resolved for role {role!r}: it is either "
                "unconfigured or its proxy did not resolve at startup"
            )
        return instances[0]


def _bool(value: Any) -> bool:
    if value is None:
        raise ValueError("no value")
    return bool(value)


def _number(value: Any) -> float:
    number = float(value)
    # NaN is how a chimera station says that it does not measure a quantity
    if math.isnan(number):
        raise ValueError("not a number (NaN)")
    return number


def _text(value: Any) -> str:
    # an enum crosses the bus as its value; a local object keeps its type
    return str(value.value if isinstance(value, enum.Enum) else value)


def _stamp(value: Any) -> datetime.datetime:
    """A station time stamp (a datetime or an ISO text) as naive UTC."""
    if value is None:
        raise ValueError("no time stamp")
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.fromisoformat(str(value))
    if value.tzinfo is not None:
        value = value.astimezone(datetime.UTC).replace(tzinfo=None)
    return value


def _sensors(values: Any) -> dict[str, float]:
    return {str(info[0]): float(info[1]) for info in values}


#: role -> key -> how to read it from the reader proxy.  The roles are the
#: role attributes of the context.
READS: dict[str, dict[str, Callable[[Any], Any]]] = {
    "domes": {
        "slit_open": lambda dome: _bool(dome.is_slit_open()),
        "flap_open": lambda dome: _bool(dome.is_flap_open()),
        "az": lambda dome: _number(dome.get_az()),
    },
    "telescopes": {
        "parked": lambda tel: _bool(tel.is_parked()),
        "tracking": lambda tel: _bool(tel.is_tracking()),
        "slewing": lambda tel: _bool(tel.is_slewing()),
        "cover_open": lambda tel: _bool(tel.is_cover_open()),
        "az": lambda tel: _number(tel.get_az()),
        "alt": lambda tel: _number(tel.get_alt()),
        "sensors": lambda tel: _sensors(tel.get_sensors()),
    },
    "weather_stations": {
        "measured_at": lambda ws: _stamp(ws.get_last_measurement_time()),
        "humidity": lambda ws: _number(ws.humidity()),
        "temperature": lambda ws: _number(ws.temperature()),
        "dew_point": lambda ws: _number(ws.dew_point()),
        "wind_speed": lambda ws: _number(ws.wind_speed()),
        "transparency": lambda ws: _number(ws.sky_transparency()),
        "rain": lambda ws: _bool(ws.is_raining()),
    },
    "schedulers": {"state": lambda scheduler: _text(scheduler.state())},
    "robobs": {
        "running": lambda robobs: _bool(robobs.is_running()),
        "state": lambda robobs: _text(robobs.state()),
    },
}

#: the roles that a snapshot reads
ROLES = tuple(READS)


def _error_text(error: BaseException) -> str:
    # a proxy raises a plain Exception whose text names the remote error and
    # then gives its traceback: keep the first line before the traceback
    text = str(error).split(" (traceback=", 1)[0].strip()
    text = text.splitlines()[0] if text else ""
    if type(error) is Exception and text:
        return text
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


class _Instrument:
    """The reads of one instrument in one snapshot.  The reads run on their
    own thread; ``close`` ends them at the deadline."""

    def __init__(self, reads: dict[str, Callable[[Any], Any]]):
        self.reads = reads
        self.readings: dict[str, Reading] = {}
        self._lock = threading.Lock()
        self._closed = False

    def run(self, proxy: Any, clock: Callable[[], datetime.datetime]) -> None:
        for key, read in self.reads.items():
            with self._lock:
                if self._closed:
                    return
            try:
                value, error = read(proxy), None
            except Exception as e:
                value, error = None, _error_text(e)
            with self._lock:
                if self._closed:
                    return
                self.readings[key] = Reading(value, error, clock())

    def close(self, error: str, now: datetime.datetime) -> dict[str, Reading]:
        """Stop the reads; a value not read yet is unknown with ``error``."""
        with self._lock:
            self._closed = True
            return {
                key: self.readings.get(key) or Reading(None, error, now)
                for key in self.reads
            }


class SnapshotReader:
    """Takes snapshots, and keeps between them the reads that are still
    running and the last error of each reading."""

    def __init__(self, log: logging.Logger):
        self.log = log
        self._threads: dict[tuple[str, int], threading.Thread] = {}
        self._errors: dict[str, str] = {}

    def read(
        self,
        readers: Mapping[str, Sequence[Any]],
        now: datetime.datetime,
        timeout: float,
    ) -> Snapshot:
        """Read every instrument in ``readers`` (role -> reader proxies) in
        parallel, waiting at most ``timeout`` seconds.  ``now`` is the time
        of the snapshot."""
        start = time.monotonic()

        def clock() -> datetime.datetime:
            return now + datetime.timedelta(seconds=time.monotonic() - start)

        instruments: list[tuple[str, _Instrument]] = []
        threads: dict[tuple[str, int], threading.Thread] = {}
        started = []
        for role, reads in READS.items():
            for index, proxy in enumerate(readers.get(role, ())):
                instrument = _Instrument(reads)
                instruments.append((role, instrument))
                previous = self._threads.get((role, index))
                if previous is not None and previous.is_alive():
                    # still waiting for its last answer: do not ask again
                    threads[role, index] = previous
                    continue
                thread = threading.Thread(
                    target=instrument.run,
                    args=(proxy, clock),
                    name=f"snapshot-{role}-{index}",
                    daemon=True,
                )
                thread.start()
                threads[role, index] = thread
                started.append(thread)
        for thread in started:
            thread.join(max(0.0, start + timeout - time.monotonic()))
        self._threads = {key: t for key, t in threads.items() if t.is_alive()}

        no_answer = f"no answer within {timeout:g} s"
        roles: dict[str, list[Readings]] = {role: [] for role in READS}
        for role, instrument in instruments:
            roles[role].append(instrument.close(no_answer, clock()))
        snapshot = Snapshot(
            time=now,
            duration=time.monotonic() - start,
            **{role: tuple(readings) for role, readings in roles.items()},
        )
        self._log(snapshot)
        return snapshot

    def _log(self, snapshot: Snapshot) -> None:
        """Log the time the reads took, and each failed read when its error
        starts or changes and once when it reads again, not on every cycle."""
        readings = {
            f"{role}[{index}].{key}": reading
            for role in ROLES
            for index, instrument in enumerate(getattr(snapshot, role))
            for key, reading in instrument.items()
        }
        errors = {
            name: reading.error
            for name, reading in readings.items()
            if reading.error is not None
        }
        self.log.debug(
            "snapshot: %d value(s) read in %.2f s, %d unknown",
            len(readings),
            snapshot.duration,
            len(errors),
        )
        for name, error in errors.items():
            if self._errors.get(name) != error:
                self.log.warning("snapshot: %s is unknown: %s", name, error)
        for name in sorted((self._errors.keys() - errors.keys()) & readings.keys()):
            self.log.info("snapshot: %s reads again", name)
        self._errors = errors
