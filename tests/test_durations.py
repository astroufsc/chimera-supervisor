# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import datetime

import pytest

from chimera_supervisor.core.durations import format_duration, parse_duration


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("90s", 90),
        ("30m", 1800),
        ("2h", 7200),
        ("1h30m", 5400),
        ("-2h", -7200),
        ("-30m", -1800),
        ("+0.5h", 1800),
        ("1h 30m", 5400),
    ],
)
def test_parse_strings(text, seconds):
    assert parse_duration(text).total_seconds() == seconds


@pytest.mark.parametrize(
    ("bare", "hint"),
    [
        (2, "write 2h, 2m or 2s"),
        (-0.5, "write -0.5h, -0.5m or -0.5s"),
        (120, "write 120h, 120m or 120s"),
        ("0.25", "write 0.25h, 0.25m or 0.25s"),
        (0, "write 0h, 0m or 0s"),
    ],
)
def test_bare_numbers_are_refused_with_a_hint(bare, hint):
    with pytest.raises(ValueError, match=f"has no unit: {hint}"):
        parse_duration(bare)


def test_parse_timedelta_passthrough():
    delta = datetime.timedelta(minutes=5)
    assert parse_duration(delta) is delta


@pytest.mark.parametrize("bad", ["", "abc", "2x", "h", True, None, "1h2x"])
def test_parse_rejects_junk(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


@pytest.mark.parametrize("text", ["90s", "30m", "2h", "1h30m", "-2h", "-30m"])
def test_format_round_trip(text):
    assert format_duration(parse_duration(text)) == text


def test_format_zero():
    assert format_duration(datetime.timedelta(0)) == "0s"
