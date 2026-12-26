# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The role flags hold only lock keys: nothing copies instrument state
into them, and the loader refuses the tests and writes of that state."""

import logging
from types import SimpleNamespace

import pytest
from chimera.controllers.scheduler.status import SchedulerStatus
from chimera.interfaces.telescope import TelescopeStatus

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core.actions import parse_action
from chimera_supervisor.core.conditions import TransientMemory, parse_condition
from chimera_supervisor.core.exceptions import (
    ActionError,
    ConfigError,
    StatusUpdateError,
)
from chimera_supervisor.core.flags import ROLE_FLAGS
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import make_context


class _RecordingStore(StateStore):
    """A state store that records every flag write."""

    def __init__(self):
        super().__init__(":memory:")
        self.writes: list[tuple[str, Flag]] = []

    def set_flag(self, instrument, flag):
        self.writes.append((instrument, flag))
        super().set_flag(instrument, flag)


def flag(instrument, test, value):
    return {"condition": "flag", "instrument": instrument, test: value}


# ----------------------------------------------------------------------
# the loader
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "use"),
    [
        (flag("scheduler", "is", "operating"), "condition: scheduler"),
        (flag("scheduler", "is_not", "operating"), "condition: scheduler"),
        (flag("scheduler", "is", "error"), "condition: scheduler"),
        (flag("scheduler", "is", "ready"), "condition: scheduler"),
        (flag("robobs", "is", "operating"), "condition: robobs"),
        (flag("robobs", "is_not", "operating"), "condition: robobs"),
        (flag("telescope", "is_not", "close"), "condition: telescope"),
        (flag("telescope", "is", "error"), "condition: telescope"),
    ],
)
def test_the_state_tests_of_the_live_roles_are_refused(cfg, use):
    with pytest.raises(ConfigError, match="holds no state") as error:
        parse_condition(cfg, "test")
    assert use in str(error.value)


@pytest.mark.parametrize("instrument", ["site", "dome", "camera"])
@pytest.mark.parametrize("value", ["operating", "error", "close", "unset"])
def test_site_and_dome_take_only_ready_and_lock(instrument, value):
    with pytest.raises(ConfigError, match="holds only lock keys"):
        parse_condition(flag(instrument, "is", value), "test")


def test_the_dome_refusal_names_the_dome_condition():
    with pytest.raises(ConfigError, match="use condition: dome"):
        parse_condition(flag("dome", "is", "close"), "test")


@pytest.mark.parametrize(
    "cfg",
    [
        flag("site", "is", "ready"),
        flag("dome", "is_not", "lock"),
        flag("site", "is", "lock"),
        flag("scheduler", "locked_with_key", "operator"),
        flag("robobs", "not_locked_with_key", "operator"),
        flag("SkyFlat", "is", "operating"),
        flag("weatherstations_01", "is_not", "close"),
    ],
)
def test_key_tests_and_free_form_flags_still_load(cfg):
    parse_condition(cfg, "test")


@pytest.mark.parametrize("instrument", ROLE_FLAGS)
def test_set_flag_on_a_role_is_refused(instrument):
    with pytest.raises(ConfigError, match="holds only lock keys and cannot be set"):
        parse_action(
            {"action": "set_flag", "instrument": instrument, "flag": "ready"}, "test"
        )


def test_set_flag_on_a_free_form_flag_still_loads():
    for name in ("SkyFlat", "weatherstations_02"):
        parse_action(
            {"action": "set_flag", "instrument": name, "flag": "close"}, "test"
        )


# ----------------------------------------------------------------------
# the store
# ----------------------------------------------------------------------


def test_a_role_flag_is_ready_while_it_holds_no_key():
    store = StateStore(":memory:")
    store.register_instrument("site")
    # a new state database: nothing has to make the site ready
    assert store.get_flag("site") == Flag.READY
    store.lock("site", "rain")
    assert store.get_flag("site") == Flag.LOCK
    store.unlock("site", "rain")
    assert store.get_flag("site") == Flag.READY


def test_a_stored_role_flag_value_is_not_read():
    # values that an earlier supervisor wrote stay in the database
    store = StateStore(":memory:")
    store._write_flag("scheduler", Flag.OPERATING)
    store._write_flag("dome", Flag.LOCK)  # a lock with no key
    assert store.get_flag("scheduler") == Flag.READY
    assert store.get_flag("dome") == Flag.READY
    assert store.can_open("dome")


def test_the_store_refuses_to_set_a_role_flag():
    store = StateStore(":memory:")
    with pytest.raises(StatusUpdateError, match="holds only lock keys"):
        store.set_flag("scheduler", Flag.OPERATING)


def test_the_site_flag_condition_passes_in_a_new_database():
    ctx = make_context()
    condition = parse_condition(flag("site", "is", "ready"), "test")
    assert condition.evaluate(ctx, TransientMemory()).passed


# ----------------------------------------------------------------------
# no copies of the state
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "cfg",
    [
        {"action": "dome", "do": "open_slit"},
        {"action": "dome", "do": "close_slit"},
        {"action": "telescope", "do": "unpark"},
        {"action": "telescope", "do": "park"},
        {"action": "scheduler", "do": "start"},
        {"action": "scheduler", "do": "stop"},
        {"action": "robobs", "do": "start"},
        {"action": "robobs", "do": "stop"},
        {"action": "camera", "do": "abort_exposure"},
    ],
)
def test_the_actions_write_no_flag(cfg):
    ctx = make_context(flags=_RecordingStore())
    ctx.domes[0].slit_open = cfg.get("do") == "close_slit"
    parse_action(cfg, "test").execute(ctx)
    assert ctx.flags.writes == []
    assert not any("flag" in message for message in ctx.notifier.messages)


def test_a_failed_queue_load_writes_no_flag(tmp_path):
    ctx = make_context(flags=_RecordingStore())
    action = parse_action(
        {"action": "configure_scheduler", "file": str(tmp_path / "missing.yaml")},
        "test",
    )
    with pytest.raises(ActionError):
        action.execute(ctx)
    assert ctx.flags.writes == []


def test_a_failed_close_writes_no_flag():
    ctx = make_context(flags=_RecordingStore())
    dome = ctx.domes[0]
    dome.slit_open = True

    def fail():
        raise TimeoutError("no answer")

    dome.close_slit = fail
    with pytest.raises(ActionError):
        parse_action({"action": "dome", "do": "close_slit"}, "test").execute(ctx)
    assert ctx.flags.writes == []


def _supervisor(store):
    supervisor = Supervisor.__new__(Supervisor)
    supervisor.store = store
    supervisor.notifier = RecordingNotifier()
    supervisor.log = logging.getLogger("test")
    supervisor.engine = SimpleNamespace(item=lambda name: object())
    supervisor.hooks = []
    supervisor._run_hook = supervisor.hooks.append
    return supervisor


def test_the_events_feed_broadcasts_and_hooks_but_no_flag():
    store = _RecordingStore()
    supervisor = _supervisor(store)

    supervisor._watch_park_complete()
    supervisor._watch_unpark_complete()
    supervisor._watch_tracking_stopped(TelescopeStatus.OBJECT_TOO_LOW)
    supervisor._watch_program_complete(1, SchedulerStatus.ERROR, "no camera")
    supervisor._watch_program_complete(2, SchedulerStatus.ABORTED, "aborted")
    supervisor._watch_program_complete(3, SchedulerStatus.OK)

    assert store.writes == []
    assert supervisor.notifier.messages == [
        "Telescope parked.",
        "Telescope unparked.",
        "Telescope tracking stopped: OBJECT_TOO_LOW",
        "Scheduler in ERROR: no camera",
        "aborted",
    ]
    assert supervisor.hooks == ["on_object_too_low", "on_scheduler_error"]
