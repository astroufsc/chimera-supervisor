# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The site checklists in tests/fixtures/sites/ load with the real loader,
mark their safety items, close an open dome under every lock key that
requires a closed dome, have the safety rules of the weather items, and
stop and close through their response groups.

The fixtures are sanitized copies made by tests/fixtures/sites/refresh.py.
When a refresh adds or removes items, update the counts here.
"""

import collections
import datetime
import pathlib

import pytest

from chimera_supervisor.core.actions import (
    CameraAction,
    DomeAction,
    FanAction,
    ProcedureAction,
    RobObsAction,
    SchedulerAction,
    TelescopeAction,
)
from chimera_supervisor.core.checklist import load_directory
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.rules import Reason
from chimera_supervisor.persistence.state import StateStore

from .fakes import make_context

SITES = pathlib.Path(__file__).parent / "fixtures" / "sites"

#: items per file, and how many of them run by themselves
EXPECTED = {
    "opd": (
        {
            "disk_space.yaml": 1,
            "dome_checks.yaml": 2,
            "night_progress.yaml": 3,
            "open_close.yaml": 7,
            "operator_procedures.yaml": 6,
            "opop_refresh.yaml": 1,
            "qc.yaml": 4,
            "robobs.yaml": 4,
            "scheduler.yaml": 4,
            "ssa_refresh.yaml": 1,
            "station_health.yaml": 5,
            "time_sync.yaml": 1,
            "tonight_queue.yaml": 1,
            "weather.yaml": 13,
        },
        40,
    ),
    "t80s": ({"production.yaml": 56}, 36),
}

#: the items marked ``safety: true``, active or not
SAFETY = {
    "opd": [
        "close_on_humidity",
        "close_on_rain",
        "close_on_wind",
        "close_while_locked_dome",
        "close_while_locked_site",
        "lock_dome_at_hard_cutoff",
        "lock_dome_on_sunrise",
        "lock_on_humidity",
        "lock_on_rain",
        "transparency_lock_day",
        "transparency_lock_night",
        "weather_station_stale",
    ],
    "t80s": [
        "CloseOnDew",
        "CloseOnDew_2",
        "CloseOnHumidity",
        "CloseOnWind",
        "CloseOnWind_2",
        "CloseOnWind_3",
        "DailightCloseOnDew",
        "DailightCloseOnHumidity",
        "DailightOnWind",
        "DailightOnWind_2",
        "DailightTransparencyLock",
        "LockDomeOnSunrise",
        "close_while_locked_dome",
        "close_while_locked_site",
    ],
}


def test_every_site_directory_is_checked():
    assert sorted(path.name for path in SITES.iterdir() if path.is_dir()) == sorted(
        EXPECTED
    )


@pytest.mark.parametrize("site", sorted(EXPECTED))
def test_site_checklist_loads(site):
    per_file, automatic = EXPECTED[site]
    directory = SITES / site

    loaded = load_directory(directory)

    assert loaded.errors == {}
    items = loaded.items
    counts = collections.Counter(pathlib.Path(item.source).name for item in items)
    assert dict(counts) == per_file
    assert sorted(path.name for path in directory.glob("*.yaml")) == sorted(per_file)
    assert sum(item.active and item.automatic for item in items) == automatic

    engine = Engine(ctx=None, store=StateStore(":memory:"))
    engine.load(items)
    assert len(engine.items) == sum(per_file.values())


#: (instrument, lock key) pairs that require a closed dome
CLOSED_DOME_KEYS = {
    "opd": [
        ("dome", "sunup"),
        ("dome", "operator"),
        ("dome", "weather_stale"),
        ("dome", "humidity"),
        ("dome", "wind"),
        ("site", "rain"),
    ],
    "t80s": [
        ("dome", "sunup"),
        ("dome", "operator"),
        ("dome", "humidity"),
        ("dome", "dew"),
        ("dome", "wind"),
        ("site", "transparency"),
    ],
}

#: (instrument, lock key) pairs under which the dome stays open on purpose
OPEN_DOME_KEYS = {
    "opd": [("dome", "manual"), ("site", "transparency")],
    "t80s": [("dome", "commissioning")],
}


@pytest.mark.parametrize("site", sorted(SAFETY))
def test_site_safety_items(site):
    items = load_directory(SITES / site).items
    assert sorted(item.name for item in items if item.safety) == SAFETY[site]


def close_while_locked(site, instrument, key):
    """Run the site's close_while_locked items for one cycle with the dome
    open and one key held; return whether the dome is open after it."""
    items = [
        item
        for item in load_directory(SITES / site).items
        if item.name.startswith("close_while_locked")
    ]
    ctx = make_context()
    engine = Engine(ctx=ctx, store=ctx.flags)
    engine.load(items)
    ctx.domes[0].slit_open = True
    ctx.flags.lock(instrument, key)
    engine.run_cycle()
    return ctx.domes[0].slit_open


@pytest.mark.parametrize(
    "site, instrument, key",
    [(site, *pair) for site, pairs in CLOSED_DOME_KEYS.items() for pair in pairs],
)
def test_close_while_locked_closes_for_each_key(site, instrument, key):
    assert not close_while_locked(site, instrument, key)


@pytest.mark.parametrize(
    "site, instrument, key",
    [(site, *pair) for site, pairs in OPEN_DOME_KEYS.items() for pair in pairs],
)
def test_close_while_locked_leaves_the_dome_open(site, instrument, key):
    assert close_while_locked(site, instrument, key)


MINUTES = datetime.timedelta(minutes=1)

#: the file with the safety section, and its rules: the close limit of the
#: close items, and the reopen limit and delay of the unlock items
RULES = {
    "opd": (
        "weather.yaml",
        (
            Reason("humidity", close=98, reopen=97, reopen_after=15 * MINUTES),
            Reason("wind", close=16, reopen=13, reopen_after=60 * MINUTES),
            Reason("rain", reopen_after=30 * MINUTES),
            Reason(
                "transparency",
                close=35,
                reopen=40,
                reopen_after=15 * MINUTES,
                action="stop",
            ),
        ),
    ),
    "t80s": (
        "production.yaml",
        (
            Reason("humidity", close=85, reopen=70, reopen_after=30 * MINUTES),
            Reason("dew_gap", close=4, reopen=5, reopen_after=30 * MINUTES),
            Reason("wind", close=16, reopen=13, reopen_after=60 * MINUTES),
        ),
    ),
}

#: the groups that the safety section names for a stop and a close
GROUPS = {"opd": ("stop_observing", None), "t80s": ("stop_observing", "close_down")}


@pytest.mark.parametrize("site", sorted(RULES))
def test_site_safety_rules(site):
    name, reasons = RULES[site]
    section = load_directory(SITES / site).rules
    assert pathlib.Path(section.source).name == name
    assert section.reasons == reasons
    assert (section.stop, section.close) == GROUPS[site]
    # shadow mode needs no open procedure
    assert section.open is None


STOP_OBSERVING = [
    RobObsAction("stop"),
    SchedulerAction("stop"),
    TelescopeAction("stop_tracking"),
    CameraAction("abort_exposure"),
]

CLOSE_DOWN = [
    FanAction("switch_off", fan="/CSKFan/DomeFanEast"),
    FanAction("switch_off", fan="/CSKFan/DomeFanWest"),
    FanAction("switch_off", fan="/SchneiderOTBFan/M1"),
    TelescopeAction("close_cover"),
    DomeAction("close_slit"),
]

#: the items that call each group
CALLERS = {
    ("opd", "stop_observing"): [
        "close_on_humidity",
        "close_on_rain",
        "close_on_wind",
        "lock_dome_at_hard_cutoff",
        "lock_dome_on_sunrise",
        "manual_mode",
        "operator_lock",
        "stop_robobs_end_of_night",
        "transparency_lock_night",
        "weather_station_stale",
    ],
    ("t80s", "stop_observing"): [
        "CloseOnDew",
        "CloseOnDew_2",
        "CloseOnHumidity",
        "CloseOnWind",
        "CloseOnWind_2",
        "CloseOnWind_3",
        "CloseTelescope",
        "LockDomeOnSunrise",
        "OperatorLock",
        "ParkTelescope",
        "SchedulerInError",
        "StopSchedEnd",
        "TransparencyLock",
    ],
    ("t80s", "close_down"): [
        "CloseOnDew",
        "CloseOnDew_2",
        "CloseOnHumidity",
        "CloseOnWind",
        "CloseOnWind_2",
        "CloseOnWind_3",
        "CloseTelescope",
        "OperatorLock",
        "ParkTelescope",
        "TransparencyLock",
    ],
}


@pytest.mark.parametrize("site, group", sorted(CALLERS))
def test_site_response_groups(site, group):
    items = {item.name: item for item in load_directory(SITES / site).items}
    assert (
        items[group].responses
        == {
            "stop_observing": STOP_OBSERVING,
            "close_down": CLOSE_DOWN,
        }[group]
    )
    assert not items[group].menu and not items[group].conditions
    callers = sorted(name for name, item in items.items() if group in item.calls)
    assert callers == CALLERS[site, group]
    for name in callers:
        responses = items[name].responses
        start = responses.index(items[group].responses[0])
        assert responses[start : start + len(items[group].responses)] == (
            items[group].responses
        )
        assert not any(isinstance(r, ProcedureAction) for r in responses)


def test_the_close_items_stop_before_they_close():
    items = {item.name: item for item in load_directory(SITES / "t80s").items}
    for name in CALLERS["t80s", "close_down"]:
        calls = [r.item for r in items[name].written if isinstance(r, ProcedureAction)]
        assert calls == ["stop_observing", "close_down"], name
