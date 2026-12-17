# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Operation flags and statuses used by the supervisor."""

import enum


class InstrumentOperationFlag(enum.Enum):
    """Operational state of a supervised instrument (or the site itself)."""

    UNSET = "unset"  # no information yet
    READY = "ready"  # may open / operate normally
    OPERATING = "operating"  # currently in use
    CLOSE = "close"  # must stay closed / not be operated
    LOCK = "lock"  # locked with one or more named keys
    ERROR = "error"  # in error; condition unknown

    @classmethod
    def parse(cls, value: "str | InstrumentOperationFlag") -> "InstrumentOperationFlag":
        """Accept a flag instance or a flag name ("ready", case-insensitive).
        A number is not a flag."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                pass
        names = ", ".join(flag.value for flag in cls)
        raise ValueError(f"unknown instrument flag {value!r}: write one of {names}")

    def __str__(self) -> str:
        return self.value


class ResponseStatus(enum.Enum):
    OK = "ok"
    ERROR = "error"
    ABORTED = "aborted"


class EngineState(enum.Enum):
    OFF = "off"
    IDLE = "idle"
    RUNNING = "running"
    SHUTDOWN = "shutdown"
