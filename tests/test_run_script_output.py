# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""run_script keeps the whole output of each run in a file of its own and
names that file in its message and log line."""

import datetime
import errno
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from chimera_supervisor.core import actions, checklist
from chimera_supervisor.core.actions import RunScriptAction, parse_action
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ActionError, CheckAbortedError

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
    slow = "echo 'waiting for the queue'; sleep 60"

    with pytest.raises(ActionError, match="timed out"):
        run({"action": "run_script", "path": slow, "timeout": "0.5s"}, ctx)

    [kept] = outputs(out)
    assert kept.read_text() == "waiting for the queue\n"
    [killed] = [m for m in ctx.notifier.messages if "killed after 0.5s" in m]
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


def wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.02)
    return predicate()


def test_writing_to_dev_stderr_keeps_the_earlier_output(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    err = script(
        tmp_path,
        "err.sh",
        "echo first\necho second\necho 'an error' > /dev/stderr\necho last\nexit 1",
    )

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": err, "quiet": True}, ctx)

    [kept] = outputs(out)
    assert kept.read_text() == "first\nsecond\nan error\nlast\n"
    [message] = ctx.notifier.messages
    assert message.endswith("first\nsecond\nan error\nlast")


def test_a_background_loop_keeps_every_line(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    done = tmp_path / "done"
    loop = script(
        tmp_path,
        "loop.sh",
        f"echo start\n(seq 1 3000 | while read i; do echo line $i; done; touch {done}) &",
    )

    run({"action": "run_script", "path": loop, "quiet": True}, ctx)

    assert wait_for(done.exists)
    [kept] = outputs(out)
    assert kept.read_text() == "start\n" + "".join(
        f"line {i}\n" for i in range(1, 3001)
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_tee_in_the_script_keeps_the_last_line_in_the_message(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    teed = tmp_path / "teed.sh"
    # tee writes the last lines after the shell has exited
    teed.write_text(
        "#!/usr/bin/env bash\n"
        f"exec > >(sleep 0.2; tee {tmp_path / 'own.log'}) 2>&1\n"
        "echo 'checking the queue'\n"
        "echo 'the queue is empty'\n"
        "exit 1\n"
    )
    teed.chmod(0o755)

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": str(teed), "quiet": True}, ctx)

    [kept] = outputs(out)
    assert kept.read_text() == "checking the queue\nthe queue is empty\n"
    [message] = ctx.notifier.messages
    assert message.endswith(f"{kept}\nchecking the queue\nthe queue is empty")


def test_the_timeout_covers_a_child_left_in_the_background(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    marker = tmp_path / "synced"
    sync = f"echo started; (sleep 0.8; touch {marker}) &"

    with pytest.raises(ActionError, match="timed out"):
        run({"action": "run_script", "path": sync, "timeout": "0.4s"}, ctx)

    [killed] = [m for m in ctx.notifier.messages if "killed after 0.4s" in m]
    assert killed.endswith("started")
    time.sleep(0.6)
    assert not marker.exists()  # the child was killed with the script


def test_a_child_that_prints_after_the_script_exits_is_kept(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    late = script(
        tmp_path, "late.sh", "(sleep 0.2; echo 'Traceback: late' >&2; exit 1) &\nexit 1"
    )

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": late, "quiet": True}, ctx)

    [kept] = outputs(out)
    assert kept.read_text() == "Traceback: late\n"
    [message] = ctx.notifier.messages
    assert message.endswith("Traceback: late")


def test_the_script_runs_when_no_temporary_file_can_be_made(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    monkeypatch.setattr(tempfile, "tempdir", str(blocker / "tmp"))
    ctx = make_context(script_output_dir=str(blocker / "out"))
    marker = tmp_path / "ran"
    fail = script(tmp_path, "fail.sh", f"touch {marker}\necho broken\nexit 2")

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": fail, "quiet": True}, ctx)

    assert marker.exists()
    [message] = ctx.notifier.messages
    assert "status 2" in message and message.endswith("broken")


class FullDisk:
    """A file on a full disk: each write fails with ENOSPC."""

    def write(self, data):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def flush(self):
        pass

    def close(self):
        pass


def test_a_full_disk_does_not_fail_the_script(tmp_path, monkeypatch, caplog):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    monkeypatch.setattr(actions, "_create_output", lambda path: FullDisk())
    check = script(tmp_path, "check.sh", "seq 1 5000\necho 'offset 3e-06s'")

    with caplog.at_level(logging.INFO, logger="chimera_supervisor.checklist"):
        run({"action": "run_script", "path": check, "quiet": True}, ctx)

    assert ctx.notifier.messages == []
    assert "No space left on device" in caplog.text
    assert "offset 3e-06s" in caplog.text  # the end of the output is kept

    fail = script(tmp_path, "fail.sh", "seq 1 5000\necho 'the last line'\nexit 1")
    with pytest.raises(ActionError):
        run({"action": "run_script", "path": fail, "quiet": True}, ctx)
    [message] = ctx.notifier.messages
    assert message.endswith("4999\n5000\nthe last line")
    assert "Whole output" not in message


def test_the_script_runs_when_its_file_cannot_be_created(tmp_path, monkeypatch, caplog):
    def refuse(path):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)

    monkeypatch.setattr(actions, "_create_output", refuse)
    ctx = make_context(script_output_dir=str(tmp_path / "out"))
    marker = tmp_path / "ran"
    fail = script(tmp_path, "fail.sh", f"touch {marker}\necho broken\nexit 2")

    with pytest.raises(ActionError):
        run({"action": "run_script", "path": fail, "quiet": True}, ctx)

    assert marker.exists()
    [message] = ctx.notifier.messages
    assert "status 2" in message and message.endswith("broken")
    assert "Whole output" not in message
    assert "cannot keep the output" in caplog.text


def test_one_output_is_cut_at_its_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(RunScriptAction, "_MAX_OUTPUT_FILE", 1000)
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))
    noisy = script(tmp_path, "noisy.sh", "seq 1 200000\necho 'the last line'\nexit 1")

    with pytest.raises(ActionError, match="status 1"):
        run({"action": "run_script", "path": noisy, "timeout": "10s"}, ctx)

    [kept] = outputs(out)
    whole = kept.read_bytes()
    lines = whole.decode().splitlines()
    assert whole.startswith(b"1\n2\n3\n")
    assert lines[-1].startswith("[run_script: output cut")
    assert len(whole) < 1000 + 100
    [message] = [m for m in ctx.notifier.messages if "status 1" in m]
    assert message.endswith("199999\n200000\nthe last line")


def test_the_oldest_outputs_go_when_the_directory_is_full(tmp_path, monkeypatch):
    monkeypatch.setattr(RunScriptAction, "_MAX_OUTPUT_FILE", 1000)
    monkeypatch.setattr(RunScriptAction, "_MAX_OUTPUT_DIR", 3000)
    out = tmp_path / "out"
    out.mkdir()
    now = datetime.datetime.now(datetime.UTC)
    old = [
        out / f"{now - datetime.timedelta(hours=hours):%Y%m%dT%H%M%SZ}-plan.sh.log"
        for hours in (4, 3, 2, 1)
    ]
    for path in old:
        path.write_text("x" * 800)
    ctx = make_context(script_output_dir=str(out))

    run({"action": "run_script", "path": "echo hi", "quiet": True}, ctx)

    # room for a whole output of the new run: at most 2000 bytes stay
    assert [path.exists() for path in old] == [False, False, True, True]
    assert len(outputs(out)) == 3


def test_the_supervisor_kills_its_scripts_when_it_stops(tmp_path):
    from chimera_supervisor.controllers.supervisor import Supervisor

    sup = Supervisor()
    for role in ("site", "telescope", "camera", "dome"):
        sup[role] = None
    ctx = sup._build_context()
    ctx.script_output_dir = str(tmp_path / "out")
    ctx.notifier = make_context().notifier
    alive = tmp_path / "alive"
    loop = script(
        tmp_path, "loop.sh", f"while :; do echo tick; touch {alive}; sleep 0.05; done"
    )
    run({"action": "run_script", "path": loop, "background": True}, ctx)
    assert wait_for(alive.exists)

    sup.__stop__()

    alive.unlink(missing_ok=True)
    time.sleep(0.3)
    assert not alive.exists()


def test_a_stop_during_a_script_leaves_the_item_unfinished():
    ctx = make_context()
    engine = Engine(ctx=ctx, store=ctx.flags)
    responses = [
        {"action": "run_script", "path": "sleep 30", "quiet": True},
        {"action": "robobs", "do": "start"},
    ]
    engine.load(checklist.parse_document({"item": {"responses": responses}}, "test"))
    # a stored False status: the next evaluation fires the item
    ctx.flags.update_item("item", False, changed=False, now=ctx.utcnow())
    threading.Timer(0.3, ctx.scripts.kill).start()

    with pytest.raises(CheckAbortedError):
        engine.evaluate_item(engine.items[0])

    assert ctx.robobs[0].calls == []
    assert ctx.flags.item_status("item") is False


def test_a_script_that_starts_after_the_stop_is_killed(tmp_path):
    ctx = make_context()
    ctx.scripts.kill()
    done = tmp_path / "done"

    with pytest.raises(CheckAbortedError):
        run({"action": "run_script", "path": f"sleep 0.3; touch {done}"}, ctx)

    time.sleep(0.5)
    assert not done.exists()


def python_child(tmp_path, body):
    """A command that leaves a Python child in the background with the output
    open."""
    child = tmp_path / "child.py"
    child.write_text(f"import os, pathlib, time\n{body}\n")
    return f"{sys.executable} {child} & wait"


def test_the_timeout_kills_a_child_that_left_the_process_group(tmp_path):
    alive = tmp_path / "alive"
    path = python_child(
        tmp_path,
        "os.setpgid(0, 0)\n"
        "for _ in range(100):\n"
        f"    pathlib.Path({str(alive)!r}).touch()\n"
        "    time.sleep(0.05)",
    )

    with pytest.raises(ActionError, match="timed out"):
        run({"action": "run_script", "path": path, "timeout": 1}, make_context())

    alive.unlink(missing_ok=True)
    time.sleep(0.3)
    assert not alive.exists()


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")
def test_the_session_kill_does_not_need_ps(tmp_path, monkeypatch):
    # where there is /proc, the kill finds the processes of the session there
    def no_ps(*args, **kwargs):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(subprocess, "run", no_ps)
    alive = tmp_path / "alive"
    path = python_child(
        tmp_path,
        "os.setpgid(0, 0)\n"
        "for _ in range(100):\n"
        f"    pathlib.Path({str(alive)!r}).touch()\n"
        "    time.sleep(0.05)",
    )

    with pytest.raises(ActionError, match="timed out"):
        run({"action": "run_script", "path": path, "timeout": 1}, make_context())

    alive.unlink(missing_ok=True)
    time.sleep(0.3)
    assert not alive.exists()


def test_the_message_names_a_child_that_left_the_session(tmp_path, monkeypatch):
    monkeypatch.setattr(RunScriptAction, "_AFTER_KILL", 0.2)
    pid = tmp_path / "pid"
    path = python_child(
        tmp_path,
        "os.setsid()\n"
        f"pathlib.Path({str(pid)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(30)",
    )
    ctx = make_context()

    try:
        with pytest.raises(ActionError, match="timed out"):
            run({"action": "run_script", "path": path, "timeout": 1}, ctx)
    finally:
        os.kill(int(pid.read_text()), signal.SIGKILL)

    assert ctx.notifier.messages[-1].endswith("outside the session holds the output]")


def test_only_the_owner_can_read_the_outputs(tmp_path):
    out = tmp_path / "out"
    ctx = make_context(script_output_dir=str(out))

    run({"action": "run_script", "path": "echo hi", "quiet": True}, ctx)

    assert out.stat().st_mode & 0o777 == 0o700
    assert outputs(out)[0].stat().st_mode & 0o777 == 0o600
