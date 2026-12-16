Checklist configuration reference
=================================

Checklist files are YAML documents in the supervisor's ``checklist_dir``
(default ``~/.chimera/supervisor``). Every ``*.yaml`` file in the directory
is loaded; item names must be unique across all files. Files are validated
as a whole — a file with any error is rejected entirely and reported, never
half-loaded.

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
  fires again while its conditions hold, after 1, 2, 4 and then 8 cycles,
  and at most 10 minutes later. The first failure and the success that ends
  the streak are broadcast.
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
* ``menu: false`` keeps such an item runnable by name but off the ``/list``
  button menu — for recovery escape hatches and one-off tools that would
  otherwise bury the procedures an operator actually needs at night.
* The event hooks ``on_scheduler_error`` and ``on_object_too_low`` are run
  by the supervisor itself when the matching chimera event arrives.  They
  carry no conditions but are not operator procedures: they never appear in
  ``/list`` and Telegram ``/run`` will not start them (the CLI still can).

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
condition unknown, with the reason of the failed read.

The safety loop
---------------

The safety items run on a thread of their own, so that a slow procedure
never delays them. Two controller keys set it:

* ``safety_period`` (seconds, default 10): a safety cycle starts this
  often, or at once when the cycle before it took longer.
* ``safety_read_timeout`` (seconds, default 5): the bound on the reads of
  the safety snapshot. It reads the time, the domes and the weather
  stations, and the telescopes when a safety item has a ``telescope``
  condition. The flag conditions read the state store.

The safety loop runs the ``dome``, ``telescope``, ``stop_all``, ``lock``
and ``notify`` responses of a safety item. It gives the other responses
(``send_photo``, ``run_script``, ``fan``, ``set_flag`` and the rest) to the
main loop, which runs them in their order before its next cycle. With
``on_error: abort``, a failed response stops the list, and the other
responses do not run.

Safety rules
------------

A checklist file may also have a ``safety:`` section at its top level, next
to ``checklist:``. It is not an item, and not the ``safety: true`` key of an
item. It gives one rule for each reason to keep the dome closed::

    safety:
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
* Only one file in ``checklist_dir`` may have the section.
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
  rules stop the observing once, as ``stop_all`` does. While it is
  ``close``, they send ``close_slit`` to the domes in each safety cycle,
  until the slit of every dome reads closed in the safety snapshot. The
  close is sent also when the slit cannot be read. After a close that
  fails, the next try waits 1, 2, 4 and then 8 cycles, and at most 10
  minutes. The first failure is broadcast, and so is the try that works
  after it. The rules open the dome only through the ``open:`` key below.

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
          - condition: flag
            instrument: robobs
            is: ready

The rules may open the dome when the action is ``open-allowed``, the sun is
below ``sun_below`` and stays below it for ``before_dawn`` (checked every
10 minutes), and every condition in ``conditions`` passes. In ``act`` mode
they then broadcast it and give the responses of ``procedure`` to the main
loop, which runs them as it runs the responses that a safety item hands
off. They do this once, and again only after one of these requirements
has stopped holding in between: so after the last reason ends, after
``manual`` or ``operator`` is released, and at the start of each night. In
``shadow`` mode they log that they would run it, and while the action is
``open-allowed`` they log why they may not open yet, when that changes.

* ``procedure`` must name an item of the checklist. Give it no
  ``conditions:``, or ``active: false``, so that it does not also run by
  itself. In ``act`` mode the supervisor warns about one that would.
* ``conditions`` are checklist conditions, without ``ask_operator``. They
  run on the safety loop and read its snapshot, which has the domes and
  the weather stations, so a condition over another instrument is
  unknown. An unknown condition does not pass. Use them for what the site
  needs before an open, for example that robobs is ready.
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

Clock
-----

Conditions read "now" in UTC from the host clock. When the chimera ``Site``
runs a simulated clock (``time_speedup`` other than 1, or ``time_start``
set), they read it from the site's ``ut()`` over the bus instead. The
supervisor reads those two settings, and the site's latitude, longitude and
altitude, once, at its first control tick.

Conditions
----------

``time`` — before/after a solar event or a fixed UT time::

    - condition: time
      after: sunset            # or before:
      offset: -2h              # optional
    # references: sunset, sunset_twilight_begin, sunset_twilight_end,
    #             sunrise, sunrise_twilight_begin, sunrise_twilight_end,
    #             "HH:MM" (UT)

``sun`` — the altitude of the sun in degrees::

    - condition: sun
      below: -12               # or above:; from -90 to 90

  The supervisor computes the sun itself, with ephem, from the site's
  coordinates. The altitude is that of the sun's centre with refraction, as
  the chimera ``Site`` computes it. When the supervisor could not read the
  coordinates, ``sun`` and ``night`` never pass and the engine reports the
  site as unavailable.

``night`` — which half of the night under way::

    - condition: night
      half: evening            # or morning

  The night's date changes at local mean noon: 12:00 UT minus
  longitude/15 hours, whatever the time zone. The middle of the night is
  half way between its sunset and the next sunrise (the sun's upper limb on
  a 0 degree horizon, with ephem's standard refraction, as the chimera
  ``Site`` computes them). ``evening`` holds from local noon to the middle
  of the night, ``morning`` from the middle of the night to the next local
  noon. With ``sun`` it tells dusk from dawn::

    - condition: sun
      above: -12
    - condition: night
      half: morning            # from morning twilight to local noon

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

``rain`` — is it raining, from the station's rain sensor rather than from
what rain later does to the humidity or the cloud cover::

    - condition: rain
      state: raining           # raining (default) | dry
    - condition: rain
      state: dry
      for: 30m                 # "the last rain was over half an hour ago"

  It is raining when any fresh station that reads rain says so, and dry
  when all of them say so. When none answers (all stale, or none has a
  rain sensor) the condition is unknown.

``flag`` — instrument operation flags and lock keys::

    - condition: flag
      instrument: dome
      is: ready                # is: / is_not: unset|ready|operating|close|lock|error
    - condition: flag
      instrument: dome
      locked_with_key: dew     # or not_locked_with_key:

``ask_operator`` — ask via the notifier (Telegram); passes on "yes"::

    - condition: ask_operator
      question: Open telescope and start robobs?
      timeout: 120s            # default 60s; times out to "no"

Actions
-------

``dome``::

    - action: dome
      do: open_slit            # open_slit|close_slit|open_flap|close_flap|track|stand|slew
    - action: dome
      do: slew
      azimuth: 90              # degrees, or oppose_sun

  ``open_slit``/``open_flap`` are refused unless the flag board allows
  opening (dome and site flags ``ready``/``operating``); closing is always
  attempted, whatever the flags say.

``telescope``::

    - action: telescope
      do: unpark               # unpark|park|open_cover|close_cover|stop_tracking|slew
    - action: telescope
      do: slew
      alt: 80                  # alt:/az: or ra:/dec:
      az: 89

  ``unpark`` refuses when the telescope flag is ``error``; ``park`` sets it
  to ``close``; ``open_cover`` requires opening permission.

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
      instrument: site
      flag: ready              # names, not numbers
    - action: lock
      instrument: dome
      key: dew
    - action: unlock
      instrument: dome
      key: dew                 # instrument reopens (flag close) only when
                               # the last key is released

``notify`` / ``send_photo`` / ``ask_operator``::

    - action: notify
      message: Power cut!
    - action: send_photo
      url: http://camera.lan/image.jpg
      message: all-sky now
    - action: ask_operator     # informational; answer is broadcast
      question: Everything looks fine?
      timeout: 120s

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

``scheduler`` / ``robobs`` / ``stop_all`` / ``configure_scheduler``::

    - action: scheduler
      do: start                # start|stop
    - action: robobs
      do: start                # start|stop|wake (start also wakes)
    - action: stop_all         # close scheduler flag, stop robobs,
                               # stop scheduler, stop telescope tracking
    - action: configure_scheduler
      file: /path/to/queue.yaml  # chimera-sched YAML; replaces the queue

Event hooks
-----------

Two item names are special — if defined, their responses run when the
matching chimera event arrives:

* ``on_scheduler_error`` — the scheduler finished a program with an ERROR
  status.
* ``on_object_too_low`` — telescope tracking stopped with
  ``OBJECT_TOO_LOW`` (the 1.x behavior of force-restarting robobs is gone;
  define this item to choose the reaction).
