# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""The Supervisor chimera controller.

Thin integration layer: owns the checklist engine, the state store and the
notifier, turns chimera events into broadcasts and event hooks, and exposes
the operator API (used by the CLI and the Telegram bot).  All checklist logic
lives in :mod:`chimera_supervisor.core`.
"""

import dataclasses
import datetime
import logging
import logging.handlers
import os
import queue
import threading
from collections.abc import Callable

from chimera.controllers.scheduler.status import SchedulerStatus
from chimera.core.chimeraobject import ChimeraObject
from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY
from chimera.core.event import event
from chimera.interfaces.telescope import TelescopeStatus

from chimera_supervisor.core import checklist, rules, safety_rules, snapshot, weather
from chimera_supervisor.core.actions import Action
from chimera_supervisor.core.checklist import ChecklistItem
from chimera_supervisor.core.commands import CommandLock
from chimera_supervisor.core.context import Context, ScriptGroups
from chimera_supervisor.core.engine import Engine, Observer
from chimera_supervisor.core.exceptions import (
    CheckAbortedError,
    ConfigError,
    RoleUnavailableError,
)
from chimera_supervisor.core.flags import InstrumentOperationFlag as Flag
from chimera_supervisor.core.loop import Loop
from chimera_supervisor.core.sun import SiteSun
from chimera_supervisor.notification import NullNotifier
from chimera_supervisor.persistence.state import StateStore

#: checklist item names run in reaction to chimera events, when defined.
#: They live in core.checklist so the engine can tell them apart from the
#: operator procedures they otherwise look like (both carry no conditions).
ON_SCHEDULER_ERROR = checklist.ON_SCHEDULER_ERROR
ON_OBJECT_TOO_LOW = checklist.ON_OBJECT_TOO_LOW

_ROLES = (
    "site",
    "telescope",
    "camera",
    "dome",
    "scheduler",
    "robobs",
    "weatherstations",
)

#: config role -> the Context attribute it populates (roles are singular in
#: the config, plural lists on the context)
_ROLE_CONTEXT_ATTR = {
    "site": "site",
    "telescope": "telescopes",
    "camera": "cameras",
    "dome": "domes",
    "scheduler": "schedulers",
    "robobs": "robobs",
    "weatherstations": "weather_stations",
}

#: the roles that the safety snapshot reads only when a safety item has a
#: condition of the same kind; it always reads the domes and the weather
#: stations
_SAFETY_READS_ON_DEMAND = ("telescope", "scheduler", "robobs")

#: roles that get one flag PER instance (``weatherstations_01``, …). Every
#: other role is addressed by its bare name from actions and conditions.
_PLURAL_FLAG_ROLES = ("weatherstations",)

#: run_script keeps the whole output of each run here, next to supervisor.log
_SCRIPT_OUTPUT_DIR = os.path.join(SYSTEM_CONFIG_DIRECTORY, "supervisor_script_output")


class Supervisor(ChimeraObject):
    __config__ = {
        "site": "/Site/0",
        "telescope": "/Telescope/0",
        "camera": "/Camera/0",
        "dome": "/Dome/0",
        "scheduler": None,  # comma-separated locations allowed
        "robobs": None,
        "weatherstations": None,
        # directory with checklist YAML files (new format)
        "checklist_dir": os.path.join(SYSTEM_CONFIG_DIRECTORY, "supervisor"),
        # runtime state (flags, lock keys, item status)
        "state_db": os.path.join(SYSTEM_CONFIG_DIRECTORY, "supervisor_state.db"),
        # each loop rewrites <heartbeat_file>.<loop> after each cycle; None:
        # supervisor_heartbeat in the directory of state_db
        "heartbeat_file": None,
        "telegram_token": None,
        "telegram_broadcast_ids": None,  # chat ids: YAML list or comma-separated
        "telegram_listen_ids": None,  # chat ids allowed to answer questions
        # verify TLS when send_photo fetches an https webcam/all-sky image;
        # set False for observatories whose feeds use self-signed certs
        # (private-network hosts are trusted regardless)
        "photo_verify_ssl": True,
        "freq": 0.01,  # checklist frequency (Hz)
        "max_weather_age": 10.0,  # minutes before weather data is stale
        # the quantities that the weather conditions take from a station:
        # station name or location -> list of quantities; a station that is
        # not listed gives every quantity
        "weather_quantities": {},
        # bound on every proxied instrument call (seconds): a hung
        # instrument fails the action instead of freezing the engine
        "proxy_timeout": 300.0,
        # bound on each read of the snapshot taken at the start of every
        # cycle (seconds); the reads have their own proxies
        "read_timeout": 10.0,
        # the safety items run on their own thread, a cycle every
        # safety_period seconds, with reads bound by safety_read_timeout
        "safety_period": 10.0,
        "safety_read_timeout": 5.0,
        # the main loop waits at most this long for one response (seconds);
        # a response with a longer timeout of its own gets that timeout and
        # one more minute
        "response_deadline": 900.0,
        # the rules of the checklist's safety section: off, shadow (each
        # safety cycle logs the action that they choose) or act (they also
        # close the dome, stop the observing and run the open procedure)
        "safety_rules": "off",
    }

    def __init__(self):
        super().__init__()
        self.store: StateStore | None = None
        #: evaluates the items that are not safety items, on the main loop
        self.engine: Engine | None = None
        #: evaluates the safety items, on the safety loop
        self.safety_engine: Engine | None = None
        self.notifier = NullNotifier()
        self._locations: dict[str, list[str]] = {}
        self._running = True
        # set when the main loop must run a cycle of its engine
        self._trigger = threading.Event()
        # held by the main loop while it runs a job or a cycle, so that a
        # reload does not change the items or the context in the middle of one
        self._cycle_lock = threading.RLock()
        # held by a safety cycle, so that a reload does not change the items
        # or the context of the safety engine in the middle of one
        self._safety_lock = threading.Lock()
        # the jobs of the main loop, in their order: the responses that the
        # safety engine hands off, the items run by name and the event hooks
        self._jobs: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        # one lock for the dome and telescope commands of both loops; every
        # context gets this one, also after a reload
        self._commands = CommandLock()
        self._main_loop: Loop | None = None
        self._safety_loop: Loop | None = None
        # every context built here shares it, so __stop__ reaches the
        # scripts of a context that a reload has replaced
        self._scripts = ScriptGroups()
        # the rules of the safety section, run by the safety loop
        self._rules_mode = "off"
        self._rules: safety_rules.Runner | None = None
        # read from the site at the control ticks until a read works (see
        # _read_site)
        self._site_sun: SiteSun | None = None
        self._simulated_clock = False
        self._site_failed = False

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def __start__(self):
        # debugging aid: kill -USR1 <pid> dumps all thread stacks to stderr
        import faulthandler
        import signal

        try:
            faulthandler.register(signal.SIGUSR1, all_threads=True)
        except (ValueError, RuntimeError):
            pass  # not on the main thread / unsupported platform

        self._setup_logger()
        self.store = StateStore(self["state_db"])

        for role in _ROLES:
            if self[role] is None:
                continue
            locations = [
                loc.strip() for loc in str(self[role]).split(",") if loc.strip()
            ]
            self._locations[role] = locations
            for name in self._flag_names(role):
                self.store.register_instrument(name)

        self._setup_notifier()

        self.engine = Engine(
            ctx=self._build_context(),
            store=self.store,
            observer=Observer(
                check_begin=lambda item, cond: self.check_begin(item.name, cond.kind),
                check_complete=lambda item, cond, res: self.check_complete(
                    item.name, cond.kind, res.passed, res.message
                ),
                item_status_changed=lambda item, status: self.item_status_changed(
                    item.name, status
                ),
                response_begin=lambda item, resp: self.item_response_begin(
                    item.name, resp.kind
                ),
                response_complete=lambda item, resp, ok: self.item_response_complete(
                    item.name, resp.kind, ok
                ),
            ),
            log=self.log,
            safety=False,
            response_deadline=float(self["response_deadline"]),
        )
        self._setup_loops()
        self._load_checklist(at_start=True)

        # event subscription happens on the first control() tick: during
        # __start__ the bus is not serving yet, so proxies can't resolve
        self._events_connected = False

        # the safety loop starts on the first control() tick, once its
        # context has proxies
        self._main_loop.start()

        self.set_hz(self["freq"])

        # last: the bot answers operators, so it starts only after everything
        # above it succeeded (an earlier failure leaves no bot that answers
        # for a supervisor that does not run).  Broadcasts made before this
        # wait in its queue.
        if hasattr(self.notifier, "start"):
            self.notifier.start()

    def __stop__(self):
        for engine in (self.engine, self.safety_engine):
            if engine is not None:
                engine.abort()
        # a script outlives the supervisor otherwise, and the next start could
        # run a second copy of it; the kill also ends a run that a loop
        # waits for
        self._scripts.kill()
        for loop in (self._safety_loop, self._main_loop):
            if loop is not None:
                loop.stop()
        if hasattr(self.notifier, "stop"):
            try:
                self.notifier.stop()
            except Exception:
                self.log.exception("error stopping notifier")
        if self.store is not None:
            self.store.close()

    def control(self):
        """Called by chimera at ``freq`` Hz: schedule one checklist cycle."""
        if not self._events_connected:
            self.log.info("control loop alive; subscribing to instrument events")
            self._connect_telescope_events()
            self._connect_scheduler_events()
            self._events_connected = True
            self._read_site()
            # Rebuild the context HERE, for the same reason the events are
            # connected here: during __start__ the bus is not serving yet, so
            # get_proxy() fails and every role silently came up empty - a
            # supervisor that looks healthy while supervising nothing.
            with self._cycle_lock, self._safety_lock:
                self._set_contexts()
            self._safety_loop.start()
            missing = self._verify_roles()
            if missing:
                message = (
                    "supervisor role(s) configured but NOT resolved: "
                    + ", ".join(missing)
                    + " — of the items that read them, only safety items can fire"
                )
                self.log.error(message)
                try:
                    self.notifier.broadcast(message)
                except Exception:
                    self.log.exception("could not broadcast missing-role alert")
            self.log.info("event subscription done; scheduling first checklist cycle")
        elif self._site_sun is None and self._read_site():
            with self._cycle_lock, self._safety_lock:
                self._set_contexts()
        self.log.debug("control tick: triggering checklist cycle")
        self._trigger.set()
        self._main_loop.wake()
        return True

    def _setup_loops(self):
        """The safety engine, over the items, the state store and the
        observer of the main engine, and the two loops: the safety loop
        runs the safety engine every ``safety_period`` seconds, and the main
        loop runs the main engine.  ``reload_checklist`` gives the safety
        engine its items and context."""
        self._rules_mode = safety_rules.parse_mode(self["safety_rules"])
        self.safety_engine = Engine(
            ctx=Context(),
            store=self.store,
            observer=self.engine.observer,
            log=self.log,
            safety=True,
            hand_off=self._hand_off,
        )
        heartbeat = self._heartbeat_file()
        self._main_loop = Loop(
            "main",
            self._main_cycle,
            self.log,
            self.broadcast,
            heartbeat=f"{heartbeat}.main",
        )
        self._safety_loop = Loop(
            "safety",
            self._safety_cycle,
            self.log,
            self.broadcast,
            period=float(self["safety_period"]),
            heartbeat=f"{heartbeat}.safety",
        )
        # while a response runs, the heartbeat of its loop gives the time
        # that it may take, so that a long response does not look like a
        # hang: its deadline on the main loop, and on the safety loop
        # proxy_timeout, the bound of a command
        self.engine.response_started = self._main_loop.beat
        self.safety_engine.response_started = self._safety_loop.beat
        self.safety_engine.response_bound = float(self["proxy_timeout"])

    def _main_cycle(self):
        """One turn of the main loop: the jobs on its queue, in order, then
        a cycle of the main engine when one is due."""
        self._run_jobs()
        if not self._trigger.is_set():
            return
        self._trigger.clear()
        if not self._running:
            return
        with self._cycle_lock:
            # clear the stop of an earlier cycle first, then test again:
            # run_cycle() does not clear must_stop, so a stop that comes
            # after this test ends the cycle, and a stop that came while
            # this thread waited for the lock runs no cycle
            self.engine.must_stop.clear()
            if not self._running:
                return
            try:
                self.engine.run_cycle()
            except CheckAbortedError:
                self.log.info("checklist cycle aborted")

    def _safety_cycle(self):
        """One cycle of the safety engine: its snapshot, then the safety
        items, then the safety rules over the same snapshot."""
        if not self._running:
            return
        with self._safety_lock:
            # clear the stop of an earlier cycle first, then test again, as
            # the main loop does
            self.safety_engine.must_stop.clear()
            if not self._running:
                return
            try:
                self.safety_engine.run_cycle()
            except CheckAbortedError:
                self.log.info("safety cycle aborted")
                return
            if self._rules is not None:
                self._rules.cycle(self.safety_engine.ctx, self.safety_engine.ran)

    def _hand_off(self, item: ChecklistItem, responses: list[Action]) -> None:
        """Queue the responses of a safety item that the safety loop does
        not run itself, for the main loop."""
        self.log.info(
            "[%s] %s handed to the main loop",
            item.name,
            ", ".join(response.kind for response in responses),
        )
        self._queue(lambda: self._run_handed_off(item, responses))

    def _run_handed_off(self, item: ChecklistItem, responses: list[Action]) -> None:
        """Run on the main loop the responses that a safety item handed off.
        They are the end of an automatic item, so they do not run while the
        checklist is stopped, and a stop ends them before the next response.
        The test reads ``_running``: the main loop clears ``must_stop``
        before it tests ``_running``, so ``must_stop`` can be clear while the
        checklist is stopped."""
        if not self._running:
            self.log.info(
                "[%s] handed-off responses skipped: the checklist is stopped",
                item.name,
            )
            return
        try:
            self.engine.run_responses(item, responses, stoppable=True)
        except CheckAbortedError:
            self.log.info("[%s] handed-off responses stopped", item.name)

    def _queue(self, job: Callable[[], None]) -> None:
        """Put a job on the queue of the main loop, and wake it."""
        self._jobs.put(job)
        self._main_loop.wake()

    def _run_jobs(self):
        """Run the jobs on the queue, one at a time, until it is empty."""
        while True:
            try:
                job = self._jobs.get_nowait()
            except queue.Empty:
                return
            with self._cycle_lock:
                job()

    def _heartbeat_file(self) -> str:
        """The path that the names of the heartbeat files of the loops
        start with."""
        configured = self["heartbeat_file"]
        if configured:
            return os.path.expanduser(str(configured))
        state_dir = os.path.dirname(os.path.expanduser(str(self["state_db"])))
        return os.path.join(state_dir, "supervisor_heartbeat")

    # ------------------------------------------------------------------
    # wiring
    # ------------------------------------------------------------------

    def _setup_logger(self):
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(SYSTEM_CONFIG_DIRECTORY, "supervisor.log"),
            maxBytes=50 * 1024 * 1024,
            backupCount=10,
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s %(threadName)s] %(message)s")
        )
        handler.setLevel(logging.DEBUG)
        self.log.addHandler(handler)

    def _setup_notifier(self):
        token = self["telegram_token"]
        if token is None:
            self.log.info(
                "no telegram_token configured; notifications go to the log only"
            )
            self.notifier = NullNotifier(self.log)
            return
        from chimera_supervisor.telegrambot import TelegramNotifier

        def _ids(key):
            raw = self[key]
            if not raw:
                return []
            parts = raw if isinstance(raw, list | tuple) else str(raw).split(",")
            return [int(str(part).strip()) for part in parts if str(part).strip()]

        self.notifier = TelegramNotifier(
            token=str(token),
            broadcast_ids=_ids("telegram_broadcast_ids"),
            listen_ids=_ids("telegram_listen_ids"),
            supervisor=self,
            log=self.log,
            verify_ssl=bool(self["photo_verify_ssl"]),
        )

    def _flag_names(self, role: str) -> list[str]:
        """Flag-board names for a role: bare name for a single instance,
        ``role_01``… for several (the naming the configs rely on).

        Only ``weatherstations`` pluralises.  The other roles are the role
        flags (``core.flags.ROLE_FLAGS``), which the actions and conditions
        address by their bare name, so ``dome_01``/``dome_02`` flags would
        be read and written by nothing.
        """
        locations = self._locations.get(role, [])
        if role not in _PLURAL_FLAG_ROLES:
            if len(locations) > 1:
                self.log.warning(
                    "role %r has %d locations but a single flag board entry "
                    "(%r): they share one flag",
                    role,
                    len(locations),
                    role,
                )
            return [role]
        if len(locations) <= 1:
            return [role]
        return [f"{role}_{i + 1:02d}" for i in range(len(locations))]

    def _proxies(self, role: str, timeout: float | None = None) -> list:
        """New proxies for the locations of ``role``, each with ``timeout``
        (default ``proxy_timeout``)."""
        if timeout is None:
            timeout = float(self["proxy_timeout"])
        proxies = []
        for location in self._locations.get(role, []):
            try:
                proxy = self.get_proxy(location)
                proxy.__timeout__ = timeout
                proxies.append(proxy)
            except Exception:
                # ERROR, not WARNING: a configured role that resolves to
                # nothing leaves every guard over it reading False, which
                # disables close-down items instead of firing them.
                self.log.error("could not get proxy for %s (%s)", role, location)
        return proxies

    def _verify_roles(self) -> list[str]:
        """Names of configured roles that resolved to no proxy at all."""
        missing = []
        for role in _ROLES:
            if not self._locations.get(role):
                continue  # not configured for this site: legitimately absent
            attribute = _ROLE_CONTEXT_ATTR[role]
            if not getattr(self.engine.ctx, attribute, None):
                missing.append(role)
        return missing

    def _weather_quantities(self) -> dict[int, frozenset[str]]:
        """``weather_quantities`` by the index of each station in
        ``weatherstations``.  Raises ``ConfigError`` for a station that is
        not configured or a quantity that is not known."""
        locations = self._locations.get("weatherstations", [])
        names = [location.rstrip("/").rsplit("/", 1)[-1] for location in locations]
        out = {}
        for station, quantities in (self["weather_quantities"] or {}).items():
            station = str(station)
            if station in locations:
                index = locations.index(station)
            elif names.count(station) == 1:
                index = names.index(station)
            else:
                raise ConfigError(
                    f"weather_quantities: {station!r} names no single station "
                    f"of weatherstations {locations}"
                )
            if not isinstance(quantities, list | tuple) or not set(quantities) <= set(
                weather.QUANTITIES
            ):
                raise ConfigError(
                    f"weather_quantities: {station}: expected a list of "
                    f"{', '.join(weather.QUANTITIES)}, got {quantities!r}"
                )
            if index in out:
                raise ConfigError(f"weather_quantities: {station!r} is listed twice")
            out[index] = frozenset(quantities)
        return out

    def _set_contexts(self) -> None:
        """New contexts for both engines.  The caller holds both cycle
        locks."""
        self.engine.ctx = self._build_context()
        self.safety_engine.ctx = self._safety_context(
            self.engine.ctx, self.engine.items
        )

    def _safety_context(self, ctx: Context, items: list[ChecklistItem]) -> Context:
        """The context of the safety engine: the command proxies, the flags
        and the notifier of ``ctx``, with a site and reader proxies of its
        own that wait at most ``safety_read_timeout``.  Its snapshot reads
        the domes and the weather stations, and the telescopes, schedulers
        or robobs only when a safety item or the open of the safety rules
        has a condition of that kind."""
        timeout = float(self["safety_read_timeout"])
        kinds = {
            condition.kind
            for item in items
            if item.safety
            for condition in item.conditions
        }
        if self._rules is not None:
            kinds |= {condition.kind for condition in self._rules.conditions}
        roles = ["dome", "weatherstations"]
        roles += [role for role in _SAFETY_READS_ON_DEMAND if role in kinds]
        return dataclasses.replace(
            ctx,
            site=(self._proxies("site", timeout) or [None])[0],
            readers={_ROLE_CONTEXT_ATTR[r]: self._proxies(r, timeout) for r in roles},
            read_timeout=timeout,
            snapshot=None,
        )

    def _read_site(self) -> bool:
        """Read the site's coordinates, its ``horizon`` setting and its
        clock mode, and return whether the read worked.

        From these the conditions compute the sun and the night in the
        supervisor, without a call to the site.  A site runs a simulated
        clock when its ``time_speedup`` is not 1 or its ``time_start`` is
        set; "now" then comes from the site's ut().  The control tick calls
        this until a read works, because the bus does not answer calls
        during ``__start__``.  The first failure is broadcast: until a read
        works, every time, sun and night condition is unknown.
        """
        site = (self._proxies("site", float(self["read_timeout"])) or [None])[0]
        try:
            if site is None:
                raise RoleUnavailableError("the site did not resolve")
            sun = SiteSun.from_horizon(
                latitude=float(site.latitude_in_degs()),
                longitude=float(site.longitude_in_degs()),
                elevation=float(site.altitude_in_m()),
                horizon=site["horizon"],
            )
            simulated = float(site["time_speedup"]) != 1.0 or bool(
                str(site["time_start"] or "").strip()
            )
        except Exception as e:
            message = (
                f"could not read the site's coordinates and clock: {e!r}. "
                "Every time, sun and night condition is unknown until a read "
                "works; the supervisor tries again at each control tick"
            )
            if self._site_failed:
                self.log.debug(message)
                return False
            self._site_failed = True
            self.log.error(message)
            try:
                self.notifier.broadcast(message)
            except Exception:
                self.log.exception("could not broadcast the site read failure")
            return False
        self._site_sun = sun
        self._simulated_clock = simulated
        self._site_failed = False
        self.log.info(
            "site at latitude %.4f, longitude %.4f, elevation %.0f m, night "
            "and twilight at %g and %g deg; clock: %s",
            sun.latitude,
            sun.longitude,
            sun.elevation,
            sun.night_horizon,
            sun.twilight_horizon,
            "simulated, from site.ut()" if simulated else "host",
        )
        return True

    def _build_context(self) -> Context:
        read_timeout = float(self["read_timeout"])
        # a command waits for the one before it at most as long as a
        # command proxy waits for its answer
        self._commands.timeout = float(self["proxy_timeout"])
        readers = {
            attribute: self._proxies(role, read_timeout)
            for role, attribute in _ROLE_CONTEXT_ATTR.items()
            if attribute in snapshot.ROLES
        }
        return Context(
            site=(self._proxies("site") or [None])[0],
            sun=self._site_sun,
            simulated_clock=self._simulated_clock,
            telescopes=self._proxies("telescope"),
            domes=self._proxies("dome"),
            cameras=self._proxies("camera"),
            weather_stations=self._proxies("weatherstations"),
            schedulers=self._proxies("scheduler"),
            robobs=self._proxies("robobs"),
            flags=self.store,
            notifier=self.notifier,
            commands=self._commands,
            log=self.log,
            readers=readers,
            read_timeout=read_timeout,
            max_weather_age=datetime.timedelta(minutes=float(self["max_weather_age"])),
            weather_quantities=self._weather_quantities(),
            script_output_dir=_SCRIPT_OUTPUT_DIR,
            scripts=self._scripts,
            resolve=self.get_proxy,
            run_action=self._queue_item,
        )

    # ------------------------------------------------------------------
    # operator API (CLI and Telegram bot)
    # ------------------------------------------------------------------

    def _alert(self, message: str) -> None:
        """Log an error and broadcast it to the operators."""
        self.log.error(message)
        try:
            self.notifier.broadcast(message)
        except Exception:
            self.log.exception("could not broadcast: %s", message)

    def reload_checklist(self) -> str:
        """Reload every checklist YAML from checklist_dir, all or nothing:
        when a file fails, the running checklist stays as it is."""
        return self._load_checklist(at_start=False)

    def _load_checklist(self, at_start: bool) -> str:
        """Load every checklist YAML from checklist_dir, all or nothing.

        When every file loads, the engines run the new items, and the safety
        rules run with the new safety section.  When any file fails, the
        failures are broadcast and the engines keep their items, with their
        stored status and timers.  At start the engines have no items yet:
        they take the items of the files that loaded for manual runs only,
        and neither loop runs an automatic item or the safety rules until a
        reload loads every file.
        """
        directory = os.path.expanduser(str(self["checklist_dir"]))
        # the locks of both loops from the read of the files until the
        # engines have the new items: two reloads at the same time then load
        # in turn, and the one that read the files last also sets the items
        # last
        with self._cycle_lock, self._safety_lock:
            try:
                loaded = checklist.load_directory(directory)
                errors = [str(error) for error in loaded.errors.values()]
            except ConfigError as e:
                loaded = checklist.LoadedChecklist()
                errors = [str(e)]
            if not errors:
                self.engine.load(loaded.items)
            elif at_start:
                self.engine.load_manual(loaded.items)
            if not errors or at_start:
                # the same item objects, so that activate and deactivate
                # reach both engines, and the same manual-only state
                self.safety_engine.items = self.engine.items
                self.safety_engine.manual_only = self.engine.manual_only
                if not errors:
                    # before the contexts: the safety snapshot also reads
                    # what the conditions of the rules' open need
                    self._rules = self._rules_runner(loaded.rules)
                self._set_contexts()
            manual_only = self.engine.manual_only
        if errors:
            if manual_only:
                outcome = self._MANUAL_ONLY
            else:
                outcome = "keeping the running checklist"
            verb = "load" if at_start else "reload"
            message = "\n".join(
                [f"checklist {verb} FAILED, {outcome}:"]
                + [f"- {error}" for error in errors]
            )
            self._alert(message)
            return message
        items = loaded.items
        message = (
            f"checklist loaded: {len(items)} item(s) from {directory} "
            f"({len(self.engine.manual_items())} manual, "
            f"{len(self.engine.safety_items())} safety)"
        )
        if not items:
            # an empty checklist is a running supervisor that supervises
            # nothing - never let that pass as a routine info line
            message = f"checklist is EMPTY: no items found in {directory}"
            self.log.warning(message)
            try:
                self.notifier.broadcast(message)
            except Exception:
                self.log.exception("could not broadcast empty-checklist warning")
            return message
        self.log.info(message)
        return message

    def _rules_runner(self, section: rules.Rules | None) -> safety_rules.Runner | None:
        """The runner of the safety section for ``safety_rules``, or None
        when the rules do not run.  It keeps the state of the reasons whose
        rule did not change."""
        if section is None:
            if self._rules_mode != "off":
                self.log.warning(
                    "safety_rules is %s, but no checklist file has a safety section",
                    self._rules_mode,
                )
            return None
        if self._rules_mode == "off":
            self.log.info(
                "safety rules of %s not used: safety_rules is off", section.source
            )
            return None
        self.log.info(
            "safety rules (%s) from %s: %s",
            self._rules_mode,
            section.source,
            ", ".join(reason.name for reason in section.reasons) or "no reasons",
        )
        return safety_rules.Runner(
            section,
            self._rules_mode,
            self.log,
            previous=self._rules,
            procedure=section.open and self.engine.item(section.open.procedure),
            hand_off=self._hand_off,
            # a close of the slit may take as long as a command
            beat=lambda: self._safety_loop.beat(self.safety_engine.response_bound),
            stop=self.engine.item(section.stop),
            close=section.close and self.engine.item(section.close),
            # the groups run as the responses of a safety item: on the
            # safety loop, and those that it does not run on the main loop
            run=lambda group: self.safety_engine.run_responses(group),
        )

    #: what an operator learns while a start with a failed file runs no
    #: automatic item
    _MANUAL_ONLY = "no automatic item runs until a reload loads every file"

    def run_action(self, name: str) -> bool:
        """Queue an item for an operator (Telegram ``/run``, the CLI ``run``),
        as :meth:`_queue_item` does.

        While a start with a failed file runs no automatic item, each manual
        run alerts the operators again: the alert at start is the only other
        one, and it is lost when Telegram is not reachable at that time.
        """
        if self.engine.manual_only:
            self._alert(f"running {name!r}: {self._MANUAL_ONLY}")
        return self._queue_item(name)

    def _queue_item(self, name: str) -> bool:
        """Queue an item's responses for the main loop (its conditions are
        skipped) and return at once: True when the item exists.  The main
        loop runs them after the jobs before them, and broadcasts whether
        they succeeded."""
        if self.engine.item(name) is None:
            self.log.warning("run_action: no item named %r", name)
            return False
        self.log.info("run_action(%r): queued for the main loop", name)
        self._queue(lambda: self._run_item(name, report=True))
        return True

    def _run_item(self, name: str, report: bool) -> None:
        """Run an item's responses on the main loop; with ``report``,
        broadcast whether they succeeded."""
        ok = self.engine.run_action(name)
        if not report:
            return
        try:
            self.notifier.broadcast(f"{name!r} {'finished' if ok else 'FAILED'}.")
        except Exception:
            self.log.exception("could not broadcast the result of %r", name)

    def items(self) -> list[str]:
        return [item.name for item in self.engine.items]

    def item_responses(self, name: str) -> list[str] | None:
        """The responses of an item, one line each, as the file writes
        them: each group call is followed by the responses that it copies,
        indented.  None when there is no such item."""
        item = self.engine.item(name)
        if item is None:
            return None
        return checklist.response_lines(item)

    def manual_items(self) -> list[str]:
        return self.engine.manual_items()

    def menu_items(self) -> list[str]:
        return self.engine.menu_items()

    def safety_items(self) -> list[str]:
        return self.engine.safety_items()

    def activate(self, name: str) -> bool:
        item = self.engine.item(name)
        if item is None:
            return False
        item.active = True
        return True

    def deactivate(self, name: str) -> bool:
        item = self.engine.item(name)
        if item is None:
            return False
        item.active = False
        return True

    def start_checklist(self) -> bool:
        self._running = True
        # a start ends the stop: the main loop runs its jobs before its next
        # cycle clears must_stop, and a must_stop left from the stop would
        # end the responses that the safety loop hands off after the start
        self.engine.must_stop.clear()
        self.safety_engine.must_stop.clear()
        return True

    def stop_checklist(self) -> bool:
        self._running = False
        self.engine.abort()
        self.safety_engine.abort()
        return True

    def wakeup(self) -> bool:
        """Trigger a cycle of each loop right now."""
        self._trigger.set()
        self._main_loop.wake()
        self._safety_loop.wake()
        return True

    def get_flag(self, instrument: str) -> str:
        return self.store.get_flag(instrument).value

    def set_flag(self, instrument: str, flag: str) -> None:
        self.store.set_flag(instrument, Flag.parse(flag))

    def lock_instrument(self, instrument: str, key: str) -> None:
        self.store.lock(instrument, key)

    def unlock_instrument(self, instrument: str, key: str) -> list[str] | None:
        """None when the key was not held, else the keys that still lock."""
        return self.store.unlock(instrument, key)

    def status_summary(self) -> str:
        lines = []
        if self.engine.manual_only:
            lines.append(f"Checklist: {self._MANUAL_ONLY}")
        lines.append("Instrument flags:")
        for instrument in self.store.instruments():
            flag = self.store.get_flag(instrument)
            keys = self.store.active_keys(instrument) if flag == Flag.LOCK else []
            suffix = f" (keys: {', '.join(keys)})" if keys else ""
            lines.append(f"- {instrument}: {flag}{suffix}")
        return "\n".join(lines)

    def broadcast(self, message: str) -> None:
        self.notifier.broadcast(message)

    # ------------------------------------------------------------------
    # chimera events in
    # ------------------------------------------------------------------

    def _connect_telescope_events(self):
        telescopes = self._proxies("telescope")
        if not telescopes:
            self.log.warning("no telescope to watch")
            return
        tel = telescopes[0]
        me = self.get_proxy()
        try:
            tel.tracking_stopped += me._watch_tracking_stopped
            tel.park_complete += me._watch_park_complete
            tel.unpark_complete += me._watch_unpark_complete
        except Exception as e:
            self.log.warning("could not subscribe to telescope events: %s", e)

    def _connect_scheduler_events(self):
        schedulers = self._proxies("scheduler")
        if not schedulers:
            return
        sched = schedulers[0]
        me = self.get_proxy()
        try:
            sched.program_complete += me._watch_program_complete
        except Exception as e:
            self.log.warning("could not subscribe to scheduler events: %s", e)

    def _run_hook(self, name: str):
        """Queue an event-hook item for the main loop.  Event watchers execute
        on the bus dispatch pool; running responses (which issue further bus
        requests) inline there can exhaust the pool and deadlock the bus."""
        self.log.info("hook %r: queued for the main loop", name)
        self._queue(lambda: self._hook(name))

    def _hook(self, name: str) -> None:
        """Run an event hook on the main loop, unless the checklist is
        stopped or the item is inactive: a hook runs by itself, like an
        automatic item.  The test runs when the main loop takes the job, so
        a stop that comes while the hook waits on the queue also skips it."""
        item = self.engine.item(name)
        if not self._running:
            self.log.warning("hook %r skipped: the checklist is stopped", name)
        elif item is not None and not item.active:
            self.log.warning("hook %r skipped: the item is inactive", name)
        else:
            self._run_item(name, report=False)

    def _watch_tracking_stopped(self, status):
        # status OK is deliberately NOT broadcast: the scheduler stops
        # tracking at the end of every program, so it fires many times a
        # night and was pure noise on telegram.
        if status == TelescopeStatus.OK:
            return

        # Anything else IS abnormal and must reach the operator on its own,
        # not only through an optional checklist hook: routing it solely to
        # ON_OBJECT_TOO_LOW meant that on a site which never defined that
        # item (every lna40 checklist) an abnormal stop surfaced nowhere but
        # chimera.log.
        self.log.warning("telescope tracking stopped abnormally: %s", status)
        try:
            self.notifier.broadcast(f"Telescope tracking stopped: {status}")
        except Exception:
            self.log.exception("could not broadcast abnormal tracking stop")
        if status == TelescopeStatus.OBJECT_TOO_LOW and self.engine.item(
            ON_OBJECT_TOO_LOW
        ):
            # site policy hook: define an item with this name to react
            self._run_hook(ON_OBJECT_TOO_LOW)

    def _watch_park_complete(self):
        self.notifier.broadcast("Telescope parked.")

    def _watch_unpark_complete(self):
        self.notifier.broadcast("Telescope unparked.")

    def _watch_program_complete(self, program, status, message=None):
        if status == SchedulerStatus.ERROR:
            text = "Scheduler in ERROR" + (f": {message}" if message else "")
            self.notifier.broadcast(text)
            if self.engine.item(ON_SCHEDULER_ERROR):
                self._run_hook(ON_SCHEDULER_ERROR)
        elif status == SchedulerStatus.ABORTED and message:
            self.notifier.broadcast(str(message))

    # ------------------------------------------------------------------
    # chimera events out
    # ------------------------------------------------------------------

    @event
    def check_begin(self, item, condition):
        pass

    @event
    def check_complete(self, item, condition, passed, message):
        pass

    @event
    def item_status_changed(self, item, status):
        pass

    @event
    def item_response_begin(self, item, response):
        pass

    @event
    def item_response_complete(self, item, response, ok):
        pass
