# Kibble vs. the Home Assistant Integration Quality Scale

Audit against `homeassistant==2026.9.2`'s real quality-scale rule set (verified via `reolink`'s
own bundled `quality_scale.yaml` and `developers.home-assistant.io`'s rule pages, not memory).
Full per-rule status lives in `custom_components/kibble/quality_scale.yaml`; this document is
the reasoning behind it, and — the most important part — where the scale would and would not
have caught each of the five real incidents that motivated this work.

**Kibble is a HACS-distributed custom integration, never submitted to `home-assistant/core`.**
`quality_scale.yaml` is a voluntary self-assessment against the same rubric core integrations
are held to; `hassfest` (the CI tool that validates it) never runs on this repo, and rules tied
to the core repo's own infrastructure (`brands`, most `docs-*` rules, `.strict-typing`
registration) are marked `exempt` for that structural reason, not because the underlying
practice doesn't matter.

## Defect → rule mapping

| # | Defect | Rule(s) that govern it | Did the rule catch it? |
|---|---|---|---|
| 1 | Starved device HTTP server → all 51 entities `unavailable` mid-dashboard | `entity-unavailable` (Silver), `log-when-unavailable` (Silver), `parallel-updates` (Silver) | **No — and this is the important finding.** `entity-unavailable`'s own canonical example is "raise `UpdateFailed` on any fetch failure," which is *exactly* the shipped behavior that caused the outage. The rule's literal example does not distinguish "the fetch failed once" from "the device is down"; nothing in the quality scale would have flagged the original code as wrong, because by the rule's own letter it was compliant. What actually protects against this is deeper: `coordinator.py`'s module docstring makes an explicit, considered exception to the rule's example (a consecutive-failure tolerance window) and defends it from the device's own known behavior (three of five attempts failed in the real incident). No mechanical rule check produces this; it takes knowing the device. |
| 2 | Bad import (`UnitOfSignalStrength`, removed in 2026.9) → entire config entry failed, all platforms | No rule directly targets this. `common-modules`, `strict-typing` are adjacent but don't cover it. | **No.** There is no "verify your imports against the installed HA version" rule in the quality scale at all — it's a CI-time concern (`hassfest`/`mypy` in `home-assistant/core`'s own pipeline), invisible to a HACS integration with no such pipeline. This is why the assignment's own verification step (a project-local venv, AST-checking every `homeassistant.*` import against the real package) exists: it's a gap the quality scale doesn't cover for custom integrations, full stop. The *isolation* half of this defect (one platform's failure taking down all nine) is closer to `config-entry-unloading`'s spirit but isn't literally that rule either — nothing in the scale asks for cross-platform failure isolation within one entry's setup. |
| 3 | `EntityCategory.CONFIG` on `sensor`/`binary_sensor` → 7 entities failed to add every startup | `entity-category` (Gold) | **Yes, directly** — `entity-category` says entities must be assigned an *appropriate* category, and HA's own `SensorEntity`/`BinarySensorEntity.async_internal_added_to_hass` hard-enforces this specific combination by raising `HomeAssistantError`. Gold-tier review (or the regression test this pass adds, `tests/test_entity_platform_rules.py`) would have caught it immediately. The gap wasn't the rule; it was that nothing before this pass checked for it in code. |
| 4 | Entity IDs missing area prefixes / stray `_2` suffixes, visible only once a competing integration was removed | `entity-unique-id` (Bronze), `has-entity-name` (Bronze) indirectly | **Partially.** `entity-unique-id`/`has-entity-name` (both already `done`, unchanged by this pass) prevent unique-id collisions and let HA generate correct, de-duplicated entity IDs from device+entity names — which is exactly the mechanism that *should* have produced correct IDs from day one. But the rules don't cover the specific failure mode here (a naming collision surfacing only once a *different* integration's device was removed and stopped occupying an entity-id slot); that's an emergent HA-registry interaction, not something a static rule check can see ahead of time. Fixed by hand before this pass; nothing further needed here. |
| 5 | Single-client-ish device HTTP server shared with Scrypted/HomeKit, polled every 10s with no timeout budget | `appropriate-polling` (Bronze), `parallel-updates` (Silver) | **Partially.** `appropriate-polling` asks for *a* sane interval, which Kibble already had (10s, deliberately chosen — see `const.py`); it doesn't ask for a *timeout budget* proportional to that interval, which was the actual defect (`api.TIMEOUT` was 10s per request, equal to the whole poll interval, times up to twelve sequential requests per cycle). `parallel-updates` is about concurrent requests *from HA*, which were already correctly serialized by `api.py`'s own lock — that part was never the problem. The real fix (tightened per-request timeout, an aggregate `POLL_TIMEOUT` bounding the whole cycle, backoff once genuinely down) isn't described by any single rule; it's ordinary defensive engineering for a slow, shared, embedded HTTP server that the scale doesn't have a dedicated rule for. |

**The honest summary for nphil:** of the five real incidents, the quality scale's own rules
would only have unambiguously caught #3. #2 and #5 are structurally outside what the scale
checks (import-version drift, timeout budgeting) — those need the AST-import-verification
habit and ordinary defensive-engineering judgement this pass applied, not a rule citation. #1 is
the most interesting case: the rule's own *example* would have produced the exact bug; avoiding
it took contradicting that example on purpose, for a documented, device-specific reason. #4 is
a registry-interaction edge case no static rule reaches. None of this means the quality scale is
without value — it caught real, fixable gaps (`entity-category`, `parallel-updates`,
`entity-disabled-by-default`, `diagnostics`, `repair-issues`, `exception-translations`) — but it
is not a substitute for understanding the specific device this integration talks to.

## The degraded-availability policy (defect #1), in one place

Implemented in `coordinator.py`; full reasoning in that module's docstring. Summary:

- A poll that fails is tolerated up to `CONSECUTIVE_FAILURES_FOR_UNAVAILABLE - 1` (2) times in a
  row *if* a prior good snapshot exists: `_async_update_data` returns the stale snapshot instead
  of raising, so `DataUpdateCoordinator.last_update_success` stays `True` and **every entity
  keeps showing its last real value** — stale-but-present, not unavailable. For a cat feeder,
  this is the correct trade: bowl-fill percentage, Wi-Fi signal, the cached schedule don't go
  stale in any way that matters over 10–20 seconds, and a dashboard that flickers unavailable
  and back for a device that was never actually down is strictly worse than one showing a
  20-second-old number.
- At the 3rd consecutive failure, it raises `UpdateFailed` for real — HA's own coordinator then
  correctly marks every entity unavailable (because by this point it is no longer a guess), logs
  once at `error` (satisfying `log-when-unavailable` for free), and `coordinator.py` raises a
  repair issue (`feeder_unresponsive`) explaining *why*, which clears automatically on recovery.
  `UpdateFailed.retry_after` also kicks in an exponential backoff (capped at 60s) past this
  point, so a feeder down for minutes gets polled less aggressively.
- The one exception: the very first poll (no prior data to fall back on) always raises
  immediately on failure. Since 0.29.2 it no longer runs inside `async_setup_entry`, so HA does
  not turn that into `ConfigEntryNotReady` and retry setup; `async_poll_until_first_data` tries
  again in the background (5 s growing to 30 s) until the feeder answers — see "Startup: the
  first poll runs in the background" below.
- A new disabled-by-default (house rule 4) diagnostic binary sensor, `binary_sensor.…_reachable`
  (`device_class: connectivity`), deliberately overrides `available` to always be `True` so it
  keeps reporting *through* the tolerance window that hides everything else — it is the one
  entity a user who enables it can watch to see "starting to have trouble" before anything goes
  unavailable for real.
- `CONSECUTIVE_FAILURES_FOR_UNAVAILABLE = 3` is not arbitrary: the real incident saw `GET
  /state` fail 3 of 5 attempts at a 10s timeout — ones and twos are this device's ordinary noise
  floor at this poll interval (some other consumer mid-request), three in a row is ~30s of zero
  contact despite three independent tries, which is where "busy" stops being the likelier
  explanation than "down."

Regression test: `tests/test_coordinator_availability.py` (17 tests) exercises the real, bound
`KibbleCoordinator` methods directly — below-threshold tolerance, threshold-crossing raise,
no-prior-data-raises-immediately, backoff growth, repair-issue create/clear timing, and the
aggregate `POLL_TIMEOUT` actually bounding a hung fetch.

## Startup: the first poll runs in the background (0.29.2, completed in 0.29.3)

Home Assistant reports "started" only after every integration's `async_setup_entry` has
returned. This feeder's first poll is a dozen serial calls to a slow device (8–18 s; **17.7 s**
measured at a real restart), and `async_setup_entry` used to await it, so one slow feeder held
the whole restart up. Now:

- `async_setup_entry` returns within `SETUP_BUDGET_SECONDS` (5 s) however the feeder is doing, and
  since 0.30.13 does not wait for the feeder at all while Home Assistant itself is starting (see
  "What setup waits for, measured" below).
  Measured against the previous release in the same harness: a feeder that never answers held
  setup for 25.7 s and then failed into a setup retry; one taking 1.4 s per call held it 19.3 s.
  Both now return in 5.0 s with the entry loaded.
- Setup itself only does local, bounded work: open the SQLite store, forward every platform.
  Everything that waits on something else runs in a task the entry owns
  (`_async_finish_setup`), and setup waits for it only for what is left of the budget — a feeder
  that answers in time leaves setup looking exactly as before. (0.29.2 moved only the feeder's
  first poll there; the next bullet is what 0.29.3 found still sitting in setup.)
- **The identity engine's rebuild is not setup work either (0.29.3).** `async_setup_store` used
  to end with `IdentityEngine.async_rebuild()`: the local histogram model, then CoralHub's. The
  start-up task now does them separately, in this order. (1) `async_rebuild_histogram`, before
  the first poll, because that poll schedules the first ingest and a verdict is silently skipped
  while there is no model; its leave-one-out accuracy builds one model per training row, so it
  grows with the square of the training set — measured with synthetic features: 0.3 s at 160
  samples, 3.4 s at 500, 57 s at 1000, 129 s at 2000 — which a "purely local" step can still
  blow a 5 s budget with. (2) `async_rebuild_coral` and then the embedding backfill, as a task of
  its own (`coral_task`, started right after (1), running beside the poll): CoralHub's health
  check alone is up to two 10 s attempts, plus a bounded batch of embedding requests. Until it
  finishes — or for as long as CoralHub is down — the histogram recognizer answers, exactly as
  for any CoralHub outage, so the first ingest after a restart can use it if CoralHub is slow.
  A failed model build is logged and start-up carries on (the feeder matters more than cat
  recognition; any later training change rebuilds). Since 0.29.7 training changes no longer
  rebuild inline: the persisted generation counter wakes the debounced learning job
  (`docs/36-ai-pipeline.md`, "Learning"), which calls `async_rebuild` (both halves, same order) off
  the label path, and which resumes after a restart if a change was still unlearned. That adds
  exactly ONE entity, the diagnostic `sensor.…_learning` (state = learning state, attributes =
  progress, last result and error), so the entity count goes up by one and nothing else.
- Every platform's `async_setup_entry` hands its entity creation to
  `entity.async_when_data_ready`: at once if the first poll has landed, otherwise the moment it
  does. Entities are built from the poll's data (serial, firmware, running stack), so none is
  created from a guess; until the poll lands the entity registry's restored/unavailable
  placeholders stand in. The push channel, retention and the two restart sweeps start at the
  same moment, in the order setup always ran them.
- No `ConfigEntryNotReady` for a feeder that has not answered: the task retries by itself
  (`FIRST_POLL_RETRY_MIN`..`MAX`, 5 s growing to 30 s), which recovers faster than HA's own
  retry delay (up to 80 s). Setup still fails with `ConfigEntryNotReady` only when no platform
  could be set up at all.
- **A feeder that has not answered raises the repair too (0.29.3).** With the entry loading
  instead of sitting in HA's "retrying setup" state, nothing else says the feeder is unreachable
  beyond one log line. `_handle_poll_failure` now raises the same `feeder_unresponsive_<entry>`
  issue after the same three failed polls whether or not a snapshot exists, with its own wording
  (`feeder_unresponsive_since_start`) because "entities keep showing their last known values"
  is untrue when there are none. Only a poll that returns data clears it — including the first
  data of a reloaded entry, whose own failure counter never moved, which is why
  `async_poll_until_first_data` clears it unconditionally on landing.
- While there is no data, services answer `feeder_not_ready` and websocket commands answer
  `not_found` ("Entry not loaded yet…") — the code an entry that is still setting up has always
  got — so nothing reads a missing snapshot and nothing reaches the feeder. Diagnostics works
  throughout (its `data` is `null` until the poll lands).
- Unload cancels the task first, then unloads the platforms, so a poll cannot land in between
  and create entities for platforms that are gone.
- Rule `test-before-setup` is therefore deliberately not met any more (`quality_scale.yaml`
  records it as exempt with this reason); `config_flow.py` still proves the feeder answers
  before the entry is created.
- Push's connect/upgrade handshake is also bounded to 10 s now (`CONNECT_TIMEOUT_SECONDS`): a
  feeder that accepts the connection and never answers used to hold the push task for as long
  as the shared HTTP session allowed.
- **What setup waits for, measured (0.30.12).** At two real restarts on 2026-12-16 (both on 0.30.11,
  02:28 and 03:10 EST) Home Assistant's own "integration startup time" put Kibble at 13.6 s (slowest
  of 215 integrations) and 14.2 s (third of 215), well over the 5 s
  budget: the budget only bounds the wait for the feeder, not the local steps before it, and those
  ran one after another while Home Assistant's start-up was at its busiest. Since 0.30.12:
  - the platforms are forwarded side by side (still one isolated call each), not in turn;
  - setup waits for the feeder's first data and its entities, and no longer for the two start-up
    sweeps after them (`_async_finish_setup` resolves a `first_data` future at that point);
  - the alerts (`alert_manager.py`) are started by the start-up task, before the model build, so
    reading their saved state is not on the setup path and they still run when the feeder never
    answers;
  - `KibbleCoordinator.setup_seconds` records, in seconds from the start of setup, when each step
    finished. It is in the entry's diagnostics under `coordinator.setup_seconds`, so every later
    restart can be checked without a debugger.

  **Result, measured at the 10:05 EST restart on 2026-12-16 (0.30.12): 4.1 s, 11th of 215** (Home
  Assistant's whole start took 49 s that time against 40 s and 47 s before: other integrations set
  that number, `twinkly` alone took 41 s). `setup_seconds` showed where the 4.1 s went:

  | Step | Cat Feeder | Founty | Note |
  |---|---|---|---|
  | `store_open` | 0.09 | 0.07 | |
  | `peers_synced` | 2.58 | 0.07 | the household cat sync, run by the entry that comes up later: 2.5 s |
  | `platforms_forwarded` | 3.48 | 3.48 | mostly waiting for shared base platforms, which Home Assistant does not count |
  | `setup_returned` | 5.01 | 5.00 | the whole budget: the first data came too late to be waited for |
  | `model_built` | 7.24 | 7.65 | background |
  | `first_data` | 7.86 | 7.93 | background |
  | `startup_done` | 13.89 | 12.24 | background |

  So the feeder's 4.1 s was 0.1 s opening the store, 2.5 s syncing cats and 1.5 s waiting for a
  first poll that the model build (3.7 s under start-up load) had pushed past the budget.
- **Nothing awaited at Home Assistant's start but local work (0.30.13).** Two changes remove both:
  - the household cat sync runs in the start-up task (`_async_sync_household_cats`), after the
    alerts and before the model build. Setup only notes which sibling entries already have their
    store open (`KibbleStore.is_open`), which is what decided who syncs before: the entry that
    comes up later, both ways;
  - setup waits for the feeder's first data only when Home Assistant is already running (a new
    entry, a reload, a stack change), where it brings the entry back with its entities in place.
    While Home Assistant is starting it returns as soon as the platforms are forwarded; the
    entities appear when the poll lands, as they did at the measured start (2.9 s after setup had
    given up waiting).

  `setup_seconds` steps since 0.30.13: `store_open`, `platforms_forwarded`, `setup_returned` are
  what setup itself does; `peers_synced`, `model_built`, `first_data`, `startup_done` are
  background (`first_data` precedes `setup_returned` only when setup waited for it).

  **Result, measured at the 11:46 EST restart on 2026-12-16 (0.30.13): 0.45 s, 28th of 215**
  (0.30.11: 13.6 s and 14.2 s; 0.30.12: 4.1 s). All 143 enabled entities came up, none
  unavailable. Home Assistant's whole start was 51 s; over the day's four restarts it was 40, 47,
  49 and 51 s whatever Kibble took, so other integrations set it.

  | Step | Cat Feeder | Founty | Note |
  |---|---|---|---|
  | `store_open` | 0.37 | 0.37 | |
  | `platforms_forwarded` | 7.09 | 7.08 | wall clock; nearly all of it is waiting for shared base platforms, which Home Assistant does not count |
  | `setup_returned` | 7.09 | 7.08 | no wait after the platforms |
  | `peers_synced` | 14.35 | 14.41 | background; both stores opened within 2 ms, so both entries ran the sync |
  | `model_built` | 15.00 | 15.01 | background |
  | `first_data` | 16.37 | 16.27 | background: this is when the entities appear |
  | `startup_done` | 18.38 | 17.82 | background |

  The cat sync then took 2.5 s (one entry) and 7.3 s (both entries at once), all background. It
  asked each store for `training_embedding_counts`, which walks the whole training gallery row
  by row, only to test "more than zero", and on that answer bumped BOTH stores' training
  generations at every restart, so each device then ran a full learning pass (about 45 s, mostly
  the DINOv3 build) for a gallery that had not changed [INFERENCE: read from the code; the
  learning sensor is not recorded, so the passes were not observed].
- **The household sync does only what changed (0.30.14).** The roster is merged with one store
  job per side, and a sibling relearns only when its models were really built without this
  entry (`KibbleStore.models_lack`) and this entry has training rows (`has_training`, one
  `LIMIT 1` query). An ordinary restart relearns nothing. Rules in
  [36-ai-pipeline.md](36-ai-pipeline.md), "Learning", "Household"; tests in
  `tests/test_household_sync.py`. **Measured at the 22:35 EST restart on 2026-12-16 (0.30.14):**
  Kibble's share of the start 0.3 s (31st of 215); `peers_synced` came 0.07 s after
  `platforms_forwarded` on the Cat Feeder (was 7.3 s) and 3.2 s on Founty, whose merge waited
  behind the feeder store's own model read on that store's single thread (background, harmless).
  The Cat Feeder did not relearn (last pass 21:56, before the restart). Founty ran one pass at
  22:46, ten minutes later: 9 s, no answers, 3 newly embedded crops from CoralHub -- the embedding
  backfill reporting new data, not the sync (a sync-caused pass would rebuild the whole gallery,
  about 45 s, within two minutes of start).

Tests: `tests_ha/test_setup.py` (setup within budget with a never-answering feeder or CoralHub,
setup not waiting for the start-up sweeps, no wait for the feeder while Home Assistant is
starting, the later entry syncing the household's cats from the start-up task,
entities when the poll lands later, nothing written to the feeder meanwhile, background retry of
refused polls, unload while the poll or CoralHub is pending, the model built before the first
poll and a slow or failing build, the repair raised / kept / cleared against the real issue
registry, services/websocket refusing, stack-change reload), `tests/test_first_poll.py` (retry
back-off, queued creation, repair cleared only on first data, cancelling both tasks in order),
`tests/test_ingest.py` (the two rebuild halves) and `tests/test_coordinator_availability.py`
(the repair's threshold and wording with and without a snapshot).

## Platform-isolation reality check (defect #2)

`__init__.py`'s `_async_forward_platforms_isolated` forwards each platform on its own
`async_forward_entry_setups(entry, [platform])` call instead of one call for the whole list.
This matters because HA's own implementation batches every platform in one call under a single
`asyncio.gather(...)` **without** `return_exceptions=True` — one platform's exception fails that
whole `gather`, taking every other platform down with it. Calling it once per platform gives
each platform its own isolated `gather` (of one), so a bad import or setup bug in, say, `image.py`
no longer prevents `camera`/`button`/`sensor` from loading. This is a real, structurally-verified
fix (`tests/test_platform_isolation.py`), not a re-implementation of retry/exception handling —
it relies entirely on the fact that a single-element `gather` fails independently of any other
`gather`.

**What is genuinely NOT isolated, and why that's correct:**
- The coordinator's *first* poll is no longer part of setup at all (see "Startup" above), so
  there is no first-refresh failure to isolate: a feeder that has not answered just means no
  platform has created its entities yet, and every one of them does when it answers.
- A hard config-entry-lifecycle exception (`ConfigEntryNotReady`/`ConfigEntryAuthFailed`) raised
  from *within* a platform's own `async_setup_entry` would be caught by the broad
  `except Exception` in `_async_forward_platforms_isolated` and merely logged, not given the
  special handling HA's setup machinery would otherwise apply (e.g. triggering a retry).
  Structural note, not a live gap: none of Kibble's nine platforms do any independent I/O or
  auth in their own `async_setup_entry` — they only register entities against data the
  coordinator already fetched — so none of them currently has a code path that raises one.
- If literally every platform fails, the entry still fails setup (`ConfigEntryNotReady`) rather
  than silently loading with zero entities.

## Regression test for defect #3

`tests/test_entity_platform_rules.py` (28 tests, 139 parametrized cases) walks every entity
Kibble defines — both `EntityDescription` tuples and one-off hardcoded classes — and asserts,
among other things, that no `sensor`/`binary_sensor` entity ever carries
`EntityCategory.CONFIG`. Two tests specifically prove the check has teeth by feeding it a
synthetic instance of the exact defect shape (`EntityCategory.CONFIG` on a
`SensorEntityDescription`) and confirming it's rejected — this is the literal regression test
requested: it demonstrably fails on the shape of the shipped defect and passes on the current,
fixed entity descriptions. The same test file also caught and let this pass fix 5 previously
undetected house-rule-4 violations (`desiccant_days`, `cloud_connection`, `control_path`,
`wifi`, `wifi_signal` sensors — all `DIAGNOSTIC` but missing
`entity_registry_enabled_default=False`) that existed before this pass and had no other check.

## Quality-scale rules newly satisfied this pass

`entity-unavailable`, `log-when-unavailable`, `parallel-updates`, `action-exceptions`,
`exception-translations`, `entity-category` (regression-tested), `entity-disabled-by-default`
(regression-tested, 5 real violations fixed), `diagnostics`, `repair-issues`, and the
`devices` rule's `configuration_url` field. See `quality_scale.yaml` for the full rule-by-rule
status, including 15 rules honestly left `todo` (mostly README-content rules not verified this
session — no claim is made there either way) rather than claimed without verification.
