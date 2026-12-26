# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The safety rules on the safety loop: after the safety items of each
cycle, the reasons of the ``safety:`` section (see core.rules) that hold,
and the action that they choose.

The controller key ``safety_rules`` says what the rules do: ``off``;
``shadow``, which only logs the action; or ``act``, which also closes the
dome, stops the observing, and gives the open procedure to the main loop
after the last reason ends.
"""

import dataclasses
import datetime
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from chimera_supervisor.core import weather
from chimera_supervisor.core.actions import Action, DomeAction
from chimera_supervisor.core.checklist import ChecklistItem
from chimera_supervisor.core.conditions import Condition, Result, TransientMemory
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.durations import format_duration
from chimera_supervisor.core.engine import RETRY_MAX_WAIT, _Retry
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.rules import Open, Reason, Rules

#: the values of the controller key ``safety_rules``
MODES = ("off", "shadow", "act")

#: what the rules choose in a cycle: close the dome; keep the dome as it is
#: and do nothing; stop the observing and keep the dome open; or nothing
#: holds, and the dome may open
CLOSE, KEEP, STOP, OPEN = "close", "keep", "stop", "open-allowed"

#: the lock keys of the dome that hold the rules, and what each one does:
#: ``operator`` closes the dome, and ``manual`` keeps the dome as it is and
#: stops the automation
HOLDS = {"operator": CLOSE, "manual": KEEP}

#: the step at which the open checks that the sun stays below ``sun_below``
NIGHT_STEP = datetime.timedelta(minutes=10)


def parse_mode(value: object) -> str:
    """The value of the controller key ``safety_rules``."""
    mode = str(value).strip().lower()
    if mode not in MODES:
        raise ConfigError(
            f"safety_rules: expected one of {', '.join(MODES)}, got {value!r}"
        )
    return mode


@dataclass
class _State:
    """What the rules know of one reason between two cycles."""

    holding: bool = True
    #: since when the value has been past the reopen limit, while it holds
    clear_since: datetime.datetime | None = None


@dataclass(frozen=True)
class Decision:
    """What the rules choose in one cycle."""

    action: str
    #: the names of the reasons and holds that hold
    names: tuple[str, ...] = ()
    #: one text for each of them, with the values that decide it
    texts: tuple[str, ...] = ()


def _read(reason: Reason, ctx: Context) -> tuple[Any, str]:
    """The value of ``reason`` in this cycle, with a text that shows it.
    The value is None when it is unknown, and the text then says why."""
    snapshot = ctx.snapshot
    if snapshot is None:
        return None, "no snapshot of the instruments in this cycle"
    if reason.quantity == "sun":
        if ctx.sun is None:
            return None, "the site's coordinates are unknown"
        altitude = ctx.sun.altitude(snapshot.time)
        return altitude, f"{altitude:.1f} deg"
    found, problems = weather.fresh_values(ctx, reason.quantity)
    if not found:
        return None, "; ".join(problems)
    if reason.unsafe is None:
        wet = [str(index) for index, raining in found if raining]
        if wet:
            return True, f"raining at station {', '.join(wet)}"
        return False, f"dry at {len(found)} station(s)"
    # the unsafe extreme of the fresh stations, as the weather conditions
    pick = max if reason.unsafe == "above" else min
    index, value = pick(found, key=lambda pair: pair[1])
    return value, f"{value:.2f} at station {index}"


def _past(reason: Reason, value: Any, closing: bool) -> tuple[bool, str]:
    """Whether ``value`` is past the close limit (``closing``) or the reopen
    limit of ``reason``, and the limit as a text."""
    if reason.unsafe is None:
        return bool(value) == closing, ""
    if closing:
        side, limit = reason.unsafe, reason.close
    else:
        side = "below" if reason.unsafe == "above" else "above"
        limit = reason.reopen
    past = value > limit if side == "above" else value < limit
    return past, f"{side} {limit:g}"


class Tracker:
    """The reasons of a ``safety:`` section, and their state between
    cycles.  The state is kept in memory, so a new tracker starts each
    reason as holding.  ``previous`` gives the state of the reasons that it
    has with the same rule."""

    def __init__(self, rules: Rules, previous: "Tracker | None" = None):
        self.rules = rules
        self._states = {
            reason.name: previous._states[reason.name]
            if previous is not None and reason in previous.rules.reasons
            else _State()
            for reason in rules.reasons
        }

    def decide(self, ctx: Context) -> Decision:
        """Update each reason from the snapshot of the cycle, read the holds
        from the flags, and choose the action: close if a reason or hold
        that closes holds, else keep for ``manual``, else stop if a reason
        that stops holds, else open-allowed."""
        holding: list[tuple[str, str, str]] = []
        for reason in self.rules.reasons:
            text = self._update(reason, ctx)
            if self._states[reason.name].holding:
                holding.append((reason.name, reason.action, text))
        for key, action in HOLDS.items():
            try:
                if ctx.flags.has_key("dome", key):
                    holding.append((key, action, "the dome has this lock key"))
            except Exception as e:
                holding.append((key, action, f"unknown, counts as holding ({e!r})"))
        actions = {action for _, action, _ in holding}
        chosen = next((a for a in (CLOSE, KEEP, STOP) if a in actions), OPEN)
        return Decision(
            chosen,
            tuple(name for name, _, _ in holding),
            tuple(f"{name}: {text}" for name, _, text in holding),
        )

    def _update(self, reason: Reason, ctx: Context) -> str:
        """Move the state of ``reason`` to this cycle, and say why."""
        state = self._states[reason.name]
        try:
            value, shown = _read(reason, ctx)
        except Exception as e:
            value, shown = None, repr(e)
        if value is None:
            # fail closed: with no value the reason holds, and the time
            # past the reopen limit starts again
            state.holding, state.clear_since = True, None
            return f"unknown, counts as holding ({shown})"
        past, limit = _past(reason, value, closing=True)
        if past:
            state.holding, state.clear_since = True, None
            return " ".join(filter(None, (shown, limit)))
        if not state.holding:
            return shown
        past, limit = _past(reason, value, closing=False)
        if not past:
            state.clear_since = None
            return f"{shown}, not {limit} yet"
        now = ctx.snapshot.time
        if state.clear_since is None:
            state.clear_since = now
        cleared = now - state.clear_since
        if cleared >= reason.reopen_after:
            state.holding, state.clear_since = False, None
            return shown
        return " ".join(
            filter(
                None,
                (
                    shown,
                    limit,
                    f"for {format_duration(cleared)} of "
                    f"{format_duration(reason.reopen_after)}",
                ),
            )
        )


def _slit(ctx: Context) -> str:
    """The slit of each dome in the snapshot: open, closed or unknown."""
    snapshot = ctx.snapshot
    if snapshot is None or not snapshot.domes:
        return "unknown"
    return ", ".join(
        "unknown"
        if dome["slit_open"].unknown
        else ("open" if dome["slit_open"].value else "closed")
        for dome in snapshot.domes
    )


class Runner:
    """The rules on the safety loop.  Each cycle chooses an action and logs
    it: one line each time that the action, the reasons that hold or the
    dome's slit change, and each time that a safety item ran, so that the
    line shows what the items did in the same cycle.

    In act mode the rules also act.  When the action becomes ``stop`` or
    ``close`` they run the ``stop`` group, once.  When it becomes ``close``
    they also run the ``close`` group, once, and in each cycle while it is
    ``close`` they send the close of the slit to the domes until the slit of
    every dome reads closed.  ``run`` runs a group as the safety engine runs
    the responses of a safety item: those of SAFETY_RESPONSES on the safety
    loop, and the others on the main loop.  After a close of the slit that
    fails, the next try waits 1, 2, 4 and then 8 cycles, and at most
    RETRY_MAX_WAIT, as a failed item does.  The close of the slit is the
    ``dome: close_slit`` action, so it holds the command lock as a close
    does.  ``beat`` is called before it, so that the heartbeat of the safety
    loop allows for the command.

    With an ``open:`` key, when the action is open-allowed, the sun stays
    below ``sun_below`` for ``before_dawn`` and the conditions pass, the
    rules give the responses of ``procedure`` to ``hand_off``, once.  They
    do it again only after the action or the sun did not allow the open in
    between.  In shadow mode they log that instead.
    """

    def __init__(
        self,
        rules: Rules,
        mode: str,
        log: logging.Logger,
        previous: "Runner | None" = None,
        procedure: ChecklistItem | None = None,
        hand_off: Callable[[ChecklistItem, list[Action]], None] | None = None,
        beat: Callable[[], None] | None = None,
        stop: ChecklistItem | None = None,
        close: ChecklistItem | None = None,
        run: Callable[[ChecklistItem], bool] | None = None,
    ):
        self.mode = mode
        self.log = log
        self.beat = beat
        #: the groups of the section's ``stop:`` and ``close:``, and who runs
        #: them
        self.stop = stop
        self.close = close
        self.run = run
        self.tracker = Tracker(rules, previous.tracker if previous else None)
        #: what the rules chose in the last cycle; None before the first
        #: cycle and after a cycle that failed
        self.decision: Decision | None = None
        self._logged: tuple | None = previous._logged if previous else None
        self._error: str | None = None
        #: the action of the last cycle in act mode
        self._acted: str | None = previous._acted if previous else None
        #: the failure streak of the close
        self._retry: _Retry | None = previous._retry if previous else None
        #: the item that opens the dome, and who runs it
        self.procedure = procedure
        self.hand_off = hand_off
        #: why the dome may not open, as last logged; None when it may
        self._waiting: str | None = previous._waiting if previous else None
        #: True after the open, until the action or the sun stops the open
        self._opened = previous._opened if previous else False
        self._memories = [
            TransientMemory() for _ in (rules.open.conditions if rules.open else ())
        ]
        if mode == "act" and procedure is not None and not procedure.manual:
            log.warning(
                "safety rules: the open procedure %s has conditions, and it "
                "also runs on them",
                procedure.name,
            )

    @property
    def conditions(self) -> tuple[Condition, ...]:
        """The conditions of the ``open:`` key, which run on the safety
        context."""
        opening = self.tracker.rules.open
        return opening.conditions if opening is not None else ()

    def cycle(self, ctx: Context, ran: Sequence[str]) -> Decision | None:
        """Run the rules once, after the safety items of the cycle.  ``ran``
        names the safety items whose responses ran in it.  An error is
        logged once, until a cycle works again, and never raised, so that it
        cannot stop the safety loop."""
        try:
            self.decision = self._cycle(ctx, ran)
        except Exception as e:
            self.decision = None
            if repr(e) != self._error:
                self._error = repr(e)
                self.log.exception("safety rules: the cycle failed")
            return None
        if self._error is not None:
            self._error = None
            self.log.info("safety rules: a cycle works again")
        return self.decision

    def _cycle(self, ctx: Context, ran: Sequence[str]) -> Decision:
        decision = self.tracker.decide(ctx)
        slit = _slit(ctx)
        state = (decision.action, decision.names, slit)
        if state != self._logged or ran:
            self._logged = state
            self.log.info(
                "safety rules (%s): %s; holding: %s; dome slit: %s; "
                "safety items run: %s",
                self.mode,
                decision.action,
                "; ".join(decision.texts) or "nothing",
                slit,
                ", ".join(ran) or "none",
            )
        if self.mode == "act":
            self._act(ctx, decision, slit)
        self._open(ctx, decision)
        return decision

    def _act(self, ctx: Context, decision: Decision, slit: str) -> None:
        action, previous = decision.action, self._acted
        self._acted = action
        if action != previous:
            reasons = "; ".join(decision.texts)
            _broadcast(ctx, f"safety rules: {action}" + (reasons and f": {reasons}"))
        if action in (CLOSE, STOP) and previous not in (CLOSE, STOP):
            self._stop(ctx)
        if action == CLOSE and previous != CLOSE:
            self._close(ctx)
        if action != CLOSE:
            self._retry = None
            return
        if set(slit.split(", ")) == {"closed"}:
            if self._retry is not None:
                self._closed_again(ctx)
            return
        retry = self._retry
        now = ctx.snapshot.time if ctx.snapshot else None
        if retry is not None:
            retry.waited += 1
            # without a cycle time (no snapshot) only the cycles count
            if now is None or retry.last_try is None:
                due = retry.waited >= retry.wait_cycles()
            else:
                due = retry.due(now)
            if not due:
                return
        try:
            self._close_slit(ctx)
        except Exception as e:
            self._close_failed(ctx, e, now)
            return
        if retry is not None:
            self._closed_again(ctx)

    def _stop(self, ctx: Context) -> None:
        """Stop the observing: run the ``stop`` group."""
        self._run_group(ctx, self.stop)

    def _close(self, ctx: Context) -> None:
        """Close the observatory: run the ``close`` group, if any."""
        self._run_group(ctx, self.close)

    def _run_group(self, ctx: Context, group: ChecklistItem | None) -> None:
        """Run ``group`` with ``run``.  A response that fails is broadcast,
        and the group does not run again."""
        if group is None or self.run is None:
            return
        if not self.run(group):
            _broadcast(
                ctx,
                f"safety rules: a response of the group {group.name} failed",
            )

    def _close_slit(self, ctx: Context) -> None:
        """Close the slit of every dome with the ``dome: close_slit`` action:
        it holds the command lock and goes before the other waiting
        commands, it reads the slit first and sends nothing to a slit that
        reads closed, and it sends the close when that read fails.  The
        rules announce the close and its failures themselves, so the action
        broadcasts nothing."""
        if self.beat is not None:
            self.beat()
        DomeAction(do="close_slit").execute(dataclasses.replace(ctx, notifier=None))

    def _close_failed(
        self, ctx: Context, error: Exception, now: datetime.datetime | None
    ) -> None:
        """Start or extend the failure streak of the close.  The first
        failure of a streak is broadcast; the later ones are only logged."""
        retry = self._retry
        if retry is None:
            retry = self._retry = _Retry(last_try=now)
            _broadcast(
                ctx,
                f"safety rules: could not close the dome ({error}); the close "
                "runs again after a backoff while a reason to close holds",
            )
        else:
            retry.failures += 1
            retry.waited = 0
            retry.last_try = now
        self.log.warning(
            "safety rules: could not close the dome (%d in a row): %s; next try "
            "in %d cycle(s), at most %s",
            retry.failures,
            error,
            retry.wait_cycles(),
            RETRY_MAX_WAIT,
        )

    def _open(self, ctx: Context, decision: Decision) -> None:
        """Run the open procedure, once, when the rules may open the dome.

        A reason, a hold or a sun that does not allow the open arms it
        again.  A condition that fails after the open does not, so that the
        procedure does not run again when, for example, robobs that it
        started stops in the night."""
        opening = self.tracker.rules.open
        if opening is None:
            return
        # in every cycle, so that a ``for:`` streak sees each one
        unmet = self._unmet(ctx, opening)
        if decision.action != OPEN:
            self._waiting, self._opened = "a reason or a hold holds", False
            return
        try:
            night = self._night(ctx, opening)
        except Exception as e:
            night = f"the night is unknown ({e!r})"
        if night is not None:
            self._opened = False
        elif self._opened:
            return
        waiting = night or unmet
        if waiting is not None:
            if waiting != self._waiting:
                self.log.info(
                    "safety rules (%s): the dome does not open yet: %s",
                    self.mode,
                    waiting,
                )
            self._waiting = waiting
            return
        self._waiting = None
        self._opened = True
        if self.mode != "act":
            self.log.info(
                "safety rules (%s): would run the open procedure %s",
                self.mode,
                opening.procedure,
            )
            return
        message = (
            f"safety rules: no reason holds; running the open procedure "
            f"{opening.procedure}"
        )
        self.log.info(message)
        _broadcast(ctx, message)
        self.hand_off(self.procedure, list(self.procedure.responses))

    def _night(self, ctx: Context, opening: Open) -> str | None:
        """Why the sun does not allow the open, or None when the night is
        on at the snapshot time and stays on for ``before_dawn``."""
        if ctx.snapshot is None or ctx.sun is None:
            return "the sun is unknown"
        steps = max(1, math.ceil(opening.before_dawn / NIGHT_STEP))
        for step in range(steps + 1):
            when = ctx.snapshot.time + opening.before_dawn * step / steps
            if ctx.sun.altitude(when) >= opening.sun_below:
                if step == 0:
                    return f"the sun is not below {opening.sun_below:g} deg"
                return (
                    f"less than {format_duration(opening.before_dawn)} before "
                    f"the sun rises above {opening.sun_below:g} deg"
                )
        return None

    def _unmet(self, ctx: Context, opening: Open) -> str | None:
        """The first condition of ``open:`` that does not pass, or None."""
        for condition, memory in zip(opening.conditions, self._memories, strict=True):
            try:
                result = condition.evaluate(ctx, memory)
            except Exception as e:
                result = Result(None, repr(e))
            if result.passed is not True:
                state = "unknown" if result.passed is None else "false"
                return f"condition {condition.kind} is {state}: {result.message}"
        return None

    def _closed_again(self, ctx: Context) -> None:
        message = (
            "safety rules: the close of the dome worked again "
            f"(failed tries before: {self._retry.failures})"
        )
        self._retry = None
        self.log.info(message)
        _broadcast(ctx, message)


def _broadcast(ctx: Context, message: str) -> None:
    """Best-effort operator notification."""
    try:
        if ctx.notifier is not None:
            ctx.notifier.broadcast(message)
    except Exception:
        ctx.log.exception("safety rules: could not broadcast")
