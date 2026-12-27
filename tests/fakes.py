# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Lightweight instrument fakes for the test suite (no chimera bus needed)."""

import datetime
import threading

from chimera.core.exceptions import RequestTimeoutException

from chimera_supervisor.core import snapshot
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.sun import SiteSun
from chimera_supervisor.notification import RecordingNotifier
from chimera_supervisor.persistence.state import StateStore

UT = datetime.datetime(2026, 7, 6, 3, 0, 0)  # night at the observatory


class Faults:
    """Failure injection shared by the fakes.

    ``fail(method, error)`` makes ``method`` raise ``error`` on every call
    until ``heal(method)``.  The real method does not run, so a failed read
    returns nothing and a failed command changes nothing.  ``hang(method)``
    raises ``RequestTimeoutException``, which is what a chimera proxy call
    raises when the instrument does not answer within the proxy timeout, so
    a test sees a hung call without waiting for one.  ``failed`` lists the
    calls that raised, in order.
    """

    @property
    def failed(self) -> list[str]:
        return self.__dict__.setdefault("_failed", [])

    def fail(self, method: str, error: Exception | None = None) -> None:
        if not callable(getattr(type(self), method, None)):
            raise AttributeError(f"{type(self).__name__} has no method {method!r}")
        if error is None:
            error = RuntimeError(f"{method} failed")

        def failing(*args, **kwargs):
            self.failed.append(method)
            raise error

        setattr(self, method, failing)

    def hang(self, method: str) -> None:
        self.fail(method, RequestTimeoutException(f"no response for {method}"))

    def heal(self, method: str) -> None:
        self.__dict__.pop(method, None)


class FakeSite(Faults):
    """A site whose clock stands at ``ut``.  The conditions compute the sun
    from its coordinates (see :data:`SUN`), so it gives no sun events."""

    latitude = -22.5
    longitude = -45.0  # local mean noon at 15:00 UT
    altitude = 1864.0

    def __init__(self, ut=UT):
        self._ut = ut
        self.sun_az = 60.0
        self.settings = {
            "time_speedup": 1.0,
            # a clock set by the test is a simulated clock
            "time_start": ut.isoformat(sep=" "),
            "horizon": {"night": -18.0, "twilight": -12.0},
        }

    def __getitem__(self, key):
        return self.settings[key]

    def ut(self):
        return self._ut

    def latitude_in_degs(self):
        return self.latitude

    def longitude_in_degs(self):
        return self.longitude

    def altitude_in_m(self):
        return self.altitude

    def sun_azimuth(self, date=None):
        return self.sun_az


#: the sun at the coordinates of FakeSite: at UT it is night, with sunset
#: at 20:29 UT the evening before, the middle of the night at 03:05 UT and
#: sunrise at 09:40 UT
SUN = SiteSun(FakeSite.latitude, FakeSite.longitude, FakeSite.altitude)


class FakeDome(Faults):
    def __init__(self):
        self.slit_open = False
        self.flap_open = False
        self.mode = "stand"
        self.azimuth = 0.0
        self.calls: list[str] = []

    def is_slit_open(self):
        return self.slit_open

    def is_flap_open(self):
        return self.flap_open

    def get_az(self):
        return self.azimuth

    def open_slit(self):
        self.calls.append("open_slit")
        self.slit_open = True

    def close_slit(self):
        self.calls.append("close_slit")
        self.slit_open = False

    def open_flap(self):
        self.calls.append("open_flap")
        self.flap_open = True

    def close_flap(self):
        self.calls.append("close_flap")
        self.flap_open = False

    def track(self):
        self.calls.append("track")
        self.mode = "track"

    def stand(self):
        self.calls.append("stand")
        self.mode = "stand"

    def slew_to_az(self, az):
        self.calls.append(f"slew_to_az:{az:.1f}")
        self.azimuth = az


class SlowDome(FakeDome):
    """A dome whose slit opens until the test releases it."""

    def __init__(self):
        super().__init__()
        self.moving = threading.Event()
        self.release = threading.Event()

    def open_slit(self):
        super().open_slit()
        self.moving.set()
        self.release.wait(10)


class SlowClosingDome(FakeDome):
    """A dome whose slit closes until the test releases it.  Like a chimera
    dome, ``close_slit`` returns when the slit is closed, and the slit reads
    open until then."""

    def __init__(self):
        super().__init__()
        self.moving = threading.Event()
        self.release = threading.Event()

    def close_slit(self):
        self.calls.append("close_slit")
        self.moving.set()
        self.release.wait(10)
        self.slit_open = False


class FakeTelescope(Faults):
    def __init__(self):
        self.parked = True
        self.cover_open = False
        self.slewing = False
        self.tracking = False
        self.azimuth = 180.0
        self.altitude = 20.0
        self.sensors = [("TM1", 10.0), ("FrontRing", 12.0)]
        self.calls: list[str] = []

    def is_parked(self):
        return self.parked

    def get_az(self):
        return self.azimuth

    def get_alt(self):
        return self.altitude

    def is_cover_open(self):
        return self.cover_open

    def is_slewing(self):
        return self.slewing

    def is_tracking(self):
        return self.tracking

    def get_sensors(self):
        return self.sensors

    def park(self):
        self.calls.append("park")
        self.parked = True

    def unpark(self):
        self.calls.append("unpark")
        self.parked = False

    def open_cover(self):
        self.calls.append("open_cover")
        self.cover_open = True

    def close_cover(self):
        self.calls.append("close_cover")
        self.cover_open = False

    def stop_tracking(self):
        self.calls.append("stop_tracking")
        self.tracking = False

    def slew_to_alt_az(self, alt, az):
        self.calls.append(f"slew_to_alt_az:{alt}:{az}")

    def slew_to_ra_dec(self, ra, dec):
        self.calls.append(f"slew_to_ra_dec:{ra}:{dec}")


class FakeWeatherStation(Faults):
    # measurements are stamped on the SITE clock (UT), like a real station at
    # a simulated site - freshness is judged with ctx.utcnow().  `age` is how
    # old the last measurement is (negative: stamped in the future), `stale`
    # makes it two hours old, and a value of float("nan") is a quantity the
    # station does not measure.
    def __init__(self, ut=UT, **values):
        self.values = {
            "humidity": 50.0,
            "temperature": 15.0,
            "wind_speed": 5.0,
            "dew_point": 5.0,
            "sky_transparency": 90.0,
            "raining": False,  # None: no rain sensor, is_raining() raises
            **values,
        }
        self.stale = False
        self.age = datetime.timedelta(0)
        self._ut = ut

    def get_last_measurement_time(self):
        age = datetime.timedelta(hours=2) if self.stale else self.age
        return (self._ut - age).isoformat()

    def humidity(self):
        return self.values["humidity"]

    def temperature(self):
        return self.values["temperature"]

    def wind_speed(self):
        return self.values["wind_speed"]

    def dew_point(self):
        return self.values["dew_point"]

    def sky_transparency(self):
        return self.values["sky_transparency"]

    def is_raining(self):
        if self.values["raining"] is None:
            raise NotImplementedError("no rain sensor on this station")
        return self.values["raining"]


class FakeSwitch(Faults):
    """Fan or lamp."""

    def __init__(self):
        self.on = False
        self.rotation = None
        self.calls: list[str] = []

    def is_switched_on(self):
        return self.on

    def switch_on(self):
        self.calls.append("switch_on")
        self.on = True
        return True

    def switch_off(self):
        self.calls.append("switch_off")
        self.on = False
        return True

    def set_rotation(self, speed):
        self.calls.append(f"set_rotation:{speed:g}")
        self.rotation = speed


class FakeStartStop(Faults):
    """Scheduler or robobs stand-in.  ``stop()`` moves the state to STOP,
    as the core scheduler does, unless ``stuck``."""

    def __init__(self):
        self.status = "IDLE"
        self.running = False
        self.stuck = False
        self.calls: list[str] = []

    def state(self):
        return self.status

    def is_running(self):
        return self.running

    def start(self):
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")
        if not self.stuck:
            self.status = "STOP"

    def wake(self):
        self.calls.append("wake")


class FakeCamera(Faults):
    """A camera whose ``abort_exposure()`` returns, as the core's, whether
    an exposure was aborted."""

    def __init__(self):
        self.exposing = False
        self.calls: list[str] = []

    def is_exposing(self):
        return self.exposing

    def abort_exposure(self, readout=True):
        self.calls.append("abort_exposure")
        aborted, self.exposing = self.exposing, False
        return aborted


def make_context(**overrides) -> Context:
    """A fully-populated context over fakes and an in-memory state store."""
    store = overrides.pop("flags", StateStore(":memory:"))
    site = overrides.pop("site", FakeSite())
    switches = {}

    def resolve(location):
        if location not in switches:
            switches[location] = FakeSwitch()
        return switches[location]

    # the fake site's ut() is a fixed instant, read like a simulated clock
    overrides.setdefault("simulated_clock", True)
    overrides.setdefault("sun", SUN)
    ctx = Context(
        site=site,
        telescopes=[FakeTelescope()],
        domes=[FakeDome()],
        cameras=[FakeCamera()],
        weather_stations=[FakeWeatherStation()],
        schedulers=[FakeStartStop()],
        robobs=[FakeStartStop()],
        flags=store,
        notifier=RecordingNotifier(),
        resolve=resolve,
        **overrides,
    )
    ctx.switches = switches  # type: ignore[attr-defined]
    if "readers" not in overrides:
        # the same fakes stand in for the reader proxies
        ctx.readers = {role: list(getattr(ctx, role)) for role in snapshot.ROLES}
    for name in ("site", "telescope", "dome", "scheduler", "robobs", "weatherstations"):
        store.register_instrument(name)
    return ctx
