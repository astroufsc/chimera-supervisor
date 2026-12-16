# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Which checklist hook an abnormal tracking stop runs."""

import pytest
import yaml
from chimera.interfaces.telescope import TelescopeStatus

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core import checklist
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.notification import RecordingNotifier

from .fakes import make_context

HOOKS = """
on_object_too_low:
  responses:
    - action: notify
      message: too low
on_tracking_error:
  responses:
    - action: robobs
      do: abort
      reason: telescope tracking error
"""


@pytest.fixture
def supervisor():
    sup = Supervisor()
    ctx = make_context()
    sup.store = ctx.flags
    sup.notifier = RecordingNotifier()
    sup.engine = Engine(ctx=ctx, store=ctx.flags)
    sup.engine.load(checklist.parse_document(yaml.safe_load(HOOKS), "test"))
    sup.hooks = []
    sup._run_hook = sup.hooks.append
    return sup


@pytest.mark.parametrize(
    "status,hooks",
    [
        (TelescopeStatus.OK, []),
        (TelescopeStatus.ABORTED, []),
        (TelescopeStatus.OBJECT_TOO_LOW, ["on_object_too_low"]),
        (TelescopeStatus.ERROR, ["on_tracking_error"]),
        (TelescopeStatus.OBJECT_TOO_HIGH, ["on_tracking_error"]),
    ],
)
def test_each_abnormal_stop_runs_its_hook(supervisor, status, hooks):
    supervisor._watch_tracking_stopped(status)
    assert supervisor.hooks == hooks
    if status != TelescopeStatus.OK:
        assert supervisor.notifier.messages == [f"Telescope tracking stopped: {status}"]


def test_a_tracking_error_without_the_hook_only_broadcasts(supervisor):
    document = "on_object_too_low:\n  responses:\n    - action: stop_all\n"
    supervisor.engine.load(checklist.parse_document(yaml.safe_load(document), "test"))
    supervisor._watch_tracking_stopped(TelescopeStatus.ERROR)
    assert supervisor.hooks == []
    assert supervisor.notifier.messages == [
        f"Telescope tracking stopped: {TelescopeStatus.ERROR}"
    ]


def test_the_tracking_error_hook_aborts_the_robobs_program(supervisor):
    hook = supervisor.engine.item("on_tracking_error")
    # an event hook, not an operator procedure
    assert not hook.manual
    assert supervisor.engine.run_action("on_tracking_error")
    assert supervisor.engine.ctx.robobs[0].calls == ["abort:telescope tracking error"]
