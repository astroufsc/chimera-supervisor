# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Execution context handed to conditions and actions.

The context is the only channel through which the checklist reaches the
outside world (instrument proxies, flag board, notifier).  Tests provide a
context built from fakes; the ``Supervisor`` controller builds one from live
chimera proxies.
"""

import contextlib
import datetime
import logging
import os
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from chimera_supervisor.core.commands import CommandLock
from chimera_supervisor.core.exceptions import RoleUnavailableError
from chimera_supervisor.core.flags import InstrumentOperationFlag
from chimera_supervisor.core.snapshot import Snapshot
from chimera_supervisor.core.sun import SiteSun


class FlagBoard(Protocol):
    """Instrument operation flags and named locks (see persistence.state)."""

    def instruments(self) -> Sequence[str]: ...

    def get_flag(self, instrument: str) -> InstrumentOperationFlag: ...

    def set_flag(self, instrument: str, flag: InstrumentOperationFlag) -> None: ...

    def lock(self, instrument: str, key: str) -> None: ...

    def unlock(self, instrument: str, key: str) -> list[str] | None: ...

    def has_key(self, instrument: str, key: str) -> bool: ...

    def active_keys(self, instrument: str) -> list[str]: ...

    def can_open(self, instrument: str | None = None) -> bool: ...


class Notifier(Protocol):
    """Operator notification channel (Telegram in production)."""

    def broadcast(self, message: str) -> None: ...

    def broadcast_photo(self, url: str, message: str = "") -> None: ...

    def ask(self, question: str, timeout: datetime.timedelta) -> str:
        """Ask the operator a yes/no question; return the answer (or "no" on
        timeout / when nobody is listening)."""
        ...


def _all_pids() -> list[int]:
    """The ids of every process: from /proc where there is one (Linux, also
    without ps), else from ps."""
    if os.path.isdir("/proc"):
        return [int(name) for name in os.listdir("/proc") if name.isdigit()]
    ps = subprocess.run(["ps", "-A", "-o", "pid="], capture_output=True, timeout=10)
    return [int(pid) for pid in ps.stdout.split()]


def kill_session(sid: int) -> None:
    """Kill the process group ``sid``, then the processes of its session that
    left the group."""
    with contextlib.suppress(OSError):
        os.killpg(sid, signal.SIGKILL)
    try:
        pids = _all_pids()
    except (OSError, subprocess.SubprocessError):
        return  # no list of processes: only the group is killed
    for pid in pids:
        with contextlib.suppress(OSError):
            if os.getsid(pid) == sid:
                os.kill(pid, signal.SIGKILL)


class ScriptGroups:
    """The process groups of the ``run_script`` runs that have not ended, so
    that the supervisor can kill them when it stops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._groups: set[int] = set()
        self.stopped = False  # kill() ran: the supervisor stops

    def add(self, pgid: int) -> None:
        with self._lock:
            self._groups.add(pgid)
        if self.stopped:
            kill_session(pgid)

    def discard(self, pgid: int) -> None:
        with self._lock:
            self._groups.discard(pgid)

    def kill(self) -> None:
        """Kill every run that has not ended, and each run added later."""
        self.stopped = True
        with self._lock:
            groups = list(self._groups)
        for pgid in groups:
            kill_session(pgid)


@dataclass
class Context:
    """Everything a condition or action may need at evaluation time.

    Instrument attributes are lists because the supervisor supports several
    instances per role (e.g. multiple weather stations); an empty list means
    the role is not configured.
    """

    site: Any = None
    telescopes: list[Any] = field(default_factory=list)
    domes: list[Any] = field(default_factory=list)
    cameras: list[Any] = field(default_factory=list)
    weather_stations: list[Any] = field(default_factory=list)
    schedulers: list[Any] = field(default_factory=list)
    robobs: list[Any] = field(default_factory=list)

    flags: FlagBoard | None = None
    notifier: Notifier | None = None
    #: held by the dome, telescope and stop_all actions while they command
    #: the instruments; the controller gives both engines the same lock
    commands: CommandLock = field(default_factory=CommandLock)

    #: diagnostic log; the controller passes its own logger so action output
    #: lands in supervisor.log (never the operator notifier / Telegram).
    log: logging.Logger = field(
        default_factory=lambda: logging.getLogger("chimera_supervisor.checklist")
    )

    #: the roles of the snapshot (see core.snapshot.ROLES), by the same
    #: names as the lists above, through their own proxies with the short
    #: read timeout; the commands go through the lists above
    readers: dict[str, list[Any]] = field(default_factory=dict)
    #: seconds that a snapshot waits for its reads
    read_timeout: float = 10.0
    #: the instruments as read at the start of the current cycle; None
    #: before the first cycle and when the snapshot could not be taken
    snapshot: Snapshot | None = None

    #: the sun at the site, computed in the supervisor from the site's
    #: coordinates; None until the controller has read them
    sun: SiteSun | None = None
    #: True when the site runs a simulated clock: "now" is then the site's
    #: ut(), asked over the bus. Otherwise "now" is the host clock.
    simulated_clock: bool = False

    #: measurements older than this are considered stale
    max_weather_age: datetime.timedelta = datetime.timedelta(minutes=10)
    #: the quantities (core.weather.QUANTITIES) that the weather conditions
    #: take from each station, by its index; a station not here gives all
    weather_quantities: dict[int, frozenset[str]] = field(default_factory=dict)

    #: directory where run_script keeps the whole output of each run in a
    #: file of its own; None keeps only the excerpts in the log and messages
    script_output_dir: str | None = None

    #: the process groups of the run_script runs that have not ended
    scripts: ScriptGroups = field(default_factory=ScriptGroups)

    #: resolve an arbitrary chimera location ("/FanClass/name") to a proxy
    resolve: Callable[[str], Any] = lambda location: None

    #: queue another checklist item's responses by name (used by future
    #: call_action response; also exposed to the CLI/bot)
    run_action: Callable[[str], bool] = lambda name: False

    def require(self, role: str) -> Any:
        """First proxy of ``role``, or raise ``RoleUnavailableError``.

        An unconfigured or unresolved role used to surface as a bare
        ``IndexError`` on ``ctx.domes[0]``, which the engine turned into a
        plain failed condition — fail-OPEN for close-down items (a
        ``dome, slit: open`` guard reads False with no dome proxy, so the
        dome is never told to close).  Naming the failure lets the engine
        log and broadcast it instead of burying it.
        """
        instances = getattr(self, role, None) or []
        if not instances:
            raise RoleUnavailableError(
                f"no instrument resolved for role {role!r}: it is either "
                "unconfigured or its proxy did not resolve at startup"
            )
        return instances[0]

    def utcnow(self) -> datetime.datetime:
        """Naive-UTC 'now': the site's clock when it is simulated, else the
        host clock."""
        if self.simulated_clock:
            return naive_utc(self.site.ut())
        return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def naive_utc(value: datetime.datetime) -> datetime.datetime:
    """Normalize a datetime to naive UTC (site methods may return aware)."""
    if value.tzinfo is not None:
        value = value.astimezone(datetime.UTC).replace(tzinfo=None)
    return value
