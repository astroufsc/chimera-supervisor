# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""A thread that runs one kind of cycle again and again.

The controller runs two of them: the safety loop, which evaluates the
safety items every ``safety_period`` seconds, and the main loop, which
evaluates the other items when the controller asks for a cycle.
"""

import logging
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
    """

    def __init__(
        self,
        name: str,
        cycle: Callable[[], None],
        log: logging.Logger,
        broadcast: Callable[[str], None],
        period: float | None = None,
        restart_delay: float = 10.0,
    ):
        self.name = name
        self.cycle = cycle
        self.log = log
        self.broadcast = broadcast
        self.period = period
        self.restart_delay = restart_delay
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        #: the error of the last crash, until a cycle ends without one
        self._crash: str | None = None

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
            if self._crash is not None:
                self._crash = None
                self.log.info("%s loop runs again", self.name)
        self.log.info("%s loop stopped", self.name)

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
