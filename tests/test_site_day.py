# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""A day at each site, compared with a golden timeline.

For each site checklist in tests/fixtures/sites/ and each date, the driver
in tests/day.py steps a fake clock from local noon through 24 h, one cycle
of the safety loop and one of the main loop a minute, with the real sun of
the site.  The timeline of the items that fired, with each change of what
the safety rules choose in shadow mode and of the reasons that hold, is
compared with tests/fixtures/timelines/<site>-<date>.txt.

A change of behavior changes the timelines.  To write them again, run

    UPDATE_TIMELINES=1 uv run pytest tests/test_site_day.py

and read the diff of tests/fixtures/timelines/ before committing it.
"""

import datetime
import os
import pathlib

import pytest

from .day import SiteSpec, run_day

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

SITES = {
    "opd": SiteSpec(latitude=-22.5344, longitude=-45.5825, altitude=1864, stations=2),
    "t80s": SiteSpec(latitude=-30.1675, longitude=-70.8047, altitude=2187, stations=3),
}

#: (site, date, local time minus UT in hours): both equinoxes and both
#: solstices
DAYS = [
    ("opd", "2026-03-20", -3),
    ("opd", "2026-06-21", -3),
    ("opd", "2026-09-23", -3),
    ("opd", "2026-12-21", -3),
    ("t80s", "2026-03-20", -3),
    ("t80s", "2026-06-21", -4),
    ("t80s", "2026-09-23", -3),
    ("t80s", "2026-12-21", -3),
]


@pytest.mark.parametrize("site, date, utc_offset", DAYS)
def test_a_day_at_the_site(site, date, utc_offset):
    timeline = run_day(
        SITES[site],
        FIXTURES / "sites" / site,
        datetime.date.fromisoformat(date),
        utc_offset,
    )

    golden = FIXTURES / "timelines" / f"{site}-{date}.txt"
    if os.environ.get("UPDATE_TIMELINES"):
        golden.write_text(timeline)
    assert timeline == golden.read_text()
