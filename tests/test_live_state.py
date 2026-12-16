# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The ``scheduler`` and ``robobs`` conditions, read from the snapshot."""

import pytest
import yaml
from chimera.controllers.scheduler.states import State

from chimera_supervisor.core.checklist import parse_item
from chimera_supervisor.core.conditions import (
    SCHEDULER_STATES,
    TransientMemory,
    parse_condition,
)
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ConfigError, RoleUnavailableError

from .fakes import make_context


def setup():
    ctx = make_context()
    return Engine(ctx=ctx, store=ctx.flags), ctx


def evaluate(cfg, ctx):
    return parse_condition(cfg, "test").evaluate(ctx, TransientMemory())


def test_the_scheduler_states_are_those_of_the_core():
    assert SCHEDULER_STATES == tuple(state.value for state in State)


def test_scheduler_state_from_the_snapshot():
    engine, ctx = setup()
    ctx.schedulers[0].status = State.BUSY
    engine.take_snapshot()
    # the snapshot is the state of the cycle: a later change is not seen
    ctx.schedulers[0].status = "IDLE"

    assert evaluate({"condition": "scheduler", "state": "busy"}, ctx) == (
        True,
        "scheduler is BUSY",
    )
    assert evaluate({"condition": "scheduler", "state": "BUSY"}, ctx).passed
    assert evaluate({"condition": "scheduler", "state": ["idle", "Busy"]}, ctx).passed
    assert not evaluate(
        {"condition": "scheduler", "state": ["off", "idle"]}, ctx
    ).passed


@pytest.mark.parametrize("state", ["operating", "ready", ["idle", "running"], []])
def test_scheduler_refuses_unknown_states_at_load(state):
    with pytest.raises(ConfigError, match="condition: scheduler: state"):
        parse_condition({"condition": "scheduler", "state": state}, "test")


def test_scheduler_reads_a_bare_off_from_yaml():
    for text in ("state: off", "state: [off, idle]"):
        cfg = {"condition": "scheduler", **yaml.safe_load(text)}
        assert "OFF" in parse_condition(cfg, "test").states
    with pytest.raises(ConfigError, match="got True"):
        parse_condition({"condition": "scheduler", "state": True}, "test")


def test_scheduler_needs_a_state():
    with pytest.raises(ConfigError, match="missing required"):
        parse_condition({"condition": "scheduler"}, "test")


def test_an_unknown_scheduler_state_is_unknown():
    engine, ctx = setup()

    def fail():
        raise TimeoutError("no answer")

    ctx.schedulers[0].state = fail
    engine.take_snapshot()

    passed, message = evaluate({"condition": "scheduler", "state": "off"}, ctx)
    assert passed is None
    assert message == "scheduler state is unknown: TimeoutError: no answer"


def test_no_snapshot_is_unknown():
    _, ctx = setup()
    assert ctx.snapshot is None
    for cfg in (
        {"condition": "scheduler", "state": "off"},
        {"condition": "robobs", "running": False},
    ):
        passed, message = evaluate(cfg, ctx)
        assert passed is None
        assert "no snapshot" in message


def test_an_unconfigured_role_raises_like_the_other_conditions():
    _, ctx = setup()
    ctx.readers["schedulers"] = []
    ctx.readers["robobs"] = []
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
    with pytest.raises(RoleUnavailableError):
        evaluate({"condition": "scheduler", "state": "off"}, ctx)
    with pytest.raises(RoleUnavailableError):
        evaluate({"condition": "robobs", "running": True}, ctx)


def test_robobs_running_from_is_running():
    engine, ctx = setup()
    robobs = ctx.robobs[0]
    # the state text is not read: only is_running() decides
    robobs.status = "robstate=ON machine=IDLE"
    robobs.running = False
    engine.take_snapshot()
    assert evaluate({"condition": "robobs", "running": False}, ctx) == (
        True,
        "robobs is not running",
    )
    assert not evaluate({"condition": "robobs", "running": True}, ctx).passed

    robobs.running = True
    engine.take_snapshot()
    assert evaluate({"condition": "robobs", "running": "yes"}, ctx) == (
        True,
        "robobs is running",
    )


class _RobObsWithoutIsRunning:
    def state(self):
        return "robstate=OFF machine=IDLE"


def test_a_robobs_without_is_running_is_unknown():
    engine, ctx = setup()
    ctx.robobs = ctx.readers["robobs"] = [_RobObsWithoutIsRunning()]

    engine.take_snapshot()
    # the state text is not parsed instead
    passed, message = evaluate({"condition": "robobs", "running": False}, ctx)
    assert passed is None
    assert message.startswith("robobs state is unknown: AttributeError")


def test_robobs_needs_a_boolean():
    with pytest.raises(ConfigError, match="condition: robobs: running"):
        parse_condition({"condition": "robobs", "running": "maybe"}, "test")
    with pytest.raises(ConfigError, match="missing required"):
        parse_condition({"condition": "robobs"}, "test")


@pytest.mark.parametrize(
    "cfg",
    [
        {"condition": "scheduler", "state": "busy"},
        {"condition": "scheduler", "state": ["off", "idle"]},
        {"condition": "robobs", "running": True},
    ],
)
def test_round_trip(cfg):
    assert parse_condition(cfg, "test").to_config() == cfg


def test_an_item_fires_on_the_live_state():
    engine, ctx = setup()
    item = parse_item(
        "stop_robobs_while_the_queue_is_off",
        {
            "run": "always",
            "conditions": [
                {"condition": "scheduler", "state": ["off", "idle"]},
                {"condition": "robobs", "running": True},
            ],
            "responses": [{"action": "notify", "message": "robobs runs idle"}],
        },
        "test",
    )
    engine.load([item])
    ctx.schedulers[0].status = "OFF"
    ctx.robobs[0].running = True

    engine.run_cycle()

    assert ctx.notifier.messages == ["robobs runs idle"]
