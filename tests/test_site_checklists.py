# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The site checklists in tests/fixtures/sites/ load with the real loader.

The fixtures are sanitized copies made by tests/fixtures/sites/refresh.py.
When a refresh adds or removes items, update the counts here.
"""

import collections
import pathlib

import pytest

from chimera_supervisor.core.checklist import load_directory
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.persistence.state import StateStore

SITES = pathlib.Path(__file__).parent / "fixtures" / "sites"

#: items per file, and how many of them run by themselves
EXPECTED = {
    "opd": (
        {
            "disk_space.yaml": 1,
            "dome_checks.yaml": 2,
            "night_progress.yaml": 3,
            "open_close.yaml": 5,
            "operator_procedures.yaml": 7,
            "opop_refresh.yaml": 1,
            "qc.yaml": 4,
            "robobs.yaml": 4,
            "scheduler.yaml": 4,
            "ssa_refresh.yaml": 1,
            "station_health.yaml": 5,
            "time_sync.yaml": 1,
            "tonight_queue.yaml": 1,
            "weather.yaml": 12,
        },
        38,
    ),
    "t80s": ({"production.yaml": 53}, 35),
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
