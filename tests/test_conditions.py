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
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag

from .fakes import FakeSite, make_context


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


class _NightSite(FakeSite):
    """00:20 UT, mid-night: the next sunset is 20 h away."""

    def __init__(self):
        super().__init__(ut=datetime.datetime(2026, 7, 22, 0, 20))
        self.sunset_time = datetime.datetime(2026, 7, 22, 20, 27)
        self.sunrise_time = datetime.datetime(2026, 7, 22, 9, 39)


class _AfternoonSite(FakeSite):
    """18:00 UT: the next sunrise is >12 h away, sunset is soon."""

    def __init__(self):
        super().__init__(ut=datetime.datetime(2026, 7, 21, 18, 0))
        self.sunset_time = datetime.datetime(2026, 7, 21, 20, 27)
        self.sunrise_time = datetime.datetime(2026, 7, 22, 9, 39)


def test_evening_reference_survives_utc_midnight():
    """`after: sunset` must stay true for the night already under way.

    site.sunset() returns the NEXT sunset, so once the UTC date rolls over
    it jumps to tomorrow evening and the condition goes false. Seen live on
    2026-07-22: open_dome_at_sunset stopped firing at midnight, so a night
    interrupted after that could not be resumed and the dome stayed shut.
    """
    ctx = make_context(site=_NightSite())
    for reference in ("sunset", "sunset_twilight_begin", "sunset_twilight_end"):
        result = evaluate({"condition": "time", "after": reference}, ctx)
        assert result.passed, f"{reference}: {result.message}"


class _MorningAfterSite(FakeSite):
    """09:47 UT in December at T80S: sunrise was 09:35, sunset is 23:40."""

    def __init__(self):
        super().__init__(ut=datetime.datetime(2026, 12, 14, 9, 47))
        self.sunset_time = datetime.datetime(2026, 12, 14, 23, 40)
        self.sunrise_time = datetime.datetime(2026, 12, 14, 9, 35)


def test_evening_reference_is_not_rolled_back_after_sunrise():
    """After sunrise, `after: sunset` means tonight's sunset."""
    ctx = make_context(site=_MorningAfterSite())
    for reference in ("sunset", "sunset_twilight_begin", "sunset_twilight_end"):
        result = evaluate({"condition": "time", "after": reference}, ctx)
        assert not result.passed, f"{reference}: {result.message}"
    result = evaluate({"condition": "time", "after": "sunset", "offset": "-2h15m"}, ctx)
    assert not result.passed, result.message


def test_evening_before_condition_is_false_after_sunrise():
    """After sunrise, `before:` an evening event is false until 12 h before it."""
    ctx = make_context(site=_MorningAfterSite())
    for reference in ("sunset", "sunset_twilight_begin", "sunset_twilight_end"):
        result = evaluate({"condition": "time", "before": reference}, ctx)
        assert not result.passed, f"{reference}: {result.message}"
    cool_m1 = {"condition": "time", "before": "sunset_twilight_end", "offset": "-30m"}
    assert not evaluate(cool_m1, ctx).passed

    # within 12 h of tonight's twilight end (00:40): true
    afternoon = _MorningAfterSite()
    afternoon._ut = datetime.datetime(2026, 12, 14, 14, 0)
    result = evaluate(cool_m1, make_context(site=afternoon))
    assert result.passed, result.message


def test_morning_reference_is_not_rolled_back():
    """The correction must not touch sunrise: in the afternoon the next
    sunrise is >12 h away, and rolling it back would make `after: sunrise`
    true and lock the dome in daylight."""
    ctx = make_context(site=_AfternoonSite())
    result = evaluate({"condition": "time", "after": "sunrise"}, ctx)
    assert not result.passed, result.message


class _EveningSite(FakeSite):
    """22:20 UT, night just started: the site resolves sunrise from today's
    midnight, i.e. THIS MORNING's - 13 h stale."""

    def __init__(self):
        super().__init__(ut=datetime.datetime(2026, 7, 23, 22, 20))
        self.sunset_time = datetime.datetime(2026, 7, 23, 20, 38)
        self.sunrise_time = datetime.datetime(2026, 7, 23, 9, 39)


def test_morning_reference_rolls_forward_in_the_evening():
    """`before: sunrise_twilight_begin` must be true for the night under
    way: the reference resolves to this MORNING's sunrise all evening, so
    start_robobs could never fire after dusk (2026-07-23 - the whole night
    needed manual starts)."""
    ctx = make_context(site=_EveningSite())
    for reference in ("sunrise", "sunrise_twilight_begin"):
        result = evaluate({"condition": "time", "before": reference}, ctx)
        assert result.passed, f"{reference}: {result.message}"
    # and the mirror stop-item guard: "after this morning's sunrise + 1h"
    # must NOT be true anymore once the reference rolls to tomorrow
    result = evaluate(
        {"condition": "time", "after": "sunrise_twilight_begin", "offset": "1h"}, ctx
    )
    assert not result.passed, result.message


def test_morning_reference_stays_latched_through_the_afternoon():
    """Within 12 h of this morning's event the reference must NOT roll:
    lock_dome_on_sunrise stays latched through the day."""
    ctx = make_context(
        site=FakeSite(ut=datetime.datetime(2026, 7, 23, 15, 0))
    )
    ctx.site.sunrise_time = datetime.datetime(2026, 7, 23, 9, 39)
    result = evaluate({"condition": "time", "after": "sunrise"}, ctx)
    assert result.passed, result.message
