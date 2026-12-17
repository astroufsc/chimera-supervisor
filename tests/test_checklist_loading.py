# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Loading the checklist directory: every file loads, or the running
checklist stays as it is."""

import datetime
import threading
import time

import pytest

from chimera_supervisor.core import checklist
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.notification import RecordingNotifier

from .fakes import FakeSite

GOOD = "{name}:\n  responses:\n    - action: robobs\n      do: stop\n"

#: an automatic item: true while the sun is up at the fake site
SUN_UP = """
{name}:
  conditions:
    - condition: sun
      above: 0
  responses:
    - action: notify
      message: {name} ran
"""

#: a manual item that tells when it ran
MANUAL = """
{name}:
  responses:
    - action: notify
      message: {name} ran
"""

#: ``1min`` is not a duration: parse_duration raises a plain ValueError
BAD_DURATION = """
slow_script:
  responses:
    - action: run_script
      path: /bin/true
      timeout: 1min
"""


def test_bad_duration_is_a_config_error_with_the_file_name(tmp_path):
    path = tmp_path / "scripts.yaml"
    path.write_text(BAD_DURATION)
    with pytest.raises(ConfigError, match="scripts.yaml: item 'slow_script'"):
        checklist.load_file(path)


def test_an_impossible_date_is_a_config_error_with_the_file_name(tmp_path):
    # yaml.safe_load() reads 2026-02-30 as a date and raises a plain ValueError
    path = tmp_path / "dates.yaml"
    path.write_text(
        "x:\n  description: 2026-02-30\n"
        "  responses:\n    - action: robobs\n      do: stop\n"
    )
    # the text of the ValueError differs between Python versions
    with pytest.raises(ConfigError, match="dates.yaml: invalid YAML value"):
        checklist.load_file(path)


def test_validate_reports_an_impossible_date_as_a_failed_file(tmp_path, capsys):
    from chimera_supervisor.cli.supervisor import main

    (tmp_path / "dates.yaml").write_text(
        "x:\n  description: 2026-02-30\n"
        "  responses:\n    - action: robobs\n      do: stop\n"
    )
    (tmp_path / "good.yaml").write_text(GOOD.format(name="y"))

    assert main(["validate", str(tmp_path)]) == 1

    out = capsys.readouterr().out
    assert f"FAIL  {tmp_path / 'dates.yaml'}: " in out
    assert "invalid YAML value" in out
    assert f"OK    {tmp_path / 'good.yaml'}: 1 item(s)" in out


def test_two_keys_with_one_name_are_an_error_of_their_file(tmp_path):
    # the keys 1 and "1" are two keys in YAML, and both give the item name "1"
    (tmp_path / "a.yaml").write_text(GOOD.format(name="a"))
    (tmp_path / "b.yaml").write_text(GOOD.format(name="1") + GOOD.format(name='"1"'))

    loaded = checklist.load_directory(tmp_path)

    assert [item.name for item in loaded.items] == ["a"]
    assert "duplicate item '1'" in str(loaded.errors[str(tmp_path / "b.yaml")])


def test_an_item_written_twice_is_an_error_of_its_file(tmp_path):
    path = tmp_path / "weather.yaml"
    path.write_text(GOOD.format(name="close_on_rain") * 2)
    with pytest.raises(ConfigError, match="duplicate key 'close_on_rain'"):
        checklist.load_file(path)


def test_a_key_written_twice_inside_an_item_is_an_error_of_its_file(tmp_path):
    path = tmp_path / "weather.yaml"
    path.write_text(
        "close_on_rain:\n  active: true\n  active: false\n"
        "  responses:\n    - action: robobs\n      do: stop\n"
    )
    with pytest.raises(ConfigError, match="weather.yaml: .*duplicate key 'active'"):
        checklist.load_file(path)


def test_a_merged_key_may_be_written_again(tmp_path):
    # a key that comes in through ``<<`` is a default that the mapping can set
    path = tmp_path / "weather.yaml"
    path.write_text(
        "base: &base\n  active: false\n"
        "  responses:\n    - action: robobs\n      do: stop\n"
        "close_on_rain:\n  <<: *base\n  active: true\n"
    )
    items = {item.name: item for item in checklist.load_file(path)}
    assert items["close_on_rain"].active is True


def test_load_directory_reports_each_file_that_failed(tmp_path):
    (tmp_path / "a.yaml").write_text(GOOD.format(name="a"))
    (tmp_path / "b.yaml").write_text(BAD_DURATION)
    (tmp_path / "c.yaml").write_text(GOOD.format(name="c"))

    loaded = checklist.load_directory(tmp_path)

    assert [item.name for item in loaded.items] == ["a", "c"]
    assert list(loaded.errors) == [str(tmp_path / "b.yaml")]


# --------------------------------------------------------------------------
# the controller
# --------------------------------------------------------------------------


class StartRecorder(RecordingNotifier):
    """Records the checklist that the supervisor had when it started the bot."""

    def __init__(self, supervisor):
        super().__init__()
        self._supervisor = supervisor
        self.items_at_start = None

    def start(self):
        self.items_at_start = self._supervisor.items()

    def stop(self):
        pass


@pytest.fixture
def make_supervisor(tmp_path, monkeypatch):
    """Supervisors on one checklist directory and one state database, at a
    site where the sun rose five hours ago."""
    from chimera_supervisor.controllers.supervisor import Supervisor

    directory = tmp_path / "checklist"
    directory.mkdir()
    site = FakeSite(ut=datetime.datetime(2026, 7, 6, 15, 0))
    made = []

    def make():
        sup = Supervisor()
        for role in ("site", "telescope", "camera", "dome"):
            sup[role] = None
        sup["checklist_dir"] = str(directory)
        sup["state_db"] = str(tmp_path / "state.db")
        sup.recorder = StartRecorder(sup)
        monkeypatch.setattr(sup, "_setup_logger", lambda: None)
        monkeypatch.setattr(
            sup, "_setup_notifier", lambda: setattr(sup, "notifier", sup.recorder)
        )
        monkeypatch.setattr(
            sup,
            "_proxies",
            lambda role, timeout=None: [site] if role == "site" else [],
        )
        made.append(sup)
        return sup

    yield make
    for sup in made:
        sup.__stop__()


@pytest.fixture
def supervisor(make_supervisor):
    return make_supervisor()


def wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.02)
    return predicate()


def first_tick(supervisor):
    """What the first control() tick does for the conditions: read the site,
    and give the engines contexts with its sun and its clock."""
    assert supervisor._read_site()
    with supervisor._cycle_lock, supervisor._safety_lock:
        supervisor._set_contexts()


def store_status(supervisor, name, status):
    """Give an item a stored status, as an earlier cycle would."""
    supervisor.store.update_item(
        name, status, changed=False, now=supervisor.engine.ctx.utcnow()
    )


def test_a_start_with_a_failed_file_runs_no_automatic_item(supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "open_close.yaml").write_text(
        SUN_UP.format(name="open_dome") + MANUAL.format(name="park")
    )
    (directory / "weather.yaml").write_text(BAD_DURATION)

    supervisor.__start__()
    first_tick(supervisor)

    [failure] = supervisor.recorder.messages
    assert failure.startswith(
        "checklist load FAILED, no automatic item runs until a reload loads every file"
    )
    assert "weather.yaml: item 'slow_script'" in failure
    # the bot started after the checklist loaded
    assert supervisor.recorder.items_at_start == ["open_dome", "park"]

    # a cycle that evaluates open_dome fires it
    store_status(supervisor, "open_dome", False)
    supervisor.engine.run_cycle()
    assert "open_dome ran" not in supervisor.recorder.messages
    # manual commands keep working: the main loop runs them
    assert supervisor.run_action("park")
    assert wait_for(lambda: "park ran" in supervisor.recorder.messages)
    # the status and each manual run repeat the warning
    assert "no automatic item runs" in supervisor.status_summary()
    assert supervisor.recorder.messages[1] == (
        "running 'park': no automatic item runs until a reload loads every file"
    )

    # a reload that also fails changes nothing
    (directory / "weather.yaml").write_text(BAD_DURATION + GOOD.format(name="dew"))
    answer = supervisor.reload_checklist()
    assert answer.startswith(
        "checklist reload FAILED, no automatic item runs until a reload loads every file"
    )
    supervisor.engine.run_cycle()
    assert "open_dome ran" not in supervisor.recorder.messages

    (directory / "weather.yaml").write_text(GOOD.format(name="dew"))
    answer = supervisor.reload_checklist()
    assert answer.startswith("checklist loaded: 3 item(s)")
    assert "no automatic item runs" not in supervisor.status_summary()
    supervisor.engine.run_cycle()
    assert "open_dome ran" in supervisor.recorder.messages


def test_a_failed_reload_keeps_the_whole_running_checklist(supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "open_close.yaml").write_text(GOOD.format(name="open_dome"))
    (directory / "weather.yaml").write_text(
        GOOD.format(name="close_on_dew") + GOOD.format(name="close_on_rain")
    )
    supervisor.__start__()
    running = list(supervisor.engine.items)
    assert supervisor.recorder.messages == []

    # a name of a later file, repeated in an earlier one
    (directory / "open_close.yaml").write_text(
        GOOD.format(name="open_dome") + GOOD.format(name="close_on_dew")
    )
    answer = supervisor.reload_checklist()

    assert supervisor.engine.items == running
    assert not supervisor.engine.manual_only
    [failure] = supervisor.recorder.messages
    assert failure == answer
    assert failure.startswith("checklist reload FAILED, keeping the running checklist")
    assert "weather.yaml: duplicate item 'close_on_dew'" in failure


def test_an_item_never_leaves_with_a_failed_file(supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "a.yaml").write_text(GOOD.format(name="x") + GOOD.format(name="y"))
    (directory / "b.yaml").write_text(GOOD.format(name="z"))
    supervisor.__start__()
    assert supervisor.items() == ["x", "y", "z"]

    # y moves to b.yaml, and b.yaml has an error
    (directory / "a.yaml").write_text(GOOD.format(name="x"))
    (directory / "b.yaml").write_text(GOOD.format(name="y") + BAD_DURATION)
    supervisor.reload_checklist()
    assert supervisor.items() == ["x", "y", "z"]

    # b.yaml is renamed, and the new file has an error
    (directory / "b.yaml").unlink()
    (directory / "c.yaml").write_text(GOOD.format(name="y") + BAD_DURATION)
    supervisor.reload_checklist()
    assert supervisor.items() == ["x", "y", "z"]


def test_a_failed_start_keeps_the_stored_status(make_supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "close.yaml").write_text(SUN_UP.format(name="close_at_sunrise"))
    (directory / "other.yaml").write_text(GOOD.format(name="other"))
    first = make_supervisor()
    first.__start__()
    first_tick(first)
    store_status(first, "close_at_sunrise", False)
    first.engine.run_cycle()
    assert first.recorder.messages == ["close_at_sunrise ran"]
    first.__stop__()

    # restart with an error in the file of the item that ran
    (directory / "close.yaml").write_text(
        SUN_UP.format(name="close_at_sunrise") + BAD_DURATION
    )
    second = make_supervisor()
    second.__start__()
    first_tick(second)
    assert second.store.item_status("close_at_sunrise") is True

    (directory / "close.yaml").write_text(SUN_UP.format(name="close_at_sunrise"))
    assert second.reload_checklist().startswith("checklist loaded")
    second.engine.run_cycle()
    assert "close_at_sunrise ran" not in second.recorder.messages


def test_two_reloads_at_the_same_time_load_in_turn(supervisor, tmp_path, monkeypatch):
    directory = tmp_path / "checklist"
    (directory / "a.yaml").write_text(GOOD.format(name="old"))
    supervisor.__start__()

    real_load_directory = checklist.load_directory
    first_read = threading.Event()
    release_first = threading.Event()

    def load_directory(path):
        loaded = real_load_directory(path)
        if not first_read.is_set():
            first_read.set()
            release_first.wait(timeout=5)
        return loaded

    monkeypatch.setattr(checklist, "load_directory", load_directory)
    first = threading.Thread(target=supervisor.reload_checklist)
    first.start()
    assert first_read.wait(timeout=5)

    # the first reload read the old file, the second one starts after the edit
    (directory / "a.yaml").write_text(GOOD.format(name="new"))
    second = threading.Thread(target=supervisor.reload_checklist)
    second.start()
    second.join(timeout=0.5)
    release_first.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert supervisor.items() == ["new"]


def test_a_missing_directory_is_broadcast(supervisor, tmp_path):
    supervisor["checklist_dir"] = str(tmp_path / "not-there")

    supervisor.__start__()

    assert supervisor.items() == []
    [failure] = supervisor.recorder.messages
    assert "does not exist" in failure


def test_start_survives_two_keys_with_one_name(supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "a.yaml").write_text(GOOD.format(name="a"))
    (directory / "b.yaml").write_text(GOOD.format(name="1") + GOOD.format(name='"1"'))

    supervisor.__start__()

    [failure] = supervisor.recorder.messages
    assert "b.yaml: duplicate item '1'" in failure


def test_a_hook_in_the_manual_only_state_sends_no_alert(supervisor, tmp_path):
    # a hook can fire many times a night: only operator runs repeat the alert
    directory = tmp_path / "checklist"
    (directory / "open_close.yaml").write_text(MANUAL.format(name="park"))
    (directory / "weather.yaml").write_text(BAD_DURATION)
    supervisor.__start__()
    assert supervisor.engine.manual_only

    supervisor._run_hook("park")

    deadline = time.monotonic() + 5
    while "park ran" not in supervisor.recorder.messages:
        assert time.monotonic() < deadline, "the hook did not run"
        time.sleep(0.01)
    assert supervisor.recorder.messages[1:] == ["park ran"]
