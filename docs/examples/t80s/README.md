# T80-South example checklists

The files in `checklist/` are a 2.0 checklist set based on the supervisor
checklists of the T80-South telescope, adapted to fake hardware for a
long-term test deployment. The comments in each file name the production
files and items that it comes from.

## The server test set

Curated, deduplicated, adapted to the fake observatory (see
[`docs/deploy-fake-observatory.md`](../../deploy-fake-observatory.md)).
Adaptations, all noted per item in the files:

- fans/lamps → `/FakeFan/fake`, `/FakeLamp/fake`; the several physical fans
  collapse to one.
- `run_script` and robobs actions dropped (no observatory filesystem, no
  robobs).
- LAN webcam photos → one representative `send_photo` with a public URL
  (exercises Telegram photo delivery); the rest dropped.
- Scheduler queue files → chimera's own `sample-sched.yaml`, which the fake
  camera can execute.
- **Additions for autonomy** (marked `ADDED`): `unlock_sunup_at_dusk`
  (releases the morning `sunup` lock so the evening open can proceed),
  `unlock_humidity` and `unlock_wind` (mirror `UnlockDew`, so weather locks
  cycle instead of accumulating forever).
- Item names in snake_case.

With the fake weather station (humidity = 40·cos(hour·π/12)+60 %, dew point
−10 °C, wind 10 m/s, transparency 84 %) and the T80S site ephemeris
(sunset ≈ 21:57 UT, sunrise ≈ 11:45 UT in July), a typical day looks like:

- ~20:35 UT — humidity crosses 85 % → `close_on_humidity` locks the dome
  (it is still closed: the lock simply blocks the evening open).
- ~21:50 UT — dew gap drops below 4 °C → `close_on_dew` adds the `dew` key.
- ~02:11 / ~03:25 UT — dew gap and humidity recover; after their sustained
  `for:` windows, `unlock_dew` / `unlock_humidity` release the keys.
- ~04:10 UT — dome unlocked, still night → `open_dome_at_sunset` opens the
  observatory (unpark, slit, fan, cover, oppose sun) and Telegram gets the
  photo + notifications.
- 11:45 UT — `close_at_sunrise` shuts down, parks, locks `sunup`, loads the
  sample queue into the scheduler and starts it (fake camera "exposes").
- ~21:27 UT — `unlock_sunup_at_dusk` releases the morning lock and the
  cycle repeats.
- Wind (10 < 16) and transparency (84 > 35) never trigger: they soak the
  quiet path. Station-health items set the `weatherstations` flag `ready`
  and would flip it to `close` if the fake ever went stale.
- Manual procedures (`park_telescope`, `operator_lock/unlock`,
  `open_telescope`, `power_off`) stay available from Telegram `/list`.

To deploy this set on a fake-observatory test server: copy
`checklist/*.yaml` into the supervisor's `checklist_dir`, run
`chimera-supervisor validate <dir>`, then `chimera-supervisor reload`.
Bootstrap note: the evening open requires the `site` flag to be `ready`
(at T80S an operator procedure set it once); set it once with
`set_flag` or a one-off checklist item.
