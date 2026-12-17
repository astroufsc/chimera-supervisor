# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The failure paths: reads and commands that raise or hang, weather
stamped too old or in the future, and NaN values.

These tests record what the code does now when an instrument fails, so a
change of that behavior shows up as a changed assertion here.
"""

import datetime

import pytest
import yaml
from chimera.core.exceptions import RequestTimeoutException

from chimera_supervisor.core import checklist
from chimera_supervisor.core.actions import parse_action
from chimera_supervisor.core.conditions import TransientMemory, parse_condition
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ActionError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag

from .fakes import FakeDome, FakeWeatherStation, make_context


def make_engine(document, ctx=None):
    ctx = ctx or make_context()
    engine = Engine(ctx=ctx, store=ctx.flags)
    items = checklist.parse_document(yaml.safe_load(document), "test")
    checklist.call_groups(items)
    engine.load(items)
    return engine, ctx


def evaluate(cfg, ctx, memory=None):
    """Read the snapshot of the fakes, then evaluate one condition."""
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
    return parse_condition(cfg, "test").evaluate(ctx, memory or TransientMemory())


def add_station(ctx, station):
    """One more weather station, for the commands and the reads."""
    ctx.weather_stations.append(station)
    ctx.readers["weather_stations"].append(station)


def advance(ctx, **delta):
    """Move the site clock, and the stations stamped against it, forward."""
    later = ctx.site.ut() + datetime.timedelta(**delta)
    ctx.site._ut = later
    for station in ctx.weather_stations:
        station._ut = later


def break_method(fake, method, how):
    if how == "raise":
        fake.fail(method, OSError("device error"))
    else:
        fake.hang(method)


# ----------------------------------------------------------------------
# the fakes
# ----------------------------------------------------------------------


def test_a_failed_method_changes_nothing_until_healed():
    dome = FakeDome()
    dome.fail("open_slit")
    with pytest.raises(RuntimeError, match="open_slit failed"):
        dome.open_slit()
    dome.hang("is_slit_open")
    with pytest.raises(RequestTimeoutException):
        dome.is_slit_open()
    assert not dome.slit_open
    assert dome.calls == []
    assert dome.failed == ["open_slit", "is_slit_open"]

    dome.heal("open_slit")
    dome.heal("is_slit_open")
    dome.open_slit()
    assert dome.is_slit_open()
    with pytest.raises(AttributeError):
        dome.fail("no_such_method")


def test_station_timestamp_age():
    station = FakeWeatherStation()
    assert station.get_last_measurement_time() == station._ut.isoformat()
    station.age = -datetime.timedelta(minutes=5)
    stamp = datetime.datetime.fromisoformat(station.get_last_measurement_time())
    assert stamp - station._ut == datetime.timedelta(minutes=5)


# ----------------------------------------------------------------------
# dome and telescope commands
# ----------------------------------------------------------------------


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_slit_read_still_sends_the_close(how):
    """A failed slit read leaves the state unknown, so the close is sent."""
    ctx = make_context()
    dome = ctx.domes[0]
    dome.slit_open = True
    break_method(dome, "is_slit_open", how)

    parse_action({"action": "dome", "do": "close_slit"}, "test").execute(ctx)

    assert dome.failed == ["is_slit_open"]
    assert dome.calls == ["close_slit"]
    assert not dome.slit_open
    assert ctx.flags.get_flag("dome") == Flag.READY


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_close_command(how):
    """A failed close writes no flag: the dome flag holds only lock keys."""
    ctx = make_context()
    dome = ctx.domes[0]
    dome.slit_open = True
    break_method(dome, "close_slit", how)

    with pytest.raises(ActionError):
        parse_action({"action": "dome", "do": "close_slit"}, "test").execute(ctx)

    assert dome.failed == ["close_slit"]
    assert dome.slit_open
    assert ctx.flags.get_flag("dome") == Flag.READY


def test_hung_telescope_command_is_an_action_error_that_names_the_telescope():
    """The proxy's timeout of a telescope command reaches the engine as the
    failure of that telescope."""
    ctx = make_context()
    ctx.telescopes[0].hang("close_cover")
    with pytest.raises(ActionError, match="telescope 1: no response for close_cover"):
        parse_action({"action": "telescope", "do": "close_cover"}, "test").execute(ctx)


def test_a_stop_group_tries_every_step_when_each_one_hangs():
    """The item fails, so the backoff runs the stop again."""
    engine, ctx = make_engine(STOP_OBSERVING + "close:\n  responses:\n" + CALL)
    robobs, scheduler = ctx.robobs[0], ctx.schedulers[0]
    telescope, camera = ctx.telescopes[0], ctx.cameras[0]
    robobs.hang("stop")
    scheduler.hang("stop")
    telescope.hang("is_tracking")
    camera.hang("abort_exposure")

    assert engine.run_responses(engine.item("close")) is False

    assert robobs.failed == ["stop"]
    assert scheduler.failed == ["stop"]
    assert telescope.failed == ["is_tracking"]
    assert camera.failed == ["abort_exposure"]
    # no flag records the stop
    assert ctx.flags.get_flag("robobs") == Flag.READY
    assert ctx.flags.get_flag("scheduler") == Flag.READY


# ----------------------------------------------------------------------
# the engine
# ----------------------------------------------------------------------

STOP_OBSERVING = """
stop_observing:
  responses:
    - action: robobs
      do: stop
    - action: scheduler
      do: stop
    - action: telescope
      do: stop_tracking
    - action: camera
      do: abort_exposure
"""

CALL = """\
    - action: procedure
      item: stop_observing
"""

CLOSE_ON_HUMIDITY = (
    STOP_OBSERVING
    + """
close_on_humidity:
  safety: true
  conditions:
    - condition: humidity
      above: 85
    - condition: flag
      instrument: dome
      not_locked_with_key: humidity
  responses:
"""
    + CALL
    + """\
    - action: telescope
      do: close_cover
    - action: dome
      do: close_slit
    - action: lock
      instrument: dome
      key: humidity
"""
)

CLOSE_WHILE_LOCKED = """
close_while_locked:
  safety: true
  run: always
  conditions:
    - condition: dome
      slit: open
    - condition: flag
      instrument: dome
      locked_with_any: [humidity]
  responses:
    - action: dome
      do: close_slit
"""


def store_status(ctx, name, status):
    """Give an item a stored status, as an earlier cycle would."""
    ctx.flags.update_item(name, status, changed=False, now=ctx.utcnow())


def close_on_wind(safety):
    return f"""
close_on_wind:
  safety: {"true" if safety else "false"}
  conditions:
    - condition: dome
      slit: open
    - condition: wind_speed
      above: 16
  responses:
    - action: dome
      do: close_slit
"""


def test_failed_latched_close_is_not_sent_again_by_its_item():
    """The lock that the responses set makes the item's own guard false, so
    the item stops holding, and it does not send the close again while the
    dome stays open."""
    engine, ctx = make_engine(CLOSE_ON_HUMIDITY)
    dome = ctx.domes[0]
    dome.slit_open = True
    ctx.weather_stations[0].values["humidity"] = 95.0
    dome.fail("close_slit")

    for _ in range(3):
        engine.run_cycle()

    assert dome.failed == ["close_slit"]
    assert dome.slit_open
    assert ctx.flags.has_key("dome", "humidity")
    assert ctx.flags.item_status("close_on_humidity") is False


def test_failed_latched_close_is_sent_again_while_the_key_is_held():
    """An item over the lock key holds while the dome is open, so it sends
    the close again after the backoff until the dome closes."""
    engine, ctx = make_engine(CLOSE_ON_HUMIDITY + CLOSE_WHILE_LOCKED)
    dome = ctx.domes[0]
    dome.slit_open = True
    ctx.weather_stations[0].values["humidity"] = 95.0
    dome.fail("close_slit")

    for _ in range(4):
        engine.run_cycle()

    # the close item, then close_while_locked in the same cycle and after
    # 1 and 2 more cycles
    assert dome.failed == ["close_slit"] * 4
    assert dome.slit_open

    dome.heal("close_slit")
    for _ in range(4):
        engine.run_cycle()
    assert dome.calls == ["close_slit"]
    assert not dome.slit_open
    assert ctx.flags.has_key("dome", "humidity")


def test_failed_close_without_a_lock_is_sent_again():
    """Without a lock the conditions stay true, and the item is not done
    until its close succeeds: it fires again after 1, 2, 4 and 8 cycles."""
    engine, ctx = make_engine(close_on_wind(safety=True))
    dome = ctx.domes[0]
    dome.slit_open = True
    ctx.weather_stations[0].values["wind_speed"] = 20.0
    dome.hang("close_slit")

    for _ in range(4):
        engine.run_cycle()

    assert dome.failed == ["close_slit"] * 3
    assert dome.slit_open
    assert ctx.flags.item_status("close_on_wind") is None

    dome.heal("close_slit")
    for _ in range(4):
        engine.run_cycle()
    assert dome.calls == ["close_slit"]
    assert not dome.slit_open
    assert ctx.flags.item_status("close_on_wind") is True


def test_hung_command_does_not_stop_the_rest_of_a_close():
    """With ``on_error: continue`` a response that fails, or hangs, is
    logged and the next one runs."""
    engine, ctx = make_engine(CLOSE_ON_HUMIDITY)
    dome, telescope = ctx.domes[0], ctx.telescopes[0]
    dome.slit_open = True
    telescope.cover_open = True
    ctx.weather_stations[0].values["humidity"] = 95.0
    telescope.hang("close_cover")

    engine.run_cycle()

    assert telescope.failed == ["close_cover"]
    assert dome.calls == ["close_slit"]
    assert not dome.slit_open
    assert ctx.flags.has_key("dome", "humidity")


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_guard_read_keeps_a_normal_item_as_it_was(how):
    """A failed read in the snapshot is unknown, so a normal item neither
    fires nor rewrites its stored status while the read fails. It fires on
    the first cycle after the read works again."""
    engine, ctx = make_engine(close_on_wind(safety=False))
    store_status(ctx, "close_on_wind", False)
    dome = ctx.domes[0]
    dome.slit_open = True
    ctx.weather_stations[0].values["wind_speed"] = 20.0
    break_method(dome, "is_slit_open", how)

    engine.run_cycle()
    engine.run_cycle()
    assert dome.calls == []
    assert ctx.flags.item_status("close_on_wind") is False

    dome.heal("is_slit_open")
    engine.run_cycle()
    assert dome.calls == ["close_slit"]


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_guard_read_fires_a_safety_close(how):
    """A safety item counts the unknown result as a pass, and the close
    after a failed read is sent."""
    engine, ctx = make_engine(close_on_wind(safety=True))
    dome = ctx.domes[0]
    dome.slit_open = True
    ctx.weather_stations[0].values["wind_speed"] = 20.0
    break_method(dome, "is_slit_open", how)

    engine.run_cycle()
    assert dome.calls == ["close_slit"]
    assert not dome.slit_open
    assert ctx.flags.item_status("close_on_wind") is True


def test_a_time_item_asks_the_site_for_no_sun_event():
    """The events come from the supervisor's own sun, so a site that hangs
    on everything but its clock changes nothing."""
    document = """
evening:
  conditions:
    - condition: time
      after: sunset
  responses:
    - action: notify
      message: evening
"""
    engine, ctx = make_engine(document)
    store_status(ctx, "evening", False)
    engine.run_cycle()
    assert ctx.notifier.messages == ["evening"]

    for method in ("latitude_in_degs", "longitude_in_degs", "altitude_in_m"):
        ctx.site.hang(method)
    engine.run_cycle()
    assert ctx.flags.item_status("evening") is True
    assert ctx.notifier.messages == ["evening"]
    assert ctx.site.failed == []


def test_failed_site_clock_skips_every_item():
    """The engine reads the clock before an item's conditions, outside their
    error handling: the item is skipped and its status is not stored."""
    engine, ctx = make_engine(CLOSE_ON_HUMIDITY)
    ctx.domes[0].slit_open = True
    ctx.weather_stations[0].values["humidity"] = 95.0
    ctx.site.hang("ut")

    engine.run_cycle()  # does not raise

    assert ctx.domes[0].calls == []
    assert ctx.flags.item_status("close_on_humidity") is None

    ctx.site.heal("ut")
    engine.run_cycle()
    assert ctx.domes[0].calls == ["close_slit"]


# ----------------------------------------------------------------------
# weather data
# ----------------------------------------------------------------------

HEALTHY = {"condition": "weather_station", "station": 0, "state": "ok"}


def test_station_is_stale_at_the_maximum_age():
    ctx = make_context()
    station = ctx.weather_stations[0]
    station.age = ctx.max_weather_age - datetime.timedelta(seconds=1)
    assert evaluate(HEALTHY, ctx).passed
    station.age = ctx.max_weather_age
    assert not evaluate(HEALTHY, ctx).passed


def test_future_timestamp_is_fresh_only_up_to_two_minutes_ahead():
    """A measurement stamped up to 2 min ahead of the cycle is fresh. One
    stamped further ahead is not, and its values are not used."""
    ctx = make_context()
    station = ctx.weather_stations[0]
    station.values["humidity"] = 60.0
    station.age = -datetime.timedelta(minutes=2)
    assert evaluate(HEALTHY, ctx).passed
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed is False

    station.age = -datetime.timedelta(days=1)
    assert not evaluate(HEALTHY, ctx).passed
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed is None


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_timestamp_read_counts_as_stale(how):
    ctx = make_context()
    break_method(ctx.weather_stations[0], "get_last_measurement_time", how)
    assert not evaluate(HEALTHY, ctx).passed
    # with no fresh station every threshold is unknown
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed is None
    assert (
        evaluate({"condition": "humidity", "below": 85, "for": "15m"}, ctx).passed
        is None
    )


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_value_read_leaves_the_other_stations(how):
    ctx = make_context()
    ctx.weather_stations[0].values["humidity"] = 60.0
    break_method(ctx.weather_stations[0], "humidity", how)
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed is None

    add_station(ctx, FakeWeatherStation(humidity=60.0))
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed is False


def test_the_unsafe_extreme_of_the_fresh_stations_decides():
    """The highest humidity of the fresh stations gives the value, and rain
    at any of them is rain."""
    ctx = make_context()
    ctx.weather_stations[0].values.update(humidity=60.0, raining=False)
    add_station(ctx, FakeWeatherStation(humidity=97.0, raining=True))
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed


def test_nan_on_every_quantity_counts_as_no_data():
    ctx = make_context()
    ctx.weather_stations[0].values.update(
        humidity=float("nan"),
        temperature=float("nan"),
        wind_speed=float("nan"),
        dew_point=float("nan"),
        sky_transparency=float("nan"),
    )
    for kind in ("humidity", "wind_speed", "transparency", "dew_point", "dew_gap"):
        assert evaluate({"condition": kind, "above": 0}, ctx).passed is None, kind
        cfg = {"condition": kind, "above": 0, "for": "1m"}
        assert evaluate(cfg, ctx).passed is None, kind


def test_nan_temperature_makes_the_dew_gap_unknown():
    ctx = make_context()
    ctx.weather_stations[0].values["temperature"] = float("nan")
    # the temperature is unknown, so the station gives no dew gap
    assert evaluate({"condition": "dew_gap", "below": 4}, ctx).passed is None
    assert evaluate({"condition": "dew_gap", "above": 4}, ctx).passed is None


@pytest.mark.parametrize("how", ["raise", "hang"])
def test_failed_rain_read_counts_as_no_sensor(how):
    ctx = make_context()
    break_method(ctx.weather_stations[0], "is_raining", how)
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed is None
    assert evaluate({"condition": "rain", "state": "dry"}, ctx).passed is None

    add_station(ctx, FakeWeatherStation(raining=False))
    assert evaluate({"condition": "rain", "state": "dry"}, ctx).passed


def test_dry_streak_restarts_after_a_stale_gap():
    """With no fresh data a ``for:`` condition is unknown and forgets its
    start time, so the streak starts again at the first dry reading after
    the gap."""
    ctx = make_context()
    memory = TransientMemory()
    cfg = {"condition": "rain", "state": "dry", "for": "30m"}
    station = ctx.weather_stations[0]

    station.values["raining"] = True
    assert not evaluate(cfg, ctx, memory).passed

    advance(ctx, minutes=31)
    station.stale = True
    assert evaluate(cfg, ctx, memory).passed is None
    assert memory.get() is None

    station.stale = False
    station.values["raining"] = False
    assert not evaluate(cfg, ctx, memory).passed
    advance(ctx, minutes=30)
    assert evaluate(cfg, ctx, memory).passed
