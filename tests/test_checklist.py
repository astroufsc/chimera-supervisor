# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import pytest
import yaml

from chimera_supervisor.core import checklist
from chimera_supervisor.core.exceptions import ConfigError

#: a response, for the items whose responses do not matter
STOP = {"action": "robobs", "do": "stop"}
STOP_YAML = "    - action: robobs\n      do: stop\n"

GOOD = """
checklist:
  close_on_dew:
    description: Close on dew risk
    conditions:
      - condition: dome
        slit: open
      - condition: dew_gap
        below: 4
    responses:
      - action: robobs
        do: stop
      - action: dome
        do: close_slit

  park_telescope:
    active: false
    responses:
      - action: telescope
        do: park
"""


def test_parse_good_document():
    items = checklist.parse_document(yaml.safe_load(GOOD), "test")
    assert [item.name for item in items] == ["close_on_dew", "park_telescope"]
    first, second = items
    assert first.automatic and len(first.conditions) == 2
    assert first.run == "on_change" and first.on_error == "continue"
    assert not second.automatic  # manual: no conditions
    assert not second.active


def test_checklist_wrapper_is_optional():
    doc = yaml.safe_load(GOOD)["checklist"]
    items = checklist.parse_document(doc, "test")
    assert len(items) == 2


def test_round_trip_dump_and_parse():
    items = checklist.parse_document(yaml.safe_load(GOOD), "test")
    dumped = checklist.dump_items(items)
    reparsed = checklist.parse_document(yaml.safe_load(dumped), "test")
    assert [item.name for item in reparsed] == [item.name for item in items]
    for old, new in zip(items, reparsed):
        assert old.conditions == new.conditions
        assert old.responses == new.responses
        assert (old.active, old.run, old.on_error) == (new.active, new.run, new.on_error)
        assert old.safety == new.safety


def test_legacy_document_is_rejected_with_hint():
    doc = {"checklist": [{"name": "X", "check": [], "responses": []}]}
    with pytest.raises(ConfigError, match="migrate"):
        checklist.parse_document(doc, "test")


def test_item_requires_responses():
    with pytest.raises(ConfigError, match="responses"):
        checklist.parse_document({"x": {"conditions": []}}, "test")


def test_unknown_item_key_rejected():
    with pytest.raises(ConfigError, match="unknown key"):
        checklist.parse_document({"x": {"responses": [STOP], "eager": True}}, "test")


def test_safety_key_is_parsed():
    items = checklist.parse_document(
        {
            "close": {"safety": True, "responses": [STOP]},
            "other": {"responses": [STOP]},
        },
        "test",
    )
    assert [item.safety for item in items] == [True, False]


def test_safety_key_round_trips():
    items = checklist.parse_document(
        {"close": {"safety": True, "responses": [STOP]}}, "test"
    )
    assert items[0].to_config()["safety"] is True
    reparsed = checklist.parse_document(
        yaml.safe_load(checklist.dump_items(items)), "test"
    )
    assert reparsed[0].safety is True


@pytest.mark.parametrize("value", [1, "maybe", None])
def test_safety_key_must_be_a_boolean(value):
    with pytest.raises(ConfigError, match="safety: expected a boolean"):
        checklist.parse_document({"x": {"safety": value, "responses": [STOP]}}, "test")


def test_bad_run_value_rejected():
    with pytest.raises(ConfigError):
        checklist.parse_document(
            {"x": {"run": "sometimes", "responses": [STOP]}}, "test"
        )


def test_load_directory_rejects_duplicates(tmp_path):
    (tmp_path / "a.yaml").write_text("x:\n  responses:\n" + STOP_YAML)
    (tmp_path / "b.yaml").write_text("x:\n  responses:\n" + STOP_YAML)
    loaded = checklist.load_directory(tmp_path)
    assert list(loaded.files) == [str(tmp_path / "a.yaml")]
    assert "duplicate" in str(loaded.errors[str(tmp_path / "b.yaml")])


def test_load_directory_skips_hidden_files(tmp_path):
    (tmp_path / "a.yaml").write_text("x:\n  responses:\n" + STOP_YAML)
    (tmp_path / ".#a.yaml").write_text("garbage: [")
    items = checklist.load_directory(tmp_path).items
    assert [item.name for item in items] == ["x"]


def test_invalid_yaml_reports_source(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("checklist: [")
    with pytest.raises(ConfigError, match="bad.yaml"):
        checklist.load_file(bad)


def test_missing_directory_is_an_error_not_an_empty_checklist(tmp_path):
    """A mistyped checklist_dir used to glob to nothing and report
    "checklist loaded: 0 item(s)" — a supervisor running all night doing
    nothing, with a number in a log line as the only clue."""
    with pytest.raises(ConfigError, match="does not exist"):
        checklist.load_directory(tmp_path / "not-there")


def test_load_directory_accepts_yml_too(tmp_path):
    (tmp_path / "a.yaml").write_text("x:\n  responses:\n" + STOP_YAML)
    (tmp_path / "b.yml").write_text("y:\n  responses:\n" + STOP_YAML)
    items = checklist.load_directory(tmp_path).items
    assert sorted(item.name for item in items) == ["x", "y"]


STOP_OBSERVING = """\
stop_observing:
  menu: false
  responses:
    - action: robobs
      do: stop
    - action: scheduler
      do: stop
"""

CLOSE_ON_WIND = """\
close_on_wind:
  conditions:
    - condition: wind_speed
      above: 16
  responses:
    - action: dome
      do: slew
      azimuth: 90
    - action: procedure
      item: stop_observing
    - action: dome
      do: close_slit
"""


def test_an_item_runs_the_responses_of_the_group_that_it_calls(tmp_path):
    # the group can be in another file of the directory
    (tmp_path / "a.yaml").write_text(STOP_OBSERVING)
    (tmp_path / "b.yaml").write_text(CLOSE_ON_WIND)
    items = {item.name: item for item in checklist.load_directory(tmp_path).items}
    close = items["close_on_wind"]
    assert [r.to_config() for r in close.responses] == [
        {"action": "dome", "do": "slew", "azimuth": 90.0},
        {"action": "robobs", "do": "stop"},
        {"action": "scheduler", "do": "stop"},
        {"action": "dome", "do": "close_slit"},
    ]
    # the item keeps the call as the file writes it, and shows what it copies
    assert close.calls == ["stop_observing"]
    assert close.to_config()["responses"][1] == {
        "action": "procedure",
        "item": "stop_observing",
    }
    assert checklist.response_lines(close) == [
        "{action: dome, do: slew, azimuth: 90.0}",
        "{action: procedure, item: stop_observing}",
        "  {action: robobs, do: stop}",
        "  {action: scheduler, do: stop}",
        "{action: dome, do: close_slit}",
    ]
    # a group is a manual item off the menu, which runs by name
    group = items["stop_observing"]
    assert group.manual and not group.in_menu


CALLER = """\
close:
  conditions:
    - condition: dome
      slit: open
  responses:
    - action: procedure
      item: stop_observing
"""


@pytest.mark.parametrize(
    ("group", "match"),
    [
        (
            "other:\n  responses:\n    - action: notify\n      message: x\n",
            "no item named 'stop_observing'",
        ),
        (
            "stop_observing:\n  conditions:\n    - condition: dome\n      slit: open\n"
            "  responses:\n" + STOP_YAML,
            "'stop_observing' has conditions; a group has none",
        ),
        (
            "stop_observing:\n  responses:\n    - action: procedure\n      item: other\n"
            "other:\n  responses:\n" + STOP_YAML,
            "'stop_observing' calls the group 'other'; a group cannot call a group",
        ),
        (
            "stop_observing:\n  responses:\n    - action: procedure\n"
            "      item: stop_observing\n",
            "a group cannot call a group",
        ),
    ],
)
def test_a_group_call_that_does_not_load(tmp_path, group, match):
    (tmp_path / "a.yaml").write_text(CALLER + group)
    loaded = checklist.load_directory(tmp_path)
    error = str(loaded.errors[str(tmp_path / "a.yaml")])
    assert match in error
    assert "item 'close': action: procedure" in error
    with pytest.raises(ConfigError, match=match):
        checklist.load_file(tmp_path / "a.yaml")


def test_a_call_that_fails_leaves_out_only_the_file_of_the_caller(tmp_path):
    (tmp_path / "a.yaml").write_text(CALLER)
    (tmp_path / "b.yaml").write_text("other:\n  responses:\n" + STOP_YAML)
    loaded = checklist.load_directory(tmp_path)
    assert [item.name for item in loaded.items] == ["other"]
    assert "no item named 'stop_observing'" in str(
        loaded.errors[str(tmp_path / "a.yaml")]
    )


def test_stop_all_is_an_unknown_action():
    with pytest.raises(ConfigError, match="unknown action 'stop_all'; available"):
        checklist.parse_document({"x": {"responses": [{"action": "stop_all"}]}}, "t")
