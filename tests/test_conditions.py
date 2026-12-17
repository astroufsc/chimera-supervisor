# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime
import os
import time

import pytest

from chimera_supervisor.core.conditions import (
    TransientMemory,
    parse_condition,
)
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ConfigError, RoleUnavailableError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag
from chimera_supervisor.core.snapshot import Reading, Snapshot
from chimera_supervisor.core.sun import SiteSun

from .fakes import UT, FakeSite, FakeWeatherStation, make_context


def evaluate(cfg, ctx, memory=None):
    """Read the snapshot of the fakes, then evaluate one condition."""
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
    condition = parse_condition(cfg, "test")
    return condition.evaluate(ctx, memory or TransientMemory())


def evaluate_on(snapshot, cfg):
    """Evaluate one condition on ``snapshot``, with no instrument to call."""
    ctx = make_context(readers={})
    ctx.telescopes, ctx.domes = [], []
    ctx.snapshot = snapshot
    return parse_condition(cfg, "test").evaluate(ctx, TransientMemory())


def readings(**values):
    """Readings at UT: a value, or an exception for an unknown one."""
    return {
        key: Reading(None, str(value), UT)
        if isinstance(value, Exception)
        else Reading(value, None, UT)
        for key, value in values.items()
    }


# ----------------------------------------------------------------------
# time
# ----------------------------------------------------------------------


def test_time_after_sunset_passes_at_night():
    ctx = make_context()
    passed, message = evaluate({"condition": "time", "after": "sunset"}, ctx)
    assert passed, message


def test_time_before_sunrise_with_offset():
    ctx = make_context()
    # sunrise at 09:40, now 03:00 -> before sunrise-2h (07:40) passes
    assert evaluate(
        {"condition": "time", "before": "sunrise", "offset": "-2h"}, ctx
    ).passed
    # before sunrise-8h (01:40) fails
    assert not evaluate(
        {"condition": "time", "before": "sunrise", "offset": "-8h"}, ctx
    ).passed


def test_time_fixed_hhmm():
    ctx = make_context()  # now is 03:00 UT
    assert evaluate({"condition": "time", "after": "02:30 UT"}, ctx).passed
    assert not evaluate({"condition": "time", "after": "04:00 UT"}, ctx).passed
    assert evaluate({"condition": "time", "before": "04:00 UT"}, ctx).passed


def test_time_refuses_a_clock_time_without_its_zone():
    with pytest.raises(ConfigError, match='write "08:30 UT" or "08:30 local"'):
        parse_condition({"condition": "time", "after": "08:30"}, "test")
    for bad in ("08:30 BRT", "24:00 UT", "08:61 local", "08:30UT"):
        with pytest.raises(ConfigError):
            parse_condition({"condition": "time", "after": bad}, "test")


def test_time_clock_reference_is_normalized():
    condition = parse_condition({"condition": "time", "before": "8:30 ut"}, "test")
    assert condition.to_config() == {"condition": "time", "before": "08:30 UT"}
    condition = parse_condition({"condition": "time", "after": "05:30 LOCAL"}, "test")
    assert condition.reference == "05:30 local"


@pytest.fixture
def host_zone():
    """Set the host time zone (a POSIX TZ string) for one test."""
    saved = os.environ.get("TZ")

    def set_zone(name):
        os.environ["TZ"] = name
        time.tzset()

    yield set_zone
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


def test_time_local_clock_uses_the_host_zone(host_zone):
    host_zone("<-03>3")
    ctx = make_context()  # now is 03:00 UT, 00:00 local
    assert evaluate({"condition": "time", "after": "02:30 UT"}, ctx).passed
    assert not evaluate({"condition": "time", "after": "02:30 local"}, ctx).passed
    assert evaluate({"condition": "time", "before": "00:30 local"}, ctx).passed
    assert not evaluate({"condition": "time", "after": "00:30 local"}, ctx).passed


def test_time_local_clock_follows_summer_time(host_zone):
    # UTC-4, and UTC-3 from September to April
    host_zone("<-04>4<-03>,M9.1.6/24,M4.1.6/24")
    july = make_context(site=FakeSite(ut=datetime.datetime(2026, 7, 15, 3, 0)))
    january = make_context(site=FakeSite(ut=datetime.datetime(2026, 1, 15, 3, 0)))
    # 03:00 UT is 23:00 local on the 14th in July, 00:00 local in January
    assert evaluate({"condition": "time", "after": "22:30 local"}, july).passed
    assert not evaluate({"condition": "time", "after": "23:30 local"}, july).passed
    assert evaluate({"condition": "time", "before": "00:30 local"}, january).passed
    assert not evaluate({"condition": "time", "after": "00:30 local"}, january).passed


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


def test_dome_reads_the_snapshot_not_the_dome():
    snapshot = Snapshot(time=UT, domes=(readings(slit_open=True, flap_open=False),))
    assert evaluate_on(snapshot, {"condition": "dome", "slit": "open"}).passed
    assert evaluate_on(snapshot, {"condition": "dome", "flap": "closed"}).passed


def test_an_unknown_dome_reading_is_unknown():
    reason = "no answer within 10 s"
    snapshot = Snapshot(time=UT, domes=(readings(slit_open=TimeoutError(reason)),))
    result = evaluate_on(snapshot, {"condition": "dome", "slit": "closed"})
    assert result.passed is None
    assert result.message == f"dome slit is unknown: {reason}"


def test_no_snapshot_is_unknown():
    ctx = make_context()
    result = parse_condition({"condition": "dome", "slit": "open"}, "t").evaluate(
        ctx, TransientMemory()
    )
    assert result.passed is None
    assert "no snapshot" in result.message


def test_a_role_without_instruments_raises():
    with pytest.raises(RoleUnavailableError):
        evaluate_on(Snapshot(time=UT), {"condition": "telescope", "state": "parked"})


def test_telescope_reads_the_snapshot_not_the_telescope():
    snapshot = Snapshot(
        time=UT,
        telescopes=(
            readings(
                parked=False,
                tracking=True,
                slewing=OSError("port closed"),
                sensors={"TM1": 14.0, "FrontRing": 12.0},
            ),
        ),
    )
    assert evaluate_on(snapshot, {"condition": "telescope", "state": "tracking"}).passed
    assert evaluate_on(snapshot, {"condition": "telescope", "state": "unparked"}).passed
    result = evaluate_on(snapshot, {"condition": "telescope", "state": "not_slewing"})
    assert result == (None, "telescope slewing is unknown: port closed")
    assert evaluate_on(
        snapshot, {"condition": "telescope", "state": "m1_warmer_than_front_ring"}
    ).passed


def test_m1_without_its_sensors_is_unknown():
    m1 = {"condition": "telescope", "state": "m1_cooler_than_front_ring"}
    snapshot = Snapshot(time=UT, telescopes=(readings(sensors={"TM1": 10.0}),))
    assert evaluate_on(snapshot, m1) == (None, "telescope has no sensor FrontRing")
    snapshot = Snapshot(
        time=UT, telescopes=(readings(sensors=TimeoutError("no answer")),)
    )
    assert evaluate_on(snapshot, m1) == (
        None,
        "telescope sensors are unknown: no answer",
    )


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


def test_no_fresh_data_is_unknown_and_forgets_the_streak():
    ctx = make_context()
    ctx.weather_stations[0].stale = True
    result = evaluate({"condition": "wind_speed", "above": 15}, ctx)
    assert result == (None, "no fresh wind speed: station 0: stale")
    memory = TransientMemory()
    memory.set(ctx.utcnow() - datetime.timedelta(hours=2))
    cfg = {"condition": "wind_speed", "below": 15, "for": "1h"}
    assert evaluate(cfg, ctx, memory).passed is None
    assert memory.get() is None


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


def test_duration_threshold_restarts_after_stale_data():
    # the last tick that broke the comparison was 2 h ago, and the station
    # was stale since: the gap must not count as time that it held
    ctx = make_context()
    memory = TransientMemory()
    memory.set(ctx.utcnow() - datetime.timedelta(hours=2))
    cfg = {"condition": "wind_speed", "below": 10, "for": "1h"}

    ctx.weather_stations[0].stale = True
    assert evaluate(cfg, ctx, memory).passed is None
    assert memory.get() is None

    ctx.weather_stations[0].stale = False
    result = evaluate(cfg, ctx, memory)
    assert not result.passed
    assert "started timing" in result.message
    assert memory.get() == ctx.utcnow()


def stations(ctx, *fakes):
    """Replace the weather stations, for the commands and the reads."""
    ctx.weather_stations = list(fakes)
    ctx.readers["weather_stations"] = list(fakes)


def test_second_station_used_when_first_is_stale():
    ctx = make_context()
    stale = FakeWeatherStation(humidity=20.0)
    stale.stale = True
    stations(ctx, stale, FakeWeatherStation(humidity=95.0))
    assert evaluate({"condition": "humidity", "above": 90}, ctx).passed
    assert not evaluate({"condition": "humidity", "below": 90}, ctx).passed


def test_nan_reading_is_treated_as_unavailable():
    # A station without a given sensor reports NaN (chimera convention);
    # it must be skipped, not silently compared (NaN comparisons are false).
    ctx = make_context()
    stale = FakeWeatherStation()
    stale.stale = True
    nan = FakeWeatherStation(humidity=float("nan"))
    stations(ctx, stale, nan)
    result = evaluate({"condition": "humidity", "above": 90}, ctx)
    assert result.passed is None
    assert "station 1: humidity unknown (ValueError: not a number (NaN))" in (
        result.message
    )
    # ... and a fresh station AFTER the NaN one is still found
    stations(ctx, stale, nan, FakeWeatherStation(humidity=95.0))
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
    stations(ctx, FakeWeatherStation(raining=None), FakeWeatherStation(raining=True))
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed


def test_rain_is_unknown_when_no_station_answers():
    ctx = make_context()
    ctx.weather_stations[0].stale = True
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed is None
    assert evaluate({"condition": "rain", "state": "dry"}, ctx).passed is None
    ctx.weather_stations[0].stale = False
    ctx.weather_stations[0].values["raining"] = None
    assert evaluate({"condition": "rain", "state": "raining"}, ctx).passed is None
    assert evaluate({"condition": "rain", "state": "dry"}, ctx).passed is None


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
    ctx.flags.set_flag("SkyFlat", Flag.READY)
    assert evaluate(
        {"condition": "flag", "instrument": "SkyFlat", "is": "ready"}, ctx
    ).passed
    assert evaluate(
        {"condition": "flag", "instrument": "SkyFlat", "is_not": "lock"}, ctx
    ).passed
    assert not evaluate(
        {"condition": "flag", "instrument": "SkyFlat", "is": "close"}, ctx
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


def test_flag_locked_with_any():
    ctx = make_context()
    cfg = {
        "condition": "flag",
        "instrument": "dome",
        "locked_with_any": ["sunup", "rain", "wind"],
    }
    result = evaluate(cfg, ctx)
    assert not result.passed
    assert result.message == "dome is not locked with any of 'sunup', 'rain', 'wind'"

    # a key outside the list does not count
    ctx.flags.lock("dome", "manual")
    assert not evaluate(cfg, ctx).passed

    ctx.flags.lock("dome", "wind")
    ctx.flags.lock("dome", "rain")
    result = evaluate(cfg, ctx)
    assert result.passed
    assert result.message == "dome is locked with 'rain', 'wind'"


def test_flag_locked_with_any_round_trips_through_config():
    cfg = {"condition": "flag", "instrument": "dome", "locked_with_any": ["a", "b"]}
    condition = parse_condition(cfg, "test")
    assert condition.value == ("a", "b")
    assert condition.to_config() == cfg


@pytest.mark.parametrize("keys", ["rain", [], None, {"rain": 1}, ["rain", None]])
def test_flag_locked_with_any_needs_a_list_of_keys(keys):
    with pytest.raises(ConfigError, match="locked_with_any: expected a non-empty list"):
        parse_condition(
            {"condition": "flag", "instrument": "dome", "locked_with_any": keys},
            "test",
        )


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
SOUTH = SiteSun(latitude=-30.1675, longitude=-70.8047, elevation=2187)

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
    return evaluate(cfg, make_context(site=FakeSite(ut=now), sun=SOUTH))


def check(now, expected):
    """``expected`` maps "after sunset" and the like to the result at
    ``now``."""
    for text, passed in expected.items():
        when, reference = text.split()
        result = at_south(now, {"condition": "time", when: reference})
        assert result.passed is passed, f"{text}: {result.message}"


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
    assert not at_south(evening, {"condition": "time", "after": "08:30 UT"}).passed
    assert at_south(evening, {"condition": "time", "before": "12:00 UT"}).passed
    morning = datetime.datetime(2026, 12, 22, 9, 0)
    assert at_south(morning, {"condition": "time", "after": "08:30 UT"}).passed
    # 12:00 UT comes before local noon, so it belongs to the night that ends
    noon = datetime.datetime(2026, 12, 22, 16, 43, 13)
    after_twelve = {"condition": "time", "after": "12:00 UT"}
    assert at_south(noon - MINUTE, after_twelve).passed
    assert not at_south(noon + MINUTE, after_twelve).passed


def test_a_local_clock_time_is_the_one_in_the_night_under_way(host_zone):
    host_zone("<-03>3")
    # 05:30 local is 08:30 UT, in the morning that ends the night
    evening = datetime.datetime(2026, 12, 21, 23, 0)
    assert not at_south(evening, {"condition": "time", "after": "05:30 local"}).passed
    morning = datetime.datetime(2026, 12, 22, 8, 31)
    assert at_south(morning, {"condition": "time", "after": "05:30 local"}).passed
    # local noon is 13:43 local: 13:00 local is in the morning of the night
    # that ends, 14:00 local in the evening of the next
    noon = datetime.datetime(2026, 12, 22, 16, 43, 13)
    after_one = {"condition": "time", "after": "13:00 local"}
    assert not at_south(noon + MINUTE, after_one).passed
    before_two = {"condition": "time", "before": "14:00 local"}
    assert at_south(noon + MINUTE, before_two).passed


def test_the_time_conditions_read_the_cycle_time_and_never_the_site():
    """The cycle time comes from the snapshot and the events from the sun of
    the context, so a site whose every method fails changes nothing."""
    ctx = make_context()
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
    for method in ("ut", "latitude_in_degs", "longitude_in_degs", "sun_azimuth"):
        ctx.site.hang(method)
    for cfg in (
        {"condition": "time", "after": "sunset"},
        {"condition": "sun", "below": -12},
        {"condition": "night", "half": "evening"},
    ):
        result = parse_condition(cfg, "test").evaluate(ctx, TransientMemory())
        assert result.passed is True, result.message
    assert ctx.site.failed == []


@pytest.mark.parametrize(
    "cfg",
    [
        {"condition": "time", "after": "sunset"},
        {"condition": "sun", "below": -12},
        {"condition": "night", "half": "evening"},
    ],
)
def test_the_time_conditions_are_unknown_without_a_cycle_time_or_coordinates(cfg):
    ctx = make_context()
    condition = parse_condition(cfg, "test")
    result = condition.evaluate(ctx, TransientMemory())
    assert result.passed is None
    assert "no snapshot" in result.message

    ctx = make_context(sun=None)
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
    result = condition.evaluate(ctx, TransientMemory())
    assert result.passed is None
    assert "coordinates are unknown" in result.message
