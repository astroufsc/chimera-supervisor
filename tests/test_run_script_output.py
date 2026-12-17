# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""run_script keeps the whole output of each run in a file of its own and
names that file in its message and log line."""

import datetime
import logging
import os

import pytest

from chimera_supervisor.core.actions import parse_action
from chimera_supervisor.core.exceptions import ActionError

from .fakes import make_context


def run(cfg, ctx):
    parse_action(cfg, "test").execute(ctx)


def script(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def outputs(directory):
    return sorted(directory.iterdir()) if directory.exists() else []


def test_a_failure_keeps_the_start_of_a_long_output(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    plan = script(
        tmp_path,
        "plan.sh",
        "echo 'Traceback: the first line'\nseq 1 5000\necho 'the last line' >&2\nexit 1",
    )

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": plan, "quiet": True}, ctx)

    [kept] = outputs(out)
    assert kept.name.endswith("-plan.sh.log")
    whole = kept.read_text()
    assert whole.startswith("Traceback: the first line\n1\n")
    assert whole.endswith("5000\nthe last line\n")
    [message] = ctx.notifier.messages
    assert f"Whole output: {kept}" in message
    assert "Traceback" not in message  # the message keeps the short excerpt
    assert message.endswith("the last line")
    assert len(message) - len(plan) - len(str(kept)) < 1300  # paths aside


def test_a_success_names_the_file_in_the_log_only(tmp_path, caplog):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    check = script(tmp_path, "check.sh", "echo 'offset 3e-06s'")

    with caplog.at_level(logging.INFO, logger="chimera_supervisor.checklist"):
        run({"action": "run_script", "path": check, "quiet": True}, ctx)

    [kept] = outputs(out)
    assert kept.read_text() == "offset 3e-06s\n"
    assert ctx.notifier.messages == []
    assert f"(whole output: {kept})" in caplog.text


def test_a_run_without_output_leaves_no_file(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    run({"action": "run_script", "path": "true", "quiet": True}, ctx)
    assert outputs(out) == []


def test_a_timeout_keeps_the_output_so_far(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    slow = script(tmp_path, "slow.sh", "echo 'waiting for the queue'\nsleep 60")

    with pytest.raises(ActionError, match="timed out"):
        run({"action": "run_script", "path": slow, "timeout": "1s"}, ctx)

    [kept] = outputs(out)
    assert kept.read_text() == "waiting for the queue\n"
    [killed] = [m for m in ctx.notifier.messages if "killed after 1s" in m]
    assert f"Whole output: {kept}" in killed
    assert killed.endswith("waiting for the queue")


def test_each_run_gets_its_own_file(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    hello = script(tmp_path, "hello.sh", "echo hello")
    for _ in range(3):
        run({"action": "run_script", "path": f"LANG=C {hello} --twice"}, ctx)
    kept = outputs(out)
    assert len(kept) == 3
    assert all("-hello.sh" in path.name for path in kept)


def test_files_older_than_two_weeks_are_deleted(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    now = datetime.datetime.now(datetime.UTC)
    old = out / f"{now - datetime.timedelta(days=15):%Y%m%dT%H%M%SZ}-plan.sh.log"
    recent = out / f"{now - datetime.timedelta(days=13):%Y%m%dT%H%M%SZ}-plan.sh.log"
    other = out / "notes.txt"
    for path in (old, recent, other):
        path.write_text("x")
    ctx = make_context(script_output_dir=str(out))

    run({"action": "run_script", "path": "echo hi", "quiet": True}, ctx)

    assert not old.exists()
    assert recent.exists() and other.exists()
    assert len(outputs(out)) == 3


def test_the_script_runs_when_its_output_cannot_be_kept(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    ctx = make_context(script_output_dir=str(blocker / "out"))
    marker = tmp_path / "ran"
    fail = script(tmp_path, "fail.sh", f"touch {marker}\necho broken\nexit 2")

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": fail, "quiet": True}, ctx)

    assert marker.exists()
    [message] = ctx.notifier.messages
    assert "status 2" in message and "broken" in message
    assert "Whole output" not in message


def test_the_supervisor_keeps_outputs_next_to_its_log():
    from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY

    from chimera_supervisor.controllers.supervisor import Supervisor

    sup = Supervisor()
    for role in ("site", "telescope", "camera", "dome"):
        sup[role] = None
    ctx = sup._build_context()
    assert ctx.script_output_dir == os.path.join(
        SYSTEM_CONFIG_DIRECTORY, "supervisor_script_output"
    )
