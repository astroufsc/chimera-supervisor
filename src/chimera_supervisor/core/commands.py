# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""One lock for the dome and telescope commands of every thread.

The safety loop, the main loop and the response threads of the main loop
all command the same dome and telescope.  The ``dome``, ``telescope`` and
``stop_all`` actions hold :class:`CommandLock` while they command them, so
that two commands never drive the instruments at the same time.
"""

import contextlib
import threading
from collections.abc import Iterator

from chimera_supervisor.core.exceptions import ActionError


class CommandLock:
    """Lets one dome or telescope command run at a time.

    A command waits for the command that runs, at most ``timeout`` seconds:
    the timeout of a command proxy, so a command that runs normally ends
    before that.  An urgent command (a close, a park, a stop) goes before
    every other waiting command, and when the running command has not ended
    after ``timeout`` seconds, it runs anyway.  Any other command that waits
    that long fails with an ``ActionError``.
    """

    def __init__(self, timeout: float = 300.0):
        self.timeout = timeout
        self._changed = threading.Condition()
        #: the commands that run now: more than one only after an urgent
        #: command stopped waiting
        self._running = 0
        #: the urgent commands that wait
        self._urgent = 0

    @contextlib.contextmanager
    def hold(self, urgent: bool = False) -> Iterator[bool]:
        """Hold the lock for one command.  Gives False when an urgent
        command runs although the command before it has not ended."""
        with self._changed:
            if urgent:
                self._urgent += 1
                try:
                    alone = self._changed.wait_for(
                        lambda: self._running == 0, self.timeout
                    )
                finally:
                    self._urgent -= 1
            elif not self._changed.wait_for(
                lambda: self._running == 0 and self._urgent == 0, self.timeout
            ):
                raise ActionError(
                    "another dome or telescope command still runs after "
                    f"{self.timeout:g} s"
                )
            else:
                alone = True
            self._running += 1
        try:
            yield alone
        finally:
            with self._changed:
                self._running -= 1
                self._changed.notify_all()
