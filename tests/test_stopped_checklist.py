# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Switching automation off (stop_checklist, deactivate) is announced, its
end is announced, and /info shows it with the time since it began."""

import datetime

import pytest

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
park:
  responses:
    - action: stop_all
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
    return sup


def test_stop_and_start_are_announced_and_shown_in_info(supervisor):
    assert supervisor.status_summary().startswith("Checklist: running\n")

    supervisor.stop_checklist("ana (CLI)")
    [stopped] = supervisor.notifier.messages
    assert "Checklist STOPPED by ana (CLI)" in stopped
    assert "safety items included" in stopped

    supervisor.clock = T0 + datetime.timedelta(hours=2, minutes=5)
    info = supervisor.status_summary()
    assert info.splitlines()[0] == (
        "Checklist: STOPPED by ana (CLI) since 2026-07-06 03:00 UTC (2h5m ago)"
    )
    assert "Instrument flags:" in info

    supervisor.start_checklist("bo (CLI)")
    started = supervisor.notifier.messages[-1]
    assert "Checklist STARTED again by bo (CLI)" in started
    assert "2026-07-06 03:00 UTC (2h5m ago)" in started
    assert supervisor.status_summary().startswith("Checklist: running\n")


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
    supervisor.deactivate("close_on_rain")

    supervisor.reload_checklist()

    assert supervisor.engine.item("close_on_rain").active is True
    assert (
        "close_on_rain take their 'active' setting from the files"
        in (supervisor.notifier.messages[-1])
    )
    assert "close_on_rain" not in supervisor.status_summary()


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
