# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime
import logging

import pytest
import yaml

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core import checklist
from chimera_supervisor.core.conditions import TransientMemory, parse_condition
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ConfigError

from .fakes import UT, FakeWeatherStation, make_context


def make(*fakes):
    """A context and engine over these weather stations."""
    ctx = make_context()
    ctx.weather_stations = list(fakes)
    ctx.readers["weather_stations"] = list(fakes)
    return ctx, Engine(ctx=ctx, store=ctx.flags)


def evaluate(cfg, ctx, engine):
    engine.take_snapshot()
    return parse_condition(cfg, "test").evaluate(ctx, TransientMemory())


def stamped(station, delta):
    """Stamp ``station`` ``delta`` after the cycle time."""
    station.get_last_measurement_time = lambda: (UT + delta).isoformat()
    return station


@pytest.mark.parametrize(
    ("kind", "values", "threshold", "unsafe"),
    [
        ("humidity", ({"humidity": 60.0}, {"humidity": 97.0}), 85, "above"),
        ("wind_speed", ({"wind_speed": 20.0}, {"wind_speed": 3.0}), 15, "above"),
        ("dew_point", ({"dew_point": 2.0}, {"dew_point": 9.0}), 5, "above"),
        ("transparency", ({"sky_transparency": 30.0}, {}), 50, "below"),
        ("dew_gap", ({}, {"temperature": 8.0, "dew_point": 6.0}), 4, "below"),
    ],
)
def test_stations_that_disagree_give_the_unsafe_extreme(
    kind, values, threshold, unsafe
):
    ctx, engine = make(*(FakeWeatherStation(**v) for v in values))
    safe = "below" if unsafe == "above" else "above"
    result = evaluate({"condition": kind, unsafe: threshold}, ctx, engine)
    assert result.passed, result.message
    assert "of 2" in result.message
    # a release needs every station
    assert not evaluate({"condition": kind, safe: threshold}, ctx, engine).passed


def test_rain_on_any_station_is_rain():
    ctx, engine = make(FakeWeatherStation(), FakeWeatherStation(raining=True))
    result = evaluate({"condition": "rain"}, ctx, engine)
    assert result == (True, "it is raining at station 1")
    assert not evaluate({"condition": "rain", "state": "dry"}, ctx, engine).passed
    ctx.weather_stations[1].values["raining"] = False
    result = evaluate({"condition": "rain", "state": "dry"}, ctx, engine)
    assert result == (True, "it is dry at 2 station(s)")


def test_one_stale_station_is_left_out():
    stale = FakeWeatherStation(humidity=97.0, raining=True)
    stale.stale = True
    ctx, engine = make(stale, FakeWeatherStation(humidity=60.0))
    result = evaluate({"condition": "humidity", "below": 85}, ctx, engine)
    assert result == (True, "humidity 60.00% (station 1) below 85.00%")
    assert evaluate({"condition": "rain", "state": "dry"}, ctx, engine).passed


def test_a_time_stamp_in_the_future_is_not_fresh():
    ahead = stamped(FakeWeatherStation(humidity=97.0), datetime.timedelta(days=1))
    ctx, engine = make(ahead)
    result = evaluate({"condition": "humidity", "above": 85}, ctx, engine)
    assert result == (None, "no fresh humidity: station 0: time stamp in the future")
    station = {"condition": "weather_station", "station": 0, "state": "stale"}
    assert evaluate(station, ctx, engine).passed

    # up to two minutes ahead is fresh
    stamped(ahead, datetime.timedelta(minutes=2))
    assert evaluate({"condition": "humidity", "above": 85}, ctx, engine).passed
    stamped(ahead, datetime.timedelta(minutes=2, seconds=1))
    assert evaluate({"condition": "humidity", "above": 85}, ctx, engine).passed is None


def test_a_station_as_old_as_max_weather_age_is_stale():
    station = stamped(FakeWeatherStation(), -datetime.timedelta(minutes=10))
    ctx, engine = make(station)
    result = evaluate({"condition": "wind_speed", "above": 1}, ctx, engine)
    assert result == (None, "no fresh wind speed: station 0: stale")
    stamped(station, -datetime.timedelta(minutes=9))
    assert evaluate({"condition": "wind_speed", "above": 1}, ctx, engine).passed


def test_a_value_out_of_range_is_unknown():
    ctx, engine = make(FakeWeatherStation(humidity=120.0))
    result = evaluate({"condition": "humidity", "above": 85}, ctx, engine)
    assert result == (None, "no fresh humidity: station 0: humidity outside 0 to 100")
    ctx.weather_stations[0].values["wind_speed"] = -1.0
    assert evaluate({"condition": "wind_speed", "above": 1}, ctx, engine).passed is None
    ctx.weather_stations[0].values["wind_speed"] = 75.0
    assert evaluate({"condition": "wind_speed", "above": 1}, ctx, engine).passed


def test_no_station_at_all_is_unknown():
    ctx, engine = make()
    result = evaluate({"condition": "transparency", "below": 50}, ctx, engine)
    assert result == (
        None,
        "no fresh sky transparency: no weather station",
    )


def test_weather_quantities_limit_what_a_station_gives():
    aag = FakeWeatherStation(humidity=10.0, sky_transparency=20.0)
    ctx, engine = make(FakeWeatherStation(humidity=60.0), aag)
    ctx.weather_quantities = {1: frozenset({"transparency", "rain"})}
    result = evaluate({"condition": "humidity", "above": 50}, ctx, engine)
    assert result == (True, "humidity 60.00% (station 0) above 50.00%")
    result = evaluate({"condition": "transparency", "below": 50}, ctx, engine)
    assert result.passed and "(station 1, the lowest of 2)" in result.message
    # the dew gap needs the temperature and the dew point of a station
    result = evaluate({"condition": "dew_gap", "below": 50}, ctx, engine)
    assert "(station 0)" in result.message


def test_temperature_reads_the_one_station_it_names():
    with pytest.raises(ConfigError, match="station"):
        parse_condition({"condition": "temperature", "below": 0}, "test")
    cfg = {"condition": "temperature", "station": 1, "below": 0}
    assert parse_condition(cfg, "test").to_config() == {
        "condition": "temperature",
        "station": 1,
        "below": 0.0,
    }

    ctx, engine = make(
        FakeWeatherStation(temperature=-5.0), FakeWeatherStation(temperature=3.0)
    )
    assert not evaluate(cfg, ctx, engine).passed
    cfg["station"] = 0
    assert evaluate(cfg, ctx, engine).passed
    cfg["station"] = 2
    result = evaluate(cfg, ctx, engine)
    assert result == (None, "no fresh temperature: no weather station 2")
    ctx.weather_quantities = {0: frozenset({"humidity"})}
    cfg["station"] = 0
    result = evaluate(cfg, ctx, engine)
    assert result == (
        None,
        "no fresh temperature: station 0: does not give temperature",
    )


def test_station_problems_are_logged_once_per_change(caplog):
    station = FakeWeatherStation(humidity=120.0)
    ctx, engine = make(station)
    with caplog.at_level(logging.INFO, logger=engine.log.name):
        engine.take_snapshot()
        station.values["humidity"] = 130.0
        engine.take_snapshot()
        station.values["humidity"] = 60.0
        engine.take_snapshot()
        station.stale = True
        engine.take_snapshot()
        engine.take_snapshot()
        station.stale = False
        engine.take_snapshot()
    messages = [r.getMessage() for r in caplog.records if "weather:" in r.getMessage()]
    assert messages == [
        "weather: weather station 0 humidity is not used: 120 is outside 0 to 100",
        "weather: weather station 0 humidity is used again",
        "weather: weather station 0 is not used: stale (measured at "
        f"{UT - datetime.timedelta(hours=2)}, cycle time {UT})",
        "weather: weather station 0 is used again",
    ]


def test_weather_quantities_by_station_name_or_location():
    supervisor = Supervisor()
    supervisor._locations = {"weatherstations": ["/Vaisala/ws", "/AAG/aag"]}
    supervisor.get_proxy = lambda location: object()

    supervisor["weather_quantities"] = {"aag": ["transparency", "rain"]}
    assert supervisor._build_context().weather_quantities == {
        1: frozenset({"transparency", "rain"})
    }
    supervisor["weather_quantities"] = {"/Vaisala/ws": ["humidity"]}
    assert supervisor._weather_quantities() == {0: frozenset({"humidity"})}

    for bad in (
        {"vaisala": ["rain"]},
        {"aag": ["clouds"]},
        {"aag": "rain"},
        {"aag": ["rain"], "/AAG/aag": ["rain"]},
    ):
        supervisor["weather_quantities"] = bad
        with pytest.raises(ConfigError):
            supervisor._weather_quantities()


SAFETY_AND_RELEASE = """
close_on_humidity:
  safety: true
  conditions:
    - condition: dome
      slit: open
    - condition: humidity
      above: 85
  responses:
    - action: dome
      do: close_slit
release_humidity:
  conditions:
    - condition: humidity
      below: 80
      for: 30m
  responses:
    - action: notify
      message: released
"""


def test_with_no_data_a_safety_close_fires_and_a_release_waits():
    stale = FakeWeatherStation(humidity=40.0)
    stale.stale = True
    ctx, engine = make(stale)
    engine.load(checklist.parse_document(yaml.safe_load(SAFETY_AND_RELEASE), "t"))
    ctx.flags.update_item("release_humidity", False, changed=False, now=UT)
    ctx.domes[0].slit_open = True
    engine.run_cycle()
    assert ctx.domes[0].calls == ["close_slit"]
    assert ctx.flags.item_status("release_humidity") is False
    assert "released" not in ctx.notifier.messages
