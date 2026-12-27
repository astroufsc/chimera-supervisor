Checklist configuration reference
=================================

Checklist files are YAML documents in the supervisor's ``checklist_dir``
(default ``~/.chimera/supervisor``). Every ``*.yaml`` file in the directory
is loaded; item names must be unique across all files and inside each file.
A load is all or nothing:

- A file fails when it has any error. A file that repeats an item name of a
  file before it (in name order) fails too, and so does a file in which two
  keys give the same item name (such as ``1:`` and ``"1":``). A key that is
  written twice in one mapping, an item name or a key inside an item, is an
  error of its file.
- On reload, when any file fails, the whole running checklist keeps running
  unchanged.
- At start, when any file fails, the supervisor runs no automatic item until
  a reload loads every file. The manual items of the files that loaded can
  still run by name, and the event hooks still run. Each manual run sends
  the alert to the operators again, and ``/info`` and the CLI ``status``
  show this state.
- Each failure is broadcast to the operators, with the file name and the
  error, and the answer to ``reload`` lists it.
- A failed load keeps the stored status and ``for:`` timers of every item.

The Telegram bot starts after the checklist is loaded.

File shape
----------

::

    checklist:            # optional wrapper; a bare mapping also works
      <item_name>:
        description: <text>            # optional, shown in logs
        active: true|false             # default true; inactive items only run manually
        menu: true|false               # default true; false hides it from /list
        run: on_change|always          # default on_change
        on_error: continue|abort       # default continue
        safety: true|false             # default false
        conditions:                    # optional; omit for manual procedures
          - condition: <kind>
            ...
        responses:                     # required, at least one
          - action: <kind>
            ...

Semantics
---------

* Conditions are evaluated in order and ANDed; the first failing condition
  stops the item (so put cheap checks first and ``ask_operator`` last).
  For OR, write two items.
* A condition that raises an error is unknown. An item with an unknown
  condition and no failing one is unknown: it does not fire and keeps its
  stored status, unless it has ``safety: true``.
* ``run: on_change`` fires responses when the aggregate status flips from
  false to true; ``run: always`` fires on every cycle while it holds.
  An ``on_change`` item that has no stored status yet (new or renamed, or a
  new state database) records its status without firing.
* ``on_error: continue`` runs the remaining responses even if one fails
  (close-down lists must try everything); ``abort`` stops at the first
  failure (don't take flats if the dome didn't open).
* An item is done only after all its responses succeed. After a failure it
  fires again while its conditions hold, after 1, 2, 4 and then 8 cycles
  of its loop (a safety item counts safety cycles), and at most 10 minutes
  later. The first failure and the success that ends the streak are
  broadcast.
* ``safety`` must be ``true`` or ``false``; any other value is a load
  error. An item with ``safety: true`` counts an unknown result as a pass,
  and it fires the first time that its conditions hold, also with no stored
  status. The safety items run on a loop of their own, apart from the
  other items (see `The safety loop`_ below).
  ``chimera-supervisor validate`` gives the number of these items in each
  file, ``chimera-supervisor items`` marks them ``[safety]``, and the
  reload message counts them. ``docs/DESIGN.md`` has the details.
* Items without ``conditions`` never run automatically; trigger them with
  ``chimera-supervisor run <item>`` or Telegram ``/run <item>`` / ``/list``.
  Both answer "started" at once, and the supervisor broadcasts
  ``'<item>' finished.`` or ``'<item>' FAILED.`` when the responses end
  (see `The safety loop`_ below).
* ``menu: false`` keeps such an item runnable by name but off the ``/list``
  button menu — for recovery escape hatches and one-off tools that would
  otherwise bury the procedures an operator actually needs at night.
* The event hooks ``on_scheduler_error`` and ``on_object_too_low`` are run
  by the supervisor itself when the matching chimera event arrives.  They
  carry no conditions but are not operator procedures: they never appear in
  ``/list`` and Telegram ``/run`` will not start them (the CLI still can).
* A Telegram command that is more than 2 minutes old when the bot receives
  it does not run, and the bot answers that it was too old. Telegram keeps
  the commands that are sent while the bot cannot reach it, and delivers
  them when the bot runs again: send such a command again if it is still
  needed.

Safety items
------------

Mark ``safety: true`` on the items that close or lock for safety: the
weather closes and locks, the close on stale weather data, and the closes
at sunrise and at a cut-off time. Without the mark such an item does not
fire when its conditions already hold at the first start, and an error in
one of its conditions keeps it from firing.

A close item that locks a key stops holding once the key is held, so it
does not try a failed close again. One more item closes a dome that is
open while a key that requires a closed dome is held, and it tries again
after each failure::

    close_while_locked_dome:
      run: always
      safety: true
      conditions:
        - condition: flag
          instrument: dome
          locked_with_any: [sunup, operator, humidity, wind]
        - condition: dome
          slit: open
      responses:
        - action: dome
          do: close_slit

``locked_with_any`` reads the keys of one instrument, so keys that another
instrument holds (for example ``rain`` on ``site``) need an item of their
own. Leave out the keys under which the dome stays open on purpose, such as
a key for manual observing.

The snapshot
------------

Each cycle starts by reading the domes, telescopes, weather stations,
schedulers and robobs once, in parallel, through proxies of their own. The
controller key ``read_timeout`` (seconds, default 10) bounds these reads; a
value that fails or does not answer in time is unknown, and the failure is
logged once when it starts or changes. Commands keep ``proxy_timeout``
(seconds, default 300). ``docs/DESIGN.md`` lists what is read.

The ``dome``, ``telescope`` and weather conditions compare the values of
this snapshot and call no instrument. A value that is unknown makes the
condition unknown, with the reason of the failed read. The snapshot also
holds the time of the cycle, which the ``time``, ``sun`` and ``night``
conditions use (see The night and the clock).

The safety loop
---------------

The safety items run on a thread of their own, so that a slow procedure
never delays them. Two controller keys set it:

* ``safety_period`` (seconds, default 10): a safety cycle starts this
  often, or at once when the cycle before it took longer.
* ``safety_read_timeout`` (seconds, default 5): the bound on the reads of
  the safety snapshot. It reads the time, the domes and the weather
  stations, and the telescopes, schedulers or robobs when a safety item, or
  the ``open:`` key of the safety rules, has a ``telescope``, ``scheduler``
  or ``robobs`` condition. The flag conditions read the state store.

The safety loop runs these responses of a safety item, and those that a
group call copies into it: ``dome``, ``telescope``, ``lock``, ``notify``,
``robobs: stop``, ``scheduler: stop`` and ``camera: abort_exposure``. It
gives the other responses (``robobs: start``, ``scheduler: start``,
``send_photo``, ``run_script``, ``fan``, ``set_flag`` and the rest) to the
main loop, which runs them after the responses of the safety loop, in
their order. So a ``fan`` listed before the close of the slit switches
after the close. With ``on_error: abort``, a failed response stops the
list, and the other responses do not run.

The main loop runs the other items, and it is the one worker of the
procedures: the responses that the safety loop gives it, the items run
with ``/run`` or ``chimera-supervisor run`` and the event hooks wait on
its queue and run one at a time, in their order, before its next cycle.
Nothing on the queue is dropped while the loop is busy. One controller key
bounds each response there:

* ``response_deadline`` (seconds, default 900): the main loop waits this
  long for one response, or the response's own ``timeout`` and one more
  minute when that is longer (``run_script``, ``ask_operator``). A
  response that passes its deadline fails (the item retries after its
  backoff), the failure is broadcast, and the loop goes on. The response
  cannot be stopped: it runs on in the background, and until it ends the
  same response fails at once instead of starting again.

The two loops send one dome or telescope command at a time. A command
waits for the one that runs at most ``proxy_timeout`` seconds. A close, a
park or a stop of the tracking goes before the other waiting commands, and
after that wait it runs anyway. Any other command fails after that wait.

Safety rules
------------

A checklist file may also have a ``safety:`` section at its top level, next
to ``checklist:``. It is not an item, and not the ``safety: true`` key of an
item. It names the response groups that stop the observing and close the
dome, and it gives one rule for each reason to keep the dome closed::

    safety:
      stop: stop_observing    # a group (see "Response groups")
      close: close_down       # optional, a group
      humidity: {close_above: 98, reopen_below: 97, reopen_after: 15m}
      wind:     {close_above: 16, reopen_below: 13, reopen_after: 1h}
      rain:     {close_when: raining, reopen_after: 30m}
      sun:      {close_above: 0}
      transparency: {close_below: 30, reopen_above: 40, reopen_after: 15m, action: stop}

* The reasons are ``humidity`` (%), ``wind`` (the wind speed, m/s),
  ``dew_point`` (°C), ``dew_gap`` (°C), ``transparency`` (%), ``rain`` and
  ``sun`` (the altitude of the sun, degrees). Each one may appear once.
* A reason starts when its value goes past the ``close_`` limit:
  ``close_above`` for ``humidity``, ``wind``, ``dew_point`` and ``sun``, and
  ``close_below`` for ``transparency`` and ``dew_gap``. ``rain`` starts with
  ``close_when: raining``.
* It ends when the value has stayed past the ``reopen_`` limit
  (``reopen_below`` or ``reopen_above``) for ``reopen_after``. The
  ``reopen_`` limit must be on the safe side of the ``close_`` limit. When
  it is not given, the ``close_`` limit is used. ``rain`` ends after it has
  been dry for ``reopen_after``.
* ``reopen_after`` is a duration with its unit (``15m``, ``1h``, ``1h30m``),
  never a bare number. Without it the reason ends at once.
* A limit must be inside the valid range of its value (see "Weather data"
  below; -90 to 90 for ``sun``).
* ``action: close`` (the default) closes the dome while the reason holds.
  ``action: stop`` only stops the observing, and the dome stays open.
* ``stop:`` is required. It names the group that stops the observing.
  ``close:`` names a group that the rules run when they close, for the
  steps around the close of the slit (fans, mirror covers). Both must be
  groups of the same directory.
* Only one file in ``checklist_dir`` may have the section. A second
  section is an error of its file, so the load fails.
  ``chimera-supervisor validate`` checks the section and gives its number of
  reasons.

The controller key ``safety_rules`` says what the rules do:

* ``off`` (the default): the rules do not run.
* ``shadow``: after the safety items of each safety cycle, the rules work
  out the reasons that hold, and the action that they choose, from the
  safety snapshot and the sun. They only log it, in the supervisor log, one
  line each time that the action, the reasons that hold or the dome's slit
  change, and each time that a safety item runs. The line also names the
  safety items that ran in that cycle, so the log compares the rules with
  the items.
* ``act``: the rules log the same lines, and they act. Each change of the
  action is broadcast. When the action becomes ``stop`` or ``close``, the
  rules run the ``stop:`` group once. When it becomes ``close``, they also
  run the ``close:`` group once. The safety loop runs the group responses
  that it runs for a safety item, and gives the others to the main loop,
  as it does for a safety item. A group response that fails is broadcast,
  and the group does not run again until the action changes again. While
  the action is ``close``, the rules also run ``dome: close_slit`` in each
  safety cycle, until the slit of every dome reads closed in the safety
  snapshot. Like any close, it holds
  the command lock, goes before the other waiting commands, sends nothing
  to a slit that reads closed, and sends the close when the slit cannot be
  read. After a close that fails, the next try waits 1, 2, 4 and then 8
  cycles, and at most 10 minutes. The first failure is broadcast, and so
  is the try that works after it. The rules open the dome only through the
  ``open:`` key below.

A site runs the rules in ``shadow`` mode next to its weather items first.
When the log shows that the rules agree with the items, it removes the
weather items and sets ``act``.

The rules run on the safety loop after the safety items, so they never
delay a safety item of the same cycle. An error in the rules is logged
once and does not stop the safety items. Before a stop or a close of the
rules, the safety heartbeat gets ``proxy_timeout`` as the time that the
command may take, as before a response of a safety item. After a start
with a failed file, the rules do not run until a reload loads every file.

Each cycle, a reason holds while its value is past the ``close_`` limit,
and until its value has stayed past the ``reopen_`` limit for
``reopen_after``. The weather reasons take the unsafe extreme of the fresh
stations, as the weather conditions do (see "Weather data" below). A reason
whose value is unknown (no fresh station, a failed read, no snapshot, or
for ``sun`` no site coordinates) holds, and the line says so. Its time past
the ``reopen_`` limit starts again when the value is known again.

Two lock keys of the dome hold the rules too: ``operator`` closes the dome,
and ``manual`` keeps the dome as it is and stops the automation. The
action is:

* ``close`` when a reason with ``action: close`` or ``operator`` holds,
* else ``keep`` when ``manual`` holds,
* else ``stop`` when a reason with ``action: stop`` holds,
* else ``open-allowed``.

The key ``open:`` of the section says when the rules open the dome, and
with which checklist item::

    safety:
      open:
        procedure: open_dome_at_sunset   # the name of a checklist item
        sun_below: 0                     # degrees
        before_dawn: 1h                  # default 1h
        conditions:                      # optional
          - condition: robobs
            running: false

The rules may open the dome when the action is ``open-allowed``, the sun is
below ``sun_below`` and stays below it for ``before_dawn`` (checked every
10 minutes), and every condition in ``conditions`` passes. In ``act`` mode
they then broadcast it and give the responses of ``procedure`` to the main
loop, which runs them as it runs the responses that a safety item hands
off. They do this once, and again only after the action or the sun did not
allow it in between: so after the last reason ends, after ``manual`` or
``operator`` is released, and at the start of each night. A condition that
fails after the open does not allow a second one, so the rules do not run
the procedure again when, for example, the robobs that it started stops in
the night. In ``shadow`` mode they log that they would run it, and while
the action is ``open-allowed`` they log why they may not open yet, when
that changes.

* ``procedure`` must name an item of the checklist. Give it no
  ``conditions:``, or ``active: false``, so that it does not also run by
  itself. In ``act`` mode the supervisor warns about one that would.
* ``conditions`` are checklist conditions, without ``ask_operator``. They
  run on the safety loop and read its snapshot. That snapshot also reads
  the telescopes, schedulers or robobs when a condition here reads them.
  An unknown condition does not pass. Use them for what the site needs
  before an open, for example that robobs does not run yet
  (``robobs: {running: false}``) or that the scheduler is not busy
  (``scheduler: {state: ...}``).
* Without ``open:``, the rules never open the dome.

The state of the reasons is kept in memory. After a restart each reason
holds until its value has stayed past the ``reopen_`` limit for
``reopen_after``. In ``act`` mode, a restart with the dome open therefore
closes it. A reload keeps the state of each reason whose rule did
not change.

Weather data
------------

The weather conditions use only fresh values:

* A station is fresh when its time stamp is younger than the controller
  key ``max_weather_age`` (minutes, default 10) and at most 2 minutes ahead
  of the cycle time. A station with a time stamp further in the future is
  not fresh.
* A value counts only when it is inside its valid range: humidity and
  transparency 0 to 100 %, temperature -60 to 60 °C, dew point -80 to
  60 °C, wind speed 0 to 75 m/s. A value outside it, or NaN, is unknown.
* The thresholds take the unsafe extreme of the fresh values of all the
  stations: the highest humidity, wind speed and dew point, and the lowest
  transparency and dew gap. ``rain`` is raining when any fresh station
  reports rain. So a close fires on any station, and a release needs every
  station.
* With no fresh value, a weather condition is unknown, and a ``for:``
  streak starts again. A ``safety: true`` item counts that as a pass, so a
  safety close fires with no weather data. Any other item keeps its stored
  status.
* A station that is set aside (stale, a time stamp in the future, a value
  out of range) is logged once when that starts or changes, and once when
  it is used again.

The controller key ``weather_quantities`` says which quantities the
supervisor takes from each station. It maps a station, by its name or its
location in ``weatherstations``, to a list of ``humidity``,
``temperature``, ``dew_point``, ``wind_speed``, ``transparency`` and
``rain``. A station that is not listed gives every quantity. A station's
``dew_gap`` needs both its ``temperature`` and its ``dew_point``. The
supervisor does not start with a station or a quantity that it does not
know::

    weatherstations: /Vaisala/ws,/AAGCloudWatcherSLD/aag
    weather_quantities:
      aag: [transparency, rain]

Durations
---------

Anywhere a duration is accepted: ``"90s"``, ``"30m"``, ``"2h"``,
``"1h30m"``, or a bare number — hours for ``offset:``/``for:``, seconds for
``timeout:`` (matching the units the legacy format used).

The night and the clock
-----------------------

The ``time``, ``sun`` and ``night`` conditions share one model of the night.
At its first control tick the supervisor reads from the chimera ``Site`` its
latitude, longitude and altitude, its ``horizon`` setting and its clock
settings, and it tries again at each tick until a read works. From then on
it computes the sun itself, with ephem and bodies of its own, and these
conditions make no call to the site. Until a read works they are unknown,
and the failure is broadcast once.

The night under way runs from one local mean noon to the next. Local mean
noon is 12:00 UT minus longitude/15 hours, with the longitude in degrees,
east positive, so neither the time zone nor summer time moves it. From one
local noon to the next, ``sunset`` and the evening twilights are the events
of the night that starts at the first noon, and ``sunrise`` and the morning
twilights are the events that end that night. The middle of the night is
half way between its sunset and its sunrise.

For these conditions "now" is the time of the cycle, taken once with its
snapshot, so they see the same instant in a cycle. It is the host clock, in
UTC. When the ``Site`` runs a simulated clock (``time_speedup`` other than
1, or ``time_start`` set), it is the site's ``ut()``, read over the bus.

The events follow the ``Site``: sunset and sunrise for the upper limb of
the sun on a 0 degree horizon, with ephem's standard refraction, and the
twilights where the sun's centre crosses the ``horizon`` altitudes of the
site, ``night`` (-18 degrees by default) and ``twilight`` (-12), at sea
level.

Conditions
----------

``time`` — before/after an event of the night under way, or a clock time::

    - condition: time
      after: sunset            # or before:
      offset: -2h              # optional
    - condition: time
      before: "08:30 UT"       # or "05:30 local"
    # references: sunset, sunset_twilight_begin, sunset_twilight_end,
    #             sunrise, sunrise_twilight_begin, sunrise_twilight_end,
    #             "HH:MM UT", "HH:MM local"

  Each reference is an event of the night under way, so before local noon
  every reference is last night's, and from local noon tonight's:
  ``after: sunset`` holds from sunset to the next local noon, and
  ``after: sunrise`` from sunrise to local noon. An item for the evening
  only needs its own bound in the same night::

    - condition: time
      after: sunset
      offset: -1h
    - condition: time
      before: sunrise

  A clock time names its zone, and it is the one instant with that time in
  the 24 hours of the night under way. ``UT`` is UT. ``local`` is the
  host's time zone, the zone that the ``Site`` reports as its local time,
  with summer time when the zone has it; on a host that runs in UTC,
  ``local`` is UT. A clock time without its zone, such as ``"08:30"``, is a
  load error, and so is an hour past 23 or a minute past 59.

``sun`` — the altitude of the sun in degrees::

    - condition: sun
      below: -12               # or above:; from -90 to 90

  The altitude of the sun's centre with refraction, the value of the
  ``Site``'s ``sun_altitude()``. ``sun`` holds in the evening and in the
  morning alike: with ``night`` it tells dusk from dawn.

``night`` — which half of the night under way::

    - condition: night
      half: evening            # or morning

  ``evening`` holds from local noon to the middle of the night, ``morning``
  from the middle of the night to the next local noon, so every moment is
  in one half. A morning item at a sun altitude::

    - condition: sun
      above: -8
    - condition: night
      half: morning            # from the sun at -8 deg to local noon

``dome`` — slit/flap state::

    - condition: dome
      slit: open               # slit: open|closed  or  flap: open|closed

``telescope`` — telescope state::

    - condition: telescope
      state: parked
    # states: parked, unparked, cover_open, cover_closed, slewing,
    #         not_slewing, tracking, not_tracking,
    #         m1_warmer_than_front_ring, m1_cooler_than_front_ring

``weather_station`` — health of one station (0-based index into the
``weatherstations`` list)::

    - condition: weather_station
      station: 2
      state: ok                # ok = fresh data; stale = no fresh data

  Fresh is as in "Weather data" above.

Weather thresholds — ``humidity`` (%), ``temperature`` (°C), ``wind_speed``
(m/s), ``transparency`` (%), ``dew_point`` (°C), ``dew_gap`` (°C; ambient
temperature minus dew point)::

    - condition: humidity
      above: 85                # exactly one of above:/below:
    - condition: wind_speed
      below: 10
      for: 30m                 # must hold continuously this long
    - condition: temperature
      station: 0               # required: one station, by its index
      below: 2

  The thresholds compare the unsafe extreme of the fresh stations (see
  "Weather data" above). After a ``for:`` threshold passes, its timer
  restarts. Temperature has no unsafe direction, so ``temperature`` reads
  only the station that ``station:`` names (0-based index into the
  ``weatherstations`` list), and it does not load without it.

  A ``for:`` timer counts only cycles with fresh data. A cycle without
  fresh data restarts it, and so do a supervisor start and a checklist
  reload: after a restart, ``for: 30m`` needs 30 minutes of fresh data
  again.

``rain`` — is it raining, from the station's rain sensor rather than from
what rain later does to the humidity or the cloud cover::

    - condition: rain
      state: raining           # raining (default) | dry
    - condition: rain
      state: dry
      for: 30m                 # "the last rain was over half an hour ago"

  It is raining when any fresh station that reads rain says so, and dry
  when all of them say so. When none answers (all stale, or none has a
  rain sensor) the condition is unknown. A ``for:`` timer restarts as for
  the thresholds above.

``scheduler`` — the state of the chimera scheduler, as read in the
snapshot of the cycle::

    - condition: scheduler
      state: busy              # one state, or a list: [off, idle]
    # states: off, start, idle, busy, stop, stopping, shutdown

  Passes while the first configured scheduler is in one of the states. A
  name is accepted in any case, and an unknown name is a load error. YAML
  reads a bare ``off`` as false, and the condition takes false as ``off``.

``robobs`` — whether robobs runs, from its ``is_running()``, as read in the
snapshot of the cycle::

    - condition: robobs
      running: true            # true | false

  ``is_running()`` is true while robobs is switched on and its machine
  thread is alive. The first configured robobs is read.

  When the snapshot has no answer for these reads (the read failed or did
  not answer within ``read_timeout``, or there is no snapshot in the cycle),
  both conditions are unknown, with the reason in their message. A
  ``scheduler`` or ``robobs`` role that is not configured gives the same
  error as a missing dome or telescope.

``flag`` — lock keys and flags::

    - condition: flag
      instrument: dome
      locked_with_key: dew     # or not_locked_with_key:
    - condition: flag
      instrument: dome
      locked_with_any: [sunup, operator, rain, humidity, wind]
    - condition: flag
      instrument: site
      is: ready                # is: / is_not: ready|lock on a role flag
    - condition: flag
      instrument: SkyFlat
      is: ready                # is: / is_not: unset|ready|operating|close|lock|error

  The role flags ``site``, ``telescope``, ``camera``, ``dome``,
  ``scheduler`` and ``robobs`` hold only lock keys. Nothing copies the
  state of an instrument into them: the ``dome``, ``telescope``,
  ``scheduler`` and ``robobs`` conditions read that state each cycle. On
  ``site``, ``dome`` and ``camera``, ``is:`` and ``is_not:`` take only
  ``ready`` (no key held) and ``lock`` (a key held); on ``telescope``,
  ``scheduler`` and ``robobs`` they are refused. Any other name, such as
  ``SkyFlat`` or ``weatherstations_01``, is a free-form flag that items set
  with ``set_flag``. The load error names the condition to use instead.

  ``locked_with_any:`` passes when the instrument holds at least one of the
  listed lock keys, and its message names the keys that are held. With it,
  one item can cover every lock key that requires a closed dome. The value
  must be a non-empty list of keys: a single key that is not in a list, or an
  empty list, is a configuration error.

``ask_operator`` — ask via the notifier (Telegram); passes on "yes"::

    - condition: ask_operator
      question: Open telescope and start robobs?
      timeout: 120s            # default 60s; times out to "no"

Actions
-------

An action that acts on several instruments of its role (the domes, the
telescopes, the cameras, the schedulers, robobs) tries each one, also after
one of them fails. Then it fails with one error that names each failure, as
``dome 2: ...``, counted from 1 in the order of the controller's
configuration. The item is then not done, and it runs again after its
backoff.

``dome``::

    - action: dome
      do: open_slit            # open_slit|close_slit|open_flap|close_flap|track|stand|slew
    - action: dome
      do: slew
      azimuth: 90              # degrees, or oppose_sun

  ``open_slit``/``open_flap`` are refused while the dome or the site holds
  a lock key; closing is always attempted, whatever the keys say.
  ``close_slit`` is skipped only when the dome answers that the slit is
  closed: if the read of the slit state fails, the close is sent anyway.

``telescope``::

    - action: telescope
      do: unpark               # unpark|park|open_cover|close_cover|stop_tracking|slew
    - action: telescope
      do: slew
      alt: 80                  # alt:/az: or ra:/dec:
      az: 89

  ``open_cover`` is refused while the telescope or the site holds a lock
  key. ``stop_tracking`` skips a telescope that does not track and a
  telescope that does not implement the call.

``fan`` / ``lamp`` — any chimera switch by location::

    - action: fan
      do: switch_on            # switch_on|switch_off
      fan: /CSKFan/DomeFanEast
      speed: 600               # optional, switch_on only
    - action: lamp
      do: switch_off
      lamp: /SchneiderOTBLamp/building

``set_flag`` / ``lock`` / ``unlock``::

    - action: set_flag
      instrument: SkyFlat
      flag: ready              # names, not numbers; never a role flag
    - action: lock
      instrument: dome
      key: dew
    - action: unlock
      instrument: dome
      key: dew                 # a role is ready again only when the
                               # last key is released

``notify`` / ``send_photo`` / ``ask_operator``::

    - action: notify
      message: Power cut!
    - action: send_photo
      url: http://camera.lan/image.jpg
      message: all-sky now
    - action: ask_operator     # informational; answer is broadcast
      question: Everything looks fine?
      timeout: 120s

``notify`` and ``send_photo`` never wait for Telegram: they queue the message
and the checklist goes on. ``send_photo`` reads a local file when it queues
the photo, so the photo shows the file as it was when the item ran. It
fetches a URL when the queue sends the photo. A URL can hold a user and a
password, as in ``http://user:password@camera.lan/image.jpg``: the bot sends
them to the camera in a basic ``Authorization`` header, and its texts and
log lines show the URL without them and without the query string.

A message that goes out more than a minute after it was queued, for example
after Telegram was out of reach, ends with its queue time, such as
``(queued 21:04 UTC)``. ``ask_operator`` waits up to 30 s for the messages
queued before it, so that the question comes after the photo or message
that it is about. When Telegram refuses a message or a question because
the bot sends too many (an answer 429), the bot waits as long as Telegram
asks and sends it again. The waits of a question count against its
``timeout``.

``run_script``::

    - action: run_script
      path: /path/to/script.sh   # non-zero exit status counts as failure
      timeout: 10m               # default 10m; the process group is killed
      background: true           # don't block the cycle; outcome is broadcast
      quiet: true                # only notify on failure

On a non-zero exit the script's output (stdout and stderr, tail-truncated) is
broadcast along with the status, so a script can be used as an ad-hoc health
check: put the logic in shell, print the reason, ``exit 1``.  Use
``quiet: true`` for a check that runs every cycle so the operator only hears
about it when it actually fails::

    - action: run_script
      path: /home/astro/bin/check-gps-time.sh
      timeout: 30s
      quiet: true

The run lasts until the script has exited and its output is closed. A child
that the script starts in the background with the output still open, such as
``rsync ... &``, is part of the run: the run waits for it, and at the timeout
it is killed with the script. A child whose output goes elsewhere, such as
``rsync ... > sync.log 2>&1 &``, is not waited for. When the supervisor stops,
it kills the scripts that still run, skips the rest of the item's responses,
and does not store the item as run.

The message and ``supervisor.log`` keep only the end of the output. The
script writes its stdout and stderr together to a pipe. The supervisor copies
the pipe to a file of its own for each run in
``~/.chimera/supervisor_script_output/``, named by the UTC start time and the
script, for example ``20260801T221500Z-plan.sh.log``, also when the timeout
killed the script. The message and the log line name that file. A run with no
output leaves no file. Only the owner of the files can read them. Two limits
keep the directory small:

* One file holds at most 10 MB (``RunScriptAction._MAX_OUTPUT_FILE``). Past
  that, a line in the file says that the output was cut. The supervisor keeps
  reading the pipe and drops the rest, so the script never waits on a full
  pipe. The end of the output is still in the message and the log.
* The directory holds at most 200 MB (``RunScriptAction._MAX_OUTPUT_DIR``).
  Before each run, files older than 14 days are deleted, and then the oldest
  files until a whole new output fits.

When the file cannot be created or written, for example on a full disk, the
supervisor stops writing it and logs why. The script goes on as if nothing
happened, and the message still has the end of the output.

``scheduler`` / ``robobs`` / ``camera`` / ``configure_scheduler``::

    - action: scheduler
      do: start                # start|stop
    - action: robobs
      do: start                # start|stop|wake (start also wakes)
    - action: camera
      do: abort_exposure
    - action: configure_scheduler
      file: /path/to/queue.yaml  # chimera-sched YAML; replaces the queue

  After its stop, ``scheduler: stop`` reads the scheduler state. It fails
  when the state is not ``OFF``, ``STOP``, ``STOPPING`` or ``SHUTDOWN``, or
  when it cannot be read. ``robobs`` fails when no robobs is configured.
  ``camera: abort_exposure`` aborts the exposure of each camera, and a
  camera that does not expose has nothing to abort.

``procedure``::

    - action: procedure
      item: stop_observing     # the name of a response group

  Runs the responses of a response group, in its place in the list (see
  "Response groups" below).

Response groups
---------------

A response group is a checklist item without ``conditions:``, which other
items call with ``action: procedure``. Use ``menu: false`` for a group that
the operator does not run by hand::

    checklist:
      stop_observing:
        menu: false
        responses:
          - action: robobs
            do: stop
          - action: scheduler
            do: stop
          - action: telescope
            do: stop_tracking
          - action: camera
            do: abort_exposure
      close_on_wind:
        conditions:
          - condition: wind_speed
            above: 16
        responses:
          - action: procedure
            item: stop_observing
          - action: dome
            do: close_slit

When the files load, each call is replaced with a copy of the group's
responses. So the item runs them as its own responses, with its own
``on_error:``, and the safety loop runs the copies of a safety item as it
runs its other responses. The group must be an item of the same
directory. ``chimera-supervisor validate`` looks for it in the files of that
directory that it is given. These are load errors:

* a call of an item that does not exist,
* a call of an item with ``conditions:``,
* a call of an item that calls a group itself. A group cannot call a group,
  so an item that needs two groups calls both, one after the other.

``chimera-supervisor items <item>`` gives the responses of an item, each
call followed by the responses that it copies, and ``chimera-supervisor
validate`` gives each group with the items that call it.

Event hooks
-----------

Two item names are special — if defined, their responses run when the
matching chimera event arrives, on the queue of the main loop:

* ``on_scheduler_error`` — the scheduler finished a program with an ERROR
  status.
* ``on_object_too_low`` — telescope tracking stopped with
  ``OBJECT_TOO_LOW`` (the 1.x behavior of force-restarting robobs is gone;
  define this item to choose the reaction).

A hook runs by itself, like an automatic item: it is skipped, and the skip
is logged, while the checklist is stopped (``chimera-supervisor stop``) or
while the item is inactive (``active: false``, or deactivated by an
operator).

The chimera events also feed broadcasts (a park, an unpark, an abnormal
tracking stop, a program in error). They change no flag.

Heartbeat
---------

Each loop of the Supervisor controller writes a heartbeat file of its own.
The names are the key ``heartbeat_file`` with the name of the loop added:

* ``<heartbeat_file>.safety``: the safety loop, after each safety cycle
  (every ``safety_period`` seconds).
* ``<heartbeat_file>.main``: the main loop, after each of its turns, at
  least on each ``control()`` tick (every ``1 / freq`` seconds).

After each cycle that ends without an exception, a loop rewrites its file
with one line, the host's UTC time and the number of such cycles since the
start::

    YYYY-MM-DDTHH:MM:SSZ CYCLES

While a response runs, the file of its loop has the time that the
response started and a third field, the seconds that it may take: on the
main loop the deadline of the response (see ``response_deadline``), and on
the safety loop ``proxy_timeout``, the bound of a dome or telescope
command, so that a close that takes longer than three safety periods is
not an alarm::

    YYYY-MM-DDTHH:MM:SSZ CYCLES DEADLINE

The file is written to a temporary file and renamed, so a reader never sees
half a line. A check outside chimera, for example a systemd timer, reads
each file and alerts when its time is older than three periods of its loop,
and the DEADLINE when the line has one: then the loop has died or hangs. A
cycle that raises writes nothing. While the checklist is stopped
(``chimera-supervisor stop``) the loops still run and write their files,
but their engines skip the items.

The path is a key of the controller in the chimera configuration::

    - type: Supervisor
      name: main
      state_db: /home/chimera/state/supervisor_state.db
      heartbeat_file: /home/chimera/state/supervisor_heartbeat

Without ``heartbeat_file`` the files are ``supervisor_heartbeat.safety``
and ``supervisor_heartbeat.main`` in the directory of ``state_db``.
