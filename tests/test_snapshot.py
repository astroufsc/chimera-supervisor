# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from chimera_supervisor.controllers.supervisor import Supervisor
from chimera_supervisor.core.engine import Engine
from chimera_supervisor.core.exceptions import RoleUnavailableError
from chimera_supervisor.core.snapshot import ROLES, Snapshot

from .fakes import UT, FakeWeatherStation, make_context


def make_engine(read_timeout=10.0, **roles):
    """An engine over the fakes; ``roles`` replaces the instruments of a role
    for both the commands and the reads."""
    ctx = make_context(read_timeout=read_timeout)
    for role, instruments in roles.items():
        setattr(ctx, role, instruments)
        ctx.readers[role] = instruments
    return Engine(ctx=ctx, store=ctx.flags), ctx


def unknown(snapshot: Snapshot) -> dict[str, str]:
    return {
        f"{role}[{index}].{key}": reading.error
        for role in ROLES
        for index, readings in enumerate(getattr(snapshot, role))
        for key, reading in readings.items()
        if reading.unknown
    }


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_the_cycle_starts_with_a_snapshot_of_every_role():
    engine, ctx = make_engine()
    ctx.domes[0].slit_open = True
    ctx.telescopes[0].parked = False
    ctx.weather_stations[0].values["humidity"] = 71.0
    ctx.robobs[0].status = "robstate=ON machine=IDLE"

    engine.run_cycle()

    snapshot = ctx.snapshot
    assert snapshot.time == UT
    assert unknown(snapshot) == {}
    dome = snapshot.require("domes")
    assert dome["slit_open"].value is True
    assert dome["az"].value == 0.0
    telescope = snapshot.require("telescopes")
    assert telescope["parked"].value is False
    assert (telescope["az"].value, telescope["alt"].value) == (180.0, 20.0)
    assert telescope["sensors"].value == {"TM1": 10.0, "FrontRing": 12.0}
    station = snapshot.weather_stations[0]
    assert station["measured_at"].value == UT
    assert station["humidity"].value == 71.0
    assert station["rain"].value is False
    assert snapshot.require("schedulers")["state"].value == "IDLE"
    assert snapshot.require("robobs")["state"].value == "robstate=ON machine=IDLE"
    assert all(reading.read_at >= UT for reading in dome.values())

    engine.run_cycle()
    assert ctx.snapshot is not snapshot


def test_a_read_that_raises_is_unknown_and_warned_once_per_change(caplog):
    engine, ctx = make_engine()
    station = ctx.weather_stations[0]

    def fail():
        raise TimeoutError("no answer")

    station.humidity = fail
    with caplog.at_level(logging.INFO, logger=engine.log.name):
        engine.run_cycle()
        engine.run_cycle()
        snapshot = ctx.snapshot
        assert unknown(snapshot) == {
            "weather_stations[0].humidity": "TimeoutError: no answer"
        }
        assert snapshot.weather_stations[0]["humidity"].value is None
        assert snapshot.weather_stations[0]["wind_speed"].value == 5.0
        assert warnings(caplog) == [
            "snapshot: weather_stations[0].humidity is unknown: TimeoutError: no answer"
        ]

        def fail_remote():
            # a proxy raises the remote error as a plain Exception
            raise Exception("OSError: port closed (traceback=Traceback ...)")

        station.humidity = fail_remote
        engine.run_cycle()
        del station.humidity
        engine.run_cycle()
        engine.run_cycle()

    assert warnings(caplog)[1:] == [
        "snapshot: weather_stations[0].humidity is unknown: OSError: port closed"
    ]
    again = [r for r in caplog.records if "reads again" in r.getMessage()]
    assert [r.getMessage() for r in again] == [
        "snapshot: weather_stations[0].humidity reads again"
    ]
    assert unknown(ctx.snapshot) == {}


def test_nan_is_unknown():
    engine, ctx = make_engine()
    ctx.weather_stations[0].values["dew_point"] = float("nan")
    snapshot = engine.take_snapshot()
    assert unknown(snapshot) == {
        "weather_stations[0].dew_point": "ValueError: not a number (NaN)"
    }


def test_a_read_that_hangs_is_unknown_after_the_timeout():
    engine, ctx = make_engine(read_timeout=0.2)
    station = ctx.weather_stations[0]
    release = threading.Event()
    calls = []

    def hang():
        calls.append("humidity")
        release.wait(5)
        return 60.0

    station.humidity = hang
    try:
        start = time.monotonic()
        snapshot = engine.take_snapshot()
        assert time.monotonic() - start < 1.0
        readings = snapshot.weather_stations[0]
        # read before the hung value
        assert readings["measured_at"].value == UT
        # the hung value and those after it
        assert readings["humidity"].error == "no answer within 0.2 s"
        assert readings["rain"].error == "no answer within 0.2 s"
        # the other instruments answer
        assert snapshot.require("domes")["slit_open"].value is False

        # while its last read runs, the station is not asked again
        snapshot = engine.take_snapshot()
        assert calls == ["humidity"]
        assert snapshot.weather_stations[0]["measured_at"].unknown
    finally:
        release.set()
    for thread in engine._reader._threads.values():
        thread.join(5)

    del station.humidity
    assert unknown(engine.take_snapshot()) == {}


def test_unconfigured_roles_are_absent():
    engine, ctx = make_engine(telescopes=[], schedulers=[], robobs=[])
    snapshot = engine.take_snapshot()
    assert snapshot.telescopes == ()
    assert snapshot.schedulers == ()
    assert snapshot.robobs == ()
    assert unknown(snapshot) == {}
    with pytest.raises(RoleUnavailableError):
        snapshot.require("telescopes")
    assert snapshot.require("domes")["slit_open"].value is False


def test_the_instruments_are_read_in_parallel():
    # each station waits in its humidity read until the other one is there
    barrier = threading.Barrier(2, timeout=2)

    def meet(station):
        def humidity():
            barrier.wait()
            return station.values["humidity"]

        return humidity

    stations = [FakeWeatherStation(), FakeWeatherStation(humidity=80.0)]
    for station in stations:
        station.humidity = meet(station)
    engine, ctx = make_engine(weather_stations=stations)
    snapshot = engine.take_snapshot()
    assert [s["humidity"].value for s in snapshot.weather_stations] == [50.0, 80.0]
    assert unknown(snapshot) == {}


def test_the_readers_have_their_own_proxies_with_the_read_timeout():
    supervisor = Supervisor()
    supervisor["read_timeout"] = 5.0
    supervisor._locations = {"dome": ["/Dome/0"], "weatherstations": ["/W/0", "/W/1"]}
    supervisor.get_proxy = lambda location: SimpleNamespace(
        location=location, __timeout__=None
    )

    ctx = supervisor._build_context()

    assert [proxy.__timeout__ for proxy in ctx.domes] == [300.0]
    assert [proxy.__timeout__ for proxy in ctx.readers["domes"]] == [5.0]
    assert ctx.readers["domes"][0] is not ctx.domes[0]
    assert [p.location for p in ctx.readers["weather_stations"]] == ["/W/0", "/W/1"]
    assert ctx.readers["telescopes"] == []
    assert ctx.read_timeout == 5.0
