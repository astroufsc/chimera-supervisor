# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The sun and the night at the site, computed in the supervisor process.

The controller reads the site's coordinates and its ``horizon`` setting once,
and from then on the ``time``, ``sun`` and ``night`` conditions compute the
sun here, without a call to the site.

Every computation builds its own ``ephem.Observer`` and ``ephem.Sun``.
``compute()`` and the rise and set searches write into the body they are
given, so a body shared between threads can hand one caller the answer
computed for another.

The events follow the conventions of the chimera ``Site``: sunset and
sunrise at horizon 0 for the upper limb of the sun, with refraction from
ephem's standard pressure and temperature, at the site's elevation; the
twilights at the ``horizon`` altitudes of the site (``night`` -18 and
``twilight`` -12 degrees by default), at elevation 0.
"""

import datetime
import functools
import math
from dataclasses import dataclass
from typing import NamedTuple

import ephem

#: the core Site derives the twilight altitude this far above the night
#: altitude when its ``horizon`` setting gives only the night
TWILIGHT_BRACKET = 6.0


class Night(NamedTuple):
    """The night under way from one local mean noon to the next, its events
    in naive UTC."""

    #: the local mean noon at which this night starts
    noon: datetime.datetime
    sunset: datetime.datetime
    #: the sun sets through the twilight altitude
    sunset_twilight_begin: datetime.datetime
    #: the sun sets through the night altitude
    sunset_twilight_end: datetime.datetime
    #: the sun rises through the night altitude
    sunrise_twilight_begin: datetime.datetime
    #: the sun rises through the twilight altitude
    sunrise_twilight_end: datetime.datetime
    sunrise: datetime.datetime

    @property
    def midpoint(self) -> datetime.datetime:
        """Half way between sunset and sunrise."""
        return self.sunset + (self.sunrise - self.sunset) / 2


@dataclass(frozen=True)
class SiteSun:
    """The sun seen from one site.

    ``latitude`` and ``longitude`` are in degrees, north and east positive.
    ``elevation`` is in metres.  ``night_horizon`` and ``twilight_horizon``
    are the sun altitudes in degrees of the twilight events.
    """

    latitude: float
    longitude: float
    elevation: float
    night_horizon: float = -18.0
    twilight_horizon: float = -12.0

    @classmethod
    def from_horizon(
        cls, latitude: float, longitude: float, elevation: float, horizon: object
    ) -> "SiteSun":
        """A ``SiteSun`` from the core Site's ``horizon`` setting, a mapping
        with ``night`` and optionally ``twilight``, in degrees."""
        horizon = horizon or {}
        if not isinstance(horizon, dict) or set(horizon) - {"night", "twilight"}:
            raise ValueError(
                f"horizon: expected 'night' and 'twilight' in degrees, got {horizon!r}"
            )
        night = float(horizon.get("night", -18.0))
        twilight = horizon.get("twilight")
        if twilight is None or str(twilight).strip() == "":
            twilight = night + TWILIGHT_BRACKET
        return cls(latitude, longitude, elevation, night, float(twilight))

    def observer(self, when: datetime.datetime) -> ephem.Observer:
        """A new observer at the site at ``when`` (naive UTC)."""
        observer = ephem.Observer()
        # a float is read as radians, a string as degrees
        observer.lat = math.radians(self.latitude)
        observer.lon = math.radians(self.longitude)
        observer.elevation = self.elevation
        observer.date = when
        return observer

    def altitude(self, when: datetime.datetime) -> float:
        """Altitude of the sun's centre at ``when`` (naive UTC), in degrees,
        with refraction, as the core Site's ``sun_altitude()``."""
        sun = ephem.Sun()
        sun.compute(self.observer(when))
        return math.degrees(sun.alt)

    def local_noon(self, when: datetime.datetime) -> datetime.datetime:
        """The last local mean noon at or before ``when`` (naive UTC).

        Local mean noon is 12:00 UT minus longitude/15 hours. It comes from
        the longitude, not from a time zone, so summer time cannot move it.
        """
        midnight = datetime.datetime.combine(when.date(), datetime.time())
        noon = midnight + datetime.timedelta(hours=12 - self.longitude / 15)
        if noon > when:
            noon -= datetime.timedelta(days=1)
        return noon

    def night(self, when: datetime.datetime) -> Night:
        """The night under way at ``when`` (naive UTC): from the last local
        mean noon to the next, each event is the first one after that noon.
        So before local noon every event is last night's, and from local
        noon tonight's."""
        return _night(self, self.local_noon(when))


@functools.lru_cache(maxsize=8)
def _night(sun: SiteSun, noon: datetime.datetime) -> Night:
    """The events of the night that starts at ``noon``.  Cached, because
    every cycle of both loops asks for the same night until the next noon."""

    def event(rising: bool, horizon: float | None) -> datetime.datetime:
        observer = sun.observer(noon)
        if horizon is not None:
            observer.elevation = 0
            observer.horizon = math.radians(horizon)
        find = observer.next_rising if rising else observer.next_setting
        return find(ephem.Sun()).datetime()

    return Night(
        noon=noon,
        sunset=event(False, None),
        sunset_twilight_begin=event(False, sun.twilight_horizon),
        sunset_twilight_end=event(False, sun.night_horizon),
        sunrise_twilight_begin=event(True, sun.night_horizon),
        sunrise_twilight_end=event(True, sun.twilight_horizon),
        sunrise=event(True, None),
    )
