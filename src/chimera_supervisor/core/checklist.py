# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Checklist items and the (new, human-readable) YAML format.

A checklist file is a mapping of item names to definitions::

    checklist:
      close_on_dew:
        description: Close everything when close to condensation
        conditions:
          - condition: dome
            slit: open
          - condition: dew_gap
            below: 4
        responses:
          - action: stop_all
          - action: telescope
            do: close_cover
          - action: dome
            do: close_slit
          - action: lock
            instrument: dome
            key: dew

(The ``checklist:`` wrapper is optional.)  A top-level ``safety:`` key is
not an item: it is the section of the safety rules (see core.rules), and
only one file of a directory may have it.  Items with no ``conditions:`` are
manual actions: they never run automatically and can be triggered by name
(CLI ``run-action`` or Telegram ``/run``) — except the event hooks below,
which the supervisor fires by itself.  ``menu: false`` keeps a manual item
runnable by name but off the operator's ``/list`` menu.
"""

import pathlib
from dataclasses import dataclass, field

import yaml

from chimera_supervisor.core import rules
from chimera_supervisor.core.actions import Action, parse_action
from chimera_supervisor.core.conditions import Condition, parse_condition
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.parsing import as_bool, as_choice, check_keys
from chimera_supervisor.core.rules import Rules

_ITEM_KEYS = {
    "description",
    "active",
    "menu",
    "run",
    "on_error",
    "safety",
    "conditions",
    "responses",
}

#: item names the supervisor runs in reaction to chimera events (see
#: :mod:`chimera_supervisor.controllers.supervisor`).  They carry no
#: conditions, so without this list the engine would take them for
#: operator procedures and offer them in the ``/list`` menu.
ON_SCHEDULER_ERROR = "on_scheduler_error"
ON_OBJECT_TOO_LOW = "on_object_too_low"
EVENT_HOOKS = frozenset({ON_SCHEDULER_ERROR, ON_OBJECT_TOO_LOW})


@dataclass
class ChecklistItem:
    name: str
    conditions: list[Condition] = field(default_factory=list)
    responses: list[Action] = field(default_factory=list)
    description: str = ""
    active: bool = True
    #: offer this procedure in the operator menu (Telegram ``/list``).  False
    #: hides it there; it stays runnable by name from the CLI and ``/run``.
    menu: bool = True
    #: "on_change": fire responses only when the aggregate condition status
    #: flips to True; "always": fire on every cycle where conditions hold.
    run: str = "on_change"
    #: "continue": run remaining responses even if one fails (close-down
    #: lists); "abort": stop at the first failing response (open-up lists).
    on_error: str = "continue"
    #: a safety item counts an unknown condition result as a pass, and it
    #: fires the first time its conditions hold (see the engine).
    safety: bool = False
    #: where this item was defined (file path), for error messages
    source: str = ""

    @property
    def automatic(self) -> bool:
        return bool(self.conditions)

    @property
    def manual(self) -> bool:
        """An operator procedure: no conditions (or switched off), and not an
        event hook the supervisor fires by itself."""
        return (not self.active or not self.automatic) and self.name not in EVENT_HOOKS

    @property
    def in_menu(self) -> bool:
        return self.manual and self.menu

    def to_config(self) -> dict:
        """Serialize back to the new YAML format (without the name key)."""
        out: dict = {}
        if self.description:
            out["description"] = self.description
        if not self.active:
            out["active"] = False
        if not self.menu:
            out["menu"] = False
        if self.run != "on_change":
            out["run"] = self.run
        if self.on_error != "continue":
            out["on_error"] = self.on_error
        if self.safety:
            out["safety"] = True
        if self.conditions:
            out["conditions"] = [condition.to_config() for condition in self.conditions]
        out["responses"] = [response.to_config() for response in self.responses]
        return out


def parse_item(name: str, cfg: object, source: str) -> ChecklistItem:
    where = f"{source}: item {name!r}"
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"item {name!r} must be a mapping, got {cfg!r}", source=source
        )
    check_keys(cfg, kind=f"item {name!r}", source=source, allowed=_ITEM_KEYS)

    conditions_cfg = cfg.get("conditions") or []
    responses_cfg = cfg.get("responses") or []
    if not isinstance(conditions_cfg, list):
        raise ConfigError(f"item {name!r}: 'conditions' must be a list", source=source)
    if not isinstance(responses_cfg, list) or not responses_cfg:
        raise ConfigError(
            f"item {name!r}: 'responses' must be a non-empty list", source=source
        )

    return ChecklistItem(
        name=name,
        description=str(cfg.get("description", "")),
        active=as_bool(
            cfg.get("active", True), kind=f"item {name!r}", key="active", source=source
        ),
        menu=as_bool(
            cfg.get("menu", True), kind=f"item {name!r}", key="menu", source=source
        ),
        run=as_choice(
            cfg.get("run", "on_change"),
            {"on_change", "always"},
            kind=f"item {name!r}",
            key="run",
            source=source,
        ),
        on_error=as_choice(
            cfg.get("on_error", "continue"),
            {"continue", "abort"},
            kind=f"item {name!r}",
            key="on_error",
            source=source,
        ),
        safety=as_bool(
            cfg.get("safety", False), kind=f"item {name!r}", key="safety", source=source
        ),
        conditions=[parse_condition(c, where) for c in conditions_cfg],
        responses=[parse_action(r, where) for r in responses_cfg],
        source=source,
    )


def is_legacy_document(doc: object) -> bool:
    """The legacy format is a list under ``checklist:`` where each entry has
    a ``name`` key; the new format is a mapping of names."""
    return isinstance(doc, dict) and isinstance(doc.get("checklist"), list)


def parse_document(doc: object, source: str) -> list[ChecklistItem]:
    """Parse a new-format YAML document (already loaded) into items."""
    if doc is None:
        return []
    if not isinstance(doc, dict):
        raise ConfigError("top level must be a mapping of item names", source=source)
    if is_legacy_document(doc):
        raise ConfigError(
            "this is a legacy (mode-number) checklist; convert it with "
            "'chimera-supervisor migrate'",
            source=source,
        )
    body = doc.get("checklist", doc)
    if not isinstance(body, dict):
        raise ConfigError("'checklist' must be a mapping of item names", source=source)

    items = []
    for name, cfg in body.items():
        if body is doc and name == rules.SECTION:
            continue
        items.append(parse_item(str(name), cfg, source))
    return items


@dataclass
class Checklist:
    """The items of a checklist directory, and its ``safety:`` section."""

    items: list[ChecklistItem]
    #: None when no file has the section
    rules: Rules | None = None


def _read(path: pathlib.Path) -> object:
    try:
        return yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML: {e}", source=str(path)) from e


def load_file(path: str | pathlib.Path) -> list[ChecklistItem]:
    path = pathlib.Path(path)
    return parse_document(_read(path), str(path))


def load_directory(directory: str | pathlib.Path) -> Checklist:
    """Load every ``*.yaml`` / ``*.yml`` in a directory; names must be unique,
    and at most one file may have a ``safety:`` section.

    A missing directory is a configuration error, not an empty checklist: it
    used to glob to nothing and report the cheerful "checklist loaded: 0
    item(s)", leaving the supervisor running all night doing nothing.
    """
    directory = pathlib.Path(directory).expanduser()
    if not directory.is_dir():
        raise ConfigError(
            f"checklist directory {str(directory)!r} does not exist "
            "(nothing would be supervised)"
        )
    items: list[ChecklistItem] = []
    section: Rules | None = None
    seen: dict[str, str] = {}
    paths = sorted(set(directory.glob("*.yaml")) | set(directory.glob("*.yml")))
    for path in paths:
        if path.name.startswith("."):
            continue
        doc = _read(path)
        for item in parse_document(doc, str(path)):
            if item.name in seen:
                raise ConfigError(
                    f"duplicate item {item.name!r} (already defined in {seen[item.name]})",
                    source=str(path),
                )
            seen[item.name] = str(path)
            items.append(item)
        found = rules.read_section(doc, str(path))
        if found is not None:
            if section is not None:
                raise ConfigError(
                    f"a second {rules.SECTION!r} section (the first is in "
                    f"{section.source}); only one file may have it",
                    source=str(path),
                )
            section = found
    if section is not None and section.open is not None:
        if section.open.procedure not in seen:
            raise ConfigError(
                f"{rules.SECTION}: open: procedure: no item named "
                f"{section.open.procedure!r}",
                source=section.source,
            )
    return Checklist(items, section)


def dump_items(items: list[ChecklistItem]) -> str:
    """Render items as a new-format YAML document."""
    body = {item.name: item.to_config() for item in items}
    return yaml.safe_dump(
        {"checklist": body},
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )
