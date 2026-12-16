# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The ``sun`` and ``night`` conditions, the sun model behind them, and the
clock that conditions read."""

import datetime
import threading

import pytest

from chimera_supervisor.core import sun as sun_module
from chimera_supervisor.core.conditions import TransientMemory, parse_condition
from chimera_supervisor.core.exceptions import ConfigError, RoleUnavailableError
from chimera_supervisor.core.sun import SiteSun

from .fakes import FakeSite, make_context

# a southern site: local mean noon at 16:43 UT
SOUTH = SiteSun(latitude=-30.1678, longitude=-70.8056, elevation=2187.0)

MINUTES = datetime.timedelta(minutes=3)


def at(*args):
    return datetime.datetime(*args)


def near(value, expected, tolerance=MINUTES):
    return abs(value - expected) <= tolerance


def evaluate(cfg, now):
    ctx = make_context(site=FakeSite(ut=now), sun=SOUTH)
    return parse_condition(cfg, "test").evaluate(ctx, TransientMemory())


# ----------------------------------------------------------------------
# the sun model
# ----------------------------------------------------------------------


def test_sun_altitude_at_the_lowest_point_of_the_night():
    # at the lower culmination the altitude is |latitude + declination| - 90
    assert SOUTH.altitude(at(2026, 6, 22, 4, 45)) == pytest.approx(-83.2, abs=0.3)
    assert SOUTH.altitude(at(2026, 12, 22, 4, 41)) == pytest.approx(-36.4, abs=0.3)


def test_the_night_near_the_june_solstice():
    # day length from cos H = (sin(-0:50) - sin(lat) sin(dec)) / (cos(lat) cos(dec))
    night = SOUTH.night(at(2026, 6, 21, 23, 0))
    assert near(night.sunset, at(2026, 6, 21, 21, 51))
    assert near(night.sunrise, at(2026, 6, 22, 11, 39))
    assert near(night.midpoint, at(2026, 6, 22, 4, 45))


def test_the_night_near_the_december_solstice():
    night = SOUTH.night(at(2026, 12, 22, 2, 0))
    assert near(night.sunset, at(2026, 12, 21, 23, 44))
    assert near(night.sunrise, at(2026, 12, 22, 9, 38))
    assert near(night.midpoint, at(2026, 12, 22, 4, 41))


def test_the_night_date_changes_at_local_mean_noon():
    noon = SOUTH.local_noon(at(2026, 6, 22, 16, 40))
    assert near(noon, at(2026, 6, 21, 16, 43), datetime.timedelta(minutes=1))
    # until local noon the morning belongs to the night that began on the 21st
    assert SOUTH.night(at(2026, 6, 22, 16, 40)).sunset.date() == datetime.date(
        2026, 6, 21
    )
    assert SOUTH.night(at(2026, 6, 22, 16, 50)).sunset.date() == datetime.date(
        2026, 6, 22
    )
    # the UT date changes during the night, the night does not
    assert SOUTH.night(at(2026, 6, 21, 23, 59)) == SOUTH.night(at(2026, 6, 22, 0, 1))


def test_two_threads_never_share_an_ephem_body(monkeypatch):
    """Both threads hold their body at the same moment, so one object in
    both would be a shared body."""
    real_sun = sun_module.ephem.Sun
    meeting = threading.Barrier(2, timeout=5)
    bodies = {}

    def sun_for_this_thread():
        body = real_sun()
        bodies[threading.current_thread().name] = body
        meeting.wait()
        return body

    times = {"evening": at(2026, 6, 21, 22, 0), "morning": at(2026, 6, 22, 11, 0)}
    expected = {name: SOUTH.altitude(when) for name, when in times.items()}
    monkeypatch.setattr(sun_module.ephem, "Sun", sun_for_this_thread)
    results = {}

    def compute(name):
        results[name] = SOUTH.altitude(times[name])

    threads = [
        threading.Thread(target=compute, args=(name,), name=name) for name in times
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert bodies["evening"] is not bodies["morning"]
    assert results == expected


# ----------------------------------------------------------------------
# condition: sun
# ----------------------------------------------------------------------


def test_sun_below_and_above():
    dusk = at(2026, 6, 21, 22, 50)  # about an hour after sunset
    assert evaluate({"condition": "sun", "below": -12}, dusk).passed
    assert not evaluate({"condition": "sun", "above": -12}, dusk).passed
    afternoon = at(2026, 6, 21, 20, 0)
    assert evaluate({"condition": "sun", "above": 0}, afternoon).passed
    result = evaluate({"condition": "sun", "below": 0}, afternoon)
    assert not result.passed
    assert "not below 0" in result.message


def test_sun_config_errors():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "sun", "below": -12, "above": 0}, "test")
    with pytest.raises(ConfigError):
        parse_condition({"condition": "sun"}, "test")
    with pytest.raises(ConfigError):
        parse_condition({"condition": "sun", "below": -100}, "test")
    with pytest.raises(ConfigError):
        parse_condition({"condition": "sun", "below": "dusk"}, "test")


def test_sun_without_site_coordinates_names_the_problem():
    ctx = make_context()
    condition = parse_condition({"condition": "sun", "below": -12}, "test")
    with pytest.raises(RoleUnavailableError):
        condition.evaluate(ctx, TransientMemory())


# ----------------------------------------------------------------------
# condition: night
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "now, half",
    [
        (at(2026, 6, 21, 17, 0), "evening"),  # afternoon, after local noon
        (at(2026, 6, 21, 23, 0), "evening"),
        (at(2026, 6, 22, 4, 40), "evening"),  # just before the middle
        (at(2026, 6, 22, 4, 50), "morning"),
        (at(2026, 6, 22, 12, 0), "morning"),  # after sunrise
        (at(2026, 6, 22, 16, 40), "morning"),  # until local noon
        (at(2026, 6, 22, 16, 50), "evening"),  # the next night
        (at(2026, 12, 22, 4, 36), "evening"),
        (at(2026, 12, 22, 4, 46), "morning"),
    ],
)
def test_night_evening_and_morning(now, half):
    other = "morning" if half == "evening" else "evening"
    assert evaluate({"condition": "night", "half": half}, now).passed
    assert not evaluate({"condition": "night", "half": other}, now).passed


def test_night_config_errors():
    with pytest.raises(ConfigError):
        parse_condition({"condition": "night"}, "test")
    with pytest.raises(ConfigError):
        parse_condition({"condition": "night", "half": "midnight"}, "test")


def test_night_round_trips_its_config():
    cfg = {"condition": "night", "half": "morning"}
    assert parse_condition(cfg, "test").to_config() == cfg
    cfg = {"condition": "sun", "below": -12.0}
    assert parse_condition(cfg, "test").to_config() == cfg


# ----------------------------------------------------------------------
# the clock
# ----------------------------------------------------------------------


class _DeadSite(FakeSite):
    def ut(self):
        raise TimeoutError("the site does not answer")


def test_now_is_the_host_clock_outside_a_simulation():
    ctx = make_context(site=_DeadSite(), simulated_clock=False)
    host = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    assert abs(ctx.utcnow() - host) < datetime.timedelta(seconds=5)


def test_now_is_the_site_clock_in_a_simulation():
    ctx = make_context(site=FakeSite(ut=at(2030, 1, 1, 3, 0)), simulated_clock=True)
    assert ctx.utcnow() == at(2030, 1, 1, 3, 0)
