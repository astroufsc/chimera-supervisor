# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The engine loop writes a heartbeat file after each cycle."""

import datetime

from chimera_supervisor.controllers.supervisor import Supervisor


def make(tmp_path, **config):
    sup = Supervisor()
    sup["state_db"] = str(tmp_path / "state" / "supervisor_state.db")
    for key, value in config.items():
        sup[key] = value
    sup._heartbeat_path = sup._heartbeat_file()
    return sup


class _Engine:
    """Runs ``cycles`` cycles, as if control() ticked before each one."""

    def __init__(self, sup, cycles, fail=False):
        self._sup = sup
        self._left = cycles
        self._fail = fail

    def run_cycle(self):
        self._left -= 1
        if self._left:
            self._sup._trigger.set()
        else:
            self._sup._shutdown.set()
        if self._fail:
            raise RuntimeError("a condition raised")


def run_loop(sup, cycles, fail=False):
    sup.engine = _Engine(sup, cycles, fail)
    sup._trigger.set()
    sup._work_loop()


def read(path):
    stamp, cycle = path.read_text().split()
    moment = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    return moment.replace(tzinfo=datetime.UTC), int(cycle)


def test_the_default_heartbeat_file_is_next_to_the_state_db(tmp_path):
    sup = make(tmp_path)
    assert sup._heartbeat_path == str(tmp_path / "state" / "supervisor_heartbeat")


def test_the_heartbeat_file_can_be_configured(tmp_path):
    sup = make(tmp_path, heartbeat_file=str(tmp_path / "engine.heartbeat"))
    assert sup._heartbeat_path == str(tmp_path / "engine.heartbeat")


def test_each_engine_cycle_writes_the_time_and_the_cycle_number(tmp_path):
    sup = make(tmp_path)
    (tmp_path / "state").mkdir()
    before = datetime.datetime.now(datetime.UTC).replace(microsecond=0)

    run_loop(sup, cycles=3)

    moment, cycle = read(tmp_path / "state" / "supervisor_heartbeat")
    assert cycle == 3
    assert before <= moment <= datetime.datetime.now(datetime.UTC)
    # written through a temporary file that is renamed over the heartbeat
    assert [p.name for p in (tmp_path / "state").iterdir()] == ["supervisor_heartbeat"]


def test_a_cycle_that_raises_still_writes_the_heartbeat(tmp_path):
    sup = make(tmp_path, heartbeat_file=str(tmp_path / "heartbeat"))
    run_loop(sup, cycles=2, fail=True)
    assert read(tmp_path / "heartbeat")[1] == 2


def test_a_heartbeat_that_cannot_be_written_does_not_stop_the_loop(tmp_path):
    sup = make(tmp_path, heartbeat_file=str(tmp_path / "missing" / "heartbeat"))
    run_loop(sup, cycles=2)  # logs the error and goes on
    assert sup._cycles == 2
