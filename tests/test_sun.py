# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The ``sun`` and ``night`` conditions, the sun model behind them, and the
clock that conditions read."""

import datetime
import math
import threading

import pytest

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core import sun as sun_module
from chimera_supervisor.core.conditions import TransientMemory, parse_condition
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.sun import SiteSun
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

from .fakes import FakeSite, make_context

# a southern site: local mean noon at 16:43 UT
SOUTH = SiteSun(latitude=-30.1678, longitude=-70.8056, elevation=2187.0)

MINUTES = datetime.timedelta(minutes=3)


def at(*args):
    return datetime.datetime(*args)


def near(value, expected, tolerance=MINUTES):
    return abs(value - expected) <= tolerance


def evaluate(cfg, now):
    """Evaluate one condition in a cycle at ``now``."""
    ctx = make_context(site=FakeSite(ut=now), sun=SOUTH)
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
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


def test_local_noon_comes_from_the_longitude():
    # 12:00 UT + 70.8056/15 h
    noon = at(2026, 6, 21, 16, 43, 13, 344000)
    day = datetime.timedelta(days=1)
    minute = datetime.timedelta(minutes=1)
    assert SOUTH.local_noon(noon - minute) == noon - day
    assert SOUTH.local_noon(noon) == noon
    assert SOUTH.local_noon(noon + minute) == noon
    # east of Greenwich local noon comes before 12:00 UT
    east = SiteSun(latitude=-33.9, longitude=150.0, elevation=0.0)
    assert east.local_noon(at(2026, 6, 21, 3)) == at(2026, 6, 21, 2)


def test_the_night_has_the_events_of_the_core_site():
    """The twilights are at the site's horizon altitudes, at elevation 0,
    and they come in order through the night."""
    night = SOUTH.night(at(2026, 12, 21, 20, 0))
    assert night.noon < night.sunset < night.sunset_twilight_begin
    assert night.sunset_twilight_begin < night.sunset_twilight_end
    assert night.sunset_twilight_end < night.sunrise_twilight_begin
    assert night.sunrise_twilight_begin < night.sunrise_twilight_end < night.sunrise
    observer = SOUTH.observer(night.sunset_twilight_end)
    observer.elevation = 0
    sun = sun_module.ephem.Sun()
    sun.compute(observer)
    assert math.degrees(sun.alt) == pytest.approx(-18, abs=0.3)
    # a site that moves its night horizon moves the twilights
    shallow = SiteSun.from_horizon(
        SOUTH.latitude, SOUTH.longitude, SOUTH.elevation, {"night": -15}
    )
    assert shallow.twilight_horizon == -9
    later = shallow.night(at(2026, 12, 21, 20, 0))
    assert later.sunset_twilight_end < night.sunset_twilight_end
    assert later.sunrise_twilight_begin > night.sunrise_twilight_begin


def test_a_horizon_with_an_unknown_key_is_refused():
    with pytest.raises(ValueError):
        SiteSun.from_horizon(-30, -70, 2000, {"dawn": -15})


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


def test_sun_without_site_coordinates_is_unknown():
    ctx = make_context(sun=None)
    Engine(ctx=ctx, store=ctx.flags).take_snapshot()
    condition = parse_condition({"condition": "sun", "below": -12}, "test")
    result = condition.evaluate(ctx, TransientMemory())
    assert result.passed is None
    assert "coordinates are unknown" in result.message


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


# ----------------------------------------------------------------------
# the controller reads the site
# ----------------------------------------------------------------------


def _supervisor(tmp_path, site):
    """A Supervisor over ``site`` after its first control tick, with no
    loop running."""
    supervisor = Supervisor()
    supervisor["checklist_dir"] = str(tmp_path)
    supervisor["heartbeat_file"] = str(tmp_path / "supervisor_heartbeat")
    supervisor.store = StateStore(":memory:")
    supervisor.notifier = RecordingNotifier()
    supervisor._locations = {"site": ["/Site/0"]}
    supervisor.get_proxy = {"/Site/0": site}.__getitem__
    supervisor.engine = Engine(
        ctx=supervisor._build_context(), store=supervisor.store, safety=False
    )
    supervisor._setup_loops()
    supervisor._events_connected = True
    return supervisor


def test_the_controller_reads_the_site_until_a_read_works(tmp_path):
    site = FakeSite()
    site.hang("latitude_in_degs")
    supervisor = _supervisor(tmp_path, site)

    assert not supervisor._read_site()
    supervisor.control()
    supervisor.control()
    assert site.failed == ["latitude_in_degs"] * 3
    assert len(supervisor.notifier.messages) == 1
    assert "could not read the site's coordinates" in supervisor.notifier.messages[0]
    assert supervisor.engine.ctx.sun is None

    site.heal("latitude_in_degs")
    supervisor.control()
    sun = SiteSun(FakeSite.latitude, FakeSite.longitude, FakeSite.altitude)
    assert supervisor.engine.ctx.sun == sun
    assert supervisor.safety_engine.ctx.sun == sun
    assert supervisor.safety_engine.ctx.simulated_clock

    supervisor.control()
    assert site.failed == ["latitude_in_degs"] * 3
    assert len(supervisor.notifier.messages) == 1


def test_a_site_without_a_simulated_clock_gives_the_host_clock(tmp_path):
    site = FakeSite()
    site.settings.update(time_start="", horizon={"night": -15.0})
    supervisor = _supervisor(tmp_path, site)
    assert supervisor._read_site()
    supervisor._set_contexts()
    ctx = supervisor.engine.ctx
    assert not ctx.simulated_clock
    assert ctx.sun.night_horizon == -15.0
    assert ctx.sun.twilight_horizon == -9.0
    site.hang("ut")
    host = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    assert abs(ctx.utcnow() - host) < datetime.timedelta(seconds=5)
    assert site.failed == []


def test_a_site_that_runs_faster_is_a_simulated_clock(tmp_path):
    site = FakeSite()
    site.settings.update(time_start="", time_speedup=60.0)
    supervisor = _supervisor(tmp_path, site)
    assert supervisor._read_site()
    assert supervisor._simulated_clock
