# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime
import logging

import yaml

from chimera_supervisor.core import checklist
from chimera_supervisor.core.engine import Engine

from .fakes import make_context


def make_engine(document, ctx=None):
    ctx = ctx or make_context()
    engine = Engine(ctx=ctx, store=ctx.flags)
    engine.load(checklist.parse_document(yaml.safe_load(document), "test"))
    return engine, ctx


def store_status(ctx, name, status):
    """Give an item a stored status, as an earlier cycle would."""
    ctx.flags.update_item(name, status, changed=False, now=ctx.utcnow())


def fail(*args):
    raise TimeoutError("no answer")


CLOSE_ON_DEW = """
close_on_dew:
  conditions:
    - condition: dome
      slit: open
    - condition: dew_gap
      below: 4
  responses:
    - action: dome
      do: close_slit
    - action: lock
      instrument: dome
      key: dew
"""


def test_responses_fire_only_on_status_change():
    engine, ctx = make_engine(CLOSE_ON_DEW)
    dome = ctx.domes[0]
    ctx.weather_stations[0].values.update(temperature=10.0, dew_point=8.0)

    # the first cycle records the status (slit closed: False)
    engine.run_cycle()
    assert dome.calls == []

    dome.slit_open = True
    engine.run_cycle()
    assert dome.calls == ["close_slit"]
    assert ctx.flags.has_key("dome", "dew")

    # next cycle: conditions now fail (slit closed) -> status flips back
    engine.run_cycle()
    assert dome.calls == ["close_slit"]

    # dome reopened somehow, dew still bad -> fires again (status changed)
    dome.slit_open = True
    engine.run_cycle()
    assert dome.calls == ["close_slit", "close_slit"]


def test_short_circuit_stops_at_first_failed_condition():
    engine, ctx = make_engine(CLOSE_ON_DEW)
    ctx.domes[0].slit_open = False  # first condition fails
    ctx.notifier.answers = []  # would explode if later conditions ran with asks
    engine.run_cycle()
    assert ctx.domes[0].calls == []


def test_run_always_fires_every_cycle():
    document = """
keep_closing:
  run: always
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: notify
      message: closing again
"""
    engine, ctx = make_engine(document)
    ctx.domes[0].slit_open = True
    engine.run_cycle()
    engine.run_cycle()
    assert ctx.notifier.messages.count("closing again") == 2


def test_on_error_abort_stops_response_list():
    document = """
open_up:
  on_error: abort
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: dome
      do: open_slit
    - action: notify
      message: should not happen
"""
    engine, ctx = make_engine(document)
    store_status(ctx, "open_up", False)
    # site flag UNSET -> open_slit raises ActionError -> abort
    engine.run_cycle()
    assert ctx.domes[0].calls == []
    assert "should not happen" not in ctx.notifier.messages


def test_on_error_continue_runs_remaining_responses():
    document = """
close_down:
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: robobs
      do: start
    - action: notify
      message: kept going
"""
    engine, ctx = make_engine(document)
    store_status(ctx, "close_down", False)
    ctx.robobs.clear()  # robobs action fails: none configured
    engine.run_cycle()
    assert "kept going" in ctx.notifier.messages


def test_inactive_items_are_skipped_but_runnable_manually():
    document = """
park:
  active: false
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: telescope
      do: park
"""
    engine, ctx = make_engine(document)
    ctx.telescopes[0].parked = False
    engine.run_cycle()
    assert not ctx.telescopes[0].parked

    assert "park" in engine.manual_items()
    assert engine.run_action("park") is True
    assert ctx.telescopes[0].parked


def test_manual_item_without_conditions_never_autoruns():
    document = """
procedure:
  responses:
    - action: notify
      message: manual only
"""
    engine, ctx = make_engine(document)
    engine.run_cycle()
    assert "manual only" not in ctx.notifier.messages
    assert engine.run_action("procedure")
    assert "manual only" in ctx.notifier.messages


def test_menu_hides_marked_items_and_event_hooks():
    document = """
procedure:
  responses:
    - action: notify
      message: hi
recovery:
  menu: false
  responses:
    - action: notify
      message: recover
on_scheduler_error:
  responses:
    - action: notify
      message: program failed
"""
    engine, ctx = make_engine(document)
    # the hook is not an operator procedure at all; `recovery` is one, it is
    # just kept off the buttons
    assert engine.manual_items() == ["procedure", "recovery"]
    assert engine.menu_items() == ["procedure"]
    # and nothing here runs by itself
    engine.run_cycle()
    assert ctx.notifier.messages == []
    assert engine.run_action("on_scheduler_error")
    assert "program failed" in ctx.notifier.messages


def test_safety_items_lists_the_marked_items():
    document = """
close:
  safety: true
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: dome
      do: close_slit
procedure:
  responses:
    - action: notify
      message: hi
"""
    engine, _ = make_engine(document)
    assert engine.safety_items() == ["close"]


def test_run_action_unknown_item():
    engine, _ = make_engine("x:\n  responses:\n    - action: stop_all\n")
    assert engine.run_action("nope") is False


def test_duration_condition_state_survives_engine_reload():
    document = """
reopen:
  conditions:
    - condition: wind_speed
      below: 10
      for: 1h
  responses:
    - action: unlock
      instrument: dome
      key: wind
"""
    engine, ctx = make_engine(document)
    ctx.weather_stations[0].values["wind_speed"] = 5.0
    engine.run_cycle()  # starts the clock, persisted in the store

    # simulate a restart: new engine over the same store
    engine2 = Engine(ctx=ctx, store=ctx.flags)
    engine2.load(checklist.parse_document(yaml.safe_load(document), "test"))
    assert ctx.flags.get_since("reopen", 0) is not None


def test_load_manual_runs_no_item_and_keeps_the_stored_state():
    engine, ctx = make_engine(CLOSE_ON_DEW)
    items = list(engine.items)
    store_status(ctx, "close_on_dew", False)
    dome = ctx.domes[0]
    dome.slit_open = True
    ctx.weather_stations[0].values.update(temperature=10.0, dew_point=8.0)
    engine.run_cycle()
    assert dome.calls == ["close_slit"]

    engine.load_manual([])
    dome.slit_open = True
    engine.run_cycle()
    assert dome.calls == ["close_slit"]
    assert ctx.flags.item_status("close_on_dew") is True

    # the stored status is still True, so the item does not run again
    engine.load(items)
    engine.run_cycle()
    assert dome.calls == ["close_slit"]
    # and it runs on the next change
    dome.slit_open = False
    engine.run_cycle()
    dome.slit_open = True
    engine.run_cycle()
    assert dome.calls == ["close_slit", "close_slit"]


def test_condition_crash_is_unknown_and_keeps_the_stored_status():
    engine, ctx = make_engine(CLOSE_ON_DEW)
    ctx.weather_stations[0].values.update(temperature=10.0, dew_point=8.0)
    ctx.domes.clear()  # the dome condition raises
    engine.run_cycle()  # must not raise
    assert ctx.flags.item_status("close_on_dew") is None

    store_status(ctx, "close_on_dew", False)
    before = ctx.flags.item_times("close_on_dew")
    advance(ctx, minutes=1)
    engine.run_cycle()
    assert ctx.flags.item_status("close_on_dew") is False
    assert ctx.flags.item_times("close_on_dew") == before


def test_a_raising_condition_gives_an_unknown_result():
    engine, ctx = make_engine(CLOSE_ON_DEW)
    ctx.weather_stations[0].values.update(temperature=10.0, dew_point=8.0)
    ctx.domes[0].is_slit_open = fail
    results = []
    engine.observer.check_complete = lambda item, cond, res: results.append(res)
    assert engine.evaluate_item(engine.item("close_on_dew")) is None
    assert results[0].passed is None
    assert "TimeoutError" in results[0].message


TIME_ONLY = """
evening:
  conditions:
    - condition: dome
      slit: closed
    - condition: time
      after: sunset
  responses:
    - action: notify
      message: evening
"""


def test_unknown_neither_fires_a_normal_item_nor_arms_it_again():
    engine, ctx = make_engine(TIME_ONLY)
    store_status(ctx, "evening", True)  # it fired already
    ctx.domes[0].is_slit_open = fail
    engine.run_cycle()
    assert ctx.flags.item_status("evening") is True

    del ctx.domes[0].is_slit_open  # the read works again
    engine.run_cycle()
    assert ctx.notifier.messages == []


def test_unknown_does_not_fire_an_armed_normal_item():
    engine, ctx = make_engine(TIME_ONLY)
    store_status(ctx, "evening", False)
    ctx.domes[0].is_slit_open = fail
    engine.run_cycle()
    assert ctx.notifier.messages == []
    assert ctx.flags.item_status("evening") is False


def test_a_failure_after_an_unknown_condition_fails_the_item():
    document = """
evening:
  conditions:
    - condition: dome
      slit: closed
    - condition: time
      before: sunset
  responses:
    - action: notify
      message: evening
"""
    engine, ctx = make_engine(document)
    ctx.domes[0].is_slit_open = fail
    assert engine.evaluate_item(engine.item("evening")) is False
    assert ctx.flags.item_status("evening") is False


SAFETY_CLOSE = """
close:
  safety: true
  conditions:
    - condition: dome
      slit: open
    - condition: time
      after: sunset
  responses:
    - action: notify
      message: closing
    - action: dome
      do: close_slit
"""


def test_a_safety_item_counts_unknown_as_a_pass():
    engine, ctx = make_engine(SAFETY_CLOSE)
    store_status(ctx, "close", False)
    ctx.domes[0].is_slit_open = fail
    engine.run_cycle()
    assert ctx.notifier.messages[0] == "closing"
    assert ctx.flags.item_status("close") is True


def test_a_safety_item_fires_on_an_unresolved_role_and_alerts():
    engine, ctx = make_engine(SAFETY_CLOSE)
    ctx.domes.clear()
    engine.run_cycle()
    assert "closing" in ctx.notifier.messages
    assert any("no instrument resolved" in m for m in ctx.notifier.messages)


def test_first_sight_records_a_normal_item_without_firing():
    engine, ctx = make_engine(TIME_ONLY)
    engine.run_cycle()
    assert ctx.notifier.messages == []
    assert ctx.flags.item_status("evening") is True

    engine.run_cycle()
    assert ctx.notifier.messages == []

    ctx.domes[0].slit_open = True
    engine.run_cycle()
    ctx.domes[0].slit_open = False
    engine.run_cycle()
    assert ctx.notifier.messages == ["evening"]


def test_first_sight_fires_a_safety_item():
    engine, ctx = make_engine(SAFETY_CLOSE)
    ctx.domes[0].slit_open = True
    engine.run_cycle()
    assert ctx.domes[0].calls == ["close_slit"]


def test_first_sight_does_not_change_run_always():
    document = """
keep_closing:
  run: always
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: notify
      message: closing again
"""
    engine, ctx = make_engine(document)
    ctx.domes[0].slit_open = True
    engine.run_cycle()
    assert ctx.notifier.messages == ["closing again"]


def test_an_unknown_result_is_logged_once_per_change(caplog):
    engine, ctx = make_engine(TIME_ONLY)
    ctx.domes[0].is_slit_open = fail
    with caplog.at_level(logging.INFO, logger=engine.log.name):
        engine.run_cycle()
        engine.run_cycle()
        del ctx.domes[0].is_slit_open
        engine.run_cycle()
        engine.run_cycle()
    unknown = [r for r in caplog.records if "result unknown" in r.getMessage()]
    assert len(unknown) == 1
    assert "TimeoutError('no answer')" in unknown[0].getMessage()
    assert sum("known again" in r.getMessage() for r in caplog.records) == 1


GATED_FOR = """
close_on_transparency_lock:
  conditions:
    - condition: dome
      slit: open
    - condition: transparency
      below: 40
      for: 30m
  responses:
    - action: dome
      do: close_slit
"""


def advance(ctx, **delta):
    """Move the site clock (and the stations stamped against it) forward."""
    later = ctx.site.ut() + datetime.timedelta(**delta)
    ctx.site._ut = later
    for station in ctx.weather_stations:
        station._ut = later


def test_for_timer_does_not_accumulate_behind_a_failing_condition():
    """opd-40 2026-07-25: `close_on_transparency_lock` fired ~1 min after the
    sky went bad because its `for: 30m` sat behind a flag gate and had not
    been evaluated - so its `since` was 6 h stale and the debounce was spent
    the instant the gate opened."""
    engine, ctx = make_engine(GATED_FOR)
    dome = ctx.domes[0]
    ctx.weather_stations[0].values["sky_transparency"] = 33.0

    # an earlier bad-sky episode with the gate OPEN arms the timer
    dome.slit_open = True
    engine.run_cycle()
    assert dome.calls == []
    assert ctx.flags.get_since("close_on_transparency_lock", 1) is not None

    # then the gate shuts for six hours - the armed timer must not keep aging
    dome.slit_open = False
    engine.run_cycle()
    advance(ctx, hours=6)
    engine.run_cycle()

    # gate opens again: the debounce starts NOW, it must not already be spent
    dome.slit_open = True
    engine.run_cycle()
    assert dome.calls == []

    # and it still has to run the full 30 m
    advance(ctx, minutes=29)
    engine.run_cycle()
    assert dome.calls == []

    advance(ctx, minutes=2)
    engine.run_cycle()
    assert dome.calls == ["close_slit"]
