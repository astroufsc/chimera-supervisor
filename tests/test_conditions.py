# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime

import pytest

from chimera_supervisor.core.conditions import (
    TransientMemory,
    parse_condition,
)
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ConfigError, RoleUnavailableError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag
from chimera_supervisor.core.snapshot import Reading, Snapshot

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


def azimuths(dome, telescope):
    """A snapshot with these dome and telescope azimuths."""
    return Snapshot(
        time=UT, domes=(readings(az=dome),), telescopes=(readings(az=telescope),)
    )


FOLLOWS = {"condition": "dome", "follows_telescope": True, "tolerance": 5}
OFF = {"condition": "dome", "follows_telescope": False, "tolerance": 5}


def test_dome_follows_telescope_within_the_tolerance():
    result = evaluate_on(azimuths(102.0, 100.0), FOLLOWS)
    assert result.passed, result.message
    assert not evaluate_on(azimuths(102.0, 100.0), OFF).passed
    result = evaluate_on(azimuths(120.0, 100.0), OFF)
    assert result == (
        True,
        "dome azimuth 120.0 is 20.0 deg from the telescope azimuth 100.0 "
        "(beyond 5 deg)",
    )
    assert not evaluate_on(azimuths(120.0, 100.0), FOLLOWS).passed
    assert evaluate_on(azimuths(105.0, 100.0), FOLLOWS).passed


@pytest.mark.parametrize(("dome", "telescope"), [(358.0, 2.0), (2.0, 358.0)])
def test_dome_follows_telescope_across_north(dome, telescope):
    result = evaluate_on(azimuths(dome, telescope), FOLLOWS)
    assert result.passed, result.message
    assert "is 4.0 deg from" in result.message
    assert not evaluate_on(azimuths(dome, (telescope + 180.0) % 360), FOLLOWS).passed


def test_dome_follows_telescope_is_unknown_without_an_azimuth():
    result = evaluate_on(azimuths(TimeoutError("no answer"), 100.0), OFF)
    assert result == (None, "dome azimuth is unknown: no answer")
    result = evaluate_on(azimuths(100.0, OSError("port closed")), OFF)
    assert result == (None, "telescope azimuth is unknown: port closed")


def test_dome_follows_telescope_config():
    assert parse_condition(OFF, "test").to_config() == {**OFF, "tolerance": 5.0}
    for bad in (
        {"condition": "dome", "follows_telescope": True},
        {"condition": "dome", "follows_telescope": True, "tolerance": 0},
        {"condition": "dome", "follows_telescope": True, "tolerance": 180},
        {"condition": "dome", "follows_telescope": "maybe", "tolerance": 5},
        {"condition": "dome", "slit": "open", "tolerance": 5},
        {"condition": "dome", "slit": "open", "follows_telescope": True},
    ):
        with pytest.raises(ConfigError):
            parse_condition(bad, "test")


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
