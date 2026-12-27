# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The checklist engine.

No chimera imports: the ``Supervisor`` controller drives ``run_cycle()``
from its own loop and forwards the observer callbacks as chimera events.
The only threads that the engine starts are those of the responses that
run with a deadline.  Everything here is testable with fakes.
"""

import datetime
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from chimera_supervisor.core import weather
from chimera_supervisor.core.actions import Action
from chimera_supervisor.core.checklist import ChecklistItem
from chimera_supervisor.core.conditions import Condition, Result
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.exceptions import (
    ActionError,
    CheckAbortedError,
    RoleUnavailableError,
)
from chimera_supervisor.core.snapshot import Snapshot, SnapshotReader
from chimera_supervisor.persistence.state import StateStore

#: cycles to wait after the first, second, third and every later failed try
RETRY_CYCLES = (1, 2, 4, 8)
#: the longest wait between two tries, whatever the cycle period
RETRY_MAX_WAIT = datetime.timedelta(minutes=10)

#: the responses that an engine with a ``hand_off`` runs itself, by kind:
#: every response of the kind (None), or only those with one of the ``do:``
#: values.  It hands the other responses of an item (photos, scripts, fans,
#: starts, ...) to ``hand_off``, because they can take long.
SAFETY_RESPONSES: dict[str, frozenset[str] | None] = {
    "dome": None,
    "telescope": None,
    "lock": None,
    "notify": None,
    "robobs": frozenset({"stop"}),
    "scheduler": frozenset({"stop"}),
    "camera": frozenset({"abort_exposure"}),
}


def is_safety_response(response: Action) -> bool:
    """Whether an engine with a ``hand_off`` runs ``response`` itself (see
    SAFETY_RESPONSES)."""
    if response.kind not in SAFETY_RESPONSES:
        return False
    dos = SAFETY_RESPONSES[response.kind]
    return dos is None or getattr(response, "do", None) in dos


#: seconds added to the own ``timeout`` of a response (``run_script``,
#: ``ask_operator``) to give its deadline, when that is longer than the
#: engine's ``response_deadline``
DEADLINE_MARGIN = 60.0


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
class _Retry:
    """The failure streak of an item whose responses failed."""

    last_try: datetime.datetime
    failures: int = 1
    #: cycles since the last try in which the item would have fired
    waited: int = 0

    def wait_cycles(self) -> int:
        return RETRY_CYCLES[min(self.failures, len(RETRY_CYCLES)) - 1]

    def due(self, now: datetime.datetime) -> bool:
        return (
            self.waited >= self.wait_cycles() or now - self.last_try >= RETRY_MAX_WAIT
        )


@dataclass
class Engine:
    ctx: Context
    store: StateStore
    observer: Observer = field(default_factory=Observer)
    log: logging.Logger = field(default_factory=lambda: logging.getLogger(__name__))
    #: the items that a cycle evaluates: all of them (None), only the safety
    #: items (True) or only the other items (False)
    safety: bool | None = None
    #: when set, :meth:`run_responses` runs only the SAFETY_RESPONSES of an
    #: item, and then calls ``hand_off(item, others)`` with the others
    hand_off: Callable[[ChecklistItem, list[Action]], None] | None = None
    #: when set, each response runs on a thread of its own, and
    #: :meth:`run_responses` waits for it at most :meth:`deadline` seconds
    response_deadline: float | None = None
    #: called before each response with the seconds that it may take: its
    #: deadline, or ``response_bound`` when it runs without one; the
    #: controller writes it into the heartbeat of the loop
    response_started: Callable[[float], None] | None = None
    #: the seconds that a response without a deadline may take, for
    #: ``response_started``; None: it is not called for such a response
    response_bound: float | None = None

    def __post_init__(self) -> None:
        self.items: list[ChecklistItem] = []
        #: True after load_manual(): run_cycle() then runs no item
        self.manual_only = False
        self.must_stop = threading.Event()
        self._alerted: set[str] = set()
        #: item name -> reason of its unknown result, as last logged
        self._unknown: dict[str, str] = {}
        #: item name -> failure streak, for the items whose responses failed
        self._retries: dict[str, _Retry] = {}
        #: id -> (response, thread) of the responses that passed their
        #: deadline and still run
        self._late: dict[int, tuple[Action, threading.Thread]] = {}
        #: the items whose responses ran in the last cycle
        self.ran: list[str] = []
        self._reader = SnapshotReader(self.log)
        self._stations = weather.StationLog(self.log)

    # ------------------------------------------------------------------

    def load(self, items: list[ChecklistItem]) -> None:
        """Run these items, and drop the stored state of every other item."""
        self._set_items(items)
        self.manual_only = False
        self.store.prune_items([item.name for item in self.items])
        # A `for:` streak counts only time that this engine saw hold. The
        # stored start times also follow the condition index, which a reload
        # can shift. So every streak starts again at a load.
        self.store.clear_streaks()
        self.log.info(
            "checklist loaded: %d item(s) (%d automatic)",
            len(self.items),
            sum(1 for i in self.items if i.automatic),
        )

    def load_manual(self, items: list[ChecklistItem]) -> None:
        """Take these items for manual runs only, until the next :meth:`load`.

        :meth:`run_cycle` runs no item, so that an automatic item never runs
        without the items of a file that failed to load.  The store keeps the
        status of every item, also of the items that are not here, so that
        :meth:`load` finds it when it brings those items back.
        """
        self._set_items(items)
        self.manual_only = True
        self.log.warning(
            "checklist loaded for manual runs only: %d item(s)", len(self.items)
        )

    def _set_items(self, items: list[ChecklistItem]) -> None:
        names = [item.name for item in items]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate checklist item names: {sorted(duplicates)}")
        self.items = list(items)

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

    def safety_items(self) -> list[str]:
        """The items marked ``safety: true``."""
        return [item.name for item in self.items if item.safety]

    # ------------------------------------------------------------------

    def cycle_order(self) -> list[ChecklistItem]:
        """The items in the order that a cycle evaluates them: the safety
        items first, then the others, each group in the order of the files,
        so that no procedure runs before a safety item.  ``safety`` keeps
        only one of the two groups."""
        items = sorted(self.items, key=lambda item: not item.safety)
        if self.safety is None:
            return items
        return [item for item in items if item.safety == self.safety]

    def run_cycle(self) -> None:
        """Take the snapshot, then evaluate every active automatic item once,
        in :meth:`cycle_order` (nothing after :meth:`load_manual`).

        A set ``must_stop`` ends the cycle.  This method does not clear it:
        the caller clears it before it decides to run a cycle, so a stop that
        comes after that decision is kept."""
        self.ran = []
        if self.manual_only:
            return
        try:
            self.take_snapshot()
        except Exception as e:
            self.log.warning("could not take the snapshot: %r", e)
        for item in self.cycle_order():
            if self.must_stop.is_set():
                raise CheckAbortedError("checklist cycle aborted")
            if not item.active or not item.automatic:
                continue
            try:
                self.evaluate_item(item)
            except CheckAbortedError:
                raise
            except Exception:
                self.log.exception("error evaluating item %r", item.name)

    def take_snapshot(self) -> Snapshot:
        """Read the instruments once into ``ctx.snapshot``, at the cycle
        time, and log the weather stations that the conditions set aside.
        If the cycle time cannot be read, ``ctx.snapshot`` is None."""
        self.ctx.snapshot = None
        self.ctx.snapshot = self._reader.read(
            self.ctx.readers, self.ctx.utcnow(), self.ctx.read_timeout
        )
        self._stations.update(self.ctx)
        return self.ctx.snapshot

    def evaluate_item(self, item: ChecklistItem) -> bool | None:
        """Evaluate one item's conditions and, when they pass and the item's
        run policy says so, fire its responses.  Returns the aggregate
        condition status: False when a condition fails, otherwise None
        (unknown) when a condition is unknown, otherwise True."""
        now = self.ctx.utcnow()
        status: bool | None = True
        messages = []
        unknown = []

        for index, condition in enumerate(item.conditions):
            if self.must_stop.is_set():
                raise CheckAbortedError(f"aborted while checking {item.name!r}")
            self._notify(self.observer.check_begin, item, condition)
            try:
                result = condition.evaluate(
                    self.ctx, _StoreMemory(self.store, item.name, index)
                )
            except RoleUnavailableError as e:
                # never quiet: an unresolved role makes every condition over
                # it unknown, so the normal items over it stop firing. Say so
                # on the operator channel, not just in the log.
                self._alert(f"[{item.name}] {condition.kind}: {e}")
                result = Result(None, str(e))
            except Exception as e:
                self.log.debug(
                    "condition %s of %r failed",
                    condition.kind,
                    item.name,
                    exc_info=True,
                )
                result = Result(None, f"condition error: {e!r}")
            self._notify(self.observer.check_complete, item, condition, result)
            self.log.debug(
                "[%s] %s: %s — %s",
                item.name,
                condition.kind,
                result.passed,
                result.message,
            )
            messages.append(result.message)
            if result.passed is None:
                # unknown does not stop the item: a later failure still
                # decides it
                status = None
                unknown.append(f"{condition.kind}: {result.message}")
            elif not result.passed:
                status = False
                # short-circuit the VERDICT, but never the timers: everything
                # after this point is skipped, so give each skipped condition
                # a chance to drop its timing state (see Condition.reset).
                for skipped, later in enumerate(
                    item.conditions[index + 1 :], start=index + 1
                ):
                    later.reset(_StoreMemory(self.store, item.name, skipped))
                break

        self._log_unknown(item, status, unknown)
        if status is None and not item.safety:
            # a normal item keeps its stored status, so an error neither
            # fires it nor arms it again
            return None

        # a safety item counts an unknown result as a pass
        passed = status is not False
        previous = self.store.item_status(item.name)
        if item.run == "always":
            should_run = passed
        elif previous is None:
            # first sight: a normal item records its status without firing
            should_run = passed and item.safety
        else:
            should_run = passed and not previous

        retry = self._retries.get(item.name)
        if not passed:
            # the conditions stopped holding: the failure streak ends
            self._retries.pop(item.name, None)
            retry = None
        elif should_run and retry is not None:
            retry.waited += 1
            if not retry.due(now):
                return status

        if previous != passed and retry is None:
            self._notify(self.observer.item_status_changed, item, passed)
        if should_run:
            self.log.info(
                "[%s] conditions %s (%s); running %d response(s)",
                item.name,
                "passed" if status else "unknown in a safety item",
                "; ".join(messages),
                len(item.responses),
            )
            self.ran.append(item.name)
            if not self.run_responses(item, stoppable=True):
                # not done: the stored status stays, so the item fires again
                # after its backoff while its conditions hold
                self._responses_failed(item, retry, now)
                return status
            if retry is not None:
                del self._retries[item.name]
                message = (
                    f"[{item.name}] responses succeeded again "
                    f"(failed tries before: {retry.failures})"
                )
                self.log.info(message)
                self._broadcast(message)
        self.store.update_item(item.name, passed, changed=should_run, now=now)
        return status

    def _responses_failed(
        self, item: ChecklistItem, retry: _Retry | None, now: datetime.datetime
    ) -> None:
        """Start or extend the failure streak of an item.  The first failure
        of a streak is broadcast; the later ones are only logged."""
        if retry is None:
            retry = self._retries[item.name] = _Retry(last_try=now)
            self._broadcast(
                f"[{item.name}] a response failed; the item runs again "
                "after a backoff while its conditions hold"
            )
        else:
            retry.failures += 1
            retry.waited = 0
            retry.last_try = now
        self.log.warning(
            "[%s] responses failed (%d in a row); next try in %d cycle(s), at most %s",
            item.name,
            retry.failures,
            retry.wait_cycles(),
            RETRY_MAX_WAIT,
        )

    def run_responses(
        self,
        item: ChecklistItem,
        responses: list[Action] | None = None,
        stoppable: bool = False,
    ) -> bool:
        """Run an item's responses (or ``responses``, some of them), honoring
        its ``on_error`` policy.  With a ``hand_off``, the responses not in
        SAFETY_RESPONSES go to it after the others, unless ``on_error: abort``
        stopped the list.  Returns True when every response run here
        succeeded.

        ``stoppable`` is for the automatic path: ``must_stop`` is read before
        each response and before the hand-off, and when it is set the item
        ends with CheckAbortedError, so a stop ends the item that runs.  A
        manual run does not read it: ``must_stop`` can stay set while the
        checklist is stopped, and a manual run must still work then."""
        if responses is None:
            responses = item.responses
        later: list[Action] = []
        if self.hand_off is not None:
            later = [r for r in responses if not is_safety_response(r)]
            responses = [r for r in responses if is_safety_response(r)]
        all_ok = True
        for response in responses:
            if stoppable and self.must_stop.is_set():
                raise CheckAbortedError(f"aborted while running {item.name!r}")
            self._notify(self.observer.response_begin, item, response)
            ok = True
            try:
                self._execute(item, response)
            except CheckAbortedError:
                raise  # the supervisor stops: the item is not stored as run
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
                    return False
        if later:
            if stoppable and self.must_stop.is_set():
                raise CheckAbortedError(f"aborted while running {item.name!r}")
            try:
                self.hand_off(item, later)
            except Exception:
                self.log.exception("[%s] could not hand off responses", item.name)
        return all_ok

    def deadline(self, response: Action) -> float:
        """The seconds that :meth:`run_responses` waits for ``response``:
        ``response_deadline``, or the own ``timeout`` of the response and
        DEADLINE_MARGIN when that is longer."""
        own = getattr(response, "timeout", None)
        if isinstance(own, datetime.timedelta):
            return max(self.response_deadline, own.total_seconds() + DEADLINE_MARGIN)
        return self.response_deadline

    def _execute(self, item: ChecklistItem, response: Action) -> None:
        """Run one response.  With a ``response_deadline`` it runs on a
        thread of its own.  When it passes its deadline, it fails, the
        failure is logged and broadcast, and the engine goes on.  Python
        cannot stop the thread: it runs on in the background, its result is
        only logged when it ends, and until then the same response fails at
        once instead of starting a second time."""
        if self.response_deadline is None:
            if self.response_bound is not None:
                self._notify(self.response_started, self.response_bound)
            response.execute(self.ctx)
            return
        late = self._late.get(id(response))
        if late is not None and late[1].is_alive():
            raise ActionError("an earlier run passed its deadline and still runs")
        ctx, deadline, started = self.ctx, self.deadline(response), time.monotonic()
        errors: list[BaseException] = []
        self._notify(self.response_started, deadline)

        def run() -> None:
            try:
                response.execute(ctx)
            except BaseException as e:
                errors.append(e)
            if self._late.pop(id(response), None) is not None:
                self.log.warning(
                    "[%s] response %s ended %.0f s after it started, after its "
                    "deadline (%s)",
                    item.name,
                    response.kind,
                    time.monotonic() - started,
                    f"error: {errors[0]!r}" if errors else "no error",
                )

        thread = threading.Thread(
            target=run,
            name=f"{threading.current_thread().name}-{response.kind}",
            daemon=True,
        )
        thread.start()
        thread.join(deadline)
        if thread.is_alive():
            self._late[id(response)] = (response, thread)
            message = (
                f"[{item.name}] response {response.kind} did not end within "
                f"{deadline:g} s: it counts as failed and runs on in the background"
            )
            self.log.error(message)
            self._broadcast(message)
            raise ActionError(f"no end within {deadline:g} s")
        if errors:
            raise errors[0]

    def run_action(self, name: str) -> bool:
        """Manually trigger an item's responses, skipping its conditions."""
        item = self.item(name)
        if item is None:
            self.log.warning("run_action: no item named %r", name)
            return False
        self.log.info("manually running responses of %r", name)
        try:
            return self.run_responses(item)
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
        self._broadcast(message)

    def _broadcast(self, message: str) -> None:
        """Best-effort operator notification."""
        notifier = getattr(self.ctx, "notifier", None)
        if notifier is None:
            return
        try:
            notifier.broadcast(message)
        except Exception:
            self.log.exception("could not broadcast engine alert")

    def _log_unknown(
        self, item: ChecklistItem, status: bool | None, reasons: list[str]
    ) -> None:
        """Log an unknown result when it starts or its reason changes, and
        once when the item's result is known again, not on every cycle."""
        if status is None:
            reason = "; ".join(reasons)
            if self._unknown.get(item.name) != reason:
                self._unknown[item.name] = reason
                self.log.warning(
                    "[%s] result unknown (%s); %s",
                    item.name,
                    reason,
                    "a safety item counts it as a pass"
                    if item.safety
                    else "keeping the stored status",
                )
        elif self._unknown.pop(item.name, None) is not None:
            self.log.info("[%s] result known again", item.name)

    @staticmethod
    def _notify(callback, *args) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:
            logging.getLogger(__name__).exception("engine observer callback failed")
