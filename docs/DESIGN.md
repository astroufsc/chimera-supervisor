# chimera-supervisor 2.0 — refactor design

Date: 2026-07-06. Target: chimera 0.2 (Python ≥ 3.13, snake_case API, pynng bus).

## Goals

1. Human-readable configuration (no numeric `mode` codes), validated against the
   T80-South production configs in use today.
2. Separation of concerns: controller / checklist engine / condition & action
   catalog / persistence / Telegram bot each in their own module.
3. Configuration lives in YAML files, not in a database. Only *runtime state*
   is persisted.
4. Tests for everything that can be tested without hardware.
5. A deliberate decision on SQLAlchemy, and a reorganized robobs DB schema.

## Package layout (template-conformant, src/ layout)

```
src/chimera_supervisor/
├── controllers/
│   └── supervisor.py      # Supervisor(ChimeraObject): lifecycle, events, public API only
├── core/
│   ├── conditions.py      # condition catalog (one class per condition, registry)
│   ├── actions.py         # action catalog (one class per action, registry)
│   ├── engine.py          # checklist engine: evaluate conditions, fire actions
│   ├── loop.py            # Loop: the thread of the safety loop and of the main loop
│   ├── checklist.py       # ChecklistItem dataclass + load/validate from YAML
│   ├── legacy.py          # legacy (mode-number) format reader + converter
│   ├── flags.py           # InstrumentOperationFlag & friends (stdlib enums)
│   └── exceptions.py
├── persistence/
│   └── state.py           # StateStore: stdlib sqlite3 (flags, lock keys, item state)
├── notification.py        # Notifier protocol + NullNotifier (tests, headless)
├── telegrambot.py         # TelegramNotifier: python-telegram-bot v21+, isolated
└── cli/
    └── supervisor.py      # chimera-supervisor: validate / migrate / control
```

## Configuration

### Where it lives

The old system loaded YAML **into a SQLite DB** with `chimera-supervisor --new/--update`;
the engine then read the DB. Editing a config required a reload dance and the DB
mixed definitions with runtime state (`lastUpdate`, `status`, reference times).

New system: the Supervisor `__config__` gets `checklist_dir` (default
`~/.chimera/supervisor`). At `__start__` (and on `reload`, also exposed via
Telegram `/reload` and the CLI), every `*.yaml` in that directory is parsed and
validated. The files are the single source of truth; nothing about definitions
is ever written anywhere else. A load is all or nothing. When any file fails
(a parse error, a key written twice in one mapping, or an item name that is
repeated in one file or across files),
the supervisor broadcasts which files failed and why, and:

- on reload, the whole running checklist keeps running unchanged;
- at start, the engine takes the items of the files that loaded for manual
  runs only (`Engine.load_manual`), and runs no automatic item until a reload
  loads every file. Manual commands and the event hooks keep working. Each
  manual run (Telegram `/run`, the CLI `run`) broadcasts the alert again, and
  `status_summary()` (`/info`, the CLI `status`) shows the state. A hook
  run sends no alert, because a hook can fire many times a night.

Only a load where every file loads replaces the items (`Engine.load`), and
only that load drops the stored state (`item_state`, `condition_state`) of
items that are gone. A failed load keeps the stored status and `for:` timers
of every item. A load holds the locks of both loops from the read of the
files until the engines have the new items, so two reloads at the same time
load in turn and the files read last are the ones that run. Every parse error, a plain
`ValueError` from a value parser or from YAML included, becomes a
`ConfigError` with the file name. The Telegram bot starts last in
`__start__`, so it never answers for a supervisor whose start failed.

### New format

Top-level mapping `checklist:` of item-name → item (matches the `example.yaml`
brainstorm; names must be unique across all loaded files):

```yaml
checklist:
  open_dome_at_sunset:
    description: Open dome at sunset and start fans
    active: true                # default true
    run: on_change              # on_change (default) | always   [was: eager]
    on_error: continue          # continue (default) | abort     [was: eager_response]
    conditions:                 # ALL must hold (AND); OR = write a second item
      - condition: time
        after: sunset           # sunset|sunrise, *_twilight_begin|*_twilight_end, "HH:MM UT"|"HH:MM local"
        offset: -2h             # "30m", "-2h", "1h30m", or plain hours (float)
      - condition: dome
        slit: closed            # slit/flap: open|closed
      - condition: flag
        instrument: site
        is: ready               # role flags: is|is_not: ready|lock (a key held)
      - condition: flag
        instrument: dome
        is_not: lock
      - condition: scheduler
        state: [off, idle]      # the live state, read in the snapshot
    responses:
      - action: telescope
        do: unpark              # park|unpark|open_cover|close_cover|stop_tracking|slew
      - action: dome
        do: open_slit           # open_slit|close_slit|open_flap|close_flap|track|stand|slew
      - action: dome
        do: slew
        azimuth: oppose_sun     # degrees or oppose_sun
      - action: fan
        do: switch_on           # switch_on|switch_off
        fan: /CSKFan/DomeFanEast
        speed: 600              # optional
      - action: lamp
        do: switch_off
        lamp: /SchneiderOTBLamp/building
      - action: send_photo
        url: http://camera.example/image.jpg
```

Full condition catalog (legacy `type`/`mode` → new form):

| legacy | new |
|---|---|
| `CheckTime mode=±1/0, deltaTime` | `condition: time, after/before: sunset, offset:` |
| `CheckTime mode=±2` | `after/before: sunset_twilight_begin` |
| `CheckTime mode=±3` | `after/before: sunset_twilight_end` |
| `CheckTime mode=±4` | `after/before: sunrise` |
| `CheckTime mode=±5` | `after/before: sunrise_twilight_begin` |
| `CheckTime mode=±6` | `after/before: sunrise_twilight_end` |
| `CheckTime mode>6, time` | `after/before: "HH:MM UT"` |
| `CheckDome 0/1/2/3` | `condition: dome, slit: open/closed, flap: open/closed` |
| `CheckTelescope ±1..±4` | `condition: telescope, state: [not_]parked/cover_open/cover_closed/[not_]slewing/[not_]tracking` |
| `CheckTelescope ±5` | `state: m1_warmer_than_front_ring / m1_cooler_than_front_ring` |
| `CheckWeatherStation mode 0/1, index` | `condition: weather_station, station: N, state: ok/stale` |
| `CheckHumidity 0 / 1` | `condition: humidity, above: X` / `below: X, for: 1h` |
| `CheckTemperature 0 / 1` | `condition: temperature, station: 0, below: X` / `above: X, for: 1h` |
| `CheckWindSpeed 0 / 1` | `condition: wind_speed, above: X` / `below: X, for: 1h` |
| `CheckTransparency 0 / 1` | `condition: transparency, below: X` / `above: X, for: 1h` |
| `CheckDew 0 / 1 (tempdiff)` | `condition: dew_gap, below: X` / `above: X, for: 1h` (gap = T − T_dew) |
| `CheckDewPoint` | `condition: dew_point, below/above: X` |
| `CheckInstrumentFlag 0/1/2/3` | `condition: flag, is:/is_not:/locked_with_key:/not_locked_with_key:` |
| `AskListener question waittime` | `condition: ask_operator, question:, timeout: 120s` |

Action catalog:

| legacy | new |
|---|---|
| `DomeAction 0/1/2/3` | `action: dome, do: open_slit/close_slit/open_flap/close_flap` |
| `DomeAction 4 parameter` | `action: dome, do: slew, azimuth: 90 / oppose_sun` |
| `DomeAction 9/10` | `action: dome, do: track/stand` |
| `DomeAction 5/6 "fan[,speed]"`, `TelescopeAction 8/9` | `action: fan, do: switch_on/switch_off, fan:, speed:` |
| `DomeAction 7/8 parameter` | `action: lamp, do: switch_on/switch_off, lamp:` |
| `TelescopeAction 0/1/2/3/7` | `action: telescope, do: unpark/park/open_cover/close_cover/stop_tracking` |
| `TelescopeAction 5/6` | `action: telescope, do: slew, alt:/az:` or `ra:/dec:` |
| `SetInstrumentFlag flag=1,3…` | `action: set_flag, instrument:, flag: ready/close/…` (names, not ints; refused on the role flags) |
| `LockInstrument`/`UnlockInstrument` | `action: lock/unlock, instrument:, key:` |
| `SendTelegram message` | `action: notify, message:` |
| `SendPhoto path` | `action: send_photo, url:, message:` |
| `ExecuteScript filename` | `action: run_script, path:` |
| `ConfigureScheduler filename` | `action: configure_scheduler, file:` |
| `StartScheduler`/`StopScheduler` | `action: scheduler, do: start/stop` |
| `StartRobObs`/`StopRobObs` | `action: robobs, do: start/stop/wake` |
| `StopAll` | `action: robobs, do: stop`, `action: scheduler, do: stop`, `action: telescope, do: stop_tracking` and `action: camera, do: abort_exposure`, one response each |
| `Question` | `action: ask_operator, question:, timeout:` |

Two actions have no legacy form: `action: camera, do: abort_exposure`, and
`action: procedure, item:`, which calls a response group (see "Engine
semantics").

Durations accept `"90s"`, `"30m"`, `"2h"`, `"1h30m"`, or bare numbers
(hours for `offset:`/`for:`, seconds for `timeout:` — matching legacy units).

A `time` reference is an event of the night under way, which runs from one
local mean noon to the next, and a clock time names its zone (see "The
night" below). Before local noon every reference is last night's, so
`after: sunset` holds until local noon. An item for the evening only
carries its own bound in the same night, such as `before: sunrise`.

### Legacy format & migration

`core/legacy.py` reads the old `checklist:`-list format (types + modes) and
converts each item into the new model — this is also how we prove equivalence.
`chimera-supervisor migrate <in> [-o out]` rewrites old files to the new format.
The test suite converts **all** T80-South production files and asserts each
legacy check/response maps to the intended condition/action with identical
parameters. The engine itself only knows the new model; legacy support is a
pure front-end conversion.

### Controller `__config__` (renamed keys)

```
site, telescope, camera, dome, scheduler, robobs, weatherstations   (locations; comma-list ok)
fans:                    (was implicit in DomeAction parameters; optional list for discovery)
checklist_dir:           NEW  directory of checklist YAMLs
state_db:                NEW  path of runtime-state sqlite (default ~/.chimera/supervisor_state.db)
heartbeat_file:          NEW  each loop rewrites <heartbeat_file>.safety or .main after each
                              cycle (default: supervisor_heartbeat next to state_db;
                              docs/configuration.rst "Heartbeat")
telegram_token:          was telegram-token
telegram_broadcast_ids:  was telegram-broascast-ids (typo fixed)
telegram_listen_ids:     was telegram-listen-ids
photo_verify_ssl:        NEW  verify TLS on send_photo fetches (default True;
                              False trusts self-signed external feeds too —
                              private-network hosts are trusted regardless)
freq:                    unchanged (Hz)
max_weather_age:         was max_mins (minutes)
weather_quantities:      NEW  station name or location -> the quantities taken from it
proxy_timeout:           NEW  bound on each call through the command proxies and on the wait
                              for the command lock (s, default 300)
read_timeout:            NEW  bound on the reads of the snapshot (s, default 10)
safety_period:           NEW  time between two cycles of the safety loop (s, default 10)
safety_read_timeout:     NEW  bound on the reads of the safety snapshot (s, default 5)
response_deadline:       NEW  longest wait of the main loop for one response (s, default 900)
safety_rules:            NEW  the rules of the safety section: off (default) | shadow | act
                              (the open procedure is the safety section's `open:` key)
```

## Repository split

The robotic-observation subsystem (RobObs controller, its scheduler DB and
planning algorithms, the `chimera-robobs` CLI) is **not part of this package
anymore**: it lives in its own repository, `chimera-robobs` (package
`chimera_robobs`), ported to Python 3 / chimera 0.2 there. The two do not
import each other. The supervisor still *supervises* a robobs controller —
the `robobs` config role points at its chimera location and the
`action: robobs` response drives it purely over proxy calls
(`start/stop/wake`), exactly as it drives the scheduler.

## SQLAlchemy trade-off

**Supervisor: drop SQLAlchemy entirely — use stdlib `sqlite3`.**

- With definitions moved to YAML, what remains is tiny runtime state:
  instrument flags, lock keys, per-item last status/timestamps, per-condition
  reference times ("below X *for 2h*"). Three small tables, key-value access
  patterns, no joins, no polymorphism. An ORM buys nothing here.
- The old code needed a full rewrite anyway: it used the pre-1.0 API
  (`relation`, import-time global engines, `metaData.bind`). There is no
  "keep sqlalchemy to save work" option.
- Import-time `create_engine`/`create_all` globals were a root cause of the
  old entanglement and untestability. `StateStore(path)` is injected,
  WAL-mode, thread-safe, trivially testable with `:memory:`/tmp paths.
- One fewer version constraint: chimera core pins `sqlalchemy==1.4`; not
  depending on it at all means supervisor core can't conflict.

- With robobs extracted to its own repository, chimera-supervisor has **no
  SQLAlchemy dependency at all** (the `configure_scheduler` action uses
  chimera's own scheduler model, which chimera itself provides).

**RobObs scheduling DB (now in the chimera-robobs repo): keep SQLAlchemy
(1.4, same pin as chimera core).**

- Genuinely relational: projects/targets/blocks/programs + a polymorphic
  action hierarchy that must round-trip into chimera's own scheduler model
  (which is itself SQLAlchemy). Hand-rolling that in sqlite3 would be more
  code and more bugs than the ORM.
- Reorganized schema (fixes the chimera-sched copy/paste): FKs point at real
  primary keys (no more `program.name → targets.name`), snake_case columns,
  no unused tables/columns, engine/session injected (no import-time side
  effects), `echo`/path configurable.

## Persistence schema (supervisor state, sqlite3)

```
instrument_flags(instrument TEXT PK, flag TEXT, last_update TEXT, last_change TEXT)
lock_keys(instrument TEXT, key TEXT, active INTEGER, updated TEXT, PRIMARY KEY(instrument, key))
item_state(name TEXT PK, last_status INTEGER, last_update TEXT, last_change TEXT)
condition_state(item TEXT, index INTEGER, since TEXT, PRIMARY KEY(item, index))
```

Flags stored as names (`"ready"`), not enum ints — survives enum reordering.

## Engine semantics

- Each cycle evaluates the safety items (`safety: true`) first, and then
  the other items, whatever file they are in. Each group keeps the order
  of the files: the files sorted by name, and the items in file order. So
  a procedure that takes long never delays a safety item of the same
  cycle. The commands (`/list`, `chimera-supervisor items`) still list the
  items in file order. The controller runs the two groups on two loops
  (see "The safety loop" below).
- A condition gives pass, fail or unknown. A condition that raises gives
  unknown, with the exception in its message. Missing weather data makes a
  weather condition unknown (see `docs/configuration.rst`).
- Conditions are evaluated in order. The first failure stops the item, and
  the item fails (short-circuit AND). An unknown condition does not stop the
  item: if no later condition fails, the item is unknown. If every condition
  passes, the item passes. The checklist has no OR and no negation of
  conditions, so AND is the only combination.
- A normal item whose result is unknown keeps its stored status. It does not
  fire, and the stored status is not rewritten, so an error neither fires the
  item nor arms it again.
- An item with `safety: true` counts an unknown result as a pass, so it
  fires, and it stores the pass.
- Responses fire when the item passes AND (item is `run: always` or the
  stored status is false, so the status flipped false→true).
- First sight: with no stored status (a new or renamed item, or a new state
  database), a `run: on_change` item records its status without firing,
  except a safety item, which fires the first time that its conditions hold.
  `run: always` items fire whenever they pass.
- An unknown result is logged with its reason when it starts and when its
  reason changes, and once when the item's result is known again.
- `on_error: continue` runs remaining responses even if one fails ("close
  everything you can"); `abort` stops at the first failure ("don't take flats
  if the dome didn't open").
- An action on a role with several instruments (the domes, telescopes,
  cameras, schedulers, robobs) tries each one, also after one fails, and
  then raises one `ActionError` that names each failure as
  `<role> <n>: <error>`, counted from 1 (`_each` in `core/actions.py`). So
  a dome that does not answer does not keep the stop from the other domes,
  and the item is not done and retries. `telescope: stop_tracking` reads
  `is_tracking()` first and skips a telescope that does not track or that
  raises `NotImplementedError`, also as the text of a remote exception.
  `scheduler: stop` reads the state after the stop and fails unless it is
  `OFF`, `STOP`, `STOPPING` or `SHUTDOWN`: the core scheduler goes from
  `STOP` through `STOPPING` to `OFF` on its own thread, so these count as
  stopped. `camera: abort_exposure` calls `abort_exposure()`, which the
  core camera answers with False at once when no exposure runs.
- Response groups: an item without `conditions:` is a group, and
  `action: procedure, item: <group>` calls it. `checklist.call_groups`
  runs after every load (`load_file`, `load_directory`, `validate`) and
  replaces each call in `ChecklistItem.responses` with the group's
  responses, so the engine, the safety loop and its hand-off never see a
  call. `ChecklistItem.written` keeps the responses as the file writes
  them, with each call holding a copy of the group's responses, for
  `to_config` and for `checklist.response_lines`, which `items <item>` and
  `validate` print. The copies run with the caller's `on_error:` and
  backoff. A call of a missing item, of an item with conditions, or of an
  item that calls a group is a load error, so a group never nests and the
  copy is one level deep. `ProcedureAction.execute` raises, because a
  call that reaches the engine is a bug of the loader.
- An item is done only after its responses succeed. When a response fails
  (it raises or reports a failure), the stored status is not written, so the
  item fires again in a later cycle while its conditions hold. With
  `on_error: continue` the later responses still run, and the item still
  counts as failed.
- Retries back off: after the first, second, third and each later failure
  the item waits 1, 2, 4 and 8 cycles in which it would fire, and at most
  10 minutes. The backoff is kept in memory for each item, so a restart
  starts it again. A success clears it, and so do conditions that stop
  holding.
- The first failure of a streak is broadcast, and so is the success that
  ends it. The retries between them are only logged. Actions that broadcast
  their own errors still do so on each try.
- `ask_operator` is a *condition* (blocks up to `timeout`, defaults to "No").
- A `for:` streak counts only ticks with fresh data. A tick without fresh
  data clears it, and so does every checklist load: at start and at
  `/reload`. The start times stay in `condition_state`, but they do not
  survive a restart, so after a restart a `for: 10m` needs 10 fresh minutes
  again.
- Instrument locking: an instrument may hold several named keys; every key
  must be released before the flag leaves `lock`. Same behavior as before,
  now in `StateStore` with tests. Releasing one key while others remain is
  not an error: `unlock` returns the keys that still hold the lock, so
  `chimera-supervisor unlock` exits 0 and `/unlock` names them.
- Flags keep only what a person or an item decided: the lock keys and the
  free-form flags that items set (`set_flag`). The role flags (`site`,
  `telescope`, `camera`, `dome`, `scheduler`, `robobs`, `ROLE_FLAGS` in
  `core/flags.py`) hold only lock keys: `StateStore.get_flag` gives `lock`
  while a key is held and `ready` otherwise, whatever value is stored, so a
  new state database needs no flag set by hand. Nothing writes the state of
  an instrument into a flag: the event watchers only broadcast and run the
  event hooks, the actions write no flag, and there is no reset at boot.
  The conditions on the live state (`dome`, `telescope`, `scheduler`,
  `robobs`) replace the state tests. The loader refuses `set_flag` on a
  role flag, `is:`/`is_not:` on `telescope`, `scheduler` and `robobs`, and
  any value but `ready` and `lock` on `site`, `dome` and `camera`, and its
  error names the condition to use.
- Each flag method (`set_flag`, `lock`, `unlock`) does its reads and writes
  under the store's lock and in one sqlite transaction. The engine, the
  operator commands and the controller's bus methods write flags from
  different threads, and a write that decides from a read must not let
  another writer run in between.

### The safety loop

The controller runs two engines over the same items and the same state
store, each on a thread of its own (`core/loop.py`), so that a procedure
that takes long never delays a safety item.

- The safety loop runs `Supervisor.safety_engine` (`Engine(safety=True)`)
  every `safety_period` seconds (default 10). It evaluates only the safety
  items. The main loop runs `Supervisor.engine` (`Engine(safety=False)`)
  on each `control()` tick and on `wakeup`. It evaluates the other items.
- The safety engine has a context of its own: the command proxies, the
  flags and the notifier of the main context, and a site and reader
  proxies of its own with `safety_read_timeout` (default 5 s). Its
  snapshot reads the time, the domes and the weather stations, and the
  telescopes, schedulers or robobs only when a safety item has a
  `telescope`, `scheduler` or `robobs` condition. The flag conditions read
  the state store, not the bus.
- The safety loop runs only the `dome`, `telescope`, `lock`, `notify`,
  `robobs: stop`, `scheduler: stop` and `camera: abort_exposure`
  responses of a safety item, those that a group call copies included
  (`SAFETY_RESPONSES` in `core/engine.py`, by kind and `do:` value). The
  engine hands the other responses, such as `robobs: start`,
  `scheduler: start`, `fan`, `send_photo` and `run_script`, to
  `Supervisor._hand_off` after them,
  which puts them on the queue of the main loop. With
  `on_error: abort`, a failed response stops the list and nothing is
  handed off. Whether the item is done depends only on the responses of
  the safety loop.
- The main loop is the one worker of the procedures. Its queue holds, in
  order, the responses that the safety loop hands off, the items run by
  name (`/run`, `chimera-supervisor run`, `Supervisor.run_action`) and the
  event hooks. On each turn it runs every job on the queue, one at a time,
  and then its cycle. `run_action` only queues the item and returns at
  once, True when the item exists. The main loop broadcasts
  `'<item>' finished.` or `'<item>' FAILED.` when the responses end. No
  job is refused because the loop is busy; it waits on the queue.
- The main engine runs each response on a thread of its own and waits for
  it at most `response_deadline` seconds (default 900), or the `timeout`
  of the response and one minute when that is longer (`run_script`,
  `ask_operator`). A response that passes its deadline fails, and the
  failure is logged and broadcast, so the item retries with its backoff
  and the loop goes on with the next response. Python cannot stop the
  thread: it runs on in the background, and its end is only logged. Until
  it ends, the same response fails at once, so a hung response never runs
  twice. The safety engine runs its responses on the safety loop itself,
  with no deadline.
- One lock, `CommandLock` in `core/commands.py`, lets one dome or
  telescope command run at a time, from either loop or a response thread
  of the main loop. The `dome` and `telescope` actions hold it while they
  command the instruments. The
  controller makes one lock and puts it on every context as
  `ctx.commands`, so both engines share it, also after a reload. A
  command waits for the command that runs at most `proxy_timeout`
  seconds, the timeout of that command's proxy. A close, a park or a stop
  (`close_slit`, `close_flap`, `close_cover`, `park`, `stop_tracking`)
  goes before every other waiting command, and when the command that runs
  has not ended after that wait, it runs anyway, with a warning in the
  log. Any other command that waits that long fails, and its item retries
  after its backoff.
- Each engine keeps the retries and the unknown results of its own items,
  so each item has one backoff, on one thread. The backoff counts the
  cycles of the item's loop, so a safety item tries again after 1, 2, 4
  and 8 safety cycles.
- The two loops write the state store from two threads. Each flag method
  runs as one transaction, so the safety loop can lock a key while the
  main loop releases another key of the same instrument.
- A close of the dome slit sends its command and broadcasts
  "Closing dome slit..." only when the slit does not read closed (or the
  read fails). A chimera dome returns from `close_slit` when the slit is
  closed, so a close that takes longer than `safety_period` holds its
  safety cycle, and the next cycle reads the slit closed. A close that
  comes after another close in the same cycle, for example a `run: always`
  close while a key is held after the item that locked the key, reads the
  slit closed, and sends and broadcasts nothing.
- A reload waits for the cycle of each loop to end, and then gives both
  engines the new items and new contexts. After a start with a failed
  file, both engines take the items for manual runs only, so neither loop
  runs an item until a reload loads every file.
- Each loop logs when it starts and when it stops. An exception that
  escapes a cycle is logged, the first one of a series is broadcast, and
  the loop starts again after 10 s. `stop_checklist` pauses both loops.
  `stop_checklist` sets `_running` to False before it sets `must_stop`.
  After a loop takes its lock, it clears the `must_stop` of its engine and
  then tests `_running` again, and `run_cycle()` does not clear
  `must_stop`. A stop that comes while a loop waits for the lock thus runs
  no cycle, a stop that comes after the test ends the cycle, and an abort
  while the checklist runs ends one cycle only. A stop also ends the
  automatic item that runs: the engine reads `must_stop` before each
  response and before the hand-off, also after an `ask_operator` answer,
  and the main loop reads it before each response that a safety item
  handed off. Handed-off responses that the main loop takes while the
  checklist is stopped do not run. The item is not recorded as done, so
  after a start it runs again from its first response if its conditions
  still hold. `start_checklist` clears `must_stop`. A run by name
  (`/run`) does not read it, so it still works while the checklist is
  stopped. An event hook on the queue is skipped, and the skip is logged,
  when the checklist is stopped or the item is inactive at the time the
  main loop takes it.
- After each cycle that ends without an exception, a loop rewrites its
  heartbeat file, `<heartbeat_file>.safety` or `<heartbeat_file>.main`
  (`Loop.beat`), so that a check outside chimera finds a loop that died
  or hangs. Before each response, the engine calls `response_started`,
  and the loop writes into its line the seconds that the response may
  take: its deadline on the main loop, and `proxy_timeout` on the safety
  loop (`Engine.response_bound`), whose commands run on the loop itself.
  So the check allows for a long response, a close of the dome that takes
  longer than three safety periods included, and still sees one that runs
  past that time.

### The safety rules

`core/rules.py` reads the `safety:` section of the checklist (one file
may have it), and `core/safety_rules.py` runs its rules on the safety
loop, after the safety items of each cycle. The controller key
`safety_rules` switches them: `off` (default), `shadow` or `act`. The
rules take the section of a load where every file loads. After a start
with a failed file they do not run, as the automatic items do not, until a
reload loads every file.

- `Tracker` keeps, for each reason, whether it holds and since when its
  value has been past the reopen limit. A reason starts holding when the
  value goes past the close limit, and it ends after the value has stayed
  past the reopen limit for `reopen_after`. A value between the two
  limits starts that time again.
- The values come from the safety snapshot: the weather reasons take the
  unsafe extreme of the fresh stations through `weather.fresh_values`, as
  the weather conditions do, and `sun` takes `ctx.sun.altitude()` at the
  snapshot time, as the `sun` condition does. An unknown value makes the
  reason hold (fail closed), and its text says so.
- The operator holds are the lock keys `operator` and `manual` of the
  dome, read from the flags each cycle. A flag store that cannot be read
  makes both hold.
- `Tracker.decide()` chooses `close` (a reason that closes, or
  `operator`), else `keep` (`manual`), else `stop` (a reason with
  `action: stop`), else `open-allowed`. A reason that closes the dome
  still closes it under `manual`, as the weather items of the sites do.
- `Runner` logs the choice in shadow mode: one line each time that the
  action, the reasons that hold or the dome's slit change, and each time
  that a safety item ran (`Engine.ran`), so that the log compares the
  rules with the items. `Runner.decision` keeps the choice of the last
  cycle. An error in the rules is logged once, until a cycle works again,
  and is never raised, so it does not stop the safety loop or its items.
- The section names two response groups: `stop:` (required), which
  stops the observing, and `close:` (optional), the steps around the
  close of the slit. The loader checks that each one is a group of the
  same directory (`checklist.check_section`).
- In act mode `Runner` also acts on the safety loop. It broadcasts each
  change of the action. On the change to `stop` or `close` it runs the
  `stop:` group once (`Runner._stop`), and on the change to `close` also
  the `close:` group once (`Runner._close`). It runs them through
  `safety_engine.run_responses`, so the group responses that the safety
  loop runs for a safety item run there, and the others go to the main
  loop as a safety item's hand-off does. A group response that fails is
  broadcast, and the group runs again only at the next change of the
  action. While the action is `close`, it runs `dome: close_slit` in each
  cycle until the slit of every dome reads closed in the safety snapshot
  (`Runner._close_slit`). The action holds the
  command lock with the priority of a close, reads the slit through the
  command proxy, sends nothing to a slit that reads closed (for example
  one that a safety item closed earlier in the cycle), and sends the close
  when that read fails. The rules give it a context without a notifier,
  because they announce the close themselves. A close that raises starts
  a failure streak with the backoff of the items (`RETRY_CYCLES`,
  `RETRY_MAX_WAIT`): the first failure is broadcast, the later ones are
  logged, and the try that works after them is broadcast. `keep` does
  nothing. Before the stop and before the close the runner calls `beat`,
  which writes `proxy_timeout` into the safety heartbeat, as the safety
  engine does before a response.
- The open (`Runner._open`), in shadow and act mode, when the section has
  an `open:` key: when the action is `open-allowed`, the sun at the
  snapshot time and every 10 minutes after it up to `before_dawn` is
  below `sun_below`, and the `open:` conditions pass on the safety
  context, the rules give the responses of the `procedure` item to
  `Supervisor._hand_off`, which queues them on the main loop as it queues
  the responses that a safety item hands off. In shadow mode they log it
  instead. They do it once, and again only after a cycle in which the
  action or the sun did not allow it, so an unlock reopens the dome only
  with enough night left and with the site's conditions met (for example
  robobs that does not run yet). A condition that fails after the open
  does not arm it again, so robobs that stops in the night is not started
  again. The safety snapshot reads the telescopes, schedulers or robobs
  when an `open:` condition reads them (`Runner.conditions`). The dome's
  state is not a requirement: after a `stop` reason ends, the procedure
  runs again on an open dome, to start the observing again. If the main
  loop runs the procedure after a reason has started, the close of the
  next safety cycle closes the dome again.
- The state is in memory only. A restart starts each reason as holding,
  so after a restart a reason ends only after `reopen_after` of good data.
  In act mode a restart with the dome open closes it.
  A reload keeps the state of the reasons whose rule did not change.

### The snapshot

Each cycle starts with one read of the instruments, `core/snapshot.py`.
The engine puts it on the context as `ctx.snapshot`, a `Snapshot`, and the
conditions can compare its values instead of calling the instruments.
The `dome` and `telescope` conditions read only the snapshot and make no
calls. When the value they need is unknown, or there is no snapshot, they
are unknown, with the reason in their message. The actions still send
their commands through the command proxies. A command does not change the
snapshot of its cycle: the items after it in the same cycle see the values
from the start of the cycle, and the next cycle sees the result. If an
earlier item closed the dome, a later close reads the slit before its
command, finds it closed, and sends and broadcasts nothing. Each loop
takes a snapshot of its own (see "The safety loop").

- The controller makes two proxies for each instrument: the command
  proxies (`ctx.domes`, …) with `proxy_timeout`, and the reader proxies
  (`ctx.readers`) with `read_timeout`. A chimera proxy has one timeout, so
  the two sets are separate objects. The snapshot reads only through the
  reader proxies.
- The snapshot of the main loop reads the domes, telescopes, weather
  stations, schedulers and robobs. Each instrument is read on its own
  thread, so they are read in parallel, and the values of one instrument
  are read one after the other. The snapshot waits at most `read_timeout`
  for all of them. An instrument whose read from an earlier snapshot has
  not ended is not asked again, and all its values are unknown.
- Each value is a `Reading(value, error, read_at)`. When the read raised or
  did not answer in time, `error` says why and the value is unknown
  (`reading.unknown`). A value of NaN is unknown too. `read_at` is
  on the clock of the snapshot. The time of the snapshot (`Snapshot.time`)
  is the cycle time, `ctx.utcnow()`, which the `time`, `sun` and `night`
  conditions use (see "The night").
- A role that is not configured, or whose proxies did not resolve, has no
  readings: `Snapshot.require(role)` raises `RoleUnavailableError`, as
  `ctx.require(role)` does.
- `READS` in `core/snapshot.py` lists the keys of each role, with the
  function that reads each one. To read a new value, add a line there.
- The `scheduler` and `robobs` conditions compare the snapshot's
  scheduler `state` (a value of the core scheduler's `State` enum) and the
  robobs `running` (its `is_running()`). They make no call, and an unknown
  reading makes them unknown.
- Each cycle logs, at debug level, how long the snapshot took. A failed
  read is logged as a warning when its error starts or changes, and once
  when it reads again.

### The night

`core/sun.py` holds the one model of the night that the `time`, `sun` and
`night` conditions share. They compute the sun in the supervisor and make
no call to the site.

- At the first control tick the controller reads the site's latitude,
  longitude, altitude, `horizon`, `time_speedup` and `time_start`
  (`Supervisor._read_site`), through a proxy with `read_timeout`, and
  makes a `SiteSun`. It tries again at each tick until a read works, and
  broadcasts the first failure. Both contexts get the same `SiteSun`
  (`ctx.sun`) and `ctx.simulated_clock`. Until a read works, the three
  conditions are unknown, so a safety item over them fires and the other
  items keep their stored status.
- `ctx.utcnow()` is the host clock in UTC, or the site's `ut()` when the
  site runs a simulated clock. The engine reads it as the time of the
  snapshot at the start of a cycle, and the three conditions take that
  time, so they see one instant in a cycle. Without a snapshot they are
  unknown. The engine also reads `ctx.utcnow()` for each item, and the
  `for:` durations read it too.
- `SiteSun.night(when)` gives the night under way: from the last local
  mean noon, 12:00 UT minus longitude/15 hours, to the next, each event is
  the first one after that noon. The night is cached by its noon, so a day
  of cycles of both loops computes it once.
- Every computation makes its own `ephem.Observer` and `ephem.Sun`. The
  core `Site` shares one body between threads, and a rise or set search on
  a shared body can return the answer computed for another caller.
- The events follow the core `Site`: sunset and sunrise at horizon 0 at
  the site's elevation, the twilights at the `horizon` altitudes at
  elevation 0. For the same coordinates they agree with the `Site`'s to
  the second, the `Site` truncating to whole seconds.
- `sun` compares `SiteSun.altitude(now)`, the apparent altitude of the
  sun's centre, as the `Site`'s `sun_altitude()`. `night` splits the night
  under way at the midpoint between its sunset and its sunrise.
- A clock time is the one instant with that time in the 24 hours from
  local noon, in UT, or in the host's time zone for `local`, with the UTC
  offset in force at that instant.

### Weather

`core/weather.py` takes the weather values of a cycle from the stations in
the snapshot. The weather conditions read nothing else.

- A station is fresh when its time stamp (`measured_at`) is younger than
  `max_weather_age` and at most `FUTURE_TOLERANCE` (2 min) ahead of the
  snapshot time. A value counts when its read worked and it is inside
  `RANGES`: humidity and transparency 0 to 100 %, temperature -60 to
  60 °C, dew point -80 to 60 °C, wind speed 0 to 75 m/s.
- The thresholds compare the unsafe extreme of the fresh values: the
  highest humidity, wind speed and dew point, and the lowest transparency
  and dew gap. It rains when any fresh station reports rain. A close then
  fires on any station, and a release needs every station.
- Temperature has no unsafe direction, so a `temperature` condition must
  name one station (`station:`, an index like `weather_station`), and the
  loader refuses it without one. The legacy converter gives
  `CheckTemperature` station 0, with a warning.
- With no fresh value the condition is unknown, with the reason of each
  station, and a `for:` streak is forgotten.
- `ctx.weather_quantities` (from the controller key `weather_quantities`)
  says which quantities each station gives. The snapshot still reads every
  quantity of every station: a read that fails is logged by the snapshot.
- After each snapshot, `StationLog` logs each station that is stale or
  ahead of the cycle time, and each value out of range, when that starts
  or changes, and once when it is used again.

## Operator interfaces (Telegram now, Slack-ready)

Chat integrations are split into a transport layer and a shared command layer
so a Slack (or Discord, Matrix, …) bot can be added without touching
supervisor logic:

- `core/context.py::Notifier` — the outbound protocol the checklist uses:
  `broadcast`, `broadcast_photo`, `ask`. The controller and engine only ever
  see this; tests use `NullNotifier`/`RecordingNotifier`.
- `operator.py::SupervisorPort` — the narrow inbound API a bot may call
  (`manual_items`, `run_action`, `status_summary`, `lock_instrument`,
  `unlock_instrument`, `reload_checklist`).
- `operator.py::OperatorCommands` — transport-agnostic dispatch of `/list`,
  `/run`, `/info`, `/lock`, `/unlock`, `/reload`, `/help`. Returns a `Reply`
  (text + optional buttons) that the transport renders natively (Telegram
  inline keyboards, Slack Block Kit buttons, …).
- `telegrambot.py::TelegramNotifier` — the only Telegram-specific file
  (python-telegram-bot ≥ 21, asyncio in a daemon thread). `broadcast` and
  `broadcast_photo` only queue and return at once; a sender thread delivers
  the queue while the bot runs. `broadcast_photo` reads a local file when it
  queues the photo, and the sender fetches a URL when it sends it, with the
  user and password of the URL in a basic `Authorization` header. Texts and
  log lines show a URL without its user info and query string. A message
  that goes out more than a minute after it was queued shows its queue time,
  such as "(queued 21:04 UTC)". When Telegram refuses a message with 429
  (flood control), the sender waits as long as Telegram asks and sends the
  same message again. `ask` waits up to 30 s for the messages queued before
  the question. It sends the question itself, with the same retry after a
  429, and the retry waits count against the timeout of the question. Every
  text, caption and answer is cut to the length that Telegram accepts
  (4096 characters, 1024 for a caption) and ends in "...", because
  Telegram refuses a longer one. The log keeps the full text. When
  the bot fails to start, or its polling task ends, its thread starts a new
  bot after 5 s, doubling with each failure in a row up to 5 min, and logs
  only the first failure of a row as an error. A future
  `slackbot.py` implements the same two protocols (`Notifier` + command
  transport delegating to `OperatorCommands`) and plugs into the controller's
  `_setup_notifier()` unchanged.

Commands are only accepted from the configured chat ids (the legacy bot
accepted `/run` from anyone). A command that is more than 2 minutes old when
the bot receives it does not run, and the bot tells the chat so: Telegram
keeps the commands sent while the bot is down and delivers them later. No
telegram import happens unless a token is configured.

## RobObs port (in the chimera-robobs repository)

Mechanical-but-careful port: Python 3 syntax, snake_case chimera API, injected
session factory, restored missing imports in `algorithms/base.py` (the legacy
tree is broken at runtime — every algorithm call `NameError`s), and the known
bugs fixed (wrong-DB backups in the CLI, uncommitted `reset_scheduler` session,
`RecurrentDB.blockid` tuple assignment, `Projects.__str__`). Behavior is
otherwise preserved; it needs on-sky validation before production use. See
`chimera-robobs/docs/robobs-port-notes.md`.

## Testing

- `pytest`; no hardware, no network, no bus needed for the core: conditions
  and actions take plain proxies/values, so tests use lightweight fakes.
- Config: every t80s production file parses (legacy), migrates, re-parses
  (new), and the resulting item trees are semantically compared field by field.
  Real files are read from `supervisor/` (untracked copy in this repo) or
  `T80S_SUPERVISOR_DIR`; sanitized fixtures cover CI.
- StateStore: full coverage including lock-key edge cases (the multi-key
  unlock rules).
- Engine: status-change vs always, on_error modes, abort, `for:` streaks
  that restart after missing data and after a restart.
