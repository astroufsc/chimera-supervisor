# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The sun and the night at the site, computed in the supervisor process.

Every call builds its own ``ephem.Observer`` and ``ephem.Sun``. ``compute()``
and the rise and set searches write into the body they are given, so a body
shared between threads can hand one caller the answer computed for another.

Sunset and sunrise use ephem's defaults, as the core ``Site`` does: horizon
0, the upper limb of the sun, and refraction from ephem's standard pressure
and temperature.
"""

import datetime
import math
from dataclasses import dataclass
from typing import NamedTuple

import ephem


class Night(NamedTuple):
    """One night, in naive UTC: from its sunset to the next sunrise."""

    sunset: datetime.datetime
    midpoint: datetime.datetime
    sunrise: datetime.datetime


@dataclass(frozen=True)
class SiteSun:
    """The sun seen from one site.

    ``latitude`` and ``longitude`` are in degrees, north and east positive.
    ``elevation`` is in metres.
    """

    latitude: float
    longitude: float
    elevation: float

    def _observer(self, when: datetime.datetime) -> ephem.Observer:
        observer = ephem.Observer()
        # a float is read as radians, a string as degrees
        observer.lat = math.radians(self.latitude)
        observer.lon = math.radians(self.longitude)
        observer.elevation = self.elevation
        observer.date = when
        return observer

    def altitude(self, when: datetime.datetime) -> float:
        """Altitude of the sun's centre at ``when`` (naive UTC), in degrees,
        with refraction."""
        sun = ephem.Sun()
        sun.compute(self._observer(when))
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
        """The night under way at ``when`` (naive UTC).

        The night's date changes at local mean noon: from one local noon to
        the next, the night is the one whose sunset follows the first noon.
        """
        sun = ephem.Sun()
        observer = self._observer(self.local_noon(when))
        sunset = observer.next_setting(sun).datetime()
        observer.date = sunset
        sunrise = observer.next_rising(sun).datetime()
        return Night(sunset, sunset + (sunrise - sunset) / 2, sunrise)
