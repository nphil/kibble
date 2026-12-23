# 37. Hopper level

How the feeder knows how much food is left. LibreFeed-only: kibbled (the vendor stack) has no
equivalent route or field.

## Why it is counted and not measured

Nothing in the feeder can see the food in a hopper:

- The MCU's three-way level (`hopper_level`, librefeed's corpus README, frame `0x03`) answers
  "ok" even when a hopper is bone dry. Checked 2026-12-23: the kibble side was empty, two portions
  were run, the before and after photos are identical, and the level never left `2`.
- The MCU's per-feed report (frame `0x1B`) counts wheel turns and sensor pulses. It reads the same
  with and without food.
- There is no scale.

So a person says how full a hopper is, the feeder counts portions out of it from there, and the
first time that hopper runs empty the count shows how much it really holds.

## Device contract (feeder HTTP, port 8765)

### `POST /hopper/level`

Body `{"hopper": "1" | "2" | "both", "percent": 0-100, "shared": bool}`: this hopper is that full
right now. The count restarts. `percent: 0` means it ran empty, which is also what teaches the
capacity. `shared: true` says the divider is out, so hopper 1 stands for the whole undivided bin.
Absent from kibbled's own route table, same footing as `/beep`/`/desiccant` -- a 404 on the vendor
stack is a real failure, not an optional read to fall back on (`KibbleClient.set_hopper_level`).

### `GET /state`

- `hopper_fill`: one object per hopper, `null` until a person has said how full it is:
  `{"at", "percent", "portions_since", "capacity", "capacity_learned", "shared", "remaining"}`.
  `remaining` is `capacity x percent - portions_since`, never below 0.
- `hopper_level`: counted from the same numbers. `0` empty (a person reported it), `1` low (10 % or
  less of a full hopper left), `2` ok, `null` when nobody has said how full it is. A count that
  reaches zero stays "low": it can be off, and "empty" is for a person to say. An MCU reading of
  low or empty would still win; none has ever been seen.
- `hopper_empty`: `hopper_level` is `0` and the low-food warning is on.

### Capacity

Until it is learned, a full hopper is PETKIT's own size (manual: hopper 1 is 2 L, hopper 2 is 3 L)
at the wheel's 1/10 cup a portion: 85 and 125 portions, 210 with the divider out.

When a hopper is reported empty, `portions_since / percent` is what a full one holds of that food:

1. The first run-out replaces PETKIT's figure. A partial fill teaches too: 77 portions out of a
   55 % fill is 140 for a full one.
2. Later ones move it in proportion to how much of the hopper they covered, half way for a
   completely full one.
3. A result under half or over double PETKIT's figure is ignored: that is a mistap, or a top-up
   nobody reported.

The feeder keeps all of it in `/opt/librefeed/hopper_fill.json` (`librefeed/daemon/src/hopper.rs`).

### Physical control: the pairing button

The recessed button (`event.py`'s node 3, exposed as `event.*_button_pairing`) already means "long
press opens BLE pairing" (`state.dev_pro.ble_open_by_key`, docs/03-app.md) -- that meaning does not
change. LibreFeed adds one more gesture on top of it: a double short press (two press-and-release
cycles inside the daemon's own double-press window) reports *both* hoppers 100 % full, and the
daemon plays a double beep to confirm it registered. Long press is never reinterpreted as a hopper
action.

This gesture is entirely device-side; the result shows up in HA's next poll of `/state`.
`event.*_button_pairing` keeps exposing the raw press/long_press/release stream for diagnostics or
the user's own automations, but no automation should treat its `long_press` event as a hopper
trigger -- that event already means the device just opened its BLE pairing window.

## Home Assistant

- **Action `kibble.set_hopper_level`** (`device_id`, `hopper`, `percent`): what the card's hopper
  sheet calls. With the divider out it always goes to hopper 1 as `shared`
  (`KibbleCoordinator.async_set_hopper_level`), because that is the dispenser a single bin feeds
  through.
- **Buttons** `hopper_1_full`, `hopper_2_full`, `hopper_full` (`button.py`): the same report at
  100 %.
- **Sensors** `hopper_1_remaining`, `hopper_2_remaining` (`sensor.py`): portions left, unknown until
  a person has said how full that hopper is. Attributes `filled_at`, `filled_percent`,
  `portions_since`, `capacity`, `capacity_learned`.
- **Sensors** `hopper_1_level`, `hopper_2_level` and binary sensors `hopper_1_empty`,
  `hopper_2_empty`: `/state`'s `hopper_level` and `hopper_empty`.

- **Phone notice** before a hopper runs out and when the count reaches 0:
  [44-feeder-alerts.md](44-feeder-alerts.md).

The buttons and the `remaining` sensors are gated `_LIBREFEED_ONLY` in `stacks.py`.

## Hopper modes and food names

Status: design of record, 2026-09-24. This section is about the removable divider between the two
hopper compartments. It lives in the same file because the divider decides what the count above
covers (one bin or two).

### The two modes

`switch.py`'s `KibbleHopperDividerSwitch` (`switch.<device>_hopper_divider`, translation key
`hopper_divider`) is the single source of truth, mirrored onto `KibbleCoordinator.single_hopper`:

- **Dual** (divider fitted, the switch on, the default): two compartments, each with its own
  dispenser, optionally holding different foods.
- **Single** (divider removed, the switch off): one shared bin. `KibbleCoordinator.async_feed`
  reroutes a `hopper="both"` feed onto dispenser 1 alone rather than running both augers into the
  same bin and dispensing twice the requested amount; `card_amounts`/`async_schedule_card_add`/
  `_edit` put a schedule-card entry's whole amount on dispenser 1 the same way, and
  `async_set_single_hopper` converts the *existing* device schedule when the divider changes
  (dual -> single sums each entry onto side 1; single -> dual splits it back, the odd portion on
  side 1), gated by the `enable_schedule_writes` option like every other schedule write.

### Food names (local only)

`text.py`'s `KibbleHopperFoodText`, one per hopper, both local-only `RestoreEntity`s with no
device round trip -- the feeder has no concept of what is loaded, so this is purely an HA-side
label:

| Entity | unique id | translation_key | Max length |
|---|---|---|---|
| `text.<device>_hopper_1_food` | `{serial}_hopper_1_food` | `hopper_1_food` | 24 |
| `text.<device>_hopper_2_food` | `{serial}_hopper_2_food` | `hopper_2_food` | 24 |

Always available (not gated on the feeder answering polls), icon `mdi:food-drumstick-outline`,
applies to both stacks (no `ENTITY_STACKS` row -- see that module's default). An empty string
means unnamed; there is no requirement to name either hopper. `KibbleCoordinator.hopper_food(n)`
(`n` is `1`/`2`) reads the current name back (`None` when empty) -- kept current by the entity
itself pushing every restore and every write onto the coordinator, the same way the divider
switch keeps `single_hopper` current. Food names are only meaningful in dual mode: with the
divider out there is one bin and nothing to name.

### Per-feed facts recorded at ingest

`store.py`'s `feeds` table (schema version 2) gained five columns: `amount1`/`amount2`
(`INTEGER`, the device's own per-hopper portions for that feed), `food1`/`food2` (`TEXT`, each
hopper's name *at the moment this feed happened*), and `single` (`INTEGER` 0/1, the divider mode
at that moment; `NULL` for a row ingested before this existed). `ingest.py`'s `Ingestor._ingest_feed`
fills all five from the device record and the coordinator's current state -- but only on that
row's first `INSERT`; `upsert_feed`'s `ON CONFLICT` clause deliberately never re-touches them, so
a later re-poll of the same feed id, a divider flip, or a food rename can never rewrite what
actually happened at feed time. `portions`/`scheduled`/`confirmed`/`before`/`after` keep updating
on every upsert exactly as before.

Migrating an existing database is additive only: `_migrate` adds each missing column with
`ALTER TABLE ... ADD COLUMN`, guarded by `PRAGMA table_info` (idempotent -- safe to run on every
open), and bumps `meta.schema_version` to `2`. The old `hopper` column these replace is left in
place, unused, rather than dropped -- nothing has read or written it since.

### The `kibble/timeline` feed shape

A timeline item's `feed` (`kind == "feed"`) is rendered by `websocket.py`'s `_feed_view` from the
stored row above:

```jsonc
{
  "portions": 3.0,
  "scheduled": false,
  "confirmed": true,
  "single": false,
  "sides": [
    {"hopper": 1, "portions": 1, "food": "Kibble"},
    {"hopper": 2, "portions": 2, "food": "Freeze-Dried"}
  ]
}
```

- `single` is the row's own recorded mode; for a `NULL` (pre-migration) row it falls back to the
  coordinator's *current* `single_hopper`.
- `sides` lists only hoppers that actually dispensed more than 0 portions, in hopper order, each
  with the food name recorded on that row -- or, when that hopper had no name of its own at feed
  time (`food1`/`food2` `NULL`, whether a genuinely unnamed feed or a pre-migration row that never
  had one), the coordinator's *current* name for that hopper instead. Naming a hopper later
  therefore also labels every past feed that never got a name of its own; a feed that *did* record
  one keeps saying exactly that even after a rename.
- In single mode `sides` is always `[]` and `portions` is the whole serving from the one bin --
  single mode, one dual feed of `2`/`0` portions, and one dual feed of `0`/`2` portions all look
  identical here, correctly: there is only one bin, so there is nothing to attribute a side to.
- The old `feed.hopper` field (a bare `1`/`2`/`null`) and `_for_hopper_mode` are gone.

Single mode example (the one-bin case above):

```jsonc
{"portions": 3.0, "scheduled": false, "confirmed": true, "single": true, "sides": []}
```

Dual mode, one side only (the other hopper dispensed nothing this feed):

```jsonc
{
  "portions": 5.0, "scheduled": false, "confirmed": true, "single": false,
  "sides": [{"hopper": 1, "portions": 5, "food": null}]
}
```

Because `single`/a side's fallback `food` both depend on live coordinator state, not just the
stored row, `kibble/timeline/subscribe`'s snapshot comparison (`_render_feeds` applied to both the
page and the subscribe check) changes -- and so pushes `{"changed": true}` -- when the divider
flips (every `NULL`-mode row's rendering changes) or a hopper is renamed (every row whose own
`food1`/`food2` is still `NULL` changes), not only when the store itself gains a new row.

`kibble-card/src/types.ts`'s `TimelineEvent.feed` mirrors this shape exactly; `lib/timeline.ts`
turns it into the "Fed ..." wording shown in the timeline (single vs. dual, one side vs. both,
named vs. unnamed).
