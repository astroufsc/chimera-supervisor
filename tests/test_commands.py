# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""One lock for the dome and telescope commands of every thread."""

import logging
import threading
import time

import pytest

from chimera_supervisor.core.actions import DomeAction, StopAllAction, TelescopeAction
from chimera_supervisor.core.commands import CommandLock
from chimera_supervisor.core.exceptions import ActionError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag

from .fakes import SlowDome, make_context


def start(target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def waits(thread, seconds=0.1):
    """True when ``thread`` still runs after ``seconds``."""
    thread.join(seconds)
    return thread.is_alive()


@pytest.fixture
def slow_dome():
    dome = SlowDome()
    ctx = make_context()
    ctx.domes = [dome]
    # the flags that let the slit open
    ctx.flags.set_flag("site", Flag.READY)
    ctx.flags.set_flag("dome", Flag.READY)
    yield dome, ctx
    dome.release.set()


def test_a_close_waits_for_the_dome_command_that_runs(slow_dome):
    dome, ctx = slow_dome
    opening = start(DomeAction("open_slit").execute, ctx)
    assert dome.moving.wait(3)

    closing = start(DomeAction("close_slit").execute, ctx)
    assert waits(closing)
    assert dome.calls == ["open_slit"]

    dome.release.set()
    closing.join(3)
    opening.join(3)
    assert dome.calls == ["open_slit", "close_slit"]
    assert not dome.slit_open


def test_a_close_and_a_park_go_before_the_other_waiting_commands(slow_dome):
    dome, ctx = slow_dome
    telescope = ctx.telescopes[0]
    opening = start(DomeAction("open_slit").execute, ctx)
    assert dome.moving.wait(3)

    # waiting first: a slew of the dome and an unpark of the telescope
    slewing = start(DomeAction("slew", azimuth=90.0).execute, ctx)
    assert waits(slewing)
    unparking = start(TelescopeAction("unpark").execute, ctx)
    assert waits(unparking)
    # then a close and a park arrive
    closing = start(DomeAction("close_slit").execute, ctx)
    parking = start(TelescopeAction("park").execute, ctx)
    assert waits(parking)

    dome.release.set()
    for thread in (opening, slewing, unparking, closing, parking):
        thread.join(3)
    assert dome.calls[:2] == ["open_slit", "close_slit"]
    assert dome.calls[2:] == ["stand", "slew_to_az:90.0"]
    assert telescope.calls == ["park", "unpark"]


def test_a_close_goes_anyway_after_the_timeout_and_other_commands_fail(
    slow_dome, caplog
):
    dome, ctx = slow_dome
    ctx.commands.timeout = 0.2
    start(DomeAction("open_slit").execute, ctx)
    assert dome.moving.wait(3)

    started = time.monotonic()
    with pytest.raises(ActionError, match="still runs after 0.2 s"):
        DomeAction("track").execute(ctx)
    assert time.monotonic() - started >= 0.2

    with caplog.at_level(logging.WARNING, logger=ctx.log.name):
        DomeAction("close_slit").execute(ctx)
    assert dome.calls == ["open_slit", "close_slit"]
    assert (
        "close_slit: the command before it has not ended after 0.2 s; it goes anyway"
    ) in [record.getMessage() for record in caplog.records]


def test_stop_all_stops_the_tracking_under_the_lock(slow_dome):
    dome, ctx = slow_dome
    telescope = ctx.telescopes[0]
    telescope.tracking = True
    start(DomeAction("open_slit").execute, ctx)
    assert dome.moving.wait(3)

    stopping = start(StopAllAction().execute, ctx)
    assert waits(stopping)
    assert "stop_tracking" not in telescope.calls

    dome.release.set()
    stopping.join(3)
    assert "stop_tracking" in telescope.calls


def test_a_new_context_has_a_lock_of_its_own():
    assert isinstance(make_context().commands, CommandLock)
    assert make_context().commands is not make_context().commands
