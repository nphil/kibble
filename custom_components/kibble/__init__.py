"""Kibble — local control for Petkit YumShare Dual feeders."""

from __future__ import annotations

import asyncio
import logging
import re

import voluptuous as vol
from homeassistant.components.camera import DOMAIN as CAMERA_DOMAIN, async_get_image
from homeassistant.const import ATTR_ENTITY_ID, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    CoreState,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .alert_manager import AlertManager
from .api import KibbleClient, KibbleCueCooldownError, KibbleError, KibbleSpeakerBusyError
from .const import (
    ATTR_AMOUNT,
    ATTR_AMOUNT2,
    ATTR_AREA,
    ATTR_CAT,
    ATTR_CLIP_NAME,
    ATTR_COUNT,
    ATTR_DAYS_LEFT,
    ATTR_EMPTY,
    ATTR_ENABLED,
    ATTR_ENTRIES,
    ATTR_ENTRY_ID,
    ATTR_FEED_ID,
    ATTR_FUR_AT_NIGHT,
    ATTR_HOPPER,
    ATTR_UNTIL,
    ATTR_HOPPER1_G,
    ATTR_HOPPER2_G,
    ATTR_HOUR,
    ATTR_ID,
    ATTR_INTERVAL_DAYS,
    ATTR_KEEP_UPLOADS,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MINUTE,
    ATTR_OFF_MS,
    ATTR_ON_MS,
    ATTR_PASSWORD,
    ATTR_PERCENT,
    ATTR_SCENE,
    ATTR_SECONDS,
    ATTR_SSID,
    ATTR_TIME,
    CONF_CORALHUB_TOKEN,
    CONF_CORALHUB_URL,
    CONF_HOST,
    CONF_PORT,
    CONF_VISION_JUDGE_MODEL,
    CONF_VISION_JUDGE_URL,
    DEFAULT_VISION_JUDGE_MODEL,
    DEFAULT_BEEP_COUNT,
    DEFAULT_BEEP_OFF_MS,
    DEFAULT_BEEP_ON_MS,
    DOMAIN,
    HOPPER_BOTH,
    HOPPERS,
    MAX_AMOUNT,
    MAX_BEEP_COUNT,
    MAX_BEEP_OFF_MS,
    MAX_BEEP_ON_MS,
    MAX_CLIP_SECONDS,
    MAX_DESICCANT_DAYS_LEFT,
    MAX_DESICCANT_INTERVAL_DAYS,
    MAX_SCHEDULE_AMOUNT,
    MAX_SCHEDULE_ENTRIES,
    MAX_SCHEDULE_SKIP,
    MIN_AMOUNT,
    MIN_BEEP_COUNT,
    MIN_BEEP_OFF_MS,
    MIN_BEEP_ON_MS,
    MIN_CLIP_SECONDS,
    MIN_DESICCANT_DAYS_LEFT,
    MIN_DESICCANT_INTERVAL_DAYS,
    MIN_SCHEDULE_AMOUNT,
    SERVICE_BEEP,
    SERVICE_CALL_CATS,
    SERVICE_CANCEL_FEED,
    SERVICE_CLEAR_TRAINING,
    SERVICE_FEED,
    SERVICE_IDENTIFY_CAT,
    SERVICE_PLAY_CLIP,
    SERVICE_RECORD_CLIP,
    SERVICE_SAVE_CLIP,
    SERVICE_SCHEDULE_ADD,
    SERVICE_SCHEDULE_CARD_ADD,
    SERVICE_SCHEDULE_CARD_EDIT,
    SERVICE_SCHEDULE_CARD_REMOVE,
    SERVICE_SCHEDULE_CARD_TOGGLE,
    SERVICE_SCHEDULE_REMOVE,
    SERVICE_SCHEDULE_SET,
    SERVICE_SCHEDULE_SET_ENABLED,
    SERVICE_SCHEDULE_SKIP,
    SERVICE_SET_DESICCANT,
    SERVICE_SET_HOPPER_LEVEL,
    SERVICE_WIFI_CONNECT,
    SETUP_BUDGET_SECONDS,
)
from .coordinator import KibbleConfigEntry, KibbleCoordinator
from .coral_client import CoralHubClient
from .coral_identity import CoralRecognizer
from .dino_identity import DinoRecognizer
from .eating_clips import ClipLinker, LocalClipRecorder
from .errors import (
    raise_agent_action_failed,
    raise_cue_cooldown,
    raise_feeder_not_ready,
    raise_speaker_busy,
)
from .ingest import IdentityEngine, Ingestor
from .judge import VisionJudge
from .splash import SplashNotifier
from .learning import LearningManager
from .media_processing import UploadRejected, crop_photo_area
from .night_fur import MIN_CONFIDENCE, EmptyViews, fur_brightness, nearest_cat, night_view
from .store import KibbleStore
from .views import KibbleClipView, KibbleMediaView, KibbleUploadAvatarView, KibbleUploadTrainingView
from .websocket import async_setup_websocket_api

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.LIGHT,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.TIME,
]

# Config-entry-only integration; `async_setup` below still exists to register the process-
# global websocket commands and HTTP view exactly once (see its own docstring), not to accept
# YAML configuration.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

FEED_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional(ATTR_HOPPER, default=HOPPER_BOTH): vol.In(HOPPERS),
        vol.Required(ATTR_AMOUNT): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_AMOUNT, max=MAX_AMOUNT)
        ),
        # Optional: a genuine per-hopper split for hopper="both". Absent means "dispense
        # `amount` from each side", exactly like every caller before this field existed.
        vol.Optional(ATTR_AMOUNT2): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_AMOUNT, max=MAX_AMOUNT)
        ),
        vol.Optional(ATTR_FEED_ID): cv.string,
    }
)

CANCEL_SCHEMA = vol.Schema({vol.Required("device_id"): cv.string})

SET_HOPPER_LEVEL_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_HOPPER): vol.In(HOPPERS),
        vol.Required(ATTR_PERCENT): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
    }
)

_SCHEDULE_AMOUNT = vol.All(
    vol.Coerce(int), vol.Range(min=MIN_SCHEDULE_AMOUNT, max=MAX_SCHEDULE_AMOUNT)
)

SCHEDULE_ENTRY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_TIME): cv.time,
        vol.Required(ATTR_HOPPER1_G): _SCHEDULE_AMOUNT,
        vol.Required(ATTR_HOPPER2_G): _SCHEDULE_AMOUNT,
        vol.Optional(ATTR_ENABLED, default=True): cv.boolean,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)

SCHEDULE_SET_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_ENTRIES): vol.All(
            cv.ensure_list, [SCHEDULE_ENTRY_SCHEMA], vol.Length(max=MAX_SCHEDULE_ENTRIES)
        ),
    }
)

SCHEDULE_ADD_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_TIME): cv.time,
        vol.Required(ATTR_HOPPER1_G): _SCHEDULE_AMOUNT,
        vol.Required(ATTR_HOPPER2_G): _SCHEDULE_AMOUNT,
        vol.Optional(ATTR_ENABLED, default=True): cv.boolean,
    }
)

SCHEDULE_REMOVE_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_ENTRY_ID): cv.string,
    }
)

SCHEDULE_SET_ENABLED_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_ENABLED): cv.boolean,
    }
)

SCHEDULE_SKIP_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("device_id"): cv.string,
            vol.Required(ATTR_ENTRY_ID): cv.string,
            vol.Exclusive(ATTR_COUNT, "skip"): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=MAX_SCHEDULE_SKIP)
            ),
            vol.Exclusive(ATTR_UNTIL, "skip"): cv.date,
        }
    ),
    cv.has_at_least_one_key(ATTR_COUNT, ATTR_UNTIL),
)

_SCHEDULE_CARD_HOUR = vol.All(vol.Coerce(int), vol.Range(min=0, max=23))
_SCHEDULE_CARD_MINUTE = vol.All(vol.Coerce(int), vol.Range(min=0, max=59))
_SCHEDULE_CARD_AMOUNT = vol.All(vol.Coerce(int), vol.Range(min=MIN_AMOUNT, max=MAX_AMOUNT))

# `dispenser-schedule-card`'s custom adapter sends exactly `{id, hour, minute, amount}`: no
# `device_id` (resolved to the only feeder when there is one), an `id` it minted itself as the
# smallest free *integer* among the ids it read back from the packed state (`null` on add when
# none parse), and integers again on edit/remove/toggle. The agent's own ids are strings
# ("daily-1725"), so the packed state exposes each entry's index instead and these services map
# an integer back to the entry at that index -- see `coordinator.resolve_card_entry_id`.
_SCHEDULE_CARD_ID = vol.Any(None, vol.Coerce(str))

SCHEDULE_CARD_ADD_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Optional(ATTR_ID): _SCHEDULE_CARD_ID,
        vol.Required(ATTR_HOUR): _SCHEDULE_CARD_HOUR,
        vol.Required(ATTR_MINUTE): _SCHEDULE_CARD_MINUTE,
        vol.Required(ATTR_AMOUNT): _SCHEDULE_CARD_AMOUNT,
    }
)

SCHEDULE_CARD_EDIT_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Required(ATTR_ID): vol.Coerce(str),
        vol.Required(ATTR_HOUR): _SCHEDULE_CARD_HOUR,
        vol.Required(ATTR_MINUTE): _SCHEDULE_CARD_MINUTE,
        vol.Required(ATTR_AMOUNT): _SCHEDULE_CARD_AMOUNT,
    }
)

SCHEDULE_CARD_REMOVE_SCHEMA = vol.Schema(
    {vol.Optional("device_id"): cv.string, vol.Required(ATTR_ID): vol.Coerce(str)}
)

SCHEDULE_CARD_TOGGLE_SCHEMA = SCHEDULE_CARD_REMOVE_SCHEMA

WIFI_CONNECT_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_SSID): cv.string,
        vol.Optional(ATTR_PASSWORD): cv.string,
    }
)

_CLIP_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _valid_clip_name(value: str) -> str:
    """Mirrors `agent/src/clips.rs`'s `valid_name` so a bad name fails fast in HA with a clear
    voluptuous error instead of a generic agent 400."""
    if value in (".", "..") or not _CLIP_NAME_RE.match(value):
        raise vol.Invalid(
            "must be 1-64 characters: letters, digits, '-', '_', '.' only, and not '.' or '..'"
        )
    return value


SAVE_CLIP_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_CLIP_NAME): vol.All(cv.string, _valid_clip_name),
        vol.Required(ATTR_MEDIA_CONTENT_ID): cv.string,
    }
)

RECORD_CLIP_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required(ATTR_CLIP_NAME): vol.All(cv.string, _valid_clip_name),
        vol.Required(ATTR_SECONDS): vol.All(
            vol.Coerce(float), vol.Range(min=MIN_CLIP_SECONDS, max=MAX_CLIP_SECONDS)
        ),
    }
)

PLAY_CLIP_SCHEMA = vol.Schema(
    {vol.Required("device_id"): cv.string, vol.Required(ATTR_CLIP_NAME): cv.string}
)

BEEP_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional(ATTR_COUNT, default=DEFAULT_BEEP_COUNT): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_BEEP_COUNT, max=MAX_BEEP_COUNT)
        ),
        vol.Optional(ATTR_ON_MS, default=DEFAULT_BEEP_ON_MS): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_BEEP_ON_MS, max=MAX_BEEP_ON_MS)
        ),
        vol.Optional(ATTR_OFF_MS, default=DEFAULT_BEEP_OFF_MS): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_BEEP_OFF_MS, max=MAX_BEEP_OFF_MS)
        ),
    }
)

CALL_CATS_SCHEMA = vol.Schema({vol.Required("device_id"): cv.string})

SET_DESICCANT_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("device_id"): cv.string,
            vol.Optional(ATTR_DAYS_LEFT): vol.All(
                vol.Coerce(int),
                vol.Range(min=MIN_DESICCANT_DAYS_LEFT, max=MAX_DESICCANT_DAYS_LEFT),
            ),
            vol.Optional(ATTR_INTERVAL_DAYS): vol.All(
                vol.Coerce(int),
                vol.Range(min=MIN_DESICCANT_INTERVAL_DAYS, max=MAX_DESICCANT_INTERVAL_DAYS),
            ),
        }
    ),
    cv.has_at_least_one_key(ATTR_DAYS_LEFT, ATTR_INTERVAL_DAYS),
)

CLEAR_TRAINING_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Required(ATTR_CAT): cv.string,
        vol.Optional(ATTR_KEEP_UPLOADS, default=False): cv.boolean,
    }
)


_PERCENT = vol.All(vol.Coerce(float), vol.Range(min=0, max=100))
_PERCENT_SIZE = vol.All(vol.Coerce(float), vol.Range(min=1, max=100))

IDENTIFY_CAT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_domain(CAMERA_DOMAIN),
        vol.Optional(ATTR_AREA): vol.Schema(
            {
                vol.Required("left"): _PERCENT,
                vol.Required("top"): _PERCENT,
                vol.Required("width"): _PERCENT_SIZE,
                vol.Required("height"): _PERCENT_SIZE,
            }
        ),
        vol.Optional(ATTR_SCENE, default=""): cv.string,
        vol.Optional(ATTR_FUR_AT_NIGHT): vol.All(
            {cv.string: vol.All(vol.Coerce(float), vol.Range(min=0, max=255))}, vol.Length(min=2)
        ),
        vol.Optional(ATTR_EMPTY, default=False): cv.boolean,
    }
)


def _entry_payload(entry: dict) -> dict:
    """Translates one validated schedule-entry dict (HA vocabulary) into kibbled's wire
    vocabulary: `hopper1_g`/`hopper2_g` -> `amount_l`/`amount_r`, `time` as `datetime.time` ->
    `"HH:MM"`."""
    payload = {
        "time": entry[ATTR_TIME].strftime("%H:%M"),
        "amount_l": entry[ATTR_HOPPER1_G],
        "amount_r": entry[ATTR_HOPPER2_G],
        "enabled": entry[ATTR_ENABLED],
    }
    if ATTR_ENTRY_ID in entry:
        payload["id"] = entry[ATTR_ENTRY_ID]
    return payload


async def _async_forward_platforms_isolated(
    hass: HomeAssistant, entry: KibbleConfigEntry, platforms: list[Platform]
) -> list[Platform]:
    """Forwards every platform in `platforms` at the same time, each on its own isolated
    `async_forward_entry_setups` call, returning whichever ones actually loaded (in the order
    given).

    One call per platform -- not one call for the whole list -- deliberately. HA's own
    implementation batches every platform passed to a single call under one
    `asyncio.gather(...)` with no `return_exceptions=True`, so one bad platform (a bad import, a
    bug in its `async_setup_entry`) fails the call it shares with every other platform. This is
    the isolation defect #2 (a removed `UnitOfSignalStrength` import taking down all 51
    entities) needed and did not have. A platform that fails is logged and skipped; the rest
    still load -- see `docs/30-quality-scale-audit.md` for exactly what is, and is not,
    achievable here.

    The calls run side by side, as HA's own batched call runs its platforms: one after another
    they made setup wait for each platform's import and base component in turn, at the moment
    Home Assistant's start-up is busiest.
    """

    async def forward(platform: Platform) -> bool:
        try:
            await hass.config_entries.async_forward_entry_setups(entry, [platform])
        except Exception:  # noqa: BLE001 -- deliberately broad, see docstring
            _LOGGER.exception(
                "Setting up the %s platform failed; other Kibble platforms still loaded",
                platform,
            )
            return False
        return True

    results = await asyncio.gather(*(forward(platform) for platform in platforms))
    return [platform for platform, ok in zip(platforms, results, strict=True) if ok]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Component-level setup, run exactly once regardless of how many feeders are configured
    -- registers the `kibble/*` websocket commands (`websocket.py`) and the
    `/api/kibble/{entry_id}/media|clip/*` HTTP views (`views.py`), both process-global and
    entry-independent. Doing this per-entry (in `async_setup_entry` below) would try to
    register the same command/route more than once for a second feeder."""
    async_setup_websocket_api(hass)
    hass.http.register_view(KibbleMediaView())
    hass.http.register_view(KibbleUploadTrainingView())
    hass.http.register_view(KibbleUploadAvatarView())
    hass.http.register_view(KibbleClipView())
    return True


def _shared_option(hass: HomeAssistant, entry: KibbleConfigEntry, key: str, default: str = "") -> str:
    """Reads an AI/recognizer option from `entry`, falling back to any sibling Kibble entry
    when blank so adding a second device (e.g. Founty) automatically inherits CoralHub & Vision Judge."""
    own = (entry.options.get(key) or "").strip()
    if own:
        return own
    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id == entry.entry_id:
            continue
        val = (other.options.get(key) or "").strip()
        if val:
            return val
    return default


def _peer_coordinators(hass: HomeAssistant, entry_id: str) -> list[KibbleCoordinator]:
    peers: list[KibbleCoordinator] = []
    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id == entry_id:
            continue
        coord = getattr(other, "runtime_data", None)
        if isinstance(coord, KibbleCoordinator):
            peers.append(coord)
    return peers


#: Unique-id suffixes of sensors that no longer exist (1.1 -> 1.2): the vendor bowl score and the
#: per-hopper calibration states built on it.
_REMOVED_SENSOR_SUFFIXES = (
    "_bowl_fill",
    "_bowl_fill_calibration_hopper_1",
    "_bowl_fill_calibration_hopper_2",
)


async def async_migrate_entry(hass: HomeAssistant, entry: KibbleConfigEntry) -> bool:
    """Runs once per entry, only when its stored version is older than `config_flow.py`'s:
    removes the registry entries of removed sensors, which would otherwise stay "unavailable"
    for ever."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == Platform.SENSOR and entity.unique_id.endswith(
                _REMOVED_SENSOR_SUFFIXES
            ):
                registry.async_remove(entity.entity_id)
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: KibbleConfigEntry) -> bool:
    """Set up one feeder, returning within `SETUP_BUDGET_SECONDS` however the feeder is doing --
    and without waiting for the feeder at all while Home Assistant itself is starting.

    What setup does itself is local and bounded: build the objects, open the SQLite store,
    forward every platform. Everything that waits on something else runs in a task the entry
    owns (`_async_finish_setup`): the household cat sync with the other Kibble entries, the
    cat-recognition model (its build grows with the square of the training set), CoralHub (a
    network round trip, started from that task), and the feeder's first poll.

    Once Home Assistant is running (a new entry, a reload, a stack change) setup waits for that
    task's first data for what is left of the budget: if it lands in time, setup returns with
    every entity in place. While Home Assistant is starting, setup does not wait: the only thing
    waiting for it to return then is Home Assistant's own start, and the model build alone
    outlasts the budget (first data 7.9 s after setup began at a real restart), so the wait
    bought nothing. Either way the entities that need the poll's answer (every platform's,
    through `entity.async_when_data_ready`) are created when it lands, the entity registry's
    restored/unavailable placeholders stand in until then, and the services and websocket
    commands say the feeder has not replied yet. A feeder that has not answered no longer raises
    `ConfigEntryNotReady` -- the task keeps trying, and Home Assistant's own retry delay would
    only postpone the recovery. See coordinator.py's module docstring, "The first poll runs in
    the background".

    Platform setup is isolated per-platform by `_async_forward_platforms_isolated` (see its own
    docstring). If every platform fails there is nothing this entry usefully provides, so that
    case still fails setup outright.
    """
    started = hass.loop.time()
    client = KibbleClient(
        async_get_clientsession(hass), entry.data[CONF_HOST], entry.data[CONF_PORT]
    )
    store = KibbleStore(hass, entry.entry_id)
    store.set_peer_stores_provider(lambda: [c.store for c in _peer_coordinators(hass, entry.entry_id)])
    coralhub_url = _shared_option(hass, entry, CONF_CORALHUB_URL)
    coral_recognizer: CoralRecognizer | None = None
    dino_recognizer: DinoRecognizer | None = None
    if coralhub_url:
        coralhub_token = _shared_option(hass, entry, CONF_CORALHUB_TOKEN)
        coralhub_client = CoralHubClient(hass, coralhub_url, coralhub_token)
        coral_recognizer = CoralRecognizer(hass, store, coralhub_client)
        # Its own client: a CoralHub without the DINOv3 model must only silence DINOv3, never
        # make the Coral recognizer think CoralHub is down.
        dino_recognizer = DinoRecognizer(hass, store, CoralHubClient(hass, coralhub_url, coralhub_token))
    engine = IdentityEngine(hass, store, coral_recognizer, dino_recognizer)
    clip_linker = ClipLinker(hass, entry, store)
    local_recorder = LocalClipRecorder(hass, store.media_dir)
    vision_judge = VisionJudge(
        hass,
        entry,
        store,
        base_url=_shared_option(hass, entry, CONF_VISION_JUDGE_URL),
        model=_shared_option(hass, entry, CONF_VISION_JUDGE_MODEL, DEFAULT_VISION_JUDGE_MODEL),
    )
    ingestor = Ingestor(
        hass,
        entry.entry_id,
        client,
        store,
        engine,
        clip_linker,
        vision_judge,
        local_recorder=local_recorder,
    )
    coordinator = KibbleCoordinator(hass, entry, client, store, engine, ingestor)
    ingestor.coordinator = coordinator
    ingestor.splash_notifier = SplashNotifier(hass, entry, store)
    entry.async_on_unload(ingestor.splash_notifier.cancel)
    vision_judge.coordinator = coordinator
    # The learning job (`learning.py`): the store tells it whenever the training gallery changes,
    # so a label never waits for -- or has to ask for -- a relearn. Also notifies sibling Kibble
    # entries (e.g. Feeder <-> Founty) when human answers increase, without waking peers on
    # every background auto-learn photo.
    learning = LearningManager(
        hass,
        entry.entry_id,
        store,
        engine,
        retention_cutoff=coordinator.retention_cutoff,
        refresh_snapshot=coordinator.async_refresh_identity_snapshot,
    )
    coordinator.learning = learning

    last_notified_answers = 0

    def _on_gallery_changed(gen: int, answers: int) -> None:
        nonlocal last_notified_answers
        learning.notify(gen, answers)
        if store.consume_peer_notify_suppressed():
            last_notified_answers = max(last_notified_answers, answers)
            return
        if answers <= last_notified_answers:
            return
        last_notified_answers = answers
        for peer in _peer_coordinators(hass, entry.entry_id):
            if peer.learning is not None:
                hass.async_create_task(peer.store.async_touch_training_generation(notify_peers=False))

    store.set_learning_listener(_on_gallery_changed)
    if coral_recognizer is not None:
        # Wired post-construction -- same chicken-and-egg reason `ingestor.coordinator`/
        # `vision_judge.coordinator` are: a batch of freshly backfilled centroids marks the
        # gallery changed (`CoralRecognizer.async_backfill`'s own docstring), and the learning
        # job then rebuilds the models.
        coral_recognizer.on_progress = store.async_touch_training_generation
    if dino_recognizer is not None:
        dino_recognizer.on_progress = store.async_touch_training_generation
    entry.runtime_data = coordinator
    await coordinator.async_setup_store()
    coordinator.mark_setup("store_open")
    # Started by `_async_finish_setup`, off the setup path: it reads its saved state first.
    coordinator.alerts = AlertManager(hass, coordinator)
    entry.async_on_unload(coordinator.alerts.async_stop)
    last_notified_answers = (await store.async_learning_state())["answers"]
    # Which sibling Kibble entries are already up decides who syncs the household's cats: the
    # entry that comes up later does, both ways. The sync itself runs in `_async_finish_setup`,
    # off the setup path (2.5 s at a real restart, while Home Assistant's start was busiest).
    household_peers = [
        peer for peer in _peer_coordinators(hass, entry.entry_id) if peer.store.is_open
    ]

    loaded = await _async_forward_platforms_isolated(hass, entry, PLATFORMS)
    coordinator.loaded_platforms = loaded
    coordinator.mark_setup("platforms_forwarded")
    if not loaded:
        raise ConfigEntryNotReady("No Kibble platform could be set up; see the log above")

    _async_register_services(hass)
    # Everything `_async_finish_setup` starts is torn down here on unload (and the push socket
    # also on HA stop -- wled's pattern); each of these is safe to run if it never got that far.
    entry.async_on_unload(coordinator.async_cancel_push)
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, coordinator.async_stop_push)
    )
    entry.async_on_unload(clip_linker.async_cancel)
    entry.async_on_unload(local_recorder.async_cancel)
    entry.async_on_unload(vision_judge.async_cancel)

    # Resolved by `_async_finish_setup` once the first poll has landed and its entities exist:
    # that is all setup ever waits for. The start-up sweeps that follow are not setup's business.
    first_data: asyncio.Future[None] = hass.loop.create_future()
    startup = entry.async_create_background_task(
        hass,
        _async_finish_setup(
            hass, entry, coordinator, clip_linker, vision_judge, coral_recognizer, first_data,
            household_peers,
        ),
        name="kibble first poll and start-up",
    )
    coordinator.startup_task = startup
    if hass.state is CoreState.running:
        # A new entry, a reload or a stack change: give the feeder what is left of the budget,
        # so the entry normally comes back with its entities in place. Not while Home Assistant
        # itself is starting -- see the docstring.
        await asyncio.wait(
            {startup, first_data},
            timeout=max(0.0, SETUP_BUDGET_SECONDS - (hass.loop.time() - started)),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not first_data.done() and not startup.done():
            _LOGGER.info(
                "Kibble's start-up (cat-recognition model, then the feeder's first poll) has not "
                "finished within the %.0f s setup budget; carrying on in the background -- the "
                "feeder's entities appear as soon as it answers",
                SETUP_BUDGET_SECONDS,
            )
    coordinator.mark_setup("setup_returned")
    return True


async def _async_sync_household_cats(
    entry: KibbleConfigEntry, store: KibbleStore, peers: list[KibbleCoordinator]
) -> None:
    """Joins this entry to the household of sibling Kibble entries (`peers`, those whose store
    was open when this one opened):

    - the cat roster -- names and coat descriptions -- is merged both ways, one store job per
      side, so Feeder and Founty share one roster whichever comes up first;
    - a peer whose recognition models were built without this entry's training gallery (it was
      up before this store opened: `KibbleStore.models_lack`) is told to relearn, through its
      persisted training generation. Nothing else is: this entry builds its own models after
      this, from the pooled gallery, and a peer that has not built yet will include it. So an
      ordinary restart, where every store opens before any model is built, relearns nothing.

    A peer whose store has closed since (it was unloaded) is skipped; any other failure is
    logged as a warning with its traceback and the next peer is still synced."""
    if not peers:
        return
    own_training: bool | None = None
    for peer in peers:
        if not peer.store.is_open:
            continue
        try:
            gained_self = await store.async_merge_cat_roster(await peer.store.async_cat_roster())
            gained_peer = await peer.store.async_merge_cat_roster(await store.async_cat_roster())
            if gained_peer > 0:
                await peer.async_refresh_identity_snapshot()
            if gained_self > 0 or gained_peer > 0:
                _LOGGER.info(
                    "Kibble synced household cats between %s and %s (+%d / +%d)",
                    entry.title, peer.entry.title, gained_self, gained_peer,
                )
            if peer.learning is None or not peer.store.models_lack(store.entry_id):
                continue
            if own_training is None:
                own_training = await store.async_has_training()
            if own_training:
                await peer.store.async_touch_training_generation(notify_peers=False)
        except Exception:  # noqa: BLE001 -- one peer must not stop the entry's start-up
            _LOGGER.warning(
                "Kibble could not sync the household's cats with %s", peer.entry.title, exc_info=True
            )


async def _async_finish_setup(
    hass: HomeAssistant,
    entry: KibbleConfigEntry,
    coordinator: KibbleCoordinator,
    clip_linker: ClipLinker,
    vision_judge: VisionJudge,
    coral_recognizer: CoralRecognizer | None,
    first_data: asyncio.Future[None] | None = None,
    household_peers: list[KibbleCoordinator] | None = None,
) -> None:
    """Everything setup would otherwise wait for, as a task the entry owns, in this order: the
    alerts (`alert_manager.py`; they read their saved state, then judge every minute whatever
    the feeder does), the household cat sync with `household_peers`
    (`_async_sync_household_cats`), the cat-recognition model, the learning job (it resumes any
    pass a restart interrupted), CoralHub's own start-up (a task of its own, started here,
    running beside the poll), the first full poll (retried until the feeder answers), the
    entities that need its answer, and the start-up work that needs a snapshot. Cancelled by
    `async_unload_entry`, and by Home Assistant when it stops.

    `first_data` is resolved once the poll has landed and its entities, the push channel and
    retention are in place: `async_setup_entry` waits for that (within its budget, and only once
    Home Assistant is running) and for nothing after it. `KibbleCoordinator.setup_seconds` (in
    diagnostics) records when each step finished.

    The cat sync and the model come before the poll because the first poll schedules the first
    ingest, and a verdict is silently skipped while there is no model -- it has to exist by
    then, built from the synced roster, exactly as when setup did both before the poll. A build
    that fails is logged and start-up goes on: the feeder, its schedule and its feed buttons
    matter more than cat recognition, and any later rebuild (every training change runs one)
    retries it."""
    if coordinator.alerts is not None:
        try:
            await coordinator.alerts.async_start()
        except Exception:  # noqa: BLE001 -- the feeder itself must still come up
            _LOGGER.exception(
                "Starting Kibble's alerts failed; a missed meal or a fall back to the backup "
                "software is not reported until the next restart"
            )
    await _async_sync_household_cats(entry, coordinator.store, household_peers or [])
    coordinator.mark_setup("peers_synced")
    # Fills any blank cat coat description (Contract 3), as its own background task -- a
    # busy-model deferral (docs/40-vision-judge.md) can take up to an hour. Started after the
    # household sync (which may bring descriptions) and before the first poll, so the very first
    # verdicts have a chance to see real descriptions instead of blank roster lines.
    entry.async_create_background_task(
        hass, vision_judge.ensure_descriptions(), name="kibble vision judge descriptions"
    )
    try:
        await coordinator.engine.async_rebuild_histogram()
    except Exception:  # noqa: BLE001 -- deliberately broad, see docstring
        _LOGGER.exception(
            "Building Kibble's cat-recognition model failed; cats are not recognised until a "
            "later rebuild (any training change runs one) succeeds"
        )
    coordinator.mark_setup("model_built")
    if coordinator.learning is not None:
        try:
            await coordinator.learning.async_start()
        except Exception:  # noqa: BLE001 -- labels are still saved without it
            _LOGGER.exception(
                "Starting Kibble's learning job failed; labels are still saved, but nothing "
                "learns from them until the next restart"
            )
    if coral_recognizer is not None:
        coordinator.coral_task = entry.async_create_background_task(
            hass,
            _async_coral_startup(coordinator.engine, coordinator.store, coral_recognizer),
            name="kibble coral model rebuild and embedding backfill",
        )
    await coordinator.async_poll_until_first_data()
    if hass.is_stopping:
        # The stop event has already come and gone; a push socket opened now would outlive it.
        return
    if entry.state is not ConfigEntryState.SETUP_IN_PROGRESS:
        _LOGGER.info("The feeder answered its first poll; creating its entities")
    coordinator.async_run_first_data_callbacks()

    # Local push: started only after the poll above proved the HTTP API and every platform
    # exists to receive frames. Torn down on unload and on HA stop (see `async_setup_entry`).
    coordinator.async_start_push()
    entry.async_on_unload(coordinator.async_start_retention())
    coordinator.mark_setup("first_data")
    if first_data is not None and not first_data.done():
        first_data.set_result(None)
    # The two restart-survival sweeps are best-effort: nothing is waiting on them any more, so
    # a failure in one is logged and must not stop the other.
    #  - `clip_linker`: relinks every closed eat session from the last `RELINK_LOOKBACK_S` that
    #    still has no clip.
    #  - `vision_judge` (docs/40-vision-judge.md, item 4): re-offers every still-eligible closed
    #    event from the last 48h to the judge, since the in-memory debounce/schedule map is lost
    #    on every restart.
    for sweep in (clip_linker.async_relink_recent, vision_judge.async_backfill_eligible):
        try:
            await sweep()
        except Exception:  # noqa: BLE001 -- deliberately broad, see above
            _LOGGER.exception("A Kibble start-up sweep failed (%s)", sweep.__qualname__)
    coordinator.mark_setup("startup_done")


async def _async_coral_startup(
    engine: IdentityEngine, store: KibbleStore, recognizer: CoralRecognizer
) -> None:
    """CoralHub's half of start-up, in a task of its own so that neither setup nor the first poll
    ever waits for it: the recognizer's health check and bounded embedding batch
    (`IdentityEngine.async_rebuild_coral`), then the unbounded embedding backfill
    (docs/41-coral-recognition.md), in the order setup always ran them. Until the rebuild
    succeeds -- or for as long as CoralHub is down -- the histogram recognizer answers, exactly
    as it does for any CoralHub outage; a rebuild that fails marks the gallery changed so the
    learning job keeps retrying it with its backoff. Cancelled first thing on unload
    (`KibbleCoordinator.async_cancel_startup`), before the store it reads is closed."""
    try:
        error = await engine.async_rebuild_coral()
    except Exception as err:  # noqa: BLE001 -- the backfill below keeps its own retry loop going
        _LOGGER.exception(
            "Building Kibble's CoralHub recognition model failed; the histogram recognizer "
            "stays in charge until a later rebuild succeeds"
        )
        error = str(err) or type(err).__name__
    if error is not None:
        await store.async_touch_training_generation()
    # DINOv3 (docs/36-ai-pipeline.md): the primary recognizer once its model is built; it embeds
    # the gallery in the background beside the Coral backfill, and until it is ready the Coral
    # recognizer answers.
    await asyncio.gather(recognizer.async_backfill(), engine.async_dino_startup())


async def async_unload_entry(hass: HomeAssistant, entry: KibbleConfigEntry) -> bool:
    coordinator = entry.runtime_data
    # First of all: a first-poll task still running could land its poll after the platforms
    # below are unloaded and create entities for platforms that no longer exist.
    await coordinator.async_cancel_startup()
    unloaded = await hass.config_entries.async_unload_platforms(
        entry, coordinator.loaded_platforms
    )
    if unloaded:
        # Before the store: `async_on_unload` callbacks only run after this function.
        await coordinator.ingestor.vision_judge.async_cancel()
        await coordinator.store.async_close()
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: KibbleConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow the UI to delete a `kibble` device only once it is no longer the entry's live
    feeder. Every kibble device's identifier is `(DOMAIN, serial)` (`entity.py`'s
    `KibbleEntity`); the live feeder's serial is the config entry's own unique id
    (`config_flow.py` sets it to `state.serial` at setup, stable across reboots and address
    changes). A device that does not carry that identifier -- an orphan from an earlier,
    since-replaced serial, or a stale duplicate registration -- is safe to remove; the device
    this entry actually represents never is."""
    return not any(
        domain == DOMAIN and identifier == entry.unique_id
        for domain, identifier in device.identifiers
    )


def _coordinator_for_device(hass: HomeAssistant, device_id: str | None) -> KibbleCoordinator:
    """The coordinator a service call targets (see `_find_coordinator_for_device`), once its
    feeder has answered its first poll. Until then `coordinator.data` is `None` (see
    `async_setup_entry`) and every service reads or acts through that snapshot, so the call is
    refused here, once, with a message that says why."""
    coordinator = _find_coordinator_for_device(hass, device_id)
    if coordinator.data is None:
        raise_feeder_not_ready(coordinator.entry.title)
    return coordinator


def _find_coordinator_for_device(
    hass: HomeAssistant, device_id: str | None
) -> KibbleCoordinator:
    """Resolve a service call's target device to its coordinator. No `device_id` (the schedule
    card's adapter never sends one) resolves to the only loaded feeder; with several set up the
    caller has to say which."""
    loaded = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]
    if device_id is None:
        if len(loaded) == 1:
            return loaded[0].runtime_data
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="device_required",
            translation_placeholders={"count": str(len(loaded))},
        )
    registry = er.async_get(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        entries = er.async_entries_for_config_entry(registry, entry.entry_id)
        if any(e.device_id == device_id for e in entries):
            return entry.runtime_data
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="unknown_device",
        translation_placeholders={"device_id": device_id},
    )


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_FEED):
        return

    async def handle_feed(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_feed(
                call.data[ATTR_HOPPER],
                call.data[ATTR_AMOUNT],
                call.data.get(ATTR_FEED_ID),
                amount2=call.data.get(ATTR_AMOUNT2),
            )
        except Exception as err:
            # Broader than the other handlers on purpose: a failed feed can now come from
            # either transport (KibbleError from Wi-Fi, or the BLE fallback's own exception
            # type from `custom_components/kibble/ble.py`) -- see `async_feed_with_fallback`.
            # The cause is preserved (`from err`) so the specific failure is still in the log.
            raise_agent_action_failed("Feed", err)

    async def handle_cancel(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_cancel_feed()
        except KibbleError as err:
            raise_agent_action_failed("Cancel", err)

    async def handle_set_hopper_level(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_set_hopper_level(call.data[ATTR_HOPPER], call.data[ATTR_PERCENT])
        except KibbleError as err:
            raise_agent_action_failed("Set hopper level", err)

    async def handle_schedule_set(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        entries = [_entry_payload(e) for e in call.data[ATTR_ENTRIES]]
        try:
            await coordinator.async_schedule_set(entries)
        except KibbleError as err:
            raise_agent_action_failed("Schedule replace", err)

    async def handle_schedule_add(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_schedule_add(
                call.data[ATTR_TIME].strftime("%H:%M"),
                call.data[ATTR_HOPPER1_G],
                call.data[ATTR_HOPPER2_G],
                call.data[ATTR_ENABLED],
            )
        except KibbleError as err:
            raise_agent_action_failed("Schedule add", err)

    async def handle_schedule_remove(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_schedule_remove(call.data[ATTR_ENTRY_ID])
        except KibbleError as err:
            raise_agent_action_failed("Schedule remove", err)

    async def handle_schedule_set_enabled(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_schedule_set_enabled(
                call.data[ATTR_ENTRY_ID], call.data[ATTR_ENABLED]
            )
        except KibbleError as err:
            raise_agent_action_failed("Schedule set-enabled", err)

    async def handle_schedule_skip(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        until = call.data.get(ATTR_UNTIL)
        try:
            await coordinator.async_schedule_skip(
                call.data[ATTR_ENTRY_ID],
                count=call.data.get(ATTR_COUNT),
                until=until.isoformat() if until is not None else None,
            )
        except KibbleError as err:
            raise_agent_action_failed("Schedule skip", err)

    async def handle_schedule_card_add(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data.get("device_id"))
        time_str = f"{call.data[ATTR_HOUR]:02d}:{call.data[ATTR_MINUTE]:02d}"
        try:
            await coordinator.async_schedule_card_add(time_str, call.data[ATTR_AMOUNT])
        except KibbleError as err:
            raise_agent_action_failed("Schedule card add", err)

    async def handle_schedule_card_edit(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data.get("device_id"))
        time_str = f"{call.data[ATTR_HOUR]:02d}:{call.data[ATTR_MINUTE]:02d}"
        try:
            await coordinator.async_schedule_card_edit(
                call.data[ATTR_ID], time_str, call.data[ATTR_AMOUNT]
            )
        except KibbleError as err:
            raise_agent_action_failed("Schedule card edit", err)

    async def handle_schedule_card_remove(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data.get("device_id"))
        try:
            await coordinator.async_schedule_card_remove(call.data[ATTR_ID])
        except KibbleError as err:
            raise_agent_action_failed("Schedule card remove", err)

    async def handle_schedule_card_toggle(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data.get("device_id"))
        try:
            await coordinator.async_schedule_card_toggle(call.data[ATTR_ID])
        except KibbleError as err:
            raise_agent_action_failed("Schedule card toggle", err)

    async def handle_wifi_connect(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_wifi_connect(
                call.data[ATTR_SSID], call.data.get(ATTR_PASSWORD)
            )
        except KibbleError as err:
            raise_agent_action_failed("Wi-Fi connect", err)

    async def handle_save_clip(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_save_clip(
                call.data[ATTR_CLIP_NAME], call.data[ATTR_MEDIA_CONTENT_ID]
            )
        except KibbleError as err:
            raise_agent_action_failed("Save clip", err)

    async def handle_record_clip(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_record_clip(
                call.data[ATTR_CLIP_NAME], call.data[ATTR_SECONDS]
            )
        except KibbleError as err:
            raise_agent_action_failed("Record clip", err)

    async def handle_play_clip(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_play_clip(call.data[ATTR_CLIP_NAME])
        except KibbleSpeakerBusyError as err:
            raise_speaker_busy(err)
        except KibbleError as err:
            raise_agent_action_failed("Play clip", err)

    async def handle_beep(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_beep(
                count=call.data[ATTR_COUNT],
                on_ms=call.data[ATTR_ON_MS],
                off_ms=call.data[ATTR_OFF_MS],
            )
        except KibbleError as err:
            raise_agent_action_failed("Beep", err)

    async def handle_call_cats(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data["device_id"])
        try:
            await coordinator.async_call_cats()
        except KibbleCueCooldownError as err:
            raise_cue_cooldown(err)
        except KibbleError as err:
            raise_agent_action_failed("Call the cats", err)

    async def handle_set_desiccant(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data.get("device_id"))
        try:
            await coordinator.async_set_desiccant(
                days_left=call.data.get(ATTR_DAYS_LEFT),
                interval_days=call.data.get(ATTR_INTERVAL_DAYS),
            )
        except KibbleError as err:
            raise_agent_action_failed("Set desiccant", err)

    async def handle_clear_training(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data.get("device_id"))
        cat = call.data[ATTR_CAT]
        target = None if cat == "all" else cat
        if target is not None and not await coordinator.store.async_cat_exists(target):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_cat",
                translation_placeholders={"cat": target},
            )
        await coordinator.store.async_clear_training(target, keep_uploads=call.data[ATTR_KEEP_UPLOADS])
        coordinator.async_schedule_identity_refresh()

    empty_views = EmptyViews()

    async def handle_identify_cat(call: ServiceCall) -> ServiceResponse:
        judge = next(
            (
                entry.runtime_data.ingestor.vision_judge
                for entry in hass.config_entries.async_loaded_entries(DOMAIN)
                if entry.runtime_data.ingestor.vision_judge.enabled
            ),
            None,
        )
        cats, learn = call.data.get(ATTR_FUR_AT_NIGHT), call.data[ATTR_EMPTY]
        if judge is None and not cats and not learn:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_vision_judge")
        image = await async_get_image(hass, call.data[ATTR_ENTITY_ID])
        area = call.data.get(ATTR_AREA)
        try:
            photo = await hass.async_add_executor_job(crop_photo_area, image.content, area)
        except UploadRejected as err:
            raise_agent_action_failed("Identify cat", err)

        no_answer = {
            "answered": False, "cat_present": None, "cat": None, "confidence": None, "reason": None, "brightness": None,
        }
        if cats or learn:
            place = (call.data[ATTR_ENTITY_ID], tuple(sorted((area or {}).items())))
            view = await hass.async_add_executor_job(night_view, photo)
            if learn:
                if view is not None:
                    empty_views.remember(place, view)
                return no_answer
            if view is not None and (empty := empty_views.usual(place, view)) is not None:
                brightness = await hass.async_add_executor_job(fur_brightness, view, empty)
                if brightness is None:
                    return {**no_answer, "answered": True, "cat_present": False, "reason": "Looks as empty as usual"}
                name, confidence = nearest_cat(brightness, cats)
                return {
                    "answered": True,
                    "cat_present": True,
                    "cat": name if confidence >= MIN_CONFIDENCE else None,
                    "confidence": round(confidence, 2),
                    "reason": f"Night picture, fur brightness {brightness:.0f}",
                    "brightness": round(brightness),
                }

        if judge is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_vision_judge")
        verdict = await judge.async_identify_photo(photo, call.data[ATTR_SCENE])
        if verdict is None:
            return no_answer
        named = verdict.cat_present and not verdict.multiple_cats and verdict.cat not in ("none", "unknown")
        return {
            "answered": True,
            "cat_present": verdict.cat_present,
            "cat": verdict.cat if named else None,
            "confidence": verdict.confidence,
            "reason": verdict.reason,
            "brightness": None,
        }

    hass.services.async_register(DOMAIN, SERVICE_FEED, handle_feed, FEED_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CANCEL_FEED, handle_cancel, CANCEL_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_SET_HOPPER_LEVEL, handle_set_hopper_level, SET_HOPPER_LEVEL_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SCHEDULE_SET, handle_schedule_set, SCHEDULE_SET_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SCHEDULE_ADD, handle_schedule_add, SCHEDULE_ADD_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SCHEDULE_REMOVE, handle_schedule_remove, SCHEDULE_REMOVE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SCHEDULE_SET_ENABLED,
        handle_schedule_set_enabled,
        SCHEDULE_SET_ENABLED_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SCHEDULE_SKIP, handle_schedule_skip, SCHEDULE_SKIP_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SCHEDULE_CARD_ADD, handle_schedule_card_add, SCHEDULE_CARD_ADD_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SCHEDULE_CARD_EDIT, handle_schedule_card_edit, SCHEDULE_CARD_EDIT_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SCHEDULE_CARD_REMOVE,
        handle_schedule_card_remove,
        SCHEDULE_CARD_REMOVE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SCHEDULE_CARD_TOGGLE,
        handle_schedule_card_toggle,
        SCHEDULE_CARD_TOGGLE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_WIFI_CONNECT, handle_wifi_connect, WIFI_CONNECT_SCHEMA
    )
    hass.services.async_register(DOMAIN, SERVICE_SAVE_CLIP, handle_save_clip, SAVE_CLIP_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_RECORD_CLIP, handle_record_clip, RECORD_CLIP_SCHEMA
    )
    hass.services.async_register(DOMAIN, SERVICE_PLAY_CLIP, handle_play_clip, PLAY_CLIP_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_BEEP, handle_beep, BEEP_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CALL_CATS, handle_call_cats, CALL_CATS_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_SET_DESICCANT, handle_set_desiccant, SET_DESICCANT_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_TRAINING, handle_clear_training, CLEAR_TRAINING_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_IDENTIFY_CAT,
        handle_identify_cat,
        IDENTIFY_CAT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
