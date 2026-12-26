# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Each checklist file loads on its own, at start and on reload."""

import pytest

from chimera_supervisor.core import checklist
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.notification import RecordingNotifier

GOOD = "{name}:\n  responses:\n    - action: stop_all\n"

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
        "x:\n  description: 2026-02-30\n  responses:\n    - action: stop_all\n"
    )
    with pytest.raises(ConfigError, match="dates.yaml: .*day is out of range"):
        checklist.load_file(path)


def test_two_keys_with_one_name_are_an_error_of_their_file(tmp_path):
    # the keys 1 and "1" are two keys in YAML, and both give the item name "1"
    (tmp_path / "a.yaml").write_text(GOOD.format(name="a"))
    (tmp_path / "b.yaml").write_text(GOOD.format(name="1") + GOOD.format(name='"1"'))

    loaded = checklist.load_directory(tmp_path)

    assert [item.name for item in loaded.items] == ["a"]
    assert "duplicate item '1'" in str(loaded.errors[str(tmp_path / "b.yaml")])


def test_one_bad_file_does_not_reject_the_others(tmp_path):
    (tmp_path / "a.yaml").write_text(GOOD.format(name="a"))
    (tmp_path / "b.yaml").write_text(BAD_DURATION)
    (tmp_path / "c.yaml").write_text(GOOD.format(name="c"))

    loaded = checklist.load_directory(tmp_path)

    assert [item.name for item in loaded.items] == ["a", "c"]
    assert list(loaded.errors) == [str(tmp_path / "b.yaml")]
    assert not loaded.kept


def test_a_failed_file_keeps_its_last_good_copy(tmp_path):
    (tmp_path / "a.yaml").write_text(GOOD.format(name="a"))
    (tmp_path / "b.yaml").write_text(GOOD.format(name="b"))
    first = checklist.load_directory(tmp_path)

    (tmp_path / "b.yaml").write_text(BAD_DURATION)
    second = checklist.load_directory(tmp_path, previous=first.files)

    assert [item.name for item in second.items] == ["a", "b"]
    assert second.kept == {str(tmp_path / "b.yaml")}
    assert "not a duration" in str(second.errors[str(tmp_path / "b.yaml")])


def test_a_last_good_copy_that_repeats_a_name_is_left_out(tmp_path):
    (tmp_path / "a.yaml").write_text(GOOD.format(name="a"))
    (tmp_path / "b.yaml").write_text(GOOD.format(name="b"))
    first = checklist.load_directory(tmp_path)

    (tmp_path / "a.yaml").write_text(GOOD.format(name="a") + GOOD.format(name="b"))
    (tmp_path / "b.yaml").write_text(BAD_DURATION)
    second = checklist.load_directory(tmp_path, previous=first.files)

    assert [item.name for item in second.items] == ["a", "b"]
    assert list(second.files) == [str(tmp_path / "a.yaml")]
    assert not second.kept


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
def supervisor(tmp_path, monkeypatch):
    from chimera_supervisor.controllers.supervisor import Supervisor

    directory = tmp_path / "checklist"
    directory.mkdir()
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
    yield sup
    sup.__stop__()


def test_start_skips_a_bad_file_and_loads_the_others(supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "a.yaml").write_text(GOOD.format(name="a"))
    (directory / "b.yaml").write_text(BAD_DURATION)
    (directory / "c.yaml").write_text(GOOD.format(name="c"))

    supervisor.__start__()

    assert supervisor.items() == ["a", "c"]
    # the bot started after the checklist loaded
    assert supervisor.recorder.items_at_start == ["a", "c"]
    [failure] = supervisor.recorder.messages
    assert "skipped" in failure
    assert "b.yaml: item 'slow_script'" in failure


def test_reload_keeps_the_last_good_copy_of_a_bad_file(supervisor, tmp_path):
    directory = tmp_path / "checklist"
    (directory / "a.yaml").write_text(GOOD.format(name="a"))
    (directory / "b.yaml").write_text(GOOD.format(name="b"))
    supervisor.__start__()
    assert supervisor.recorder.messages == []

    (directory / "a.yaml").write_text(GOOD.format(name="a2"))
    (directory / "b.yaml").write_text(BAD_DURATION)
    answer = supervisor.reload_checklist()

    assert supervisor.items() == ["a2", "b"]
    [failure] = supervisor.recorder.messages
    assert "keeping its last good copy" in failure
    assert "b.yaml" in failure
    assert failure in answer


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
