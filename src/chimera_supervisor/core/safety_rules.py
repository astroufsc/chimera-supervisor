# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The safety rules on the safety loop: after the safety items of each
cycle, the reasons of the ``safety:`` section (see core.rules) that hold,
and the action that they choose.

The controller key ``safety_rules`` says what the rules do: ``off``;
``shadow``, which only logs the action; or ``act``, which also closes the
dome and stops the observing.
"""

import dataclasses
import datetime
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from chimera_supervisor.core import weather
from chimera_supervisor.core.actions import StopAllAction, _guarded_close
from chimera_supervisor.core.context import Context
from chimera_supervisor.core.durations import format_duration
from chimera_supervisor.core.engine import RETRY_MAX_WAIT, _Retry
from chimera_supervisor.core.exceptions import ConfigError
from chimera_supervisor.core.rules import Reason, Rules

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
    ``close`` they stop the observing, once.  While it is ``close`` they
    send the close to the domes in each cycle until the slit of every dome
    reads closed.  After a close that fails, the next try waits 1, 2, 4 and
    then 8 cycles, and at most RETRY_MAX_WAIT, as a failed item does.
    """

    def __init__(
        self,
        rules: Rules,
        mode: str,
        log: logging.Logger,
        previous: "Runner | None" = None,
    ):
        self.mode = mode
        self.log = log
        self.tracker = Tracker(rules, previous.tracker if previous else None)
        self._logged: tuple | None = previous._logged if previous else None
        self._error: str | None = None
        #: the action of the last cycle in act mode
        self._acted: str | None = previous._acted if previous else None
        #: the failure streak of the close
        self._retry: _Retry | None = previous._retry if previous else None

    def cycle(self, ctx: Context, ran: Sequence[str]) -> Decision | None:
        """Run the rules once, after the safety items of the cycle.  ``ran``
        names the safety items whose responses ran in it."""
        try:
            decision = self.tracker.decide(ctx)
        except Exception as e:
            if repr(e) != self._error:
                self._error = repr(e)
                self.log.exception("safety rules: could not decide")
            return None
        self._error = None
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
        return decision

    def _act(self, ctx: Context, decision: Decision, slit: str) -> None:
        action, previous = decision.action, self._acted
        self._acted = action
        if action != previous:
            reasons = "; ".join(decision.texts)
            _broadcast(ctx, f"safety rules: {action}" + (reasons and f": {reasons}"))
        if action in (CLOSE, STOP) and previous not in (CLOSE, STOP):
            StopAllAction().execute(ctx)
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
        # the rules announce their close and alert its failures themselves,
        # so the close broadcasts nothing; it is sent whatever the slit reads
        quiet = dataclasses.replace(ctx, notifier=None)
        errors = []
        for dome in ctx.domes:
            try:
                _guarded_close(
                    quiet, "dome", lambda: True, dome.close_slit, "close dome slit"
                )
            except Exception as e:
                errors.append(e)
        if errors:
            self._close_failed(ctx, errors[0], now)
            return
        if retry is not None:
            self._closed_again(ctx)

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
