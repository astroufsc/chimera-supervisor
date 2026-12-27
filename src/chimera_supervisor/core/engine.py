# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The checklist engine.

Pure logic, no threads, no chimera imports: the ``Supervisor`` controller
drives ``run_cycle()`` from its own loop and forwards the observer callbacks
as chimera events.  Everything here is testable with fakes.
"""

import datetime
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from chimera_supervisor.core.actions import Action
from chimera_supervisor.core.checklist import ChecklistItem
from chimera_supervisor.core.conditions import Condition, Result
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.exceptions import (
    ActionError,
    CheckAbortedError,
    RoleUnavailableError,
)
from chimera_supervisor.persistence.state import StateStore


@dataclass
class Observer:
    """Optional callbacks fired while the engine works (all best-effort)."""

    check_begin: Callable[[ChecklistItem, Condition], None] | None = None
    check_complete: Callable[[ChecklistItem, Condition, Result], None] | None = None
    item_status_changed: Callable[[ChecklistItem, bool], None] | None = None
    response_begin: Callable[[ChecklistItem, Action], None] | None = None
    response_complete: Callable[[ChecklistItem, Action, bool], None] | None = None


class _StoreMemory:
    """MemorySlot backed by the state store, keyed by (item, condition idx)."""

    def __init__(self, store: StateStore, item: str, index: int):
        self._store = store
        self._item = item
        self._index = index

    def get(self) -> datetime.datetime | None:
        return self._store.get_since(self._item, self._index)

    def set(self, value: datetime.datetime | None) -> None:
        self._store.set_since(self._item, self._index, value)


@dataclass
class Engine:
    ctx: Context
    store: StateStore
    observer: Observer = field(default_factory=Observer)
    log: logging.Logger = field(default_factory=lambda: logging.getLogger(__name__))

    def __post_init__(self) -> None:
        self.items: list[ChecklistItem] = []
        #: True after load_manual(): run_cycle() then runs no item
        self.manual_only = False
        self.must_stop = threading.Event()
        self._alerted: set[str] = set()

    # ------------------------------------------------------------------

    def load(self, items: list[ChecklistItem]) -> None:
        """Run these items, and drop the stored state of every other item."""
        names = self._names(items)
        # write first: when the write raises, the old items stay loaded
        self.store.prune_items(names)
        self.items = list(items)
        self.manual_only = False
        self.log.info(
            "checklist loaded: %d item(s) (%d automatic)",
            len(self.items),
            sum(1 for i in self.items if i.automatic),
        )

    def load_manual(self, items: list[ChecklistItem]) -> None:
        """Take these items for manual runs only, until the next :meth:`load`.

        :meth:`run_cycle` runs no item, so that an automatic item never runs
        without the items of a file that failed to load.  The store keeps the
        status and the timers of every item, also of the items that are not
        here, so that :meth:`load` finds them when it brings those items back.
        """
        self._names(items)
        self.items = list(items)
        self.manual_only = True
        self.log.warning(
            "checklist loaded for manual runs only: %d item(s)", len(self.items)
        )

    @staticmethod
    def _names(items: list[ChecklistItem]) -> list[str]:
        """The names of ``items``: ValueError when two have one name."""
        names = [item.name for item in items]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate checklist item names: {sorted(duplicates)}")
        return names

    def item(self, name: str) -> ChecklistItem | None:
        for item in self.items:
            if item.name == name:
                return item
        return None

    def manual_items(self) -> list[str]:
        """Items runnable by hand — historically the inactive ones (they are
        the operator-triggered procedures)."""
        return [item.name for item in self.items if item.manual]

    def menu_items(self) -> list[str]:
        """The manual items to offer in the operator menu: everything
        :meth:`manual_items` returns except those marked ``menu: false``."""
        return [item.name for item in self.items if item.in_menu]

    # ------------------------------------------------------------------

    def run_cycle(self) -> None:
        """Evaluate every active automatic item once (none after
        :meth:`load_manual`).

        A set ``must_stop`` ends the cycle.  This method does not clear it:
        the caller clears it before it decides to run a cycle, so a stop that
        comes after that decision is kept."""
        if self.manual_only:
            return
        for item in self.items:
            if self.must_stop.is_set():
                raise CheckAbortedError("checklist cycle aborted")
            if not item.active or not item.automatic:
                continue
            since = [
                self.store.get_since(item.name, index)
                for index in range(len(item.conditions))
            ]
            try:
                self.evaluate_item(item)
            except CheckAbortedError:
                # the item did not end: put its `for:` timers back
                for index, value in enumerate(since):
                    self.store.set_since(item.name, index, value)
                raise
            except Exception:
                self.log.exception("error evaluating item %r", item.name)

    def evaluate_item(self, item: ChecklistItem) -> bool:
        """Evaluate one item's conditions and, when they pass and the item's
        run policy says so, fire its responses.  Returns the aggregate
        condition status."""
        now = self.ctx.utcnow()
        status = True
        messages = []

        for index, condition in enumerate(item.conditions):
            if self.must_stop.is_set():
                raise CheckAbortedError(f"aborted while checking {item.name!r}")
            self._notify(self.observer.check_begin, item, condition)
            try:
                result = condition.evaluate(
                    self.ctx, _StoreMemory(self.store, item.name, index)
                )
            except RoleUnavailableError as e:
                # never quiet: an unresolved role turns every guard over it
                # into a False, which DISABLES close-down items instead of
                # firing them. Say so on the operator channel, not just here.
                self.log.error("[%s] %s: %s", item.name, condition.kind, e)
                self._alert(f"[{item.name}] {condition.kind}: {e}")
                result = Result(False, str(e))
            except Exception as e:
                self.log.exception(
                    "condition %s of %r failed", condition.kind, item.name
                )
                result = Result(False, f"condition error: {e!r}")
            self._notify(self.observer.check_complete, item, condition, result)
            self.log.debug(
                "[%s] %s: %s — %s",
                item.name,
                condition.kind,
                result.passed,
                result.message,
            )
            messages.append(result.message)
            if not result.passed:
                status = False
                # short-circuit the VERDICT, but never the timers: everything
                # after this point is skipped, so give each skipped condition
                # a chance to drop its timing state (see Condition.reset).
                for skipped, later in enumerate(
                    item.conditions[index + 1 :], start=index + 1
                ):
                    later.reset(_StoreMemory(self.store, item.name, skipped))
                break

        previous = self.store.item_status(item.name)
        should_run = status and (item.run == "always" or previous is not True)
        changed = previous is None or previous != status

        if changed:
            self._notify(self.observer.item_status_changed, item, status)
        if should_run:
            self.log.info(
                "[%s] conditions passed (%s); running %d response(s)",
                item.name,
                "; ".join(messages),
                len(item.responses),
            )
            self.run_responses(item, stoppable=True)
        self.store.update_item(item.name, status, changed=should_run, now=now)
        return status

    def run_responses(self, item: ChecklistItem, stoppable: bool = False) -> bool:
        """Run an item's responses, honoring its ``on_error`` policy.
        Returns True when every response succeeded.

        ``stoppable`` is for the automatic path: ``must_stop`` is read before
        each response, and when it is set the item ends with
        CheckAbortedError, so a stop ends the item that runs.  A manual run
        does not read it: ``must_stop`` stays set while the checklist is
        stopped, and a manual run must still work then."""
        all_ok = True
        for response in item.responses:
            if stoppable and self.must_stop.is_set():
                raise CheckAbortedError(f"aborted while running {item.name!r}")
            self._notify(self.observer.response_begin, item, response)
            ok = True
            try:
                response.execute(self.ctx)
            except ActionError as e:
                self.log.warning(
                    "[%s] response %s failed: %s", item.name, response.kind, e
                )
                ok = False
            except Exception:
                self.log.exception("[%s] response %s crashed", item.name, response.kind)
                ok = False
            self._notify(self.observer.response_complete, item, response, ok)
            if not ok:
                all_ok = False
                if item.on_error == "abort":
                    self.log.info(
                        "[%s] on_error: abort — stopping response list", item.name
                    )
                    break
        return all_ok

    def run_action(self, name: str, stoppable: bool = False) -> bool:
        """Manually trigger an item's responses, skipping its conditions.
        ``stoppable`` is as in :meth:`run_responses`."""
        item = self.item(name)
        if item is None:
            self.log.warning("run_action: no item named %r", name)
            return False
        self.log.info("manually running responses of %r", name)
        try:
            return self.run_responses(item, stoppable)
        except Exception:
            self.log.exception("manual run of %r failed", name)
            return False

    def abort(self) -> None:
        self.must_stop.set()

    # ------------------------------------------------------------------

    def _alert(self, message: str) -> None:
        """Best-effort operator notification for engine-level faults.

        Rate-limited to once per distinct message so a permanently missing
        role does not broadcast on every cycle.
        """
        if message in self._alerted:
            return
        self._alerted.add(message)
        notifier = getattr(self.ctx, "notifier", None)
        if notifier is None:
            return
        try:
            notifier.broadcast(message)
        except Exception:
            self.log.exception("could not broadcast engine alert")

    @staticmethod
    def _notify(callback, *args) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:
            logging.getLogger(__name__).exception("engine observer callback failed")
