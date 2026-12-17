# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import argparse

import pytest

from chimera_supervisor.cli import supervisor as cli
from chimera_supervisor.core import checklist
from chimera_supervisor.persistence.state import StateStore


class _StoreProxy:
    """The controller's unlock_instrument, over a real StateStore."""

    def __init__(self, store):
        self.store = store

    def unlock_instrument(self, instrument, key):
        return self.store.unlock(instrument, key)


@pytest.fixture
def store(monkeypatch):
    store = StateStore(":memory:")
    monkeypatch.setattr(cli, "_proxy", lambda args: (None, _StoreProxy(store)))
    return store


def _unlock(key):
    return cli.cmd_unlock(argparse.Namespace(instrument="dome", key=key))


def test_unlock_with_other_keys_left_exits_0(store, capsys):
    store.lock("dome", "dew")
    store.lock("dome", "operator")

    assert _unlock("dew") == 0
    assert "still locked with key(s) operator" in capsys.readouterr().out
    assert store.active_keys("dome") == ["operator"]


def test_unlock_of_the_last_key_and_of_a_key_not_held(store, capsys):
    store.lock("dome", "dew")

    assert _unlock("rain") == 0
    assert capsys.readouterr().out == "was not locked with that key\n"
    assert _unlock("dew") == 0
    assert capsys.readouterr().out == "unlocked\n"


def test_validate_counts_the_safety_items(tmp_path, capsys):
    path = tmp_path / "close.yaml"
    path.write_text(
        """
close_on_rain:
  safety: true
  conditions:
    - condition: rain
  responses:
    - action: dome
      do: close_slit
park:
  responses:
    - action: telescope
      do: park
"""
    )
    assert cli.main(["validate", str(path)]) == 0
    assert "2 item(s), 1 safety" in capsys.readouterr().out


CALLER = """
stop_observing:
  menu: false
  responses:
    - action: robobs
      do: stop
    - action: scheduler
      do: stop
close_on_rain:
  conditions:
    - condition: rain
  responses:
    - action: procedure
      item: stop_observing
    - action: dome
      do: close_slit
"""


class _ItemsProxy:
    """The controller's item_responses, over loaded items."""

    def __init__(self, items):
        self.items = {item.name: item for item in items}

    def item_responses(self, name):
        item = self.items.get(name)
        return None if item is None else checklist.response_lines(item)


def test_items_shows_the_responses_that_a_group_call_copies(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "close.yaml"
    path.write_text(CALLER)
    proxy = _ItemsProxy(checklist.load_file(path))
    monkeypatch.setattr(cli, "_proxy", lambda args: (None, proxy))

    assert cli.main(["items", "close_on_rain", "stop_observing", "park"]) == 1
    assert capsys.readouterr().out == (
        "close_on_rain:\n"
        "  {action: procedure, item: stop_observing}\n"
        "    {action: robobs, do: stop}\n"
        "    {action: scheduler, do: stop}\n"
        "  {action: dome, do: close_slit}\n"
        "stop_observing:\n"
        "  {action: robobs, do: stop}\n"
        "  {action: scheduler, do: stop}\n"
        "park: no such item\n"
    )
