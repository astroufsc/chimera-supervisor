# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime

import pytest

from chimera_supervisor.core.conditions import (
    TransientMemory,
    local_noon,
    parse_condition,
)
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag

from .day import EphemSite, SiteSpec
from .fakes import make_context


def evaluate(cfg, ctx, memory=None):
    condition = parse_condition(cfg, "test")
    return condition.evaluate(ctx, memory or TransientMemory())


# ----------------------------------------------------------------------
# time
# ----------------------------------------------------------------------


def test_time_after_sunset_passes_at_night():
    ctx = make_context()
    passed, message = evaluate({"condition": "time", "after": "sunset"}, ctx)
    assert passed, message


def test_time_before_sunrise_with_offset():
    ctx = make_context()
    # sunrise at 10:00, now 03:00 -> before sunrise-2h (08:00) passes
    assert evaluate(
        {"condition": "time", "before": "sunrise", "offset": "-2h"}, ctx
    ).passed
    # before sunrise-8h (02:00) fails
    assert not evaluate(
        {"condition": "time", "before": "sunrise", "offset": "-8h"}, ctx
    ).passed


def test_time_fixed_hhmm():
    ctx = make_context()  # now is 03:00 UT
    assert evaluate({"condition": "time", "after": "02:30"}, ctx).passed
    assert not evaluate({"condition": "time", "after": "04:00"}, ctx).passed
    assert evaluate({"condition": "time", "before": "04:00"}, ctx).passed


def test_time_requires_exactly_one_direction():
    with pytest.raises(ConfigError):
        parse_condition(
            {"condition": "time", "after": "sunset", "before": "sunrise"}, "test"
        )
    with pytest.raises(ConfigError):
        parse_condition({"condition": "time"}, "test")


def test_time_rejects_unknown_reference():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "time", "after": "noonish"}, "test")


# ----------------------------------------------------------------------
# dome / telescope / weather station
# ----------------------------------------------------------------------


def test_dome_slit_and_flap():
    ctx = make_context()
    assert evaluate({"condition": "dome", "slit": "closed"}, ctx).passed
    ctx.domes[0].slit_open = True
    assert evaluate({"condition": "dome", "slit": "open"}, ctx).passed
    assert not evaluate({"condition": "dome", "flap": "open"}, ctx).passed


def test_telescope_states():
    ctx = make_context()
    tel = ctx.telescopes[0]
    assert evaluate({"condition": "telescope", "state": "parked"}, ctx).passed
    tel.parked = False
    tel.tracking = True
    assert evaluate({"condition": "telescope", "state": "unparked"}, ctx).passed
    assert evaluate({"condition": "telescope", "state": "tracking"}, ctx).passed
    assert not evaluate({"condition": "telescope", "state": "not_tracking"}, ctx).passed


def test_telescope_m1_temperature():
    ctx = make_context()
    ctx.telescopes[0].sensors = [("TM1", 10.0), ("FrontRing", 12.0)]
    assert evaluate(
        {"condition": "telescope", "state": "m1_cooler_than_front_ring"}, ctx
    ).passed
    ctx.telescopes[0].sensors = [("TM1", 14.0), ("FrontRing", 12.0)]
    assert evaluate(
        {"condition": "telescope", "state": "m1_warmer_than_front_ring"}, ctx
    ).passed


def test_weather_station_health():
    ctx = make_context()
    assert evaluate(
        {"condition": "weather_station", "station": 0, "state": "ok"}, ctx
    ).passed
    ctx.weather_stations[0].stale = True
    assert evaluate(
        {"condition": "weather_station", "station": 0, "state": "stale"}, ctx
    ).passed
    # out-of-range station counts as stale
    assert evaluate(
        {"condition": "weather_station", "station": 5, "state": "stale"}, ctx
    ).passed


# ----------------------------------------------------------------------
# weather thresholds
# ----------------------------------------------------------------------


def test_humidity_above():
    ctx = make_context()
    ctx.weather_stations[0].values["humidity"] = 90.0
    assert evaluate({"condition": "humidity", "above": 85}, ctx).passed
    ctx.weather_stations[0].values["humidity"] = 60.0
    assert not evaluate({"condition": "humidity", "above": 85}, ctx).passed


def test_dew_gap_below():
    ctx = make_context()
    ctx.weather_stations[0].values.update(temperature=10.0, dew_point=8.0)
    assert evaluate({"condition": "dew_gap", "below": 4}, ctx).passed
    ctx.weather_stations[0].values.update(temperature=15.0, dew_point=5.0)
    assert not evaluate({"condition": "dew_gap", "below": 4}, ctx).passed


def test_stale_data_is_fail_safe():
    ctx = make_context()
    ctx.weather_stations[0].stale = True
    # bare threshold: assume the weather is bad
    assert evaluate({"condition": "wind_speed", "above": 15}, ctx).passed
    # duration threshold (reopen-style): never pass on stale data
    assert not evaluate(
        {"condition": "wind_speed", "below": 15, "for": "1h"}, ctx
    ).passed


def test_duration_threshold_requires_elapsed_time():
    ctx = make_context()
    ctx.weather_stations[0].values["wind_speed"] = 5.0
    memory = TransientMemory()
    cfg = {"condition": "wind_speed", "below": 10, "for": "1h"}

    # first evaluation starts the clock
    assert not evaluate(cfg, ctx, memory).passed
    assert memory.get() is not None

    # pretend the comparison has been holding for two hours
    memory.set(ctx.utcnow() - datetime.timedelta(hours=2))
    result = evaluate(cfg, ctx, memory)
    assert result.passed
    # the timer restarts after a pass
    assert memory.get() == ctx.utcnow()


def test_duration_threshold_resets_when_comparison_breaks():
    ctx = make_context()
    memory = TransientMemory()
    memory.set(ctx.utcnow() - datetime.timedelta(hours=2))
    ctx.weather_stations[0].values["wind_speed"] = 20.0
    assert not evaluate(
        {"condition": "wind_speed", "below": 10, "for": "1h"}, ctx, memory
    ).passed
    assert memory.get() == ctx.utcnow()  # clock restarted


def test_second_station_used_when_first_is_stale():
    ctx = make_context()
    from .fakes import FakeWeatherStation

    ctx.weather_stations[0].stale = True
    ctx.weather_stations.append(FakeWeatherStation(humidity=95.0))
    assert evaluate({"condition": "humidity", "above": 90}, ctx).passed


def test_nan_reading_is_treated_as_unavailable():
    # A station without a given sensor reports NaN (chimera convention);
    # it must be skipped, not silently compared (NaN comparisons are false).
    ctx = make_context()
    from .fakes import FakeWeatherStation

    ctx.weather_stations[0].stale = True
    ctx.weather_stations.append(FakeWeatherStation(humidity=float("nan")))
    # no usable humidity anywhere: bare threshold fail-safes to unsafe
    assert evaluate({"condition": "humidity", "above": 90}, ctx).passed
    # ... and a fresh station AFTER the NaN one is still found
    ctx.weather_stations.append(FakeWeatherStation(humidity=95.0))
    assert evaluate({"condition": "humidity", "above": 90}, ctx).passed
    assert not evaluate({"condition": "humidity", "below": 90}, ctx).passed


def test_rain_state_raining_and_dry():
    ctx = make_context()
    ctx.weather_stations[0].values["raining"] = True
    assert evaluate({"condition": "rain"}, ctx).passed  # state defaults to raining
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed
    assert not evaluate({"condition": "rain", "state": "dry"}, ctx).passed
    ctx.weather_stations[0].values["raining"] = False
    assert not evaluate({"condition": "rain", "state": "raining"}, ctx).passed
    assert evaluate({"condition": "rain", "state": "dry"}, ctx).passed


def test_rain_station_without_sensor_is_skipped():
    ctx = make_context()
    from .fakes import FakeWeatherStation

    ctx.weather_stations[0].values["raining"] = None  # no rain sensor here
    ctx.weather_stations.append(FakeWeatherStation(raining=True))
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed


def test_rain_fail_safe_when_no_station_answers():
    # every station stale or sensorless: assume the worst in both directions,
    # so a dead sensor closes the site and never releases it
    ctx = make_context()
    ctx.weather_stations[0].stale = True
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed
    assert not evaluate({"condition": "rain", "state": "dry"}, ctx).passed
    ctx.weather_stations[0].stale = False
    ctx.weather_stations[0].values["raining"] = None
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed
    assert not evaluate({"condition": "rain", "state": "dry"}, ctx).passed


def test_rain_dry_for_duration_needs_the_full_streak():
    ctx = make_context()
    memory = TransientMemory()
    cfg = {"condition": "rain", "state": "dry", "for": "30m"}

    ctx.weather_stations[0].values["raining"] = True
    assert not evaluate(cfg, ctx, memory).passed  # raining: timer pinned to now
    ctx.weather_stations[0].values["raining"] = False
    assert not evaluate(cfg, ctx, memory).passed  # dry, but the streak is 0

    # 29 minutes of dry is still not enough; 30 releases
    memory.set(ctx.utcnow() - datetime.timedelta(minutes=29))
    assert not evaluate(cfg, ctx, memory).passed
    memory.set(ctx.utcnow() - datetime.timedelta(minutes=30))
    assert evaluate(cfg, ctx, memory).passed


def test_rain_resuming_resets_the_dry_streak():
    # 25 dry minutes then a single drop must start the 30 m over, not release
    ctx = make_context()
    memory = TransientMemory()
    cfg = {"condition": "rain", "state": "dry", "for": "30m"}

    memory.set(ctx.utcnow() - datetime.timedelta(minutes=25))
    ctx.weather_stations[0].values["raining"] = True
    assert not evaluate(cfg, ctx, memory).passed
    ctx.weather_stations[0].values["raining"] = False
    assert not evaluate(cfg, ctx, memory).passed
    assert ctx.utcnow() - memory.get() < datetime.timedelta(minutes=1)


def test_rain_gated_streak_is_forgotten_on_reset():
    # the index-0 trap: a `for:` behind a failing sibling must not keep ageing
    condition = parse_condition(
        {"condition": "rain", "state": "dry", "for": "30m"}, "t"
    )
    memory = TransientMemory()
    memory.set(datetime.datetime(2026, 1, 1))
    condition.reset(memory)
    assert memory.get() is None


def test_rain_round_trips_through_config():
    cfg = {"condition": "rain", "state": "dry", "for": "30m"}
    assert parse_condition(cfg, "test").to_config() == cfg
    assert parse_condition({"condition": "rain"}, "test").to_config() == {
        "condition": "rain",
        "state": "raining",
    }


def test_rain_rejects_unknown_state():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "rain", "state": "drizzle"}, "test")


def test_threshold_requires_exactly_one_direction():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "humidity", "above": 1, "below": 2}, "test")
    with pytest.raises(ConfigError):
        parse_condition({"condition": "humidity"}, "test")


# ----------------------------------------------------------------------
# flags / operator
# ----------------------------------------------------------------------


def test_flag_is_and_is_not():
    ctx = make_context()
    ctx.flags.set_flag("dome", Flag.READY)
    assert evaluate(
        {"condition": "flag", "instrument": "dome", "is": "ready"}, ctx
    ).passed
    assert evaluate(
        {"condition": "flag", "instrument": "dome", "is_not": "lock"}, ctx
    ).passed
    assert not evaluate(
        {"condition": "flag", "instrument": "dome", "is": "close"}, ctx
    ).passed


def test_flag_accepts_legacy_integer():
    condition = parse_condition(
        {"condition": "flag", "instrument": "dome", "is": 1}, "test"
    )
    assert condition.value == "ready"


def test_flag_lock_keys():
    ctx = make_context()
    ctx.flags.lock("dome", "dew")
    assert evaluate(
        {"condition": "flag", "instrument": "dome", "locked_with_key": "dew"}, ctx
    ).passed
    assert evaluate(
        {"condition": "flag", "instrument": "dome", "not_locked_with_key": "operator"},
        ctx,
    ).passed


def test_ask_operator():
    ctx = make_context()
    ctx.notifier.answers = ["yes"]
    assert evaluate(
        {"condition": "ask_operator", "question": "Open?", "timeout": "10s"}, ctx
    ).passed
    assert ctx.notifier.questions == ["Open?"]
    # defaults to "no"
    assert not evaluate({"condition": "ask_operator", "question": "Again?"}, ctx).passed


def test_unknown_condition_kind():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "wibble"}, "test")


def test_unknown_key_rejected():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "dome", "slit": "open", "mode": 1}, "test")


# ----------------------------------------------------------------------
# time: the night under way
# ----------------------------------------------------------------------

#: a southern site, local mean noon at 16:43:13 UT
SOUTH = SiteSpec(latitude=-30.1675, longitude=-70.8047, altitude=2187, stations=1)

#: (sunset, sunrise) of the night that starts on each solstice, from ephem
NIGHTS = {
    "june": (
        datetime.datetime(2026, 6, 21, 21, 51, 19),
        datetime.datetime(2026, 6, 22, 11, 39, 2),
    ),
    "december": (
        datetime.datetime(2026, 12, 21, 23, 44, 33),
        datetime.datetime(2026, 12, 22, 9, 38, 42),
    ),
}
MINUTE = datetime.timedelta(minutes=1)


def at_south(now, cfg):
    return evaluate(cfg, make_context(site=EphemSite(SOUTH, now)))


def check(now, expected):
    """``expected`` maps "after sunset" and the like to the result at
    ``now``."""
    for text, passed in expected.items():
        when, reference = text.split()
        result = at_south(now, {"condition": "time", when: reference})
        assert result.passed is passed, f"{text}: {result.message}"


def test_local_noon_comes_from_the_longitude():
    noon = datetime.datetime(2026, 6, 21, 16, 43, 13, 128000)
    day = datetime.timedelta(days=1)
    assert local_noon(noon - MINUTE, SOUTH.longitude) == noon - day
    assert local_noon(noon, SOUTH.longitude) == noon
    assert local_noon(noon + MINUTE, SOUTH.longitude) == noon
    # east of Greenwich local noon comes before 12:00 UT
    assert local_noon(datetime.datetime(2026, 6, 21, 3), 150.0) == (
        datetime.datetime(2026, 6, 21, 2)
    )


@pytest.mark.parametrize("night", NIGHTS)
def test_the_night_under_way_changes_at_local_noon(night):
    """Until local noon every reference is last night's event, and from
    local noon tonight's."""
    _, sunrise = NIGHTS[night]
    noon = datetime.datetime.combine(sunrise.date(), datetime.time(16, 43, 13))
    last_night = {
        "after sunset": True,
        "after sunset_twilight_end": True,
        "before sunrise_twilight_begin": False,
        "after sunrise": True,
        "before sunrise": False,
    }
    check(noon - MINUTE, last_night)
    check(noon + MINUTE, {text: not passed for text, passed in last_night.items()})


@pytest.mark.parametrize("night", NIGHTS)
def test_sunset_of_the_night_under_way(night):
    sunset, _ = NIGHTS[night]
    check(
        sunset - MINUTE,
        {"after sunset": False, "before sunset": True, "before sunrise": True},
    )
    check(
        sunset + MINUTE,
        {"after sunset": True, "before sunset": False, "before sunrise": True},
    )


@pytest.mark.parametrize("night", NIGHTS)
def test_sunrise_of_the_night_under_way(night):
    """After sunrise, sunset is still the sunset of the night that ends."""
    _, sunrise = NIGHTS[night]
    check(
        sunrise - MINUTE,
        {"before sunrise": True, "after sunrise": False, "after sunset": True},
    )
    check(
        sunrise + MINUTE,
        {
            "before sunrise": False,
            "after sunrise": True,
            "after sunset": True,
            "before sunset": False,
            "before sunset_twilight_end": False,
        },
    )


@pytest.mark.parametrize("night", NIGHTS)
def test_offsets_apply_to_the_events_of_the_night_under_way(night):
    sunset, sunrise = NIGHTS[night]
    evening = {"condition": "time", "after": "sunset", "offset": "-2h15m"}
    assert not at_south(sunset - datetime.timedelta(minutes=136), evening).passed
    assert at_south(sunset - datetime.timedelta(minutes=134), evening).passed
    assert at_south(sunrise + datetime.timedelta(minutes=7), evening).passed

    morning = {"condition": "time", "after": "sunrise", "offset": "6m"}
    assert not at_south(sunset, morning).passed
    assert not at_south(sunrise + datetime.timedelta(minutes=5), morning).passed
    assert at_south(sunrise + datetime.timedelta(minutes=7), morning).passed


def test_a_clock_time_is_the_one_in_the_night_under_way():
    evening = datetime.datetime(2026, 12, 21, 23, 0)
    assert not at_south(evening, {"condition": "time", "after": "08:30"}).passed
    assert at_south(evening, {"condition": "time", "before": "12:00"}).passed
    morning = datetime.datetime(2026, 12, 22, 9, 0)
    assert at_south(morning, {"condition": "time", "after": "08:30"}).passed
    # 12:00 UT comes before local noon, so it belongs to the night that ends
    noon = datetime.datetime(2026, 12, 22, 16, 43, 13)
    assert at_south(noon - MINUTE, {"condition": "time", "after": "12:00"}).passed
    assert not at_south(noon + MINUTE, {"condition": "time", "after": "12:00"}).passed
