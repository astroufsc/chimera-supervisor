# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""End-to-end: the Supervisor controller inside a real chimera Manager/Bus
with fake instruments (no network beyond localhost, no hardware)."""

import random
import threading
import time

import pytest


@pytest.fixture
def observatory(tmp_path, request):
    """A running supervisor. Parametrize indirectly with ``site`` (extra Site
    configuration) and ``checklist`` (YAML text) to change either."""
    options = getattr(request, "param", {})
    from chimera.core.bus import Bus
    from chimera.core.manager import Manager
    from chimera.core.site import Site
    from chimera.instruments.fakedome import FakeDome
    from chimera.instruments.faketelescope import FakeTelescope
    from chimera.instruments.fakeweatherstation import FakeWeatherStation

    from chimera_supervisor.controllers.supervisor import Supervisor

    checklist_dir = tmp_path / "checklist"
    checklist_dir.mkdir()
    (checklist_dir / "test.yaml").write_text(
        options.get("checklist")
        or """
checklist:
  notify_when_parked:
    conditions:
      - condition: telescope
        state: parked
    responses:
      - action: notify
        message: telescope is parked
  park_it:
    responses:
      - action: telescope
        do: park
"""
    )

    port = random.randint(20000, 60000)
    bus = Bus(f"tcp://127.0.0.1:{port}")
    manager = Manager(bus=bus)
    threading.Thread(target=bus.run_forever, daemon=True).start()
    time.sleep(0.5)

    manager.add_class(
        Site,
        "obs",
        {
            "name": "T80S",
            "latitude": "-30:10:04",
            "longitude": "-70:48:20",
            "altitude": 2187,
            **options.get("site", {}),
        },
        start=True,
    )
    manager.add_class(FakeTelescope, "tel", start=True)
    manager.add_class(FakeDome, "dome", {"telescope": "/FakeTelescope/tel"}, start=True)
    manager.add_class(FakeWeatherStation, "ws", start=True)
    manager.add_class(
        Supervisor,
        "main",
        {
            "site": "/Site/obs",
            "telescope": "/FakeTelescope/tel",
            "dome": "/FakeDome/dome",
            "camera": None,
            "weatherstations": "/FakeWeatherStation/ws",
            "checklist_dir": str(checklist_dir),
            "state_db": str(tmp_path / "state.db"),
        },
        start=True,
    )

    proxy = manager.get_proxy(f"tcp://127.0.0.1:{port}/Supervisor/main")
    telescope = manager.get_proxy(f"tcp://127.0.0.1:{port}/FakeTelescope/tel")
    yield proxy, telescope

    manager.shutdown()
    bus.shutdown()


def test_supervisor_over_the_bus(observatory):
    proxy, telescope = observatory

    assert proxy.items() == ["notify_when_parked", "park_it"]
    assert proxy.manual_items() == ["park_it"]
    assert proxy.safety_items() == []
    # a role flag holds only lock keys: with none held it is ready
    assert "telescope: ready" in proxy.status_summary()

    # manual procedure over RPC: queued on the main loop, it parks the fake
    # telescope, and writes no flag
    assert telescope.is_parked() is False
    assert proxy.run_action("park_it") is True
    deadline = time.monotonic() + 10
    while not telescope.is_parked() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert telescope.is_parked() is True
    assert proxy.get_flag("telescope") == "ready"

    # named locks over RPC
    proxy.lock_instrument("dome", "testkey")
    assert proxy.get_flag("dome") == "lock"
    assert proxy.unlock_instrument("dome", "testkey") == []
    assert proxy.get_flag("dome") == "ready"

    # live reload
    assert "2 item(s)" in proxy.reload_checklist()

    # an automatic cycle runs without blowing up
    assert proxy.wakeup() is True
    time.sleep(1.5)


SUN_CHECKLIST = """
checklist:
  ready_at_midnight:
    run: always
    conditions:
      - condition: sun
        below: -80
      - condition: night
        half: morning
    responses:
      - action: lock
        instrument: site
        key: midnight
"""


@pytest.mark.parametrize(
    "observatory",
    [
        {
            # just after the middle of a June night, when the sun is near
            # its lowest at this latitude
            "site": {"time_start": "2026-06-22 04:50:00"},
            "checklist": SUN_CHECKLIST,
        }
    ],
    indirect=True,
)
def test_sun_and_night_from_the_site_over_the_bus(observatory):
    """The supervisor reads the site's coordinates and its simulated clock
    over the bus, and the sun and night conditions use both."""
    proxy, _ = observatory
    deadline = time.monotonic() + 10
    while proxy.get_flag("site") != "lock" and time.monotonic() < deadline:
        proxy.wakeup()
        time.sleep(0.2)
    assert proxy.get_flag("site") == "lock"
