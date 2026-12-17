# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import pytest

from chimera_supervisor.core.actions import parse_action
from chimera_supervisor.core.exceptions import ActionError, ConfigError
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag

from .fakes import FakeCamera, FakeDome, FakeStartStop, FakeTelescope, make_context


def run(cfg, ctx):
    parse_action(cfg, "test").execute(ctx)


@pytest.mark.parametrize("instrument", ["dome", "site"])
def test_dome_open_slit_is_refused_while_a_key_is_held(instrument):
    ctx = make_context()
    ctx.flags.lock(instrument, "operator")
    with pytest.raises(ActionError):
        run({"action": "dome", "do": "open_slit"}, ctx)
    assert not ctx.domes[0].slit_open

    ctx.flags.unlock(instrument, "operator")
    run({"action": "dome", "do": "open_slit"}, ctx)
    assert ctx.domes[0].slit_open


def test_dome_opens_with_a_new_state_database():
    # no key held: the site and the dome are ready, with no flag to set first
    ctx = make_context()
    run({"action": "dome", "do": "open_slit"}, ctx)
    assert ctx.domes[0].slit_open


def test_dome_close_slit_always_closes():
    ctx = make_context()
    ctx.domes[0].slit_open = True
    ctx.flags.lock("dome", "rain")
    run({"action": "dome", "do": "close_slit"}, ctx)
    assert not ctx.domes[0].slit_open
    assert ctx.flags.active_keys("dome") == ["rain"]
    assert ctx.notifier.messages == ["Closing dome slit..."]


def test_dome_close_slit_skipped_when_closed():
    ctx = make_context()
    run({"action": "dome", "do": "close_slit"}, ctx)
    assert "close_slit" not in ctx.domes[0].calls
    # nothing is sent, so nothing is announced
    assert ctx.notifier.messages == []


def test_dome_close_slit_sent_after_failed_read(caplog):
    ctx = make_context()
    dome = ctx.domes[0]
    dome.slit_open = True

    def failed_read():
        raise TimeoutError("slit position unknown")

    dome.is_slit_open = failed_read
    with caplog.at_level("WARNING", logger=ctx.log.name):
        run({"action": "dome", "do": "close_slit"}, ctx)
    assert dome.calls == ["close_slit"]
    assert not dome.slit_open
    assert "slit position unknown" in caplog.text


def test_dome_slew_to_azimuth():
    ctx = make_context()
    run({"action": "dome", "do": "slew", "azimuth": 90}, ctx)
    assert ctx.domes[0].azimuth == 90.0


def test_dome_slew_opposes_sun():
    # sun_azimuth() crosses the bus; sunpos()'s Position does not
    ctx = make_context()
    ctx.site.sun_az = 300.0
    run({"action": "dome", "do": "slew", "azimuth": "oppose_sun"}, ctx)
    assert ctx.domes[0].azimuth == 120.0
    assert isinstance(ctx.domes[0].azimuth, float)


def test_telescope_park():
    ctx = make_context()
    ctx.telescopes[0].parked = False
    run({"action": "telescope", "do": "park"}, ctx)
    assert ctx.telescopes[0].parked


def test_a_failed_telescope_action_does_not_block_the_next_unpark():
    ctx = make_context()
    telescope = ctx.telescopes[0]

    def fail():
        raise TimeoutError("no answer")

    telescope.park = fail
    with pytest.raises(ActionError, match="could not park"):
        run({"action": "telescope", "do": "park"}, ctx)

    run({"action": "telescope", "do": "unpark"}, ctx)
    assert not telescope.parked


def test_telescope_open_cover_is_refused_while_the_site_holds_a_key():
    ctx = make_context()
    ctx.flags.lock("site", "rain")
    with pytest.raises(ActionError):
        run({"action": "telescope", "do": "open_cover"}, ctx)
    ctx.flags.unlock("site", "rain")
    run({"action": "telescope", "do": "open_cover"}, ctx)
    assert ctx.telescopes[0].cover_open


def test_fan_on_with_speed():
    ctx = make_context()
    run({"action": "fan", "do": "switch_on", "fan": "/Fan/east", "speed": 600}, ctx)
    fan = ctx.resolve("/Fan/east")
    assert fan.on and fan.rotation == 600


def test_fan_off():
    ctx = make_context()
    ctx.resolve("/Fan/east").on = True
    run({"action": "fan", "do": "switch_off", "fan": "/Fan/east"}, ctx)
    assert not ctx.resolve("/Fan/east").on


def test_lamp_on_off():
    ctx = make_context()
    run({"action": "lamp", "do": "switch_on", "lamp": "/Lamp/dome"}, ctx)
    assert ctx.resolve("/Lamp/dome").on
    run({"action": "lamp", "do": "switch_off", "lamp": "/Lamp/dome"}, ctx)
    assert not ctx.resolve("/Lamp/dome").on


def test_set_flag_by_name_and_legacy_int():
    ctx = make_context()
    run({"action": "set_flag", "instrument": "SkyFlat", "flag": "ready"}, ctx)
    assert ctx.flags.get_flag("SkyFlat") == Flag.READY
    run({"action": "set_flag", "instrument": "SkyFlat", "flag": 3}, ctx)
    assert ctx.flags.get_flag("SkyFlat") == Flag.CLOSE


def test_lock_unlock_round_trip():
    ctx = make_context()
    run({"action": "lock", "instrument": "dome", "key": "dew"}, ctx)
    assert ctx.flags.has_key("dome", "dew")
    run({"action": "unlock", "instrument": "dome", "key": "dew"}, ctx)
    assert ctx.flags.get_flag("dome") == Flag.READY


def test_unlock_with_remaining_keys_does_not_raise():
    ctx = make_context()
    ctx.flags.lock("dome", "dew")
    ctx.flags.lock("dome", "operator")
    # partial release is not an ActionError (legacy tolerated it)
    run({"action": "unlock", "instrument": "dome", "key": "dew"}, ctx)
    assert ctx.flags.get_flag("dome") == Flag.LOCK
    assert ctx.notifier.messages[-1] == (
        "dome: released key 'dew', still locked with key(s) ['operator']"
    )


def test_notify_and_send_photo():
    ctx = make_context()
    run({"action": "notify", "message": "hello"}, ctx)
    assert "hello" in ctx.notifier.messages
    run({"action": "send_photo", "url": "http://x/y.jpg", "message": "cam"}, ctx)
    assert ctx.notifier.photos == [("http://x/y.jpg", "cam")]


def test_run_script(tmp_path):
    ctx = make_context()
    marker = tmp_path / "ran"
    script = tmp_path / "do.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    run({"action": "run_script", "path": str(script)}, ctx)
    assert marker.exists()


def test_run_script_expands_home_and_vars_in_existence_check(tmp_path, monkeypatch):
    ctx = make_context()
    marker = tmp_path / "ran"
    script = tmp_path / "do.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    run({"action": "run_script", "path": "$HOME/do.sh"}, ctx)
    run({"action": "run_script", "path": "~/do.sh"}, ctx)
    assert marker.exists()


def test_run_script_missing_or_failing(tmp_path):
    ctx = make_context()
    with pytest.raises(ActionError):
        run({"action": "run_script", "path": str(tmp_path / "nope.sh")}, ctx)
    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/sh\nexit 3\n")
    bad.chmod(0o755)
    with pytest.raises(ActionError):
        run({"action": "run_script", "path": str(bad)}, ctx)


def test_run_script_timeout_kills_hung_script(tmp_path):
    ctx = make_context()
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 60\n")
    slow.chmod(0o755)
    with pytest.raises(ActionError, match="timed out"):
        run({"action": "run_script", "path": str(slow), "timeout": "1s"}, ctx)
    assert any("killed after 1s" in m for m in ctx.notifier.messages)


def test_run_script_timeout_must_be_positive():
    with pytest.raises(ConfigError):
        parse_action({"action": "run_script", "path": "/x.sh", "timeout": 0}, "test")


def test_run_script_background_does_not_block(tmp_path):
    import time

    ctx = make_context()
    marker = tmp_path / "ran"
    script = tmp_path / "bg.sh"
    script.write_text(f"#!/bin/sh\nsleep 0.3\ntouch {marker}\n")
    script.chmod(0o755)
    t0 = time.monotonic()
    run({"action": "run_script", "path": str(script), "background": True}, ctx)
    assert time.monotonic() - t0 < 0.25  # returned before the script finished
    assert not marker.exists()
    for _ in range(50):
        if marker.exists():
            break
        time.sleep(0.1)
    assert marker.exists()


def test_run_script_background_reports_failure(tmp_path):
    import time

    ctx = make_context()
    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/sh\nexit 3\n")
    bad.chmod(0o755)
    run({"action": "run_script", "path": str(bad), "background": True}, ctx)
    for _ in range(50):
        if any("status 3" in m for m in ctx.notifier.messages):
            break
        time.sleep(0.1)
    assert any("status 3" in m for m in ctx.notifier.messages)


def test_run_script_failure_reports_output(tmp_path):
    """A check script's own message is what tells the operator what is wrong."""
    ctx = make_context()
    bad = tmp_path / "check.sh"
    bad.write_text("#!/bin/sh\necho 'clock is NOT on the GPS reference' >&2\nexit 1\n")
    bad.chmod(0o755)
    with pytest.raises(ActionError):
        run({"action": "run_script", "path": str(bad)}, ctx)
    assert any("clock is NOT on the GPS reference" in m for m in ctx.notifier.messages)


def test_run_script_quiet_only_speaks_on_failure(tmp_path):
    ctx = make_context()
    ok = tmp_path / "ok.sh"
    ok.write_text("#!/bin/sh\necho fine\nexit 0\n")
    ok.chmod(0o755)
    run({"action": "run_script", "path": str(ok), "quiet": True}, ctx)
    assert ctx.notifier.messages == []  # nothing at all on a passing check

    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/sh\necho broken\nexit 2\n")
    bad.chmod(0o755)
    with pytest.raises(ActionError):
        run({"action": "run_script", "path": str(bad), "quiet": True}, ctx)
    assert any("broken" in m and "status 2" in m for m in ctx.notifier.messages)


def test_run_script_logs_output_on_success_without_broadcasting(tmp_path, caplog):
    """Happy-path output is recorded in the log (verifiable later) but never
    sent to the operator/Telegram - this is what the GPS check relies on."""
    import logging

    ctx = make_context()
    ok = tmp_path / "check.sh"
    ok.write_text("#!/bin/sh\necho 'MBG,stratum 1,offset 3e-06s'\nexit 0\n")
    ok.chmod(0o755)
    with caplog.at_level(logging.INFO, logger="chimera_supervisor.checklist"):
        run({"action": "run_script", "path": str(ok), "quiet": True}, ctx)
    assert ctx.notifier.messages == []  # nothing to the operator
    assert "MBG,stratum 1,offset 3e-06s" in caplog.text  # but kept in the log
    assert any(r.levelno == logging.INFO for r in caplog.records)


def test_run_script_output_is_truncated(tmp_path):
    ctx = make_context()
    noisy = tmp_path / "noisy.sh"
    noisy.write_text("#!/bin/sh\nyes abcdefgh | head -2000\nexit 1\n")
    noisy.chmod(0o755)
    with pytest.raises(ActionError):
        run({"action": "run_script", "path": str(noisy), "quiet": True}, ctx)
    (message,) = [m for m in ctx.notifier.messages if "status 1" in m]
    assert "[...]" in message
    assert len(message) < 1500  # tail only, keeps notifications sane


def test_run_script_config_roundtrip():
    action = parse_action(
        {
            "action": "run_script",
            "path": "/x.sh",
            "timeout": "5m",
            "background": True,
            "quiet": True,
        },
        "test",
    )
    assert action.to_config() == {
        "action": "run_script",
        "path": "/x.sh",
        "timeout": "5m",
        "background": True,
        "quiet": True,
    }
    # defaults stay out of the config (legacy converter emits the bare form)
    assert parse_action(
        {"action": "run_script", "path": "/x.sh"}, "test"
    ).to_config() == {
        "action": "run_script",
        "path": "/x.sh",
    }


def test_scheduler_start_stop():
    ctx = make_context()
    run({"action": "scheduler", "do": "start"}, ctx)
    assert ctx.schedulers[0].calls == ["start"]
    run({"action": "scheduler", "do": "stop"}, ctx)
    assert ctx.schedulers[0].calls == ["start", "stop"]


def test_robobs_start_wakes_it():
    ctx = make_context()
    run({"action": "robobs", "do": "start"}, ctx)
    assert ctx.robobs[0].calls == ["start", "wake"]
    run({"action": "robobs", "do": "stop"}, ctx)
    assert ctx.robobs[0].calls[-1] == "stop"


def test_an_action_tries_each_instrument_and_names_each_failure():
    ctx = make_context()
    ctx.domes = [FakeDome(), FakeDome(), FakeDome()]
    for dome in ctx.domes:
        dome.slit_open = True
    ctx.domes[0].fail("close_slit", RuntimeError("no answer"))
    ctx.domes[2].fail("is_slit_open", RuntimeError("bus error"))
    ctx.domes[2].fail("close_slit", RuntimeError("motor fault"))
    with pytest.raises(ActionError) as raised:
        run({"action": "dome", "do": "close_slit"}, ctx)
    assert str(raised.value) == (
        "dome 1: could not close dome slit: no answer; "
        "dome 3: could not close dome slit: motor fault"
    )
    # the dome between them still closed
    assert not ctx.domes[1].slit_open

    ctx.telescopes = [FakeTelescope(), FakeTelescope()]
    ctx.telescopes[0].hang("close_cover")
    with pytest.raises(ActionError, match="^telescope 1: no response for close_cover$"):
        run({"action": "telescope", "do": "close_cover"}, ctx)
    assert ctx.telescopes[1].calls == ["close_cover"]


def test_stop_tracking_skips_a_telescope_that_does_not_track_or_cannot():
    ctx = make_context()
    idle, tracking, unable, remote = (FakeTelescope() for _ in range(4))
    tracking.tracking = True
    unable.fail("is_tracking", NotImplementedError())
    # a proxy raises a remote error as an Exception named by its class
    remote.tracking = True
    remote.fail("stop_tracking", Exception("NotImplementedError:  (traceback=...)"))
    ctx.telescopes = [idle, tracking, unable, remote]
    run({"action": "telescope", "do": "stop_tracking"}, ctx)
    assert idle.calls == [] and tracking.calls == ["stop_tracking"]
    assert not tracking.tracking
    assert ctx.notifier.messages == ["Stopping telescope tracking."] * 2

    # any other error is a failure
    broken = FakeTelescope()
    broken.fail("is_tracking", RuntimeError("bus error"))
    ctx.telescopes = [broken]
    with pytest.raises(ActionError, match="telescope 1: bus error"):
        run({"action": "telescope", "do": "stop_tracking"}, ctx)


@pytest.mark.parametrize("state", ["OFF", "STOP", "STOPPING", "SHUTDOWN"])
def test_a_scheduler_stop_counts_these_states_as_stopped(state):
    ctx = make_context()
    scheduler = ctx.schedulers[0]
    scheduler.stuck, scheduler.status = True, state
    run({"action": "scheduler", "do": "stop"}, ctx)
    assert scheduler.calls == ["stop"]


@pytest.mark.parametrize("state", ["START", "IDLE", "BUSY"])
def test_a_scheduler_stop_fails_while_a_scheduler_still_runs(state):
    ctx = make_context()
    stuck = FakeStartStop()
    stuck.stuck, stuck.status = True, state
    ctx.schedulers = [stuck, FakeStartStop()]
    with pytest.raises(
        ActionError, match=f"^scheduler 1: still {state} after the stop$"
    ):
        run({"action": "scheduler", "do": "stop"}, ctx)
    # the second scheduler was still stopped
    assert ctx.schedulers[1].calls == ["stop"]


def test_a_scheduler_state_that_cannot_be_read_fails_the_stop():
    ctx = make_context()
    ctx.schedulers[0].hang("state")
    with pytest.raises(ActionError, match="scheduler 1: no response for state"):
        run({"action": "scheduler", "do": "stop"}, ctx)


def test_the_camera_aborts_an_exposure():
    ctx = make_context()
    idle, exposing, broken = FakeCamera(), FakeCamera(), FakeCamera()
    exposing.exposing = True
    broken.fail("abort_exposure", RuntimeError("no answer"))
    ctx.cameras = [idle, broken, exposing]
    with pytest.raises(ActionError, match="^camera 2: no answer$"):
        run({"action": "camera", "do": "abort_exposure"}, ctx)
    # a camera that does not expose gets the call, and nothing is said
    assert idle.calls == ["abort_exposure"]
    assert not exposing.exposing
    assert ctx.notifier.messages == ["Camera exposure aborted."]


def test_the_camera_action_takes_only_abort_exposure():
    with pytest.raises(ConfigError, match="expected one of"):
        parse_action({"action": "camera", "do": "expose"}, "test")


def test_ask_operator_action_broadcasts_answer():
    ctx = make_context()
    ctx.notifier.answers = ["yes"]
    run({"action": "ask_operator", "question": "All good?"}, ctx)
    assert ctx.notifier.questions == ["All good?"]
    assert any("yes" in message for message in ctx.notifier.messages)


def test_unknown_action_and_bad_keys():
    with pytest.raises(ConfigError):
        parse_action({"action": "wibble"}, "test")
    with pytest.raises(ConfigError):
        parse_action({"action": "dome", "do": "open_slit", "mode": 1}, "test")
    with pytest.raises(ConfigError):
        parse_action({"action": "dome", "do": "slew"}, "test")  # missing azimuth
    with pytest.raises(ConfigError):
        parse_action(
            {"action": "fan", "do": "switch_off", "fan": "/f", "speed": 1}, "test"
        )


def test_robobs_start_refuses_while_dome_locked():
    """A locked dome or site is somebody's explicit "do not open".

    `run RobobsStart` executes responses without the checklist's
    conditions, and on 2026-07-22 it started the whole night against a
    closed, operator-locked dome - autofocus on shut-dome darkness and
    science slews to nowhere. The action itself must respect the locks.
    """
    ctx = make_context()
    ctx.flags.lock("dome", "operator")
    run({"action": "robobs", "do": "start"}, ctx)
    assert ctx.robobs[0].calls == [], "robobs started against a locked dome"
    assert any("NOT starting robobs" in m for m in ctx.notifier.messages)

    # site lock refuses too
    ctx2 = make_context()
    ctx2.flags.lock("site", "transparency")
    run({"action": "robobs", "do": "start"}, ctx2)
    assert ctx2.robobs[0].calls == []

    # released: starts normally
    ctx.flags.unlock("dome", "operator")
    run({"action": "robobs", "do": "start"}, ctx)
    assert ctx.robobs[0].calls == ["start", "wake"]


def test_a_robobs_stop_keeps_going_after_a_failing_robobs():
    """One robobs that raises does not leave the next one running."""

    class BrokenRobobs:
        def stop(self):
            raise RuntimeError("proxy is wedged")

    ctx = make_context()
    good = ctx.robobs[0]
    ctx.robobs = [BrokenRobobs(), good]

    with pytest.raises(
        ActionError, match="^robobs 1: could not stop robobs: proxy is wedged$"
    ):
        run({"action": "robobs", "do": "stop"}, ctx)

    assert good.calls == ["stop"]  # the second controller was still stopped


def test_a_failed_robobs_stop_raises():
    class BrokenRobobs:
        def stop(self):
            raise RuntimeError("proxy is wedged")

    ctx = make_context()
    ctx.robobs = [BrokenRobobs()]

    with pytest.raises(ActionError, match="could not stop robobs"):
        run({"action": "robobs", "do": "stop"}, ctx)


def test_run_script_accepts_a_command_on_path():
    """`path:` is a command line handed to a shell, not a filename: a PATH
    lookup, a leading assignment or a builtin are all legitimate and none of
    them exist on disk."""
    ctx = make_context()
    run({"action": "run_script", "path": "true", "quiet": True}, ctx)
