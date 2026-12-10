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
refill_waiting,refill_paused_until,refills_24h}` (unix seconds), `alerts[]`.

Behaviour: *smart* = water flows while a cat is at the fountain and 3 min after, else rests (falls
back to the intermittent rhythm when camera pet detection is off). *Intermittent* = `flow_on_min`
on / `flow_off_min` off, repeating. Auto refill keeps working in quiet hours and waits for a
drinking cat. Auto flush / water change wait for quiet hours to end and the cat to leave, and are
skipped while the clean tank is low or the waste tank is full/missing.
Alert codes: `refill_timeout`, `refill_frequent`, `lift_fault`, `pump_fault` (sentences in
`fountain.ALERT_MESSAGES`).

## Entities (all fountain-only; ids shown for the device named "Plant Room Founty")
| Key | Platform | Entity id | Writes |
|---|---|---|---|
| `fountain_flow_mode` (+ option `intermittent`) | select | `select.plant_room_founty_water_flow` | `flow_mode` |
| `fountain_flow_on_minutes` | number | `number.plant_room_founty_flow_on_time` | setting `flow_on_min` |
| `fountain_flow_off_minutes` | number | `number.plant_room_founty_flow_pause_time` | setting `flow_off_min` |
| `fountain_auto_refill` / `fountain_auto_flush` | switch | `…_auto_refill` / `…_auto_flush` | settings |
| `fountain_auto_water_change` | switch | `switch.plant_room_founty_auto_water_change` | `auto_water_change` |
| `fountain_do_not_disturb` (named "Quiet hours") | switch | `switch.plant_room_founty_quiet_hours` | `do_not_disturb` |
| `fountain_quiet_hours` | text `HH:MM-HH:MM` | `text.plant_room_founty_quiet_hours_times` | `dnd_from_min` + `dnd_till_min` in one call |
| `fountain_beeps` | switch | `switch.plant_room_founty_beeps` | `sound_enable` |
| `fountain_next_flush` | sensor (timestamp) | `sensor.plant_room_founty_next_flush` | attrs `waiting_for`, `last_flush` |
| `fountain_last_refill` | sensor (timestamp) | `sensor.plant_room_founty_last_tray_refill` | attrs `waiting_for`, `paused_until`, `refills_24h` |
| `fountain_problem` | binary_sensor (problem) | `binary_sensor.plant_room_founty_problem` | attrs `alerts`, `message` |
| `fountain_clear_alerts` | button | `button.plant_room_founty_clear_alerts` | `POST /fountain/clear_alerts` |

Auto-care controls (switches, flush interval, water-change cycle, intensity, flow minutes, quiet
hours text) are config entities enabled by default on purpose (documented exceptions in
`tests/test_entity_platform_rules.py`). The shared feeder-style `sound_enable` switch is no longer
created on the fountain (`fountain_beeps` replaces it).
