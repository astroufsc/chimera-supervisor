# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""A thread that runs one kind of cycle again and again.

The controller runs two of them: the safety loop, which evaluates the
safety items every ``safety_period`` seconds, and the main loop, which
evaluates the other items when the controller asks for a cycle.
"""

import datetime
import logging
import os
import threading
import time
from collections.abc import Callable


class Loop:
    """Calls ``cycle()`` on a thread of its own until :meth:`stop`.

    With a ``period`` a cycle starts every ``period`` seconds, or at once
    when the cycle before it took longer.  Without one, a cycle starts on
    :meth:`wake`.  The loop logs when it starts and when it stops.  An
    exception that escapes ``cycle()`` is logged; the first one of a series
    is broadcast, and the loop starts again after ``restart_delay`` seconds.

    With a ``heartbeat`` path, the loop rewrites that file after each cycle
    that ends without an exception (see :meth:`beat`).
    """

    def __init__(
        self,
        name: str,
        cycle: Callable[[], None],
        log: logging.Logger,
        broadcast: Callable[[str], None],
        period: float | None = None,
        restart_delay: float = 10.0,
        heartbeat: str | None = None,
    ):
        self.name = name
        self.cycle = cycle
        self.log = log
        self.broadcast = broadcast
        self.period = period
        self.restart_delay = restart_delay
        self.heartbeat = heartbeat
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        #: the error of the last crash, until a cycle ends without one
        self._crash: str | None = None
        #: the cycles that ended without an exception
        self._cycles = 0
        #: the error of the last heartbeat that could not be written
        self._beat_error: str | None = None

    def start(self) -> None:
        """Start the thread, unless it runs already."""
        if self.thread is not None and self.thread.is_alive():
            return
        self._stop.clear()
        self.thread = threading.Thread(
            target=self._run, name=f"supervisor-{self.name}", daemon=True
        )
        self.thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the loop to stop after its cycle, and wait at most
        ``timeout`` seconds for it."""
        self._stop.set()
        self._wake.set()
        if self.thread is not None:
            self.thread.join(timeout)

    def wake(self) -> None:
        """Start the next cycle now."""
        self._wake.set()

    def _run(self) -> None:
        every = "" if self.period is None else f", every {self.period:g} s"
        self.log.info("%s loop started%s", self.name, every)
        next_start = time.monotonic()
        while not self._stop.is_set():
            if self.period is None:
                self._wake.wait()
            else:
                self._wake.wait(max(0.0, next_start - time.monotonic()))
            self._wake.clear()
            if self._stop.is_set():
                break
            next_start = time.monotonic() + (self.period or 0.0)
            try:
                self.cycle()
            except Exception as e:
                self._crashed(e)
                self._stop.wait(self.restart_delay)
                continue
            self._cycles += 1
            self.beat()
            if self._crash is not None:
                self._crash = None
                self.log.info("%s loop runs again", self.name)
        self.log.info("%s loop stopped", self.name)

    def beat(self, busy: float | None = None) -> None:
        """Rewrite the heartbeat file with one line: the host's UTC time and
        the number of cycles that ended without an exception.  ``busy`` adds
        a third field: the seconds that the work that starts now may take,
        so that a check outside chimera can allow for them.

        The line goes to a temporary file that is renamed over the old one,
        so a reader never sees half a line.  A write that fails is logged
        once, until a write works again."""
        if self.heartbeat is None:
            return
        now = datetime.datetime.now(datetime.UTC)
        line = f"{now:%Y-%m-%dT%H:%M:%SZ} {self._cycles}"
        if busy is not None:
            line += f" {busy:g}"
        temporary = f"{self.heartbeat}.tmp"
        try:
            with open(temporary, "w") as heartbeat:
                heartbeat.write(line + "\n")
            os.replace(temporary, self.heartbeat)
        except OSError as e:
            if self._beat_error != str(e):
                self._beat_error = str(e)
                self.log.error(
                    "%s loop: could not write the heartbeat %s: %s",
                    self.name,
                    self.heartbeat,
                    e,
                )
            return
        if self._beat_error is not None:
            self._beat_error = None
            self.log.info("%s loop: the heartbeat is written again", self.name)

    def _crashed(self, error: Exception) -> None:
        self.log.exception(
            "%s loop crashed; it starts again in %g s", self.name, self.restart_delay
        )
        if self._crash is not None:
            return
        self._crash = f"{type(error).__name__}: {error}"
        try:
            self.broadcast(
                f"supervisor: the {self.name} loop crashed ({self._crash}); "
                f"it starts again in {self.restart_delay:g} s"
            )
        except Exception:
            self.log.exception(
                "could not broadcast the crash of the %s loop", self.name
            )
