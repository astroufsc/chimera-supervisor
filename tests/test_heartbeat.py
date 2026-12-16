# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Each loop writes a heartbeat file of its own after each good cycle."""

import datetime
import logging

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.loop import Loop
from chimera_supervisor.persistence.state import StateStore

LOG = logging.getLogger("test_heartbeat")


def make(tmp_path, **config):
    supervisor = Supervisor()
    supervisor["state_db"] = str(tmp_path / "state" / "supervisor_state.db")
    for key, value in config.items():
        supervisor[key] = value
    supervisor.store = StateStore(":memory:")
    supervisor.engine = Engine(ctx=Context(), store=supervisor.store, safety=False)
    supervisor._setup_loops()
    return supervisor


def read(path):
    """(time, cycles, the other fields) of a heartbeat line."""
    stamp, cycles, *rest = path.read_text().split()
    moment = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    return moment.replace(tzinfo=datetime.UTC), int(cycles), rest


def run(heartbeat, cycles, fail=()):
    """Run ``cycles`` cycles of a loop on this thread; the cycles whose
    number is in ``fail`` raise."""
    count = 0

    def cycle():
        nonlocal count
        count += 1
        if count == cycles:
            loop._stop.set()
        if count in fail:
            raise RuntimeError("boom")

    loop = Loop(
        "test",
        cycle,
        LOG,
        lambda message: None,
        period=0.0,
        restart_delay=0.0,
        heartbeat=str(heartbeat),
    )
    loop._run()
    return loop


def test_each_loop_has_a_heartbeat_file_next_to_the_state_db(tmp_path):
    supervisor = make(tmp_path)
    state = tmp_path / "state"
    assert supervisor._safety_loop.heartbeat == str(
        state / "supervisor_heartbeat.safety"
    )
    assert supervisor._main_loop.heartbeat == str(state / "supervisor_heartbeat.main")


def test_the_heartbeat_files_take_their_names_from_heartbeat_file(tmp_path):
    supervisor = make(tmp_path, heartbeat_file=str(tmp_path / "beat"))
    assert supervisor._safety_loop.heartbeat == str(tmp_path / "beat.safety")
    assert supervisor._main_loop.heartbeat == str(tmp_path / "beat.main")


def test_a_loop_writes_the_time_and_its_good_cycles(tmp_path):
    before = datetime.datetime.now(datetime.UTC).replace(microsecond=0)

    run(tmp_path / "beat", cycles=4, fail=(2,))

    moment, cycles, rest = read(tmp_path / "beat")
    assert cycles == 3
    assert rest == []
    assert before <= moment <= datetime.datetime.now(datetime.UTC)
    # written through a temporary file that is renamed over the heartbeat
    assert [p.name for p in tmp_path.iterdir()] == ["beat"]


def test_a_cycle_that_raises_writes_no_heartbeat(tmp_path):
    run(tmp_path / "beat", cycles=1, fail=(1,))
    assert not (tmp_path / "beat").exists()


def test_a_heartbeat_that_cannot_be_written_is_logged_once(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger=LOG.name):
        run(tmp_path / "missing" / "beat", cycles=3)
    errors = [r for r in caplog.records if "could not write" in r.getMessage()]
    assert len(errors) == 1


def test_beat_adds_the_seconds_that_the_work_may_take(tmp_path):
    loop = Loop("test", lambda: None, LOG, print, heartbeat=str(tmp_path / "beat"))
    loop.beat(1260.0)
    assert read(tmp_path / "beat")[1:] == (0, ["1260"])
