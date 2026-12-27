# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Switching automation off (stop_checklist, deactivate) is announced, its
end is announced, and /info shows it with the time since it began."""

import datetime
import logging
import sqlite3
import threading

import pytest
from chimera.controllers.scheduler.status import SchedulerStatus

from chimera_supervisor.cli import supervisor as cli
from chimera_supervisor.core import checklist
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.notification import RecordingNotifier

from .fakes import make_context

CHECKLIST = """
close_on_rain:
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: stop_all
close_on_dew:
  active: false
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: stop_all
park:
  responses:
    - action: stop_all
on_scheduler_error:
  responses:
    - action: notify
      message: scheduler hook ran
    - action: notify
      message: scheduler hook ended
"""

T0 = datetime.datetime(2026, 7, 6, 3, 0, tzinfo=datetime.UTC)


@pytest.fixture
def supervisor(tmp_path):
    from chimera_supervisor.controllers.supervisor import Supervisor

    (tmp_path / "checklist.yaml").write_text(CHECKLIST)
    sup = Supervisor()
    sup["checklist_dir"] = str(tmp_path)
    ctx = make_context()
    sup.store = ctx.flags
    sup.notifier = RecordingNotifier()
    sup.engine = Engine(ctx=ctx, store=sup.store)
    sup.engine.load(checklist.load_directory(tmp_path).items)
    sup.clock = T0
    sup._now = lambda: sup.clock
    sup.log = logging.getLogger("tests.supervisor")
    return sup


def test_stop_and_start_are_announced_and_shown_in_info(supervisor):
    assert supervisor.status_summary().startswith(
        "Checklist: running, 1 automatic item\n"
    )

    supervisor.stop_checklist("ana (CLI)")
    [stopped] = supervisor.notifier.messages
    assert "Checklist STOPPED by ana (CLI)" in stopped
    assert "safety items included" in stopped

    supervisor.clock = T0 + datetime.timedelta(hours=2, minutes=5)
    info = supervisor.status_summary()
    assert info.splitlines()[0] == (
        "Checklist: STOPPED by ana (CLI) since 2026-07-06 03:00 UTC (2h5m ago), "
        "1 automatic item"
    )
    assert "Instrument flags:" in info

    supervisor.start_checklist("bo (CLI)")
    started = supervisor.notifier.messages[-1]
    assert "Checklist STARTED again by bo (CLI)" in started
    assert "2026-07-06 03:00 UTC (2h5m ago)" in started
    assert supervisor.status_summary().startswith(
        "Checklist: running, 1 automatic item\n"
    )


def first_line(supervisor):
    return supervisor.status_summary().splitlines()[0]


def test_info_counts_the_automatic_items_that_are_active(supervisor):
    supervisor.activate("close_on_dew")
    assert first_line(supervisor) == "Checklist: running, 2 automatic items"

    supervisor.deactivate("close_on_dew")
    supervisor.deactivate("close_on_rain")
    assert first_line(supervisor) == "Checklist: running, no automatic items"


def test_info_shows_an_empty_checklist(supervisor):
    supervisor.engine.load([])
    assert first_line(supervisor) == "Checklist: EMPTY, no item is loaded"

    supervisor.stop_checklist("ana")
    assert first_line(supervisor) == (
        "Checklist: STOPPED by ana since 2026-07-06 03:00 UTC (1m ago), "
        "EMPTY, no item is loaded"
    )


def test_info_shows_a_checklist_for_manual_runs_only(supervisor):
    # a start with a failed file
    supervisor.engine.load_manual(list(supervisor.engine.items))
    assert first_line(supervisor) == (
        "Checklist: no automatic item runs until a reload loads every file"
    )

    supervisor.stop_checklist("ana")
    assert first_line(supervisor) == (
        "Checklist: STOPPED by ana since 2026-07-06 03:00 UTC (1m ago), "
        "no automatic item runs until a reload loads every file"
    )


def test_a_second_stop_keeps_the_first_time_and_says_nothing(supervisor):
    supervisor.stop_checklist("ana (CLI)")
    supervisor.clock = T0 + datetime.timedelta(minutes=30)
    supervisor.stop_checklist("bo (CLI)")

    assert len(supervisor.notifier.messages) == 1
    assert "by ana (CLI) since 2026-07-06 03:00 UTC" in supervisor.status_summary()


def test_deactivate_and_activate_are_announced_and_shown_in_info(supervisor):
    assert supervisor.deactivate("close_on_rain") is True
    [deactivated] = supervisor.notifier.messages
    assert "Item 'close_on_rain' DEACTIVATED" in deactivated

    supervisor.clock = T0 + datetime.timedelta(minutes=45)
    assert (
        "- close_on_rain: DEACTIVATED since 2026-07-06 03:00 UTC (45m ago)"
        in supervisor.status_summary().splitlines()
    )

    assert supervisor.activate("close_on_rain", "ana") is True
    assert (
        "Item 'close_on_rain' activated again by ana"
        in (supervisor.notifier.messages[-1])
    )
    assert "close_on_rain" not in supervisor.status_summary()


def test_a_reload_ends_a_deactivation_and_says_so(supervisor):
    supervisor.deactivate("close_on_rain", "ana")
    supervisor.clock = T0 + datetime.timedelta(minutes=10)

    supervisor.reload_checklist()

    assert supervisor.engine.item("close_on_rain").active is True
    assert supervisor.notifier.messages[-1] == (
        "Checklist reloaded: item 'close_on_rain' is active again, as in its "
        "file; it was deactivated by ana since 2026-07-06 03:00 UTC (10m ago)."
    )
    assert "close_on_rain" not in supervisor.status_summary()


def test_activating_an_item_that_its_file_switches_off_is_announced(supervisor):
    assert supervisor.activate("close_on_dew", "ana") is True
    assert supervisor.notifier.messages == [
        "Item 'close_on_dew' activated by ana; its file has 'active: false', "
        "so a reload deactivates it again."
    ]

    supervisor.reload_checklist()

    assert supervisor.engine.item("close_on_dew").active is False
    assert supervisor.notifier.messages[-1] == (
        "Checklist reloaded: item 'close_on_dew' is DEACTIVATED, as in its "
        "file: it does not run by itself until it is activated."
    )


def test_a_reload_announces_an_item_that_its_file_now_switches_off(
    supervisor, tmp_path
):
    (tmp_path / "checklist.yaml").write_text(
        CHECKLIST.replace("close_on_rain:\n", "close_on_rain:\n  active: false\n")
    )

    supervisor.reload_checklist()

    assert supervisor.engine.item("close_on_rain").active is False
    assert supervisor.notifier.messages == [
        "Checklist reloaded: item 'close_on_rain' is DEACTIVATED, as in its "
        "file: it does not run by itself until it is activated."
    ]


def test_a_switch_that_changes_nothing_is_not_announced(supervisor):
    assert supervisor.activate("close_on_rain") is True
    assert supervisor.deactivate("close_on_dew") is True
    supervisor.reload_checklist()

    assert supervisor.notifier.messages == []
    assert "DEACTIVATED" not in supervisor.status_summary()


def test_a_reload_that_fails_to_write_keeps_the_items_and_info(supervisor):
    supervisor.deactivate("close_on_rain")

    def locked(keep):
        raise sqlite3.OperationalError("database is locked")

    supervisor.store.prune_items = locked
    with pytest.raises(sqlite3.OperationalError):
        supervisor.reload_checklist()

    assert supervisor.engine.item("close_on_rain").active is False
    assert "- close_on_rain: DEACTIVATED since" in supervisor.status_summary()


def in_a_thread_during(target, call):
    """Run ``call`` on another thread while ``target`` runs, and give it
    0.2 s to end before ``target`` goes on."""
    threads = []

    def wrapper(*args):
        thread = threading.Thread(target=call)
        thread.start()
        thread.join(timeout=0.2)
        threads.append(thread)
        return target(*args)

    return wrapper, threads


def test_a_deactivate_during_a_reload_applies_to_the_new_items(supervisor):
    supervisor.store.prune_items, threads = in_a_thread_during(
        supervisor.store.prune_items,
        lambda: supervisor.deactivate("close_on_rain", "ana"),
    )

    supervisor.reload_checklist()
    threads[0].join(timeout=5)

    assert supervisor.engine.item("close_on_rain").active is False
    assert "- close_on_rain: DEACTIVATED by ana since" in supervisor.status_summary()


def test_a_start_during_a_stop_leaves_the_checklist_running(supervisor):
    supervisor.engine.abort, threads = in_a_thread_during(
        supervisor.engine.abort, lambda: supervisor.start_checklist("bo")
    )

    supervisor.stop_checklist("ana")
    threads[0].join(timeout=5)

    assert supervisor._running is True
    assert first_line(supervisor) == "Checklist: running, 1 automatic item"
    assert "Checklist STARTED again by bo" in supervisor.notifier.messages[-1]


def test_the_messages_keep_the_order_of_the_changes(supervisor, monkeypatch):
    supervisor.stop_checklist("ana")
    # a stop that comes while the start writes its message to the log
    slow, threads = in_a_thread_during(
        supervisor.log.warning, lambda: supervisor.stop_checklist("bo")
    )
    monkeypatch.setattr(supervisor.log, "warning", slow)

    supervisor.start_checklist("bo")
    threads[0].join(timeout=5)

    assert supervisor._running is False
    assert "Checklist STOPPED by bo" in supervisor.notifier.messages[-1]


def test_the_cli_names_who_stopped_and_started(monkeypatch):
    calls = []

    class Proxy:
        def stop_checklist(self, by):
            calls.append(("stop", by))
            return True

        def start_checklist(self, by):
            calls.append(("start", by))
            return True

    monkeypatch.setattr(cli.getpass, "getuser", lambda: "ana")
    monkeypatch.setattr(cli, "_online", lambda args, call: call(Proxy()))

    cli.cmd_stop(None)
    cli.cmd_start(None)

    assert calls == [("stop", "ana (CLI)"), ("start", "ana (CLI)")]


def scheduler_error(supervisor):
    """The scheduler reports an ERROR program, which starts the hook."""
    supervisor._watch_program_complete(None, SchedulerStatus.ERROR, "boom")


def join_hook():
    for thread in threading.enumerate():
        if thread.name == "hook-on_scheduler_error":
            thread.join(timeout=5)


def hook_ran(supervisor):
    return "scheduler hook ran" in supervisor.engine.ctx.notifier.messages


def test_an_event_hook_runs_while_the_checklist_runs(supervisor):
    scheduler_error(supervisor)
    join_hook()

    assert hook_ran(supervisor)


def test_an_event_hook_is_skipped_while_the_checklist_is_stopped(supervisor, caplog):
    supervisor.stop_checklist("ana")

    scheduler_error(supervisor)
    join_hook()

    assert not hook_ran(supervisor)
    assert "hook 'on_scheduler_error' skipped: the checklist is stopped" in caplog.text


def test_a_deactivated_event_hook_is_skipped(supervisor, caplog):
    supervisor.deactivate("on_scheduler_error")

    scheduler_error(supervisor)
    join_hook()

    assert not hook_ran(supervisor)
    assert "hook 'on_scheduler_error' skipped: the item is inactive" in caplog.text


def test_a_stop_while_the_hook_waits_for_a_cycle_skips_it(supervisor):
    with supervisor._cycle_lock:  # a cycle or a /run holds the lock
        scheduler_error(supervisor)
        supervisor.stop_checklist("ana")
    join_hook()

    assert not hook_ran(supervisor)


def run_hook_with(supervisor, during):
    """Run the hook with ``during`` called in its first response, and
    return the messages of its responses."""
    notifier = supervisor.engine.ctx.notifier
    broadcast = notifier.broadcast

    def first_response(message):
        notifier.broadcast = broadcast
        broadcast(message)
        during()

    notifier.broadcast = first_response
    scheduler_error(supervisor)
    join_hook()
    return notifier.messages


def test_a_stop_ends_an_event_hook_that_runs(supervisor):
    messages = run_hook_with(supervisor, lambda: supervisor.stop_checklist("ana"))

    assert messages == ["scheduler hook ran"]


def test_a_start_after_a_stop_lets_the_item_that_runs_go_on(supervisor):
    def stop_and_start():
        supervisor.stop_checklist("ana")
        supervisor.start_checklist("ana")

    messages = run_hook_with(supervisor, stop_and_start)

    assert messages == ["scheduler hook ran", "scheduler hook ended"]
    assert supervisor._trigger.is_set()  # a cycle starts at once


class WatchedLock:
    """A reentrant lock that sets ``waiting`` when a thread starts to wait
    for it in a ``with`` block."""

    def __init__(self):
        self._lock = threading.RLock()
        self.waiting = threading.Event()

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.waiting.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


def test_a_stop_while_the_worker_waits_for_the_lock_runs_no_cycle(supervisor):
    cycles = []
    supervisor.engine.run_cycle = lambda: cycles.append("cycle")
    supervisor._cycle_lock = lock = WatchedLock()
    worker = threading.Thread(target=supervisor._work_loop, daemon=True)

    with lock:  # a /run holds the lock
        lock.waiting.clear()
        supervisor._trigger.set()
        worker.start()
        assert lock.waiting.wait(timeout=5)  # the worker passed its first test
        supervisor.stop_checklist("ana")
    supervisor._shutdown.set()
    worker.join(timeout=5)

    assert cycles == []


def run_one_cycle(supervisor, before_the_cycle=lambda: None):
    """Run the worker until it has called run_cycle() once, with
    ``before_the_cycle`` called just before the call: after the worker
    decided to run the cycle, before the cycle starts.  Return the items
    that the cycle evaluated."""
    engine = supervisor.engine
    evaluated = []
    engine.evaluate_item = lambda item: evaluated.append(item.name)
    run_cycle = engine.run_cycle
    done = threading.Event()

    def cycle():
        try:
            before_the_cycle()
            run_cycle()
        finally:
            done.set()

    engine.run_cycle = cycle
    worker = threading.Thread(target=supervisor._work_loop, daemon=True)
    supervisor._trigger.set()
    worker.start()
    assert done.wait(timeout=5)
    supervisor._shutdown.set()
    worker.join(timeout=5)
    return evaluated


def test_a_stop_after_the_worker_decided_to_run_ends_the_cycle(supervisor):
    evaluated = run_one_cycle(
        supervisor, before_the_cycle=lambda: supervisor.stop_checklist("ana")
    )

    assert evaluated == []


def test_an_abort_while_the_checklist_runs_does_not_block_the_next_cycle(
    supervisor,
):
    supervisor.engine.abort()  # an abort that is not a stop

    assert run_one_cycle(supervisor) == ["close_on_rain"]
