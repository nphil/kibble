# Feeder alerts: backup software, missed meals, short meals, food running out

Why: on 2026-12-15 the Cat Feeder fell back from LibreFeed to the vendor software (`kibbled`) for ten
hours. The 00:00 meal (2 + 4 portions) never came out and Home Assistant showed nothing wrong.

## What the owner sees

| Key | Entity | Notes |
|---|---|---|
| `feeder_problem` | `binary_sensor.<feeder>_problem` (problem, enabled) | Attributes: `alerts` (list of codes), `message` (plain sentences), `meal`, `meals`, `since`, `daemon_restarts`, `last_heal` |
| `fountain_problem` | `binary_sensor.<fountain>_problem` | Unchanged device codes (`refill_timeout`, ...), now also `fallback_mode`; same extra attributes |
| `feeder_clear_alerts` | `button.<feeder>_clear_alerts` | Acknowledges missed/short meals (local; works while the feeder is unreachable) |

Alert codes in `alerts`:

- `fallback_mode` (both devices): the device runs the vendor software although this entry has seen it on
  LibreFeed. Text: "Cat Feeder is running its backup software. Scheduled meals may not match your schedule."
  Clears when LibreFeed is back. A deliberate switch to the vendor software (`async_set_mode("vendor")`, the
  Stack select) forgets that LibreFeed was ever seen, and LibreFeed sightings in the 5 minutes after it
  (the device reboots after acknowledging) do not count, so it is not a fallback. An unreachable device
  neither starts nor ends a fallback.
- `meal_missed` (feeder): "No record that the 12:00 AM meal (2 + 4 portions) was dispensed." (worded this way because an offline feeder may have fed without Home Assistant seeing it)
- `meal_short` (feeder): "The 12:00 AM meal came out short: 3 of 6 portions."

Each alert also creates a Repairs issue (`fallback_mode_<entry>`, `meal_missed_<entry>`, `meal_short_<entry>`;
texts in `strings.json` > `issues`; not fixable) and one persistent notification per episode
(`kibble_<code>_<entry>`). Both are removed when the alert clears. An episode (`fallback_mode:<since>`,
`meal_missed:<entry id>:<due>`) is announced once: the keys are persisted, so a restart or a stack-change
reload does not notify again (the Repairs issue is recreated, since those do not survive a restart).

`meals` lists every open meal alert (`code` plus the fields below); `meal` is the first one without `code`. It holds `time` (`HH:MM`), `label` (`12:00 AM`), `amount_l`, `amount_r`, `portions`, `dispensed`
(portions that came out, `meal_short` only), `due_utc` (ISO). `since` is the earliest start among the alerts.
The sensor is always available (it must work when the feeder does not answer); the fountain's own device
codes are left out while the last poll failed. `daemon_restarts` / `last_heal` come from `/state`'s `watchdog`
object when it has one; they raise no alert.

## Rules (`alerts.py`, pure; `alert_manager.py` runs them)

Started by the entry's background start-up task (`_async_finish_setup`), first thing and before the
feeder is polled, so it costs Home Assistant's own start nothing and still runs when the feeder never
answers. Re-evaluated after every poll/push frame and every 60 s, so a missed meal raises ten minutes
after it was due even when no poll arrives.

For each enabled schedule entry the latest due time (`HH:MM` in Home Assistant's time zone, today or
yesterday; DST-safe) is judged:

- Window: raise when due more than 600 s ago; fades 24 h after due.
- Not judged: due before the schedule's `last_modified`, or at/before "Clear alerts".
- Not a miss: skipped on purpose (`last_fired_outcome` `skipped`/`skipped_surplus` for that occurrence, a
  `skipping_utc` within 90 s, or a `skips` log entry).
- Confirmed on LibreFeed: `last_fired_outcome == dispensed` for that occurrence (an agent that reports no
  `last_fired_*` fields at all is judged by the feed row alone) AND a non-manual feed row within
  `[due - 120 s, due + 2 h + 5 min]` (the scheduler's own grace window). A feed row confirms at most one meal.
- On the vendor stack, or when nothing is known live: the last LibreFeed schedule seen (persisted) is used and
  any feed row (manual or not) confirms.
- `meal_short`: confirmed, but the feed's `amount1 + amount2` is below `amount_l + amount_r`.
- A miss is dropped when a later occurrence was confirmed.

Feed rows come from the store (`feeds`) plus the latest poll.

## Phone notice: food running out

A phone notice, not a problem: the Problem sensor, Repairs and Home Assistant's own notifications
stay out of it. `alerts.py`'s `food_notice` judges each hopper's count
([37-hopper-level.md](37-hopper-level.md)) and `AlertManager._notify_food` sends it, titled with the
device name:

- **Runs out soon**, at 5 days of enabled scheduled meals out of that hopper (`FOOD_LOW_DAYS`), or at a
  tenth of the hopper when that is more or nothing is scheduled out of it: "Kibble runs out in about 5 days
  (20 portions left)."
- **Ran out**, when the count reaches 0: "Kibble has probably run out. Refill it, then set its level on the
  feeder card." "Probably", because the count is an estimate.

Each is sent once per level report (`fill.at`): refilling and setting a level starts over. Whoever reports a
level that is already low, or empty, is not told so. The feeder card's own "Low" chip is a fixed tenth of
the hopper, so the notice usually comes first.

With the divider out only hopper 1's count is judged, against both sides' portions, and it is called "Food".
A hopper nobody has set a level for never notifies, nor does the vendor stack (it has no count).

Nothing is sent until the entry's start-up task is done, because the food names and the divider are
restored by entities that the first poll creates. When the notify service does not exist (yet) the notice
stays due and goes out once it does.

Options (feeder entry, Settings > Devices > Configure): `low_food_notify` (default on), and
`notify_service`, shared with the fountain's splash notice ([43-fountain-automation.md](43-fountain-automation.md));
each entry has its own. The feeder's low-food warning switch (`food_warn`) does not affect it.

## Persisted state

One JSON value in `meta` (`alerts_state`, `KibbleStore.async_get_alert_state`/`async_set_alert_state`):
`seen` (LibreFeed seen), `since` (fallback start), `ack`, `chosen` (last deliberate vendor switch),
`notified` (last 24 episode keys), `schedule` (last LibreFeed schedule, without last-attempt fields),
`food` (per hopper: the level report last told about on the phone, and whether that was "soon" or "ran out").
Written only when it changes.

## Junk rows from the vendor stack

The vendor stack's `/events` rows carry no `event_id`; `DetectionEvent.from_json` reads that as 0, and
ingest used to store them as pictureless "track"/"eat" rows (uid `<entry>-e0-<ts>`). They are no longer
ingested (see [36-ai-pipeline.md](36-ai-pipeline.md)) and schema v17 removed the existing ones. The card
also never shows "Who is this cat?" for a row with no picture and no cat.

A feed the backup stack's own scheduler ran (`kibbled`, feed id `kibble-sched-*`) is on record twice: the
backup stack's capture of it at the true time (`scheduled-<ts>-<n>`, with photos) and the feeder
controller's own record, stamped by the clock the vendor stack keeps 43200 s behind, so 12 hours early
and with no photos. The device goes on listing the second one in `/feeds` after LibreFeed is back, for as
long as the controller remembers the dispense. `store.has_vendor_clock_twin` recognises it (a picture-less
`kibble-sched-*` feed with another feed 43200 s later, within 120 s, whose amounts agree wherever both are
known):

- ingest never stores such a copy while its twin is on record (so it is not counted as a dispense either);
- a copy stored before its twin is removed when a new feed lands (`remove_vendor_clock_copies`);
- schema v18 removes the one left from 2026-12-15 (v17's rule compared the amounts exactly and missed it).

A `kibble-sched-*` feed with no twin is kept: it is then the only record of that dispense.
