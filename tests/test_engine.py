# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime
import logging

import pytest
import yaml

from chimera_supervisor.core import checklist
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import CheckAbortedError
from chimera_supervisor.persistence.state import StateStore

from .fakes import make_context


def make_engine(document, ctx=None):
    ctx = ctx or make_context()
    engine = Engine(ctx=ctx, store=ctx.flags)
    items = checklist.parse_document(yaml.safe_load(document), "test")
    checklist.call_groups(items)
    engine.load(items)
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
    # a key on the site -> open_slit raises ActionError -> abort
    ctx.flags.lock("site", "operator")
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


def notify_item(name, safety=False):
    return f"""
{name}:
  run: always
  safety: {"true" if safety else "false"}
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: notify
      message: {name}
"""


def test_a_cycle_runs_the_safety_items_first_whatever_their_file(tmp_path):
    (tmp_path / "a_procedures.yaml").write_text(
        notify_item("queue") + notify_item("flats")
    )
    (tmp_path / "b_weather.yaml").write_text(
        notify_item("close_on_rain", safety=True) + notify_item("unlock_rain")
    )
    (tmp_path / "c_dawn.yaml").write_text(notify_item("close_at_dawn", safety=True))
    ctx = make_context()
    engine = Engine(ctx=ctx, store=ctx.flags)
    engine.load(checklist.load_directory(tmp_path).items)

    engine.run_cycle()

    assert ctx.notifier.messages == [
        "close_on_rain",
        "close_at_dawn",
        "queue",
        "flats",
        "unlock_rain",
    ]
    # the order of the items as loaded does not change
    assert [item.name for item in engine.items][:2] == ["queue", "flats"]


def test_run_action_unknown_item():
    engine, _ = make_engine(
        "x:\n  responses:\n    - action: notify\n      message: x\n"
    )
    assert engine.run_action("nope") is False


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
    ctx.readers["domes"] = []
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
    engine.take_snapshot()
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
    engine.take_snapshot()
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


def test_a_safety_item_fires_on_an_unresolved_role_and_alerts():
    engine, ctx = make_engine(SAFETY_CLOSE)
    ctx.domes.clear()
    ctx.readers["domes"] = []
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
    assert "dome slit is unknown: TimeoutError: no answer" in unknown[0].getMessage()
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


FAILING_CLOSE = """
close:
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: dome
      do: close_slit
    - action: notify
      message: closed
"""


def failing_close(ctx):
    """Make the dome refuse to close; return the list of its tries."""
    tries = []

    def close_slit():
        tries.append(ctx.utcnow())
        raise TimeoutError("no answer")

    ctx.domes[0].close_slit = close_slit
    return tries


def cycles_with_tries(engine, ctx, tries, cycles, **step):
    """Run cycles, moving the clock by ``step``; return the cycle numbers
    (from 1) in which the item tried its responses."""
    tried = []
    for cycle in range(1, cycles + 1):
        count = len(tries)
        engine.run_cycle()
        if len(tries) > count:
            tried.append(cycle)
        advance(ctx, **step)
    return tried


def test_a_failed_close_fires_again_after_the_backoff():
    engine, ctx = make_engine(FAILING_CLOSE)
    store_status(ctx, "close", False)
    ctx.domes[0].slit_open = True
    tries = failing_close(ctx)
    tried = cycles_with_tries(engine, ctx, tries, 24, seconds=10)
    # waits of 1, 2, 4 and then 8 cycles
    assert tried == [1, 2, 4, 8, 16, 24]
    # on_error: continue ran the notify, but the item is not done
    assert ctx.notifier.messages.count("closed") == 6
    assert ctx.flags.item_status("close") is False


def test_the_backoff_is_at_most_ten_minutes():
    engine, ctx = make_engine(FAILING_CLOSE)
    store_status(ctx, "close", False)
    ctx.domes[0].slit_open = True
    tries = failing_close(ctx)
    tried = cycles_with_tries(engine, ctx, tries, 13, minutes=4)
    # after the third failure, 3 cycles of 4 min pass the 10 min limit
    assert tried == [1, 2, 4, 7, 10, 13]


def test_a_failure_streak_alerts_once_and_once_more_on_success():
    engine, ctx = make_engine(FAILING_CLOSE)
    store_status(ctx, "close", False)
    dome = ctx.domes[0]
    dome.slit_open = True
    tries = failing_close(ctx)
    cycles_with_tries(engine, ctx, tries, 8, seconds=10)
    assert len(tries) == 4
    failed = [m for m in ctx.notifier.messages if "a response failed" in m]
    assert len(failed) == 1

    del dome.close_slit  # the dome closes again
    cycles_with_tries(engine, ctx, tries, 9, seconds=10)
    assert dome.calls == ["close_slit"]
    succeeded = [m for m in ctx.notifier.messages if "succeeded again" in m]
    assert succeeded == ["[close] responses succeeded again (failed tries before: 4)"]
    assert ctx.flags.item_status("close") is False  # slit closed now

    # a new streak alerts again
    dome.slit_open = True
    tries = failing_close(ctx)
    engine.run_cycle()
    failed = [m for m in ctx.notifier.messages if "a response failed" in m]
    assert len(failed) == 2


def test_success_clears_the_backoff():
    document = """
start_robobs:
  run: always
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: robobs
      do: start
"""
    engine, ctx = make_engine(document)
    tries = []
    engine.observer.response_begin = lambda item, response: tries.append(item)
    robobs = ctx.robobs.pop()  # the start fails with no robobs
    assert cycles_with_tries(engine, ctx, tries, 4, seconds=10) == [1, 2, 4]
    ctx.robobs.append(robobs)
    assert cycles_with_tries(engine, ctx, tries, 6, seconds=10) == [4, 5, 6]
    assert engine._retries == {}

    # the next failure is a first failure again: retried in the next cycle
    ctx.robobs.clear()
    assert cycles_with_tries(engine, ctx, tries, 2, seconds=10) == [1, 2]


def test_the_backoff_clears_when_the_conditions_stop_holding():
    engine, ctx = make_engine(FAILING_CLOSE)
    store_status(ctx, "close", False)
    dome = ctx.domes[0]
    dome.slit_open = True
    tries = failing_close(ctx)
    cycles_with_tries(engine, ctx, tries, 4, seconds=10)  # three failures
    dome.slit_open = False  # closed by hand
    engine.run_cycle()
    dome.slit_open = True
    assert cycles_with_tries(engine, ctx, tries, 2, seconds=10) == [1, 2]


def test_a_failed_safety_item_fires_again_on_first_sight():
    document = """
close:
  safety: true
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: dome
      do: close_slit
"""
    engine, ctx = make_engine(document)
    ctx.domes[0].slit_open = True
    tries = failing_close(ctx)
    assert cycles_with_tries(engine, ctx, tries, 2, seconds=10) == [1, 2]
    assert ctx.flags.item_status("close") is None


UNLOCK_WIND = """
unlock_wind:
  conditions:
    - condition: wind_speed
      below: 10
      for: 1h
  responses:
    - action: unlock
      instrument: dome
      key: wind
"""


def test_for_streak_restarts_after_a_restart(tmp_path):
    path = tmp_path / "state.db"
    engine, ctx = make_engine(UNLOCK_WIND, make_context(flags=StateStore(path)))
    ctx.flags.lock("dome", "wind")
    ctx.weather_stations[0].values["wind_speed"] = 5.0
    engine.run_cycle()  # the streak starts
    advance(ctx, minutes=50)
    engine.run_cycle()
    assert ctx.flags.has_key("dome", "wind")

    # restart: a new store over the same file, and a new engine
    ctx.flags.close()
    ctx.flags = StateStore(path)
    engine = Engine(ctx=ctx, store=ctx.flags)
    engine.load(checklist.parse_document(yaml.safe_load(UNLOCK_WIND), "test"))

    # 70 min after the first calm tick, but only 20 min after the restart
    advance(ctx, minutes=20)
    engine.run_cycle()
    assert ctx.flags.has_key("dome", "wind")

    advance(ctx, minutes=59)
    engine.run_cycle()
    assert ctx.flags.has_key("dome", "wind")

    advance(ctx, minutes=2)
    engine.run_cycle()
    assert not ctx.flags.has_key("dome", "wind")


UNLOCK_RAIN = """
unlock_rain:
  conditions:
    - condition: rain
      state: dry
      for: 30m
  responses:
    - action: unlock
      instrument: dome
      key: rain
"""


def test_for_streak_restarts_after_a_tick_without_fresh_data():
    engine, ctx = make_engine(UNLOCK_RAIN)
    station = ctx.weather_stations[0]
    ctx.flags.lock("dome", "rain")
    station.values["raining"] = True
    engine.run_cycle()

    # the station is stale for 40 min, and its first fresh reading is dry
    station.stale = True
    advance(ctx, minutes=40)
    engine.run_cycle()
    station.stale = False
    station.values["raining"] = False
    engine.run_cycle()
    assert ctx.flags.has_key("dome", "rain")

    advance(ctx, minutes=29)
    engine.run_cycle()
    assert ctx.flags.has_key("dome", "rain")

    advance(ctx, minutes=2)
    engine.run_cycle()
    assert not ctx.flags.has_key("dome", "rain")


def test_an_engine_can_run_only_the_safety_items_or_only_the_others():
    engine, ctx = make_engine(notify_item("queue") + notify_item("close", safety=True))
    engine.safety = True
    engine.run_cycle()
    assert ctx.notifier.messages == ["close"]
    engine.safety = False
    engine.run_cycle()
    assert ctx.notifier.messages == ["close", "queue"]


SAFETY_CLOSE_WITH_PHOTO = """
close:
  safety: true
  on_error: {on_error}
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: run_script
      path: /bin/true
    - action: dome
      do: close_slit
    - action: send_photo
      url: http://camera/dome.jpg
    - action: notify
      message: closed
"""


def test_a_hand_off_takes_the_responses_that_can_take_long():
    engine, ctx = make_engine(SAFETY_CLOSE_WITH_PHOTO.format(on_error="continue"))
    handed = []
    engine.hand_off = lambda item, responses: handed.append(
        (item.name, [r.kind for r in responses])
    )
    ctx.domes[0].slit_open = True
    engine.run_cycle()
    assert ctx.domes[0].calls == ["close_slit"]
    assert ctx.notifier.messages[-1] == "closed"
    assert ctx.notifier.photos == []
    assert handed == [("close", ["run_script", "send_photo"])]


SAFETY_STOP_FROM_A_GROUP = """
stop_and_restart:
  responses:
    - action: robobs
      do: stop
    - action: robobs
      do: start
    - action: scheduler
      do: stop
    - action: scheduler
      do: start
    - action: camera
      do: abort_exposure
    - action: fan
      do: switch_off
      fan: /Fan/0
close:
  safety: true
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: procedure
      item: stop_and_restart
    - action: dome
      do: close_slit
    - action: lock
      instrument: dome
      key: wind
"""


def test_a_hand_off_takes_the_responses_by_kind_and_do():
    """The stops run on the safety loop, also when they come from a group,
    and the starts and the fans go to the main loop."""
    engine, ctx = make_engine(SAFETY_STOP_FROM_A_GROUP)
    handed = []
    engine.hand_off = lambda item, responses: handed.append(
        [(r.kind, r.do) for r in responses]
    )
    ctx.domes[0].slit_open = True
    ctx.cameras[0].exposing = True
    engine.run_cycle()
    assert ctx.robobs[0].calls == ["stop"]
    assert ctx.schedulers[0].calls == ["stop"]
    assert ctx.cameras[0].calls == ["abort_exposure"]
    assert ctx.domes[0].calls == ["close_slit"]
    assert ctx.flags.has_key("dome", "wind")
    assert handed == [
        [("robobs", "start"), ("scheduler", "start"), ("fan", "switch_off")]
    ]


def test_nothing_is_handed_off_after_an_abort():
    engine, ctx = make_engine(SAFETY_CLOSE_WITH_PHOTO.format(on_error="abort"))
    handed = []
    engine.hand_off = lambda item, responses: handed.append(responses)
    failing_close(ctx)
    ctx.domes[0].slit_open = True
    engine.run_cycle()
    assert handed == []
    assert ctx.notifier.messages[-1].startswith("[close] a response failed")


def test_a_response_with_a_longer_timeout_of_its_own_gets_a_longer_deadline():
    engine, _ = make_engine(
        """
procedure:
  responses:
    - action: run_script
      path: make_queue
      timeout: 20m
    - action: run_script
      path: check
      timeout: 30s
    - action: notify
      message: done
"""
    )
    engine.response_deadline = 900.0
    long_script, short_script, notify = engine.item("procedure").responses
    assert engine.deadline(long_script) == 20 * 60 + 60
    assert engine.deadline(short_script) == 900.0
    assert engine.deadline(notify) == 900.0


OPEN_UP = """
open_up:
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: notify
      message: first
    - action: notify
      message: second
"""


def test_a_stop_during_a_response_ends_the_item():
    engine, ctx = make_engine(OPEN_UP)
    store_status(ctx, "open_up", False)
    broadcast = ctx.notifier.broadcast

    def stop_during(message):
        broadcast(message)
        engine.abort()  # the checklist is stopped while this response runs

    ctx.notifier.broadcast = stop_during
    with pytest.raises(CheckAbortedError):
        engine.run_cycle()
    assert ctx.notifier.messages == ["first"]
    # the item did not finish, so the next cycle runs it again from the start
    assert ctx.flags.item_status("open_up") is False

    ctx.notifier.broadcast = broadcast
    with pytest.raises(CheckAbortedError):
        engine.run_cycle()  # run_cycle() keeps the stop
    engine.must_stop.clear()  # the loop clears it before the next cycle
    engine.run_cycle()
    assert ctx.notifier.messages == ["first", "first", "second"]


def test_a_yes_that_comes_after_a_stop_runs_no_response():
    engine, ctx = make_engine(
        """
open_up:
  conditions:
    - condition: ask_operator
      question: open the dome?
  responses:
    - action: notify
      message: opening
"""
    )
    store_status(ctx, "open_up", False)

    def yes_after_a_stop(question, timeout):
        engine.abort()  # the checklist is stopped while the question is open
        return "yes"

    ctx.notifier.ask = yes_after_a_stop
    with pytest.raises(CheckAbortedError):
        engine.run_cycle()
    assert "opening" not in ctx.notifier.messages


def test_a_stop_during_a_safety_response_hands_nothing_off():
    engine, ctx = make_engine(SAFETY_CLOSE_WITH_PHOTO.format(on_error="continue"))
    handed = []
    engine.hand_off = lambda item, responses: handed.append(responses)
    dome = ctx.domes[0]
    close_slit = dome.close_slit

    def stop_during_the_close():
        close_slit()
        engine.abort()

    dome.close_slit = stop_during_the_close
    dome.slit_open = True
    with pytest.raises(CheckAbortedError):
        engine.run_cycle()
    assert dome.calls == ["close_slit"]
    assert "closed" not in ctx.notifier.messages
    assert handed == []


def test_a_manual_run_ignores_a_stop():
    # must_stop stays set while the checklist is stopped, and /run must work
    engine, ctx = make_engine(OPEN_UP)
    engine.abort()

    assert engine.run_action("open_up") is True
    assert ctx.notifier.messages == ["first", "second"]
