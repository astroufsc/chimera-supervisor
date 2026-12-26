# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Runtime-state persistence.

Checklist *definitions* live in YAML; this module persists only what must
survive a restart:

- instrument operation flags and their named lock keys,
- per-item last status / timestamps (for run-on-change detection).

It also holds the per-condition reference timestamps of ``for: <duration>``
thresholds, which the engine clears each time it loads the checklist.

Plain stdlib ``sqlite3`` — see docs/DESIGN.md for why SQLAlchemy was dropped
here.  All methods are thread-safe (single connection guarded by a lock,
WAL journal).  A flag method that reads and then writes holds the lock for
all its statements and runs them in one transaction.
"""

import contextlib
import datetime
import pathlib
import sqlite3
import threading

from chimera_supervisor.core.exceptions import StatusUpdateError
from chimera_supervisor.core.flags import ROLE_FLAGS
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag

_SCHEMA = """
CREATE TABLE IF NOT EXISTS instrument_flags (
    instrument  TEXT PRIMARY KEY,
    flag        TEXT NOT NULL,
    last_update TEXT,
    last_change TEXT
);
CREATE TABLE IF NOT EXISTS lock_keys (
    instrument TEXT NOT NULL,
    key        TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    updated    TEXT,
    PRIMARY KEY (instrument, key)
);
CREATE TABLE IF NOT EXISTS item_state (
    name        TEXT PRIMARY KEY,
    last_status INTEGER,
    last_update TEXT,
    last_change TEXT
);
CREATE TABLE IF NOT EXISTS condition_state (
    item    TEXT NOT NULL,
    idx     INTEGER NOT NULL,
    since   TEXT,
    PRIMARY KEY (item, idx)
);
"""


def _iso(moment: datetime.datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(sep=" ")


def _from_iso(text: str | None) -> datetime.datetime | None:
    return None if text is None else datetime.datetime.fromisoformat(text)


def _utcnow() -> datetime.datetime:
    """HOST wall-clock UTC — deliberately not the site clock.

    The store mixes two clocks on purpose.  ``update_item`` records the
    ``now`` the engine passes in, which is ``ctx.utcnow()`` (site time, so a
    simulated site's checklist timings are self-consistent).  Flag and lock
    timestamps use this one instead: they are an audit trail of when a real
    person or a real event touched the board, and must stay meaningful when
    the site clock is simulated or offset.  The two are therefore NOT
    comparable under a simulated site; in production they agree to within
    NTP error.
    """
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


class StateStore:
    """Flag board + engine state, persisted in one small SQLite file."""

    def __init__(self, path: str | pathlib.Path = ":memory:"):
        if path != ":memory:":
            pathlib.Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # FlagBoard
    # ------------------------------------------------------------------

    def instruments(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT instrument FROM instrument_flags ORDER BY rowid"
            ).fetchall()
        return [row[0] for row in rows]

    def register_instrument(self, instrument: str) -> None:
        """Make sure an instrument exists on the board (flag UNSET)."""
        now = _iso(_utcnow())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO instrument_flags (instrument, flag, last_update, last_change)"
                " VALUES (?, ?, ?, ?)",
                (instrument, Flag.UNSET.value, now, now),
            )

    def get_flag(self, instrument: str) -> Flag:
        """Current flag of ``instrument``; UNSET when it is not on the board.

        A read never REGISTERS: it used to, so a typo in a checklist
        (``instrument: dmoe``) silently created a ghost instrument that then
        showed up in ``/info`` and — because the no-argument ``can_open()``
        requires every registered instrument to be READY/OPERATING —
        disabled every open with nothing pointing at the cause.
        ``register_instrument`` is the only writer.

        A role flag (``ROLE_FLAGS``) holds only lock keys: it is LOCK while
        a key is held and READY otherwise, whatever value is stored.
        """
        with self._lock:
            return self._read_flag(instrument)

    @contextlib.contextmanager
    def _transaction(self):
        """Hold the lock and one sqlite transaction around a whole method.

        The engine, the operator commands and the controller's bus methods
        write flags from different threads.  A method that decides from what it read must not let
        another writer run between that read and its own write, and its
        writes commit together or roll back together.
        """
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    # The _read_* and _write_flag helpers run inside a caller's lock.

    def _read_flag(self, instrument: str) -> Flag:
        if instrument in ROLE_FLAGS:
            return Flag.LOCK if self._read_keys(instrument) else Flag.READY
        row = self._conn.execute(
            "SELECT flag FROM instrument_flags WHERE instrument = ?", (instrument,)
        ).fetchone()
        if row is None:
            return Flag.UNSET
        return Flag.parse(row[0])

    def _read_keys(self, instrument: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT key FROM lock_keys WHERE instrument = ? AND active = 1 ORDER BY key",
            (instrument,),
        ).fetchall()
        return [row[0] for row in rows]

    def _write_flag(self, instrument: str, flag: Flag) -> None:
        now = _iso(_utcnow())
        self._conn.execute(
            "INSERT INTO instrument_flags (instrument, flag, last_update, last_change)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(instrument) DO UPDATE SET"
            "   last_change = CASE WHEN flag != excluded.flag THEN excluded.last_update"
            "                      ELSE last_change END,"
            "   flag = excluded.flag,"
            "   last_update = excluded.last_update",
            (instrument, flag.value, now, now),
        )

    def set_flag(self, instrument: str, flag: Flag) -> None:
        """Change a flag.  Locked instruments refuse plain flag changes —
        use unlock() with the right key.  A role flag cannot be set: it
        holds only lock keys."""
        if instrument in ROLE_FLAGS:
            raise StatusUpdateError(
                f"the {instrument} flag holds only lock keys; lock or unlock it"
            )
        with self._transaction():
            if self._read_flag(instrument) == Flag.LOCK and flag != Flag.LOCK:
                raise StatusUpdateError(
                    f"{instrument} is locked (keys: {self._read_keys(instrument)}); "
                    "unlock it before changing its flag"
                )
            self._write_flag(instrument, flag)

    def lock(self, instrument: str, key: str) -> None:
        """Lock an instrument with a named key (adds the key if already
        locked with others)."""
        if not key:
            raise StatusUpdateError(f"cannot lock {instrument} with an empty key")
        now = _iso(_utcnow())
        with self._transaction():
            self._conn.execute(
                "INSERT INTO lock_keys (instrument, key, active, updated) VALUES (?, ?, 1, ?)"
                " ON CONFLICT(instrument, key) DO UPDATE SET active = 1, updated = excluded.updated",
                (instrument, key, now),
            )
            self._write_flag(instrument, Flag.LOCK)

    def unlock(self, instrument: str, key: str) -> list[str] | None:
        """Release one key.

        Returns None when the instrument was not locked or did not hold
        that key (a no-op, so periodic unlock items don't produce noise).
        Otherwise the key is released and the result lists the keys that
        still hold the lock.  An empty list means that the instrument is
        fully unlocked: its flag goes to CLOSE (the legacy behavior), and a
        role flag reads READY.
        """
        now = _iso(_utcnow())
        with self._transaction():
            if self._read_flag(instrument) != Flag.LOCK:
                return None
            if key not in self._read_keys(instrument):
                return None
            self._conn.execute(
                "UPDATE lock_keys SET active = 0, updated = ? WHERE instrument = ? AND key = ?",
                (now, instrument, key),
            )
            remaining = self._read_keys(instrument)
            if not remaining:
                self._write_flag(instrument, Flag.CLOSE)
        return remaining

    def active_keys(self, instrument: str) -> list[str]:
        with self._lock:
            return self._read_keys(instrument)

    def has_key(self, instrument: str, key: str) -> bool:
        return self.get_flag(instrument) == Flag.LOCK and key in self.active_keys(
            instrument
        )

    def can_open(self, instrument: str | None = None) -> bool:
        """No instrument given: every registered instrument must be READY or
        OPERATING.  Instrument given: it and the site must be, so a role
        flag and the site must hold no lock key."""
        operational = (Flag.READY, Flag.OPERATING)
        if instrument is None:
            return all(
                self.get_flag(name) in operational for name in self.instruments()
            )
        return (
            self.get_flag(instrument) in operational
            and self.get_flag("site") in operational
        )

    # ------------------------------------------------------------------
    # checklist item state
    # ------------------------------------------------------------------

    def item_status(self, name: str) -> bool | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_status FROM item_state WHERE name = ?", (name,)
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return bool(row[0])

    def item_times(
        self, name: str
    ) -> tuple[datetime.datetime | None, datetime.datetime | None]:
        """(last_update, last_change)"""
        with self._lock:
            row = self._conn.execute(
                "SELECT last_update, last_change FROM item_state WHERE name = ?",
                (name,),
            ).fetchone()
        if row is None:
            return None, None
        return _from_iso(row[0]), _from_iso(row[1])

    def update_item(
        self, name: str, status: bool | None, *, changed: bool, now: datetime.datetime
    ) -> None:
        stamp = _iso(now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO item_state (name, last_status, last_update, last_change)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET"
                "   last_status = excluded.last_status,"
                "   last_update = excluded.last_update,"
                "   last_change = CASE WHEN ? THEN excluded.last_update ELSE last_change END",
                (
                    name,
                    None if status is None else int(status),
                    stamp,
                    stamp if changed else None,
                    changed,
                ),
            )

    # ------------------------------------------------------------------
    # condition memory ("for:" thresholds)
    # ------------------------------------------------------------------

    def get_since(self, item: str, index: int) -> datetime.datetime | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT since FROM condition_state WHERE item = ? AND idx = ?",
                (item, index),
            ).fetchone()
        return _from_iso(row[0]) if row else None

    def set_since(self, item: str, index: int, since: datetime.datetime | None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO condition_state (item, idx, since) VALUES (?, ?, ?)"
                " ON CONFLICT(item, idx) DO UPDATE SET since = excluded.since",
                (item, index, _iso(since)),
            )

    def clear_streaks(self) -> None:
        """Forget every ``for:`` reference time."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM condition_state")

    def prune_items(self, keep: list[str]) -> None:
        """Drop state of items that no longer exist in the configuration."""
        with self._lock, self._conn:
            placeholders = ",".join("?" for _ in keep) or "''"
            self._conn.execute(
                f"DELETE FROM item_state WHERE name NOT IN ({placeholders})", keep
            )
            self._conn.execute(
                f"DELETE FROM condition_state WHERE item NOT IN ({placeholders})", keep
            )
