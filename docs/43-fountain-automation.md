# 43 — Fountain automatic care (Founty, LibreFeed `board-w7h`)

The firmware runs the automatic behaviours itself; the integration only shows and edits them.
Everything comes from `GET /state` (parsed in `fountain.py` `FountainState.from_raw`); older
firmware lacks the new fields and every one parses to `None` / empty.

## State fields
`flow_mode` (`off|smart|intermittent|continuous`), `flow_on_min`, `flow_off_min`, `auto_refill`,
`auto_flush`, `flush_interval_hours`, `flush_intensity`, `auto_water_change`,
`water_change_cycle_days` (1–14), `do_not_disturb` (= quiet hours on), `dnd_from_min`,
`dnd_till_min` (minute of day, device local time; from == till = all day), `quiet_now`,
`sound_enable` (the fountain's beeps), `automation{last_refill,last_flush,next_flush,flush_waiting,
refill_waiting,refill_paused_until,refills_24h,last_splash,splash_guard_until}` (unix seconds), `alerts[]`.

Behaviour: *smart* = water flows while a cat is at the fountain and 3 min after, else rests (falls
back to the intermittent rhythm when camera pet detection is off). *Intermittent* = `flow_on_min`
on / `flow_off_min` off, repeating. Auto refill keeps working in quiet hours and waits for a
drinking cat. Auto flush / water change wait for quiet hours to end and the cat to leave, and are
skipped while the clean tank is low or the waste tank is full/missing.
Alert codes: `refill_timeout`, `refill_frequent`, `lift_fault`, `pump_fault` (sentences in
`fountain.ALERT_MESSAGES`).

## Entities (all fountain-only)
Entity ids below are for the device named "Plant Room Founty" on a fresh install. An entity that
already exists in the registry keeps its old id when a name changes (only the display name
moves), so on nphil's HA `switch.plant_room_founty_do_not_disturb` is the id of the switch that is
now *named* "Quiet hours"; the card finds entities by `translation_key`, never by id or name.

| Key | Platform | Name | Fresh-install id | Writes |
|---|---|---|---|---|
| `fountain_flow_mode` (+ option `intermittent`) | select | Water flow | `select.plant_room_founty_water_flow` | `flow_mode` |
| `fountain_flow_on_minutes` | number | Water flow: on time | `number.plant_room_founty_water_flow_on_time` | setting `flow_on_min` |
| `fountain_flow_off_minutes` | number | Water flow: pause time | `number.plant_room_founty_water_flow_pause_time` | setting `flow_off_min` |
| `fountain_auto_refill` / `fountain_auto_flush` | switch | Auto refill / Auto flush | `…_auto_refill` / `…_auto_flush` | settings |
| `fountain_auto_water_change` | switch | Auto water change | `switch.plant_room_founty_auto_water_change` | `auto_water_change` |
| `fountain_do_not_disturb` | switch | Quiet hours | `switch.plant_room_founty_quiet_hours` (nphil's HA: `…_do_not_disturb`) | `do_not_disturb`; attr `quiet_now` |
| `fountain_quiet_from` | time | Quiet hours: from | `time.plant_room_founty_quiet_hours_from` | setting `dnd_from_min` (minutes after local midnight) |
| `fountain_quiet_until` | time | Quiet hours: until | `time.plant_room_founty_quiet_hours_until` | setting `dnd_till_min` |
| `fountain_beeps` | switch | Beeps | `switch.plant_room_founty_beeps` | `sound_enable` |
| `fountain_next_flush` | sensor (timestamp) | Next tray flush | `sensor.plant_room_founty_next_tray_flush` (nphil's HA: `…_next_flush`) | attrs `waiting_for`, `last_flush` |
| `fountain_last_refill` | sensor (timestamp) | Last tray refill | `sensor.plant_room_founty_last_tray_refill` | attrs `waiting_for`, `paused_until`, `refills_24h` |
| `fountain_problem` | binary_sensor (problem) | Problem | `binary_sensor.plant_room_founty_problem` | attrs `alerts` (device codes plus `fallback_mode`), `message`, `since`, `daemon_restarts`, `last_heal`; see [44](44-feeder-alerts.md) |
| `fountain_clear_alerts` | button | Clear alerts | `button.plant_room_founty_clear_alerts` | `POST /fountain/clear_alerts` |
| `fountain_clean_percent` / `fountain_waste_percent` | sensor (%) | Clean tank level / Waste tank level | `sensor.plant_room_founty_clean_tank_level` / `…_waste_tank_level` | read-only; beside the enum "Clean tank" / "Waste tank" |

`fountain_activity` also carries `processor_temperature_c`, `supply_voltage_v` and `firmware` as
attributes: the dedicated diagnostic sensors are disabled by default, and the card reads these
copies instead.

Auto-care controls (switches, flush interval, water-change cycle, intensity, flow minutes, quiet
hours text) are config entities enabled by default on purpose (documented exceptions in
`tests/test_entity_platform_rules.py`). The shared feeder-style `sound_enable` switch is no longer
created on the fountain (`fountain_beeps` replaces it; the old registry entry becomes an orphan
to remove in HA). The feeder-style `do_not_disturb_hours` text (the camera's tone window) is also
no longer created on the fountain.

## Device page layout (HA lists each card alphabetically by name)
Device info: manufacturer Petkit, model Eversweet Ultra AI, hardware = board (`w7h` / `d4sh2`),
software = `"<build> (Petkit <firmware>)"` (`"Petkit <firmware>"` when the firmware reports no
build or `dev`), "Visit" = `http://<host>:<port>/` (the daemon's status page).

**Controls (no category)** Beep · Child lock · Clean tank light · Clean tank refilled · Clear
alerts · Deep clean: confirm boiling water added · Deep clean: start · Deep clean: stop · Speaker ·
Tray drain · Tray flush · Tray refill · Tray turbo flush · Waste tank light · Water flow.

**Sensors (no category)** Activity · Clean tank · Clean tank level · Detections today · Drinking ·
Drinking tray · Fountain Cube C remaining · Kitty/Pancake drinks today, last drink, last seen,
present, recognition · Last detection · Last seen pet · Last tray refill · Next tray flush ·
Problem · Recognition · Waste tank · Waste tank level · Water temperature · Clean/Waste tank
seated · the avatar and "Last detection photo" images.

**Configuration** Auto flush · Auto flush interval · Auto flush intensity · Auto refill · Auto
water change · Auto water change cycle · Beeps · Camera indicator · Drinking detection ·
Microphone · Night vision · Quiet hours · Quiet hours: from · Quiet hours: until · Reset water level calibration ·
Stack · Video timestamp overlay · Water flow: on time · Water flow: pause time · Wi-Fi network ·
(camera-side settings).

**Diagnostic** Cloud connection (enabled); disabled until wanted: Controller firmware, Firmware,
Processor temperature, Supply voltage, Wi-Fi network/signal, Reachable.

## Splash (a cat playing in the tray water)
The firmware recognises play from the tray level (`librefeed/boards/petkit-eversweet-ultra/NOTES.md`
§13) and reports that visit in `/events` with class `play`.

- **Store:** `ingest.py` saves it as a normal `visit` (never an `eat`, so it is never a drink in
  any count or "last seen drinking") with the `events.played` column set. The device may change
  its mind while the visit is open, so every poll rewrites the flag; split children inherit it,
  and a play visit is never auto-split into an "ate" part.
- **Wire (`kibble/timeline`, `kibble/event`):** every event dict has `played` (bool); a card shows
  such a row as "Played" instead of the visit/eat label.
- **State:** `automation.last_splash` / `splash_guard_until` become attributes of the
  "last tray refill" sensor; `refill_waiting == "splash_guard"` means the refill waits for the
  cat to stay away 10 min.
- **Phone notice (`splash.py`):** one `notify` message per splash session, "Pancake is playing in the
  fountain water" ("A cat is playing…" if the cat is not identified; two cats are both named). A session ends
  after 30 min with no play visit, so the next splash after that notifies again. The notice waits
  20 s for the identity engine, is skipped for a visit older than 10 min (restarts) and if the
  service does not exist. Options (fountain entry, Settings > Devices > Configure): `splash_notify`
  (default on) and `notify_service` (default `notify.mobile_app_<your_phone>`, also used by the feeder's
  low-food notice, [44-feeder-alerts.md](44-feeder-alerts.md); each entry has its own); both are read when
  sending, so no reload is needed.
