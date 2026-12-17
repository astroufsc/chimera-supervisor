# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime

import pytest
import yaml

from chimera_supervisor.cli import supervisor as cli
from chimera_supervisor.core import checklist, rules
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.rules import Reason

RECOMMENDED = """
safety:
  stop: stop_observing
  humidity: {close_above: 98, reopen_below: 97, reopen_after: 15m}
  wind:     {close_above: 16, reopen_below: 13, reopen_after: 1h}
  rain:     {close_when: raining, reopen_after: 30m}
  sun:      {close_above: 0}
  transparency: {close_below: 30, reopen_above: 40, reopen_after: 15m, action: stop}
"""

ITEM = """
  park:
    responses:
      - action: telescope
        do: park
"""

#: the stop group of RECOMMENDED, in a file with the ``checklist:`` wrapper
GROUP = """
  stop_observing:
    menu: false
    responses:
      - action: robobs
        do: stop
"""

#: the same, in a file without the wrapper
STOP_OBSERVING = """
stop_observing:
  menu: false
  responses:
    - action: robobs
      do: stop
"""


def section(text: str) -> rules.Rules:
    """The section of ``text``.  A section that names no stop group names
    ``stop_observing``."""
    cfg = yaml.safe_load(text)["safety"]
    if isinstance(cfg, dict):
        cfg.setdefault("stop", "stop_observing")
    return rules.parse_section(cfg, "test")


def test_the_recommended_section():
    parsed = section(RECOMMENDED)
    minutes = datetime.timedelta(minutes=1)
    assert parsed.reasons == (
        Reason("humidity", close=98, reopen=97, reopen_after=15 * minutes),
        Reason("wind", close=16, reopen=13, reopen_after=60 * minutes),
        Reason("rain", reopen_after=30 * minutes),
        Reason("sun", close=0, reopen=0),
        Reason(
            "transparency",
            close=30,
            reopen=40,
            reopen_after=15 * minutes,
            action="stop",
        ),
    )
    assert parsed.source == "test"
    assert (parsed.stop, parsed.close) == ("stop_observing", None)
    assert [(r.quantity, r.unsafe) for r in parsed.reasons] == [
        ("humidity", "above"),
        ("wind_speed", "above"),
        ("rain", None),
        ("sun", "above"),
        ("transparency", "below"),
    ]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("{close_above: 98, reopen_below: 98}", "reopen_below .98. must be below"),
        ("{close_above: 98, reopen_below: 99}", "must be below close_above"),
        ("{close_above: 98, reopen_after: 15}", "duration with its unit"),
        ("{close_above: 98, reopen_after: 15m30}", "not a duration"),
        ("{close_above: 98, reopen_after: -15m}", "negative"),
        ("{close_above: 980}", "outside 0 to 100"),
        ("{close_above: high}", "expected a number"),
        ("{reopen_below: 97}", "missing required key"),
        ("{close_below: 30}", "unknown key"),
        ("{close_above: 98, action: open}", "expected one of"),
        ("98", "expected a mapping"),
    ],
)
def test_a_humidity_reason_that_does_not_load(text, match):
    with pytest.raises(ConfigError, match=match):
        section(f"safety:\n  humidity: {text}\n")


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (
            "transparency: {close_below: 30, reopen_above: 20}",
            "must be above close_below",
        ),
        ("transparency: {close_above: 30}", "unknown key"),
        ("rain: {close_when: dry}", "expected one of \\['raining'\\]"),
        ("rain: {close_above: 1}", "unknown key"),
        ("sun: {close_above: 95}", "outside -90 to 90"),
        ("clouds: {close_above: 3}", "unknown reason 'clouds'"),
        ("wind_speed: {close_above: 16}", "unknown reason 'wind_speed'"),
    ],
)
def test_other_reasons_that_do_not_load(text, match):
    with pytest.raises(ConfigError, match=match):
        section(f"safety:\n  {text}\n")


def test_the_section_must_be_a_mapping():
    with pytest.raises(ConfigError, match="mapping of reasons"):
        section("safety:\n")


def test_the_section_is_not_an_item_without_the_wrapper():
    doc = yaml.safe_load(RECOMMENDED + STOP_OBSERVING)
    assert [item.name for item in checklist.parse_document(doc, "t")] == [
        "stop_observing"
    ]
    assert len(rules.read_section(doc, "t").reasons) == 5


def test_an_item_keeps_its_safety_key(tmp_path):
    (tmp_path / "a.yaml").write_text(
        "checklist:\n  safety:\n    safety: true\n    responses:\n"
        "      - action: notify\n        message: x\n" + GROUP + RECOMMENDED
    )
    loaded = checklist.load_directory(tmp_path)
    assert [(item.name, item.safety) for item in loaded.items] == [
        ("safety", True),
        ("stop_observing", False),
    ]
    assert loaded.rules.source == str(tmp_path / "a.yaml")


def test_a_directory_without_the_section(tmp_path):
    (tmp_path / "a.yaml").write_text("checklist:" + ITEM)
    assert checklist.load_directory(tmp_path).rules is None


def test_only_one_file_may_have_the_section(tmp_path):
    (tmp_path / "a.yaml").write_text(RECOMMENDED + STOP_OBSERVING)
    (tmp_path / "b.yaml").write_text("safety:\n  stop: x\n  sun: {close_above: 0}\n")
    loaded = checklist.load_directory(tmp_path)
    assert loaded.rules.source == str(tmp_path / "a.yaml")
    [(source, error)] = loaded.errors.items()
    assert source == str(tmp_path / "b.yaml")
    assert f"second 'safety' section (the first is in {tmp_path / 'a.yaml'})" in str(
        error
    )


def test_validate_reports_the_section(tmp_path, capsys):
    (tmp_path / "a.yaml").write_text("checklist:" + ITEM + GROUP + RECOMMENDED)
    assert cli.main(["validate", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "2 item(s), 0 safety, safety section of 5 reason(s)" in out
    assert (
        "      group stop_observing, called by: the safety section's stop\n"
        "        {action: robobs, do: stop}\n"
    ) in out


def test_validate_refuses_a_second_section(tmp_path, capsys):
    (tmp_path / "a.yaml").write_text(RECOMMENDED + STOP_OBSERVING)
    (tmp_path / "b.yaml").write_text("safety:\n  stop: x\n  sun: {close_above: 0}\n")
    assert cli.main(["validate", str(tmp_path)]) == 1
    assert "only one file of a directory may have a 'safety' section" in (
        capsys.readouterr().out
    )


def test_validate_takes_one_section_in_each_directory(tmp_path, capsys):
    # a site checklist and its copy for a simulation, in one call
    for name in ("checklist", "checklist-sim"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.yaml").write_text(RECOMMENDED + STOP_OBSERVING)
    paths = [str(tmp_path / name / "a.yaml") for name in ("checklist", "checklist-sim")]
    assert cli.main(["validate", *paths]) == 0
    assert "FAIL" not in capsys.readouterr().out


def test_validate_reports_a_bad_section(tmp_path, capsys):
    (tmp_path / "a.yaml").write_text(
        "safety:\n  stop: x\n  wind: {close_above: 16, reopen_below: 20}\n"
    )
    assert cli.main(["validate", str(tmp_path)]) == 1
    assert "reopen_below (20) must be below close_above (16)" in capsys.readouterr().out


OPEN = (
    """
safety:
  stop: stop_observing
  sun: {close_above: 0}
  open:
    procedure: open_dome_at_sunset
    sun_below: -10
    conditions:
      - condition: robobs
        running: false
open_dome_at_sunset:
  responses:
    - action: dome
      do: open_slit
"""
    + STOP_OBSERVING
)


def test_the_open_key():
    doc = yaml.safe_load(OPEN)
    parsed = rules.read_section(doc, "t")
    assert [reason.name for reason in parsed.reasons] == ["sun"]
    assert parsed.open.procedure == "open_dome_at_sunset"
    assert parsed.open.sun_below == -10
    assert parsed.open.before_dawn == datetime.timedelta(hours=1)
    assert [c.to_config() for c in parsed.open.conditions] == [
        {"condition": "robobs", "running": False}
    ]
    assert [item.name for item in checklist.parse_document(doc, "t")] == [
        "open_dome_at_sunset",
        "stop_observing",
    ]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("{sun_below: -10}", "missing required key"),
        ("{procedure: x}", "missing required key"),
        ("{procedure: x, sun_below: -100}", "outside -90 to 90"),
        ("{procedure: x, sun_below: -10, before_dawn: 1}", "duration with its unit"),
        ("{procedure: x, sun_below: -10, when: []}", "unknown key"),
        ("{procedure: x, sun_below: -10, conditions: {condition: rain}}", "a list"),
        (
            "{procedure: x, sun_below: -10, conditions: [{condition: ask_operator, "
            "question: open}]}",
            "no ask_operator",
        ),
        (
            "{procedure: x, sun_below: -10, conditions: [{condition: clouds}]}",
            "unknown",
        ),
        (
            "{procedure: x, sun_below: -10, conditions: [{condition: flag, "
            "instrument: robobs, is: ready}]}",
            "use condition: robobs for its state",
        ),
    ],
)
def test_an_open_key_that_does_not_load(text, match):
    with pytest.raises(ConfigError, match=match):
        section(f"safety:\n  open: {text}\n")


def test_the_open_procedure_must_be_an_item(tmp_path):
    (tmp_path / "a.yaml").write_text(OPEN)
    assert checklist.load_directory(tmp_path).rules.open.procedure == (
        "open_dome_at_sunset"
    )
    (tmp_path / "a.yaml").write_text(OPEN.replace("procedure: open_", "procedure: x_"))
    loaded = checklist.load_directory(tmp_path)
    # the file of the section is left out
    assert (loaded.rules, loaded.items) == (None, [])
    assert "no item named 'x_dome_at_sunset'" in str(
        loaded.errors[str(tmp_path / "a.yaml")]
    )


def test_the_stop_and_close_groups():
    parsed = section("safety:\n  stop: halt\n  close: shut\n  sun: {close_above: 0}\n")
    assert (parsed.stop, parsed.close) == ("halt", "shut")
    assert [reason.name for reason in parsed.reasons] == ["sun"]


def test_the_section_names_its_stop_group():
    with pytest.raises(ConfigError, match="missing 'stop:', the group that stops"):
        rules.parse_section({"sun": {"close_above": 0}}, "t")


@pytest.mark.parametrize(
    ("section_text", "items", "match"),
    [
        ("  stop: halt\n", STOP_OBSERVING, "safety: stop: no item named 'halt'"),
        (
            "  stop: stop_observing\n  close: shut\n",
            STOP_OBSERVING,
            "safety: close: no item named 'shut'",
        ),
        (
            "  stop: stop_observing\n  close: park\n",
            STOP_OBSERVING
            + "park:\n  conditions:\n    - condition: dome\n      slit: open\n"
            "  responses:\n    - action: telescope\n      do: park\n",
            "safety: close: 'park' has conditions; a group has none",
        ),
        (
            "  stop: halt\n",
            STOP_OBSERVING + "halt:\n  responses:\n    - action: procedure\n"
            "      item: stop_observing\n",
            "safety: stop: 'halt' calls the group 'stop_observing'",
        ),
    ],
)
def test_the_groups_of_the_section_must_be_groups(
    tmp_path, capsys, section_text, items, match
):
    (tmp_path / "a.yaml").write_text("safety:\n" + section_text + items)
    loaded = checklist.load_directory(tmp_path)
    assert match in str(loaded.errors[str(tmp_path / "a.yaml")])
    assert cli.main(["validate", str(tmp_path)]) == 1
    assert match in capsys.readouterr().out
