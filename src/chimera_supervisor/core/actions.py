# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Checklist action (response) catalog.

Actions are executed when all conditions of an item pass.  Like conditions
they are dataclasses parsed from mappings::

    - action: dome
      do: open_slit

``execute(ctx)`` performs the action through the context, broadcasting
operator-relevant progress via the notifier, and raises
:class:`~chimera_supervisor.core.exceptions.ActionError` on failure so the
engine can apply the item's ``on_error`` policy.
"""

import abc
import contextlib
import datetime
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import IO, Any, ClassVar

from chimera_supervisor.core.context import Context, kill_session
from chimera_supervisor.core.durations import format_duration, parse_duration
from chimera_supervisor.core.exceptions import (
    ActionError,
    CheckAbortedError,
    ConfigError,
)
from chimera_supervisor.core.flags import ROLE_FLAGS, STATE_CONDITIONS
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag
from chimera_supervisor.core.parsing import (
    as_bool,
    as_choice,
    as_float,
    as_str,
    check_keys,
)

_REGISTRY: dict[str, type["Action"]] = {}


def action_kinds() -> list[str]:
    return sorted(_REGISTRY)


def parse_action(cfg: object, source: str) -> "Action":
    """Build an action from one entry of a ``responses:`` list."""
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"response entry must be a mapping, got {cfg!r}", source=source
        )
    if "action" not in cfg:
        raise ConfigError(
            f"response entry missing 'action:' key: {cfg!r}", source=source
        )
    kind = str(cfg["action"]).strip().lower()
    try:
        cls = _REGISTRY[kind]
    except KeyError:
        raise ConfigError(
            f"unknown action {kind!r}; available: {action_kinds()}", source=source
        ) from None
    return cls._from_config(cfg, source)


class Action(abc.ABC):
    kind: ClassVar[str]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if kind:
            _REGISTRY[kind] = cls

    @classmethod
    @abc.abstractmethod
    def _from_config(cls, cfg: dict, source: str) -> "Action": ...

    @abc.abstractmethod
    def to_config(self) -> dict: ...

    @abc.abstractmethod
    def execute(self, ctx: Context) -> None: ...


def _broadcast(ctx: Context, message: str) -> None:
    if ctx.notifier is not None:
        ctx.notifier.broadcast(message)


#: the dome and telescope commands that make the observatory safe: they go
#: before the other waiting commands (core.commands.CommandLock)
_URGENT = frozenset(
    {"close_slit", "close_flap", "close_cover", "park", "stop_tracking"}
)


def _each(label: str, instruments: list, command: Callable[[Any], None]) -> None:
    """Run ``command`` on each of ``instruments``, also after one of them
    fails, so that one instrument that raises does not leave the next one
    as it was.  Then raise one ActionError that names each failure, as
    ``<label> <n>`` counted from 1."""
    failures = []
    for number, instrument in enumerate(instruments, start=1):
        try:
            command(instrument)
        except Exception as e:
            failures.append(f"{label} {number}: {e}")
    if failures:
        raise ActionError("; ".join(failures))


def _not_implemented(error: Exception) -> bool:
    """Whether ``error`` is a NotImplementedError of the instrument.  A
    proxy raises the error of a remote call as an Exception whose text
    starts with the name of the error's class."""
    return isinstance(error, NotImplementedError) or str(error).startswith(
        "NotImplementedError"
    )


@contextlib.contextmanager
def _command(ctx: Context, do: str):
    """Hold the command lock of ``ctx`` for the dome or telescope command
    ``do``."""
    with ctx.commands.hold(urgent=do in _URGENT) as alone:
        if not alone:
            ctx.log.warning(
                "%s: the command before it has not ended after %g s; it goes anyway",
                do,
                ctx.commands.timeout,
            )
        yield


# --------------------------------------------------------------------------
# dome
# --------------------------------------------------------------------------


def _guarded_open(ctx: Context, instrument: str, is_done, do_open, what: str) -> None:
    """Open something only while neither it nor the site holds a lock key
    (legacy openFunc semantics)."""
    if not ctx.flags.can_open(instrument):
        _broadcast(ctx, f"Cannot {what} due to supervisor constraints.")
        raise ActionError(f"cannot {what}: supervisor constraints")
    if not is_done():
        do_open()


def _guarded_close(ctx: Context, is_open, do_close, what: str, announce: str) -> None:
    """Close something whatever the flags say (legacy closeFunc semantics:
    closing must always be attempted).

    The close is skipped only when ``is_open()`` answers that it is already
    closed. A failed read leaves the state unknown, so the close is sent.
    ``announce`` is broadcast only when the close is sent, so a close that
    finds the slit closed sends nothing and says nothing."""
    try:
        needs_close = is_open()
    except Exception as e:
        ctx.log.warning("could not read state before %s, closing anyway: %s", what, e)
        needs_close = True
    if not needs_close:
        ctx.log.info("%s: it reads closed, so no command is sent", what)
        return
    _broadcast(ctx, announce)
    try:
        do_close()
    except Exception as e:
        _broadcast(ctx, f"Could not {what}! ({e})")
        raise ActionError(f"could not {what}: {e}") from e


@dataclass(frozen=True)
class DomeAction(Action):
    """``do:`` open_slit | close_slit | open_flap | close_flap | track |
    stand | slew (with ``azimuth:`` degrees or ``oppose_sun``)."""

    kind: ClassVar[str] = "dome"

    do: str
    azimuth: float | str | None = None

    _DOS: ClassVar[set[str]] = {
        "open_slit",
        "close_slit",
        "open_flap",
        "close_flap",
        "track",
        "stand",
        "slew",
    }

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "DomeAction":
        check_keys(
            cfg,
            kind="action: dome",
            source=source,
            allowed={"action", "do", "azimuth"},
            required={"do"},
        )
        do = as_choice(
            cfg["do"], cls._DOS, kind="action: dome", key="do", source=source
        )
        azimuth: float | str | None = None
        if do == "slew":
            if "azimuth" not in cfg:
                raise ConfigError(
                    "action: dome: do: slew requires 'azimuth:'", source=source
                )
            raw = cfg["azimuth"]
            if (
                isinstance(raw, str)
                and raw.strip().lower().replace("-", "_") == "oppose_sun"
            ):
                azimuth = "oppose_sun"
            else:
                azimuth = as_float(
                    raw, kind="action: dome", key="azimuth", source=source
                )
        elif "azimuth" in cfg:
            raise ConfigError(
                "action: dome: 'azimuth:' only valid with do: slew", source=source
            )
        return cls(do=do, azimuth=azimuth)

    def to_config(self) -> dict:
        out: dict = {"action": self.kind, "do": self.do}
        if self.azimuth is not None:
            out["azimuth"] = self.azimuth
        return out

    def execute(self, ctx: Context) -> None:
        with _command(ctx, self.do):
            _each("dome", ctx.domes, lambda dome: self._command_dome(ctx, dome))

    def _command_dome(self, ctx: Context, dome: Any) -> None:
        if self.do == "open_slit":
            _broadcast(ctx, "Opening dome slit...")
            _guarded_open(
                ctx, "dome", dome.is_slit_open, dome.open_slit, "open dome slit"
            )
        elif self.do == "close_slit":
            _guarded_close(
                ctx,
                dome.is_slit_open,
                dome.close_slit,
                "close dome slit",
                "Closing dome slit...",
            )
        elif self.do == "open_flap":
            _broadcast(ctx, "Opening dome flap...")
            _guarded_open(
                ctx, "dome", dome.is_flap_open, dome.open_flap, "open dome flap"
            )
        elif self.do == "close_flap":
            # the dome may keep operating with the flap closed: no flag changes
            if dome.is_flap_open():
                _broadcast(ctx, "Closing dome flap...")
                dome.close_flap()
        elif self.do == "track":
            _broadcast(ctx, "Activating dome tracking.")
            dome.track()
        elif self.do == "stand":
            _broadcast(ctx, "Deactivating dome tracking.")
            dome.stand()
        elif self.do == "slew":
            azimuth = self.azimuth
            if azimuth == "oppose_sun":
                # sun_azimuth() returns a float, which crosses the bus;
                # sunpos() returns a Position, which does not
                azimuth = (ctx.site.sun_azimuth() + 180.0) % 360.0
            azimuth = float(azimuth)
            dome.stand()
            _broadcast(ctx, f"Moving dome to azimuth {azimuth:.1f}...")
            dome.slew_to_az(azimuth)


# --------------------------------------------------------------------------
# telescope
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TelescopeAction(Action):
    """``do:`` unpark | park | open_cover | close_cover | stop_tracking |
    slew (with ``alt:``/``az:`` or ``ra:``/``dec:``)."""

    kind: ClassVar[str] = "telescope"

    do: str
    alt: float | None = None
    az: float | None = None
    ra: str | None = None
    dec: str | None = None

    _DOS: ClassVar[set[str]] = {
        "unpark",
        "park",
        "open_cover",
        "close_cover",
        "stop_tracking",
        "slew",
    }

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "TelescopeAction":
        check_keys(
            cfg,
            kind="action: telescope",
            source=source,
            allowed={"action", "do", "alt", "az", "ra", "dec"},
            required={"do"},
        )
        do = as_choice(
            cfg["do"], cls._DOS, kind="action: telescope", key="do", source=source
        )
        alt = az = ra = dec = None
        if do == "slew":
            if {"alt", "az"} <= set(cfg):
                alt = as_float(
                    cfg["alt"], kind="action: telescope", key="alt", source=source
                )
                az = as_float(
                    cfg["az"], kind="action: telescope", key="az", source=source
                )
            elif {"ra", "dec"} <= set(cfg):
                ra = as_str(
                    cfg["ra"], kind="action: telescope", key="ra", source=source
                )
                dec = as_str(
                    cfg["dec"], kind="action: telescope", key="dec", source=source
                )
            else:
                raise ConfigError(
                    "action: telescope: do: slew requires alt:/az: or ra:/dec:",
                    source=source,
                )
        elif set(cfg) & {"alt", "az", "ra", "dec"}:
            raise ConfigError(
                "action: telescope: coordinates only valid with do: slew", source=source
            )
        return cls(do=do, alt=alt, az=az, ra=ra, dec=dec)

    def to_config(self) -> dict:
        out: dict = {"action": self.kind, "do": self.do}
        for key in ("alt", "az", "ra", "dec"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        return out

    def execute(self, ctx: Context) -> None:
        with _command(ctx, self.do):
            _each(
                "telescope",
                ctx.telescopes,
                lambda tel: self._command_telescope(ctx, tel),
            )

    def _command_telescope(self, ctx: Context, tel: Any) -> None:
        if self.do == "unpark":
            try:
                _broadcast(ctx, "Unparking telescope...")
                tel.unpark()
            except Exception as e:
                _broadcast(ctx, str(e))
                raise ActionError(f"could not unpark telescope: {e}") from e
        elif self.do == "park":
            try:
                _broadcast(ctx, "Parking telescope...")
                tel.park()
            except Exception as e:
                _broadcast(ctx, str(e))
                raise ActionError(f"could not park telescope: {e}") from e
        elif self.do == "open_cover":
            if not ctx.flags.can_open("telescope"):
                _broadcast(
                    ctx,
                    "Cannot open telescope cover due to supervisor constraints.",
                )
                raise ActionError("cannot open telescope cover: supervisor constraints")
            _broadcast(ctx, "Opening telescope cover.")
            tel.open_cover()
        elif self.do == "close_cover":
            _broadcast(ctx, "Closing telescope cover...")
            tel.close_cover()
        elif self.do == "stop_tracking":
            # a telescope that does not track, or that cannot tell or stop
            # it, has no tracking to stop
            try:
                if not tel.is_tracking():
                    return
                _broadcast(ctx, "Stopping telescope tracking.")
                tel.stop_tracking()
            except Exception as e:
                if not _not_implemented(e):
                    raise
        elif self.do == "slew":
            if self.alt is not None:
                _broadcast(ctx, f"Slewing telescope to alt/az {self.alt}/{self.az}.")
                tel.slew_to_alt_az(self.alt, self.az)
            else:
                _broadcast(ctx, f"Slewing telescope to ra/dec {self.ra}/{self.dec}.")
                tel.slew_to_ra_dec(self.ra, self.dec)


# --------------------------------------------------------------------------
# fans and lamps (any chimera Switch at an explicit location)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FanAction(Action):
    """Switch a fan on/off by chimera location, optionally setting speed."""

    kind: ClassVar[str] = "fan"

    do: str  # "switch_on" | "switch_off"
    fan: str
    speed: float | None = None

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "FanAction":
        check_keys(
            cfg,
            kind="action: fan",
            source=source,
            allowed={"action", "do", "fan", "speed"},
            required={"do", "fan"},
        )
        do = as_choice(
            cfg["do"],
            {"switch_on", "switch_off"},
            kind="action: fan",
            key="do",
            source=source,
        )
        speed = None
        if "speed" in cfg:
            if do == "switch_off":
                raise ConfigError(
                    "action: fan: 'speed:' only valid with switch_on", source=source
                )
            speed = as_float(
                cfg["speed"], kind="action: fan", key="speed", source=source
            )
        return cls(
            do=do,
            fan=as_str(cfg["fan"], kind="action: fan", key="fan", source=source),
            speed=speed,
        )

    def to_config(self) -> dict:
        out: dict = {"action": self.kind, "do": self.do, "fan": self.fan}
        if self.speed is not None:
            out["speed"] = self.speed
        return out

    def execute(self, ctx: Context) -> None:
        try:
            fan = ctx.resolve(self.fan)
            if self.do == "switch_on":
                if fan.is_switched_on():
                    _broadcast(ctx, f"Fan {self.fan} is already running.")
                elif fan.switch_on():
                    _broadcast(ctx, f"Fan {self.fan} started.")
                else:
                    _broadcast(ctx, f"Could not start fan {self.fan}.")
                if self.speed is not None:
                    try:
                        _broadcast(
                            ctx, f"Setting fan {self.fan} speed to {self.speed:g}."
                        )
                        fan.set_rotation(self.speed)
                    except Exception:
                        _broadcast(
                            ctx,
                            f"Could not set fan {self.fan} speed to {self.speed:g}.",
                        )
            else:
                if not fan.is_switched_on():
                    _broadcast(ctx, f"Fan {self.fan} is already off.")
                elif fan.switch_off():
                    _broadcast(ctx, f"Fan {self.fan} stopped.")
                else:
                    _broadcast(ctx, f"Could not stop fan {self.fan}.")
        except ActionError:
            raise
        except Exception as e:
            _broadcast(ctx, f"Could not operate fan {self.fan}: {e!r}")
            raise ActionError(f"could not operate fan {self.fan}: {e}") from e


@dataclass(frozen=True)
class LampAction(Action):
    """Switch a lamp on/off by chimera location."""

    kind: ClassVar[str] = "lamp"

    do: str  # "switch_on" | "switch_off"
    lamp: str

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "LampAction":
        check_keys(
            cfg,
            kind="action: lamp",
            source=source,
            allowed={"action", "do", "lamp"},
            required={"do", "lamp"},
        )
        do = as_choice(
            cfg["do"],
            {"switch_on", "switch_off"},
            kind="action: lamp",
            key="do",
            source=source,
        )
        return cls(
            do=do,
            lamp=as_str(cfg["lamp"], kind="action: lamp", key="lamp", source=source),
        )

    def to_config(self) -> dict:
        return {"action": self.kind, "do": self.do, "lamp": self.lamp}

    def execute(self, ctx: Context) -> None:
        try:
            lamp = ctx.resolve(self.lamp)
            if self.do == "switch_on":
                if lamp.is_switched_on():
                    _broadcast(ctx, f"Lamp {self.lamp} is already on.")
                elif lamp.switch_on():
                    _broadcast(ctx, f"Lamp {self.lamp} switched on.")
                else:
                    _broadcast(ctx, f"Could not switch lamp {self.lamp} on.")
            else:
                if not lamp.is_switched_on():
                    _broadcast(ctx, f"Lamp {self.lamp} is already off.")
                elif lamp.switch_off():
                    _broadcast(ctx, f"Lamp {self.lamp} switched off.")
                else:
                    _broadcast(ctx, f"Could not switch lamp {self.lamp} off.")
        except Exception as e:
            _broadcast(ctx, f"Could not operate lamp {self.lamp}: {e!r}")
            raise ActionError(f"could not operate lamp {self.lamp}: {e}") from e


# --------------------------------------------------------------------------
# flags, locks
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SetFlagAction(Action):
    """Set an instrument operation flag by name (``flag: ready``).  A role
    flag (``ROLE_FLAGS``) cannot be set: it holds only lock keys."""

    kind: ClassVar[str] = "set_flag"

    instrument: str
    flag: Flag

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "SetFlagAction":
        check_keys(
            cfg,
            kind="action: set_flag",
            source=source,
            allowed={"action", "instrument", "flag"},
            required={"instrument", "flag"},
        )
        try:
            flag = Flag.parse(cfg["flag"])
        except ValueError as e:
            raise ConfigError(f"action: set_flag: {e}", source=source) from None
        instrument = as_str(
            cfg["instrument"], kind="action: set_flag", key="instrument", source=source
        )
        if instrument in ROLE_FLAGS:
            use = "action: lock and action: unlock for a lock key"
            if instrument in STATE_CONDITIONS:
                use += f", and {STATE_CONDITIONS[instrument]} for its state"
            raise ConfigError(
                f"action: set_flag: the {instrument} flag holds only lock keys "
                f"and cannot be set; use {use}",
                source=source,
            )
        return cls(instrument=instrument, flag=flag)

    def to_config(self) -> dict:
        return {
            "action": self.kind,
            "instrument": self.instrument,
            "flag": self.flag.value,
        }

    def execute(self, ctx: Context) -> None:
        try:
            ctx.flags.set_flag(self.instrument, self.flag)
        except Exception as e:
            raise ActionError(
                f"could not set {self.instrument} flag to {self.flag}: {e}"
            ) from e


@dataclass(frozen=True)
class LockAction(Action):
    kind: ClassVar[str] = "lock"

    instrument: str
    key: str

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "LockAction":
        check_keys(
            cfg,
            kind="action: lock",
            source=source,
            allowed={"action", "instrument", "key"},
            required={"instrument", "key"},
        )
        return cls(
            instrument=as_str(
                cfg["instrument"], kind="action: lock", key="instrument", source=source
            ),
            key=as_str(cfg["key"], kind="action: lock", key="key", source=source),
        )

    def to_config(self) -> dict:
        return {"action": self.kind, "instrument": self.instrument, "key": self.key}

    def execute(self, ctx: Context) -> None:
        _broadcast(ctx, f"Locking {self.instrument} with key {self.key!r}.")
        try:
            ctx.flags.lock(self.instrument, self.key)
        except Exception as e:
            _broadcast(ctx, str(e))
            raise ActionError(f"could not lock {self.instrument}: {e}") from e


@dataclass(frozen=True)
class UnlockAction(Action):
    kind: ClassVar[str] = "unlock"

    instrument: str
    key: str

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "UnlockAction":
        check_keys(
            cfg,
            kind="action: unlock",
            source=source,
            allowed={"action", "instrument", "key"},
            required={"instrument", "key"},
        )
        return cls(
            instrument=as_str(
                cfg["instrument"],
                kind="action: unlock",
                key="instrument",
                source=source,
            ),
            key=as_str(cfg["key"], kind="action: unlock", key="key", source=source),
        )

    def to_config(self) -> dict:
        return {"action": self.kind, "instrument": self.instrument, "key": self.key}

    def execute(self, ctx: Context) -> None:
        try:
            remaining = ctx.flags.unlock(self.instrument, self.key)
        except Exception as e:
            _broadcast(ctx, str(e))
            raise ActionError(f"could not unlock {self.instrument}: {e}") from e
        if remaining is None:
            return
        if remaining:
            _broadcast(
                ctx,
                f"{self.instrument}: released key {self.key!r}, "
                f"still locked with key(s) {remaining}",
            )
        else:
            _broadcast(ctx, f"{self.instrument} unlocked with key {self.key!r}.")


# --------------------------------------------------------------------------
# operator interaction
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NotifyAction(Action):
    kind: ClassVar[str] = "notify"

    message: str

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "NotifyAction":
        check_keys(
            cfg,
            kind="action: notify",
            source=source,
            allowed={"action", "message"},
            required={"message"},
        )
        return cls(
            message=as_str(
                cfg["message"], kind="action: notify", key="message", source=source
            )
        )

    def to_config(self) -> dict:
        return {"action": self.kind, "message": self.message}

    def execute(self, ctx: Context) -> None:
        _broadcast(ctx, self.message)


@dataclass(frozen=True)
class SendPhotoAction(Action):
    """Broadcast a photo fetched from a URL or local path."""

    kind: ClassVar[str] = "send_photo"

    url: str
    message: str = ""

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "SendPhotoAction":
        check_keys(
            cfg,
            kind="action: send_photo",
            source=source,
            allowed={"action", "url", "message"},
            required={"url"},
        )
        return cls(
            url=as_str(cfg["url"], kind="action: send_photo", key="url", source=source),
            message=str(cfg.get("message", "")),
        )

    def to_config(self) -> dict:
        out: dict = {"action": self.kind, "url": self.url}
        if self.message:
            out["message"] = self.message
        return out

    def execute(self, ctx: Context) -> None:
        if ctx.notifier is None:
            return
        ctx.notifier.broadcast_photo(self.url, self.message)


@dataclass(frozen=True)
class AskOperatorAction(Action):
    """Ask the operator a question and broadcast the answer (informational)."""

    kind: ClassVar[str] = "ask_operator"

    question: str
    timeout: datetime.timedelta = datetime.timedelta(seconds=60)

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "AskOperatorAction":
        check_keys(
            cfg,
            kind="action: ask_operator",
            source=source,
            allowed={"action", "question", "timeout"},
            required={"question"},
        )
        timeout = datetime.timedelta(seconds=60)
        if "timeout" in cfg:
            try:
                timeout = parse_duration(cfg["timeout"], default_unit="s")
            except ValueError as e:
                raise ConfigError(
                    f"action: ask_operator: timeout: {e}", source=source
                ) from None
        return cls(
            question=as_str(
                cfg["question"],
                kind="action: ask_operator",
                key="question",
                source=source,
            ),
            timeout=timeout,
        )

    def to_config(self) -> dict:
        return {
            "action": self.kind,
            "question": self.question,
            "timeout": format_duration(self.timeout),
        }

    def execute(self, ctx: Context) -> None:
        answer = ctx.notifier.ask(self.question, self.timeout)
        _broadcast(ctx, f"Operator answered: {answer}")


# --------------------------------------------------------------------------
# scripts
# --------------------------------------------------------------------------


#: the name of a run_script output file: UTC start time, then the script
_OUTPUT_NAME = re.compile(r"\d{8}T\d{6}Z-.*\.log")


def _prune_outputs(directory: str, before: datetime.datetime, max_bytes: int) -> None:
    """Delete the run_script output files of runs started before ``before``,
    then the oldest of the others until they hold at most ``max_bytes``.

    The start time is the first 16 characters of the name, so the names sort
    from the oldest to the newest.
    """
    cutoff = f"{before:%Y%m%dT%H%M%SZ}"
    kept = []
    for entry in sorted(os.scandir(directory), key=lambda entry: entry.name):
        if not _OUTPUT_NAME.fullmatch(entry.name):
            continue
        with contextlib.suppress(OSError):
            if entry.name[:16] < cutoff:
                os.remove(entry.path)
            else:
                kept.append((entry.path, entry.stat().st_size))
    total = sum(size for _, size in kept)
    for path, size in kept:
        if total <= max_bytes:
            break
        with contextlib.suppress(OSError):
            os.remove(path)
            total -= size


def _create_output(path: str) -> IO[bytes]:
    """Create the file for the output of one run (it must not exist yet).
    Only the owner can read it, because a script can print a secret."""
    return open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))


class _OutputCopy(threading.Thread):
    """Copy the output of a script from its pipe to a file, and keep the end
    of it in memory for the message and the log line.

    The file is ``<stem>.log`` (``<stem>-1.log`` and so on when the name is
    taken).  It is created at the first byte, so a run with no output leaves
    no file.  Past ``limit`` bytes, one line says that the output was cut and
    the rest is not written.  When the file cannot be created or written, the
    copy gives it up and logs why.  In all cases the thread reads the pipe to
    its end: the script never blocks on a full pipe and never sees an error
    of the file.
    """

    #: how much the thread reads from the pipe at a time
    _CHUNK: ClassVar[int] = 65536

    def __init__(
        self,
        pipe: IO[bytes],
        stem: str | None,
        limit: int,
        tail_bytes: int,
        script: str,
        log: logging.Logger,
    ):
        super().__init__(name=f"run_script output:{script[:40]}", daemon=True)
        self._pipe = pipe
        self._stem = stem
        self._limit = limit
        self._tail_bytes = tail_bytes
        self._script = script
        self._log = log
        self._lock = threading.Lock()
        self._tail = bytearray()
        self._file: IO[bytes] | None = None
        self._path: str | None = None
        self._written = 0
        self._at_line_start = True
        self._done = stem is None  # nothing more goes to the file

    @property
    def path(self) -> str | None:
        """The file with the whole output (cut at the limit), or None when
        there was no output or the file could not be created or written."""
        return self._path

    def tail(self) -> str:
        """The end of the output read so far."""
        with self._lock:
            return bytes(self._tail).decode(errors="replace")

    def run(self) -> None:
        try:
            while chunk := os.read(self._pipe.fileno(), self._CHUNK):
                with self._lock:
                    self._tail += chunk
                    del self._tail[: -self._tail_bytes]
                if not self._done:
                    self._write(chunk)
        finally:
            self._pipe.close()
            self._close()

    def _write(self, chunk: bytes) -> None:
        try:
            if self._file is None:
                self._file = self._create()
            room = self._limit - self._written
            head = chunk[:room]
            self._file.write(head)
            self._written += len(head)
            if head:
                self._at_line_start = head.endswith(b"\n")
            if len(chunk) > room:
                note = f"[run_script: output cut after {self._limit} bytes]\n"
                if not self._at_line_start:
                    note = "\n" + note
                self._file.write(note.encode())
                self._done = True
            self._file.flush()
        except OSError as e:
            self._log.warning(
                "run_script: cannot keep the output of %s in %s: %s",
                self._script,
                self._path or f"{self._stem}.log",
                e,
            )
            self._path = None
            self._done = True
            self._close()

    def _create(self) -> IO[bytes]:
        n = 0
        while True:
            path = f"{self._stem}-{n}.log" if n else f"{self._stem}.log"
            try:
                file = _create_output(path)
            except FileExistsError:
                n += 1
                continue
            self._path = path
            return file

    def _close(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None


@dataclass(frozen=True)
class RunScriptAction(Action):
    """Run a shell command; a non-zero exit is reported with the script's output.

    That makes a script usable as an ad-hoc health check - the check lives in
    shell (so it can be site-specific) and only the pass/fail convention is in
    the supervisor.  Pair with ``quiet: true`` for a check that runs every
    cycle, so the operator only hears about it when it fails.
    """

    kind: ClassVar[str] = "run_script"

    _DEFAULT_TIMEOUT: ClassVar[datetime.timedelta] = datetime.timedelta(minutes=10)
    #: cap the output pasted into a notification (Telegram truncates ~4k)
    _MAX_OUTPUT: ClassVar[int] = 1200
    #: a log line can hold more than a notification; still bound pathological output
    _MAX_LOG_OUTPUT: ClassVar[int] = 4000
    #: how long the file with a run's whole output is kept
    _KEEP_OUTPUT: ClassVar[datetime.timedelta] = datetime.timedelta(days=14)
    #: the largest file kept for one run; the rest of the output is dropped
    _MAX_OUTPUT_FILE: ClassVar[int] = 10 * 1024 * 1024
    #: the largest size of the output directory; the oldest files go first
    _MAX_OUTPUT_DIR: ClassVar[int] = 200 * 1024 * 1024
    #: after a kill, how long to wait for a process outside the session that
    #: still holds the output pipe
    _AFTER_KILL: ClassVar[float] = 1.0

    path: str
    timeout: datetime.timedelta = _DEFAULT_TIMEOUT
    background: bool = False
    quiet: bool = False

    #: mutable per-instance bookkeeping for background runs (this is a frozen
    #: dataclass, so the state lives inside a field instead of on self);
    #: excluded from equality and repr so the config round-trip is unaffected
    _state: dict = field(
        default_factory=lambda: {"lock": threading.Lock(), "thread": None},
        compare=False,
        repr=False,
    )

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "RunScriptAction":
        check_keys(
            cfg,
            kind="action: run_script",
            source=source,
            allowed={"action", "path", "timeout", "background", "quiet"},
            required={"path"},
        )
        timeout = cls._DEFAULT_TIMEOUT
        if "timeout" in cfg:
            # bare numbers are seconds, like the operator ask timeouts
            timeout = parse_duration(cfg["timeout"], default_unit="s")
            if timeout <= datetime.timedelta(0):
                raise ConfigError(
                    f"action: run_script: timeout must be positive, got {cfg['timeout']!r}",
                    source=source,
                )
        background = False
        if "background" in cfg:
            background = as_bool(
                cfg["background"],
                kind="action: run_script",
                key="background",
                source=source,
            )
        quiet = False
        if "quiet" in cfg:
            quiet = as_bool(
                cfg["quiet"], kind="action: run_script", key="quiet", source=source
            )
        return cls(
            path=as_str(
                cfg["path"], kind="action: run_script", key="path", source=source
            ),
            timeout=timeout,
            background=background,
            quiet=quiet,
        )

    def to_config(self) -> dict:
        cfg: dict[str, Any] = {"action": self.kind, "path": self.path}
        if self.timeout != self._DEFAULT_TIMEOUT:
            cfg["timeout"] = format_duration(self.timeout)
        if self.background:
            cfg["background"] = True
        if self.quiet:
            cfg["quiet"] = True
        return cfg

    def _output_stem(self, ctx: Context) -> str | None:
        """The path without ``.log`` of the file for the whole output of a
        run that starts now, or None when it is not kept.

        The file is in ``ctx.script_output_dir``, named by the UTC start time
        and the script.  Old files are deleted there first: those older than
        ``_KEEP_OUTPUT``, then the oldest until a whole new output fits in
        ``_MAX_OUTPUT_DIR``.  When the directory cannot be used, the output is
        not kept and the script runs anyway.
        """
        directory = ctx.script_output_dir
        if not directory:
            return None
        now = datetime.datetime.now(datetime.UTC)
        # the first word that is not a VAR=value assignment
        words = [word for word in self.path.split() if "=" not in word]
        name = os.path.basename(words[0]) if words else "script"
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:40]
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            _prune_outputs(
                directory,
                now - self._KEEP_OUTPUT,
                self._MAX_OUTPUT_DIR - self._MAX_OUTPUT_FILE,
            )
        except OSError as e:
            ctx.log.warning(
                "run_script: cannot keep the output of %s in %s: %s",
                self.path,
                directory,
                e,
            )
            return None
        return os.path.join(directory, f"{now:%Y%m%dT%H%M%SZ}-{name}")

    def _run_script(self, ctx: Context) -> tuple[int | None, str, str | None]:
        """Run the command in its own process group so a timeout can kill
        the whole tree, not just the shell.  Its stdout and stderr go together
        into a pipe, and a thread copies the pipe to a file (see
        :class:`_OutputCopy`).

        The run ends when the pipe is closed and the shell has exited, so a
        child that the script leaves in the background with the output open
        is part of the run.  The timeout covers the whole run: when it
        expires, its whole session is killed.  ``ctx.scripts`` holds the
        group while the run lasts, so the supervisor can kill it when it
        stops; the run then raises ``CheckAbortedError``.

        Returns the exit status (None when the timeout killed it), the end of
        the output, and the path of the file with the whole output (None when
        it is not kept, or the output was empty).
        """
        stem = self._output_stem(ctx)
        deadline = time.monotonic() + self.timeout.total_seconds()
        proc = subprocess.Popen(
            self.path,
            shell=True,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        ctx.scripts.add(proc.pid)
        try:
            copy = _OutputCopy(
                proc.stdout,
                stem,
                limit=self._MAX_OUTPUT_FILE,
                # enough bytes for _MAX_LOG_OUTPUT characters of any encoding
                tail_bytes=4 * self._MAX_LOG_OUTPUT,
                script=self.path,
                log=ctx.log,
            )
            copy.start()
            copy.join(max(0.0, deadline - time.monotonic()))
            status = None
            if not copy.is_alive():
                with contextlib.suppress(subprocess.TimeoutExpired):
                    status = proc.wait(max(0.0, deadline - time.monotonic()))
            if status is None:
                kill_session(proc.pid)
                proc.wait()  # reap the child
                copy.join(self._AFTER_KILL)
        finally:
            ctx.scripts.discard(proc.pid)
        if ctx.scripts.stopped:
            raise CheckAbortedError(f"the supervisor stopped during {self.path}")
        output = copy.tail()
        if copy.is_alive():
            output += "\n[run_script: a process outside the session holds the output]"
        return status, output, copy.path

    @staticmethod
    def _tail(text: str, limit: int) -> str:
        text = text.strip()
        if len(text) > limit:
            return "[...]" + text[-limit:]
        return text

    def _failure_message(
        self, status: int | None, output: str, saved: str | None, what: str = "Script"
    ) -> str:
        """Report the exit status (or the timeout) and the file with the whole
        output, quoting the tail of the output - for a check script that is
        the line explaining what is wrong."""
        if status is None:
            message = (
                f"{what} {self.path} killed after "
                f"{format_duration(self.timeout)} timeout."
            )
        else:
            message = f"{what} {self.path} exited with status {status}."
        if saved:
            message += f" Whole output: {saved}"
        text = self._tail(output, self._MAX_OUTPUT)
        return f"{message}\n{text}" if text else message

    def _log_output(
        self, ctx: Context, status: int | None, output: str, saved: str | None
    ) -> None:
        """Record the script's output in supervisor.log (never the notifier),
        so a ``quiet`` periodic check still leaves a verifiable trail - e.g. a
        health check can print its measurement and it is kept for later."""
        text = self._tail(output, self._MAX_LOG_OUTPUT)
        if not text:
            return
        level = logging.INFO if status == 0 else logging.WARNING
        outcome = "timed out" if status is None else f"exited {status}"
        whole = f" (whole output: {saved})" if saved else ""
        ctx.log.log(
            level, "run_script %s %s; output%s:\n%s", self.path, outcome, whole, text
        )

    def _run_and_report(self, ctx: Context) -> None:
        """Background worker: never raises, only broadcasts the outcome."""
        try:
            status, output, saved = self._run_script(ctx)
        except Exception as e:
            _broadcast(ctx, f"Background script {self.path} failed: {e}")
            return
        self._log_output(ctx, status, output, saved)
        if status != 0:
            _broadcast(
                ctx,
                self._failure_message(status, output, saved, what="Background script"),
            )

    def execute(self, ctx: Context) -> None:
        executable = self.path.split()[0] if self.path.split() else self.path
        # self.path is a COMMAND LINE handed to a shell, not a filename: a
        # PATH lookup (`systemctl is-active chimera`), a leading assignment
        # (`PGPASSWORD=x psql ...`) or a builtin (`cd /srv && ./check.sh`)
        # are all legitimate and none of them exist on disk. Only refuse
        # when the first token looks like a path AND is missing.
        looks_like_path = os.sep in executable or executable.startswith(".")
        # the shell will expand ~ and $VARs; the existence check must too,
        # or `$HOME/x.sh` is refused even though it would have run fine
        expanded = os.path.expanduser(os.path.expandvars(executable))
        if looks_like_path and not os.path.exists(expanded):
            _broadcast(ctx, f"Could not find script {self.path} to run.")
            raise ActionError(f"script not found: {self.path}")
        if not looks_like_path and shutil.which(executable) is None:
            ctx.log.debug(
                "run_script: %r is not on PATH; letting the shell report it",
                executable,
            )
        if self.background:
            with self._state["lock"]:
                previous = self._state["thread"]
                if previous is not None and previous.is_alive():
                    # `background: true` on a `run: always` item started a new
                    # detached process EVERY cycle with no cap - one per freq
                    # tick, forever, whether or not the last one had finished.
                    ctx.log.warning(
                        "run_script: previous background run of %r still "
                        "going; skipping this one",
                        self.path,
                    )
                    return
                thread = threading.Thread(
                    target=self._run_and_report,
                    args=(ctx,),
                    name=f"run_script:{executable}",
                    daemon=True,
                )
                self._state["thread"] = thread
            if not self.quiet:
                _broadcast(ctx, f"Running {self.path} in the background...")
            thread.start()
            return
        if not self.quiet:
            _broadcast(ctx, f"Running {self.path}...")
        status, output, saved = self._run_script(ctx)
        self._log_output(ctx, status, output, saved)
        if status is None:
            _broadcast(ctx, self._failure_message(status, output, saved))
            raise ActionError(
                f"script {self.path} timed out after {format_duration(self.timeout)}"
            )
        if status != 0:
            _broadcast(ctx, self._failure_message(status, output, saved))
            raise ActionError(f"script {self.path} exited with status {status}")


# --------------------------------------------------------------------------
# scheduler / robobs / camera
# --------------------------------------------------------------------------

#: the scheduler states after a stop.  The scheduler stops on a thread of
#: its own: stop() moves it to STOP, then STOPPING, and to OFF after the
#: running program ends.  START, IDLE and BUSY mean that it still runs.
_SCHEDULER_STOPPED = frozenset({"OFF", "STOP", "STOPPING", "SHUTDOWN"})


def _stop_scheduler(scheduler: Any) -> None:
    """Stop ``scheduler``, then read its state, and raise if it still runs.
    A state that cannot be read raises too."""
    scheduler.stop()
    state = scheduler.state()
    # an enum crosses the bus as its value; a local object keeps its type
    state = str(getattr(state, "value", state)).upper()
    if state not in _SCHEDULER_STOPPED:
        raise ActionError(f"still {state} after the stop")


@dataclass(frozen=True)
class SchedulerAction(Action):
    """``do:`` start | stop.  A stop reads the state of each scheduler after
    it, and fails for a scheduler that still runs."""

    kind: ClassVar[str] = "scheduler"

    do: str  # "start" | "stop"

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "SchedulerAction":
        check_keys(
            cfg,
            kind="action: scheduler",
            source=source,
            allowed={"action", "do"},
            required={"do"},
        )
        do = as_choice(
            cfg["do"],
            {"start", "stop"},
            kind="action: scheduler",
            key="do",
            source=source,
        )
        return cls(do=do)

    def to_config(self) -> dict:
        return {"action": self.kind, "do": self.do}

    def execute(self, ctx: Context) -> None:
        if self.do == "start":
            _broadcast(ctx, "Starting scheduler.")
            _each("scheduler", ctx.schedulers, lambda sched: sched.start())
        else:
            _broadcast(ctx, "Stopping scheduler.")
            _each("scheduler", ctx.schedulers, _stop_scheduler)


@dataclass(frozen=True)
class RobObsAction(Action):
    kind: ClassVar[str] = "robobs"

    do: str  # "start" | "stop" | "wake"

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "RobObsAction":
        check_keys(
            cfg,
            kind="action: robobs",
            source=source,
            allowed={"action", "do"},
            required={"do"},
        )
        do = as_choice(
            cfg["do"],
            {"start", "stop", "wake"},
            kind="action: robobs",
            key="do",
            source=source,
        )
        return cls(do=do)

    def to_config(self) -> dict:
        return {"action": self.kind, "do": self.do}

    def execute(self, ctx: Context) -> None:
        controllers = [robobs for robobs in ctx.robobs if robobs is not None]
        if not controllers:
            raise ActionError("no robobs controller configured")
        if self.do == "start":
            # Never start the night while the dome or the site is locked: a
            # manual run of an item executes its responses without the
            # checklist's conditions, and the locks are somebody's explicit
            # "do not open", which starting the robot must respect from
            # every path.
            locked = [name for name in ("dome", "site") if ctx.flags.active_keys(name)]
            if locked:
                _broadcast(
                    ctx,
                    f"NOT starting robobs: {', '.join(locked)} locked "
                    f"(release the lock first).",
                )
                return
            _broadcast(ctx, "Starting robobs and waking it up.")
            _each("robobs", controllers, _start_robobs)
        elif self.do == "stop":
            _broadcast(ctx, "Stopping robobs.")
            _each("robobs", controllers, _stop_robobs)
        else:
            _each("robobs", controllers, _wake_robobs)


def _start_robobs(robobs: Any) -> None:
    try:
        robobs.start()
        robobs.wake()
    except Exception as e:
        raise ActionError(f"could not start robobs: {e}") from e


def _stop_robobs(robobs: Any) -> None:
    try:
        robobs.stop()
    except Exception as e:
        raise ActionError(f"could not stop robobs: {e}") from e


def _wake_robobs(robobs: Any) -> None:
    try:
        robobs.wake()
    except Exception as e:
        raise ActionError(f"could not wake robobs: {e}") from e


@dataclass(frozen=True)
class CameraAction(Action):
    """``do: abort_exposure``: abort the exposure of each camera.  The
    core's ``abort_exposure()`` returns False at once when the camera does
    not expose, and otherwise returns after the exposure ended."""

    kind: ClassVar[str] = "camera"

    do: str

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "CameraAction":
        check_keys(
            cfg,
            kind="action: camera",
            source=source,
            allowed={"action", "do"},
            required={"do"},
        )
        do = as_choice(
            cfg["do"],
            {"abort_exposure"},
            kind="action: camera",
            key="do",
            source=source,
        )
        return cls(do=do)

    def to_config(self) -> dict:
        return {"action": self.kind, "do": self.do}

    def execute(self, ctx: Context) -> None:
        def abort(camera: Any) -> None:
            if camera.abort_exposure():
                _broadcast(ctx, "Camera exposure aborted.")

        _each("camera", ctx.cameras, abort)


# --------------------------------------------------------------------------
# response groups
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcedureAction(Action):
    """``item:`` the name of a group: a checklist item without conditions.
    The loader puts the group's responses in place of this call
    (core.checklist.call_groups), so an item runs them as its own, and this
    action never runs itself."""

    kind: ClassVar[str] = "procedure"

    item: str
    #: the group's responses, set by the loader
    responses: tuple[Action, ...] = field(default=(), compare=False, repr=False)

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "ProcedureAction":
        check_keys(
            cfg,
            kind="action: procedure",
            source=source,
            allowed={"action", "item"},
            required={"item"},
        )
        return cls(
            item=as_str(
                cfg["item"], kind="action: procedure", key="item", source=source
            )
        )

    def to_config(self) -> dict:
        return {"action": self.kind, "item": self.item}

    def execute(self, ctx: Context) -> None:
        raise ActionError(
            f"the call of group {self.item!r} runs only as the responses that "
            "the loader copies in its place"
        )


@dataclass(frozen=True)
class ConfigureSchedulerAction(Action):
    """Replace the chimera scheduler queue with the programs described in a
    YAML file (same format as ``chimera-sched --new -f file.yaml``)."""

    kind: ClassVar[str] = "configure_scheduler"

    file: str

    @classmethod
    def _from_config(cls, cfg: dict, source: str) -> "ConfigureSchedulerAction":
        check_keys(
            cfg,
            kind="action: configure_scheduler",
            source=source,
            allowed={"action", "file"},
            required={"file"},
        )
        return cls(
            file=as_str(
                cfg["file"],
                kind="action: configure_scheduler",
                key="file",
                source=source,
            )
        )

    def to_config(self) -> dict:
        return {"action": self.kind, "file": self.file}

    def execute(self, ctx: Context) -> None:
        try:
            count = _load_scheduler_programs(self.file, ctx.log)
        except Exception as e:
            _broadcast(ctx, f"Could not configure scheduler from {self.file}: {e!r}")
            raise ActionError(
                f"could not configure scheduler from {self.file}: {e}"
            ) from e
        _broadcast(
            ctx,
            f"Scheduler configured with {count} program(s) from {self.file}. "
            "Restart it to run with the new queue.",
        )


def _load_scheduler_programs(filename: str, log: logging.Logger | None = None) -> int:
    """Clear chimera's scheduler queue and load programs from a YAML file.

    Mirrors chimera's own ``chimera-sched`` YAML loader (``cli/sched.py``) so
    files written for that tool work unchanged here. An action key that the
    action does not have is logged, where ``chimera-sched`` drops it silently.
    """
    log = log or logging.getLogger(__name__)
    import yaml
    from chimera.controllers.scheduler.model import (
        AutoFlat,
        AutoFocus,
        Autoguide,
        Expose,
        Point,
        PointVerify,
        Program,
        Session,
    )
    from chimera.util.coord import Coord
    from chimera.util.position import Position

    # mirrors chimera's own `action_dict` (cli/sched.py) - keep in step with it
    action_types = {
        "autofocus": AutoFocus,
        "autoflat": AutoFlat,
        "autoguide": Autoguide,
        "pointverify": PointVerify,
        "point": Point,
        "expose": Expose,
    }

    path = os.path.expanduser(filename)
    with open(path) as stream:
        prgconfig = yaml.safe_load(stream)

    def _offset(value: object) -> "Coord":
        try:
            return Coord.from_as(int(value))
        except ValueError:
            return Coord.from_dms(value)

    programs = []
    for prg in prgconfig["programs"]:
        program = Program()
        for key, value in prg.items():
            if key != "actions" and hasattr(program, key):
                setattr(program, key, value)

        for actconfig in prg["actions"]:
            act = action_types[actconfig["action"]]()
            if actconfig["action"] == "point":
                if {"ra", "dec"} <= set(actconfig):
                    epoch = actconfig.get("epoch", "J2000")
                    act.target_ra_dec = Position.from_ra_dec(
                        actconfig["ra"], actconfig["dec"], epoch
                    )
                elif {"alt", "az"} <= set(actconfig):
                    act.target_alt_az = Position.from_alt_az(
                        actconfig["alt"], actconfig["az"]
                    )
                elif "name" in actconfig:
                    act.target_name = actconfig["name"]
                elif not ({"offset", "dome_az", "dome_tracking"} & set(actconfig)):
                    raise ValueError(f"point action with nothing to do: {actconfig}")
                if "offset" in actconfig:
                    offset = actconfig["offset"]
                    if "north" in offset:
                        act.offset_ns = _offset(offset["north"])
                    elif "south" in offset:
                        act.offset_ns = Coord.from_as(-_offset(offset["south"]).arcsec)
                    if "west" in offset:
                        act.offset_ew = _offset(offset["west"])
                    elif "east" in offset:
                        act.offset_ew = Coord.from_as(-_offset(offset["east"]).arcsec)
                if "pa" in actconfig:
                    act.pa = actconfig["pa"]
                # dome constraints, mainly for dome flats
                if "dome_az" in actconfig:
                    act.dome_az = Coord.from_dms(actconfig["dome_az"])
                if "dome_tracking" in actconfig:
                    tracking = actconfig["dome_tracking"]
                    act.dome_tracking = None if tracking == "None" else tracking
            else:
                for key, value in actconfig.items():
                    if key == "action":
                        continue
                    if hasattr(act, key):
                        setattr(act, key, value)
                    else:
                        log.warning(
                            "%s: %s action has no %r; ignored",
                            filename,
                            actconfig["action"],
                            key,
                        )
            program.actions.append(act)
        programs.append(program)

    # Parse FIRST, write second: the queue used to be deleted and committed
    # before any program was parsed, so a bad action left chimera with an
    # EMPTY queue mid-night while the action reported failure.
    session = Session()
    try:
        for old in session.query(Program).all():
            session.delete(old)
        session.add_all(programs)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return len(programs)
