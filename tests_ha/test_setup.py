"""Real-Home-Assistant integration smoke test for the pipeline-v2 rebuild.

Runs `custom_components/kibble` against a real `homeassistant` core via
pytest-homeassistant (`python -m pytest tests_ha`; setup is in the README's Development section)
-- the only place `__init__.py`, `config_flow.py`, `coordinator.py`, `websocket.py` and every
entity platform file actually execute against real Home Assistant before a live deploy.

No network is used anywhere. `KibbleClient` is patched at the `_request`/`_get_bytes` level --
the only two methods that ever touch `aiohttp` -- so every dataclass parser (`FeederState.
from_json`, `DetectionEvent.from_json`, ...) still runs for real against a canned but
realistic agent response built from api.py's own documented shapes. The agent's separate local
push channel (`push.py`, a raw WebSocket the coordinator dials on its own) is patched to report
itself unsupported so the coordinator falls back to (already-patched) polling instead of ever
opening a real socket -- pytest-socket is active in this environment and blocks any real
socket a gap in either patch would otherwise reach for.
"""

from __future__ import annotations

import asyncio
import io
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
import voluptuous as vol
from homeassistant.components.camera import Image as CameraImage
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from PIL import Image
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

import custom_components.kibble as kibble_mod
import custom_components.kibble.coordinator as coordinator_mod
import custom_components.kibble.crop_geometry as crop_geometry_mod
from custom_components.kibble import PLATFORMS
from custom_components.kibble.api import KibbleClient, KibbleConnectionError, KibbleNotFoundError
from custom_components.kibble.const import (
    CONF_CORALHUB_URL,
    CONF_ENABLE_SCHEDULE_WRITES,
    CONF_HOST,
    CONF_PORT,
    CONF_RETENTION_DAYS,
    CONF_STREAM_ENTITY,
    DOMAIN,
    HOPPER_BOTH,
    ISSUE_FEEDER_UNRESPONSIVE,
    ISSUE_FEEDER_UNRESPONSIVE_SINCE_START,
    SERVICE_FEED,
    SERVICE_SET_DESICCANT,
    SETUP_BUDGET_SECONDS,
)
from custom_components.kibble.coral_client import CoralHubClient
from custom_components.kibble.ingest import IdentityEngine
from custom_components.kibble.judge import Verdict
from custom_components.kibble.learning import LearningManager
from custom_components.kibble.push import KibblePushUnsupported
from custom_components.kibble.store import DeviceIdentitySummary, KibbleStore

# The real production entry id this will eventually run against (per the assignment).
ENTRY_ID = "01M2HWYNKK5HMBR0J4J62XP5S2"
SECOND_ENTRY_ID = "01M2HWYNKK5HMBR0J4J62XSECN"
# TEST-NET-1 (RFC 5737): guaranteed non-routable, deliberately distinct from the real feeder
# (192.168.1.85) and the real HA host (192.168.1.146) -- nothing here is ever meant to resolve.
HOST = "192.0.2.85"
PORT = 8765
SERIAL = "KIBBLE-TEST-0001"
CAT_NAME = "Kitty"
CAT_SLUG = "kitty"


def _jpeg_bytes(color: tuple[int, int, int]) -> bytes:
    """A tiny, real, Pillow-decodable JPEG -- not a hand-rolled fixture. `identity.
    features_from` runs its real appearance-descriptor pipeline against these bytes."""
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="JPEG")
    return buf.getvalue()


def _embedding_bytes(seed: int) -> bytes:
    """512 little-endian float32 -- exactly `identity.FACE_EMB_BYTES`/docs/36-ai-pipeline.md's
    "512 little-endian f32, L2-normalised" device embedding shape."""
    rng = np.random.default_rng(seed)
    vec = rng.standard_normal(512).astype("<f4")
    vec /= np.linalg.norm(vec)
    return vec.tobytes()


def _sample_json(k: int, t: int, prefix: str) -> dict[str, Any]:
    """One docs/36-ai-pipeline.md-shaped `samples[]` entry: a usable box (>=4% of frame,
    nowhere near the edge) with both a body and a face crop, so `store.pick_thumb` always
    has something to choose and `identity.features_from` gets real bytes for every field."""
    return {
        "k": k,
        "t": t,
        "box": [0.3, 0.3, 0.7, 0.7],
        "score": 0.93,
        "body": f"{prefix}-body.jpg",
        "face": {"jpeg": f"{prefix}-face.jpg", "emb": f"{prefix}-face.emb", "score": 0.81},
    }


class FakeFeeder:
    """An in-memory stand-in for one real LibreFeed or vendor agent's HTTP surface: every
    route `_fetch_all`, `ingest.py` and `websocket.py`'s own live `client.spool_stats()` call
    touch, built from api.py's documented request/response shapes -- never a loosened subset.

    Two events: a closed "eat" (`event_id=101`) and a still-open "visit" (`event_id=102`,
    more recent) -- both timestamped early today (local time) so `KibbleCatMealsTodaySensor`'s
    "since local midnight" filter and the store's 48h `recent_meals` window both include them
    regardless of what time this test happens to run.

    `stack`: what `GET /mode`'s `running` reports -- "librefeed" (default) or "vendor". Drives
    `stacks.detect_stack`/`applies_to`, so a "vendor" feeder must never create a
    LibreFeed-only entity (`docs/37-hopper-level.md`'s hopper buttons/sensors, among others).
    """

    def __init__(self, *, stack: str = "librefeed") -> None:
        self.stack = stack
        today = int(dt_util.start_of_local_day().timestamp())
        self.feed_ts = today + 15
        self.eat_ts = today + 30
        self.visit_ts = today + 90  # newer than eat_ts -> becomes last_seen once labelled

        self.assets: dict[str, bytes] = {
            "e101-scene.jpg": _jpeg_bytes((10, 10, 10)),
            "e101-s1-body.jpg": _jpeg_bytes((200, 150, 100)),
            "e101-s1-face.jpg": _jpeg_bytes((180, 140, 90)),
            "e101-s1-face.emb": _embedding_bytes(101),
            "e102-scene.jpg": _jpeg_bytes((20, 20, 20)),
            "e102-s1-body.jpg": _jpeg_bytes((190, 130, 90)),
            "e102-s1-face.jpg": _jpeg_bytes((170, 120, 80)),
            "e102-s1-face.emb": _embedding_bytes(102),
        }
        self.feed_assets: dict[str, bytes] = {
            "f1-before.jpg": _jpeg_bytes((60, 60, 60)),
            "f1-after.jpg": _jpeg_bytes((60, 80, 60)),
        }
        self.deleted_assets: list[str] = []
        self.hopper_level_calls: list[dict[str, Any]] = []
        self.feed_calls: list[dict[str, Any]] = []
        self._feeds: list[dict[str, Any]] = [
            {
                "ts": self.feed_ts, "id": "f1", "amount1": 5, "amount2": 0, "manual": True,
                "before": "f1-before.jpg", "after": "f1-after.jpg", "confirmed": True,
            }
        ]

    def state_json(self) -> dict[str, Any]:
        return {
            "serial": SERIAL,
            "firmware": f"1.2.3-{self.stack}",
            "ble_firmware": 4,
            "volume": 5,
            "desiccant_days": 30,
            "feeding": False,
            "eating": False,
            "bowl_portions": 2.5,
            "bowl_empty": False,
            "bowl_occluded": False,
            "hopper_empty": [False, False],
            "hopper_level": [2, 2],
            # Hopper 1 was reported half full and 3 portions have left it; nobody has ever said
            # how full hopper 2 is, so it stays unknown.
            "hopper_fill": [
                {
                    "at": self.eat_ts, "percent": 50, "portions_since": 3, "capacity": 85,
                    "capacity_learned": False, "shared": False, "remaining": 40,
                },
                None,
            ],
            "event_counter": 2,
            "kibbled_start_count": 1,
            "kibbled_last_start_unix": self.eat_ts - 100,
            "kibbled_last_exit_code": None,
            "last_key": None,
            "keys": [],
        }

    def events_json(self) -> list[dict[str, Any]]:
        # Newest first, matching the real device's own ordering (docs/36-ai-pipeline.md).
        return [
            {
                "event_id": 102, "seq": 2, "ts": self.visit_ts, "end": None, "open": True,
                "class": "visit", "eat_start": None, "scene": "e102-scene.jpg",
                "samples": [_sample_json(1, self.visit_ts + 1, "e102-s1")],
                "image": "e102-s1-body.jpg", "image_before": None, "image_after": None,
            },
            {
                "event_id": 101, "seq": 1, "ts": self.eat_ts, "end": self.eat_ts + 30,
                "open": False, "class": "eat", "eat_start": self.eat_ts,
                "scene": "e101-scene.jpg",
                "samples": [_sample_json(1, self.eat_ts + 1, "e101-s1")],
                "image": "e101-s1-body.jpg", "image_before": None, "image_after": None,
            },
        ]

    def feeds_json(self) -> list[dict[str, Any]]:
        return list(self._feeds)

    def add_feed(self, **fields: Any) -> None:
        """Appends one more `GET /feeds` record the next poll will report -- lets a test push
        a feed the coordinator has not already ingested, without disturbing the canned "f1"
        every other test already relies on."""
        self._feeds.append(fields)


class _NoPushKibblePush:
    """Stands in for `push.KibblePush`: reports the (fake) agent as not offering the push
    protocol at all -- `_push_loop`'s own real, already-designed-for fallback for an agent
    build old enough to lack it -- so the coordinator polls exclusively and never opens a
    real socket to try."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def listen(self):
        raise KibblePushUnsupported("push disabled for the smoke test")
        yield  # pragma: no cover -- unreachable; makes this a generator function

    async def close(self) -> None:
        pass

    async def resync(self) -> None:
        pass


def _install_fake_agent(monkeypatch: pytest.MonkeyPatch, feeder: FakeFeeder) -> None:
    async def fake_request(
        self: KibbleClient,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        data: bytes | None = None,
        timeout: Any = None,
        not_found_is_missing: bool = False,
        nullable: bool = False,
        busy_error: Any = None,
    ) -> Any:
        route = (method, path)
        if route == ("GET", "/state"):
            return feeder.state_json()
        if route == ("GET", "/schedule"):
            return {"entries": [], "last_modified": 0}
        if route == ("GET", "/config"):
            return {}
        if route == ("GET", "/cloud"):
            return {"enabled": True, "last_error": None, "routes": [], "connections": []}
        if route == ("GET", "/mode"):
            return {
                "running": feeder.stack, "next": feeder.stack,
                "librefeed_installed": feeder.stack == "librefeed",
            }
        if route == ("GET", "/led"):
            return {"white": "auto", "green": 0, "camera": "auto"}
        if route == ("GET", "/desiccant"):
            return {"days_left": 30, "replaced_unix": feeder.eat_ts - 1000, "interval_days": 60}
        if route == ("GET", "/wifi"):
            return {
                "ssid": "IoT", "bssid": "AA:BB:CC:DD:EE:FF", "freq_mhz": 2437,
                "band": "2.4GHz", "signal_dbm": -50, "ip": HOST, "state": "connected",
                "desired_ssid": "IoT", "last_error": None,
            }
        if route == ("GET", "/wifi/scan"):
            return []
        if route == ("GET", "/clips"):
            return []
        if route == ("GET", "/feeds"):
            return feeder.feeds_json()
        if route == ("GET", "/events"):
            return feeder.events_json()
        if route == ("GET", "/spool"):
            return {
                "used_bytes": 4096, "cap_bytes": 8 * 1024 * 1024, "files": 4,
                "evicted_total": 0, "opt_free_bytes": 40 * 1024 * 1024,
            }
        if method == "POST" and path == "/feed":
            feeder.feed_calls.append(dict(payload or {}))
            return {"ok": True}
        if method == "POST" and path == "/hopper/level":
            feeder.hopper_level_calls.append(dict(payload))
            return {"ok": True}
        if method == "DELETE" and path.startswith("/events/"):
            feeder.deleted_assets.append(path.removeprefix("/events/"))
            return {}
        raise AssertionError(f"FakeFeeder: unexpected request {method} {path}")

    async def fake_get_bytes(self: KibbleClient, path: str) -> bytes:
        if path.startswith("/events/"):
            data = feeder.assets.get(path.removeprefix("/events/"))
        elif path.startswith("/feeds/"):
            data = feeder.feed_assets.get(path.removeprefix("/feeds/"))
        else:
            data = None
        if data is None:
            raise KibbleNotFoundError(path)
        return data

    monkeypatch.setattr(KibbleClient, "_request", fake_request)
    monkeypatch.setattr(KibbleClient, "_get_bytes", fake_get_bytes)
    monkeypatch.setattr(coordinator_mod, "KibblePush", _NoPushKibblePush)
    # The fake feeder stands in for the fixed librefeed-media build. Its captures sit at "today"
    # plus a few seconds, which falls before the real crop-fix cutoff whenever the suite runs on
    # or before 2026-09-25; without this, the outcome would depend on the calendar date.
    monkeypatch.setattr(crop_geometry_mod, "LEGACY_CROP_BEFORE", 0)


@pytest.fixture
def feeder(hass: HomeAssistant) -> FakeFeeder:
    """Depends on `hass` (unused directly) so `dt_util`'s process-wide default timezone is
    already set to the test instance's own (US/Pacific -- see `async_test_home_assistant`)
    before "today"'s timestamps are computed, matching what `identity_summary`/
    `KibbleCatMealsTodaySensor` will later use to decide what counts as "today"."""
    return FakeFeeder()


@pytest.fixture
def fake_agent(monkeypatch: pytest.MonkeyPatch, feeder: FakeFeeder) -> FakeFeeder:
    _install_fake_agent(monkeypatch, feeder)
    return feeder


@pytest.fixture
def vendor_fake_agent(monkeypatch: pytest.MonkeyPatch, hass: HomeAssistant) -> FakeFeeder:
    """Same canned data as `fake_agent`, but `GET /mode` reports the vendor stack -- proves
    LibreFeed-only entities (docs/37-hopper-level.md's hopper buttons/sensors, among others)
    stay off a feeder that cannot actually serve `POST /hopper/level`/`hopper_fill`."""
    vendor_feeder = FakeFeeder(stack="vendor")
    _install_fake_agent(monkeypatch, vendor_feeder)
    return vendor_feeder


@pytest.fixture
def real_learning_worker() -> None:
    """Opts a test out of `_idle_learning_worker` below: it runs the learning job's real worker."""


@pytest.fixture(autouse=True)
def _idle_learning_worker(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """`LearningManager` runs one never-ending worker as a Home Assistant background task, and
    this file waits for start-up with `hass.async_block_till_done(wait_background_tasks=True)`,
    which would wait for that worker forever. These tests are about set-up wiring, not about the
    learning passes (`tests/test_learning.py` drives the real worker), so every test but the ones
    that request `real_learning_worker` runs with a worker that returns at once; the manager
    itself -- `notify`, `status`, `subscribe`, `async_start`/`async_stop` -- is the real one."""
    if "real_learning_worker" in request.fixturenames:
        return

    async def _no_worker(self: LearningManager) -> None:
        return

    monkeypatch.setattr(LearningManager, "_worker", _no_worker)


async def _async_wait_until(predicate, *, timeout: float = 5.0) -> None:
    """Polls `predicate` on the loop until it holds. For effects of Home Assistant *background*
    tasks (`async_create_background_task`), which `hass.async_block_till_done()` deliberately
    does not wait for -- the identity-snapshot refresh a label schedules is one."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def _make_entry(
    entry_id: str = ENTRY_ID, *, unique_id: str = SERIAL, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        unique_id=unique_id,
        data={CONF_HOST: HOST, CONF_PORT: PORT},
        options=options or {},
    )


@pytest.fixture
async def configured_entry(
    hass: HomeAssistant, enable_custom_integrations: None, fake_agent: FakeFeeder
) -> MockConfigEntry:
    entry = _make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    # The first ingest runs in the background, and most tests start from its result.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    # `_async_forward_platforms_isolated` swallows one bad platform's exception so the other
    # eleven still load (__init__.py's own docstring) -- state LOADED alone only proves at
    # least one did. Every platform must actually have loaded against this canned agent, or
    # a real per-platform setup bug would pass silently.
    assert set(entry.runtime_data.loaded_platforms) == set(PLATFORMS)
    return entry


# --- setup / unload lifecycle -------------------------------------------------------------


async def test_setup_and_unload_round_trip(
    hass: HomeAssistant, enable_custom_integrations: None, fake_agent: FakeFeeder
) -> None:
    """async_setup_entry succeeds (state LOADED), async_unload_entry succeeds cleanly and
    closes the store, and a fresh async_setup_entry on a brand new entry works right after --
    nothing about the store's executor or KibbleClient's connection lock leaked."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert set(entry.runtime_data.loaded_platforms) == set(PLATFORMS)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED

    entry2 = _make_entry(entry_id=SECOND_ENTRY_ID, unique_id=SERIAL + "-2")
    entry2.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry2.entry_id)
    await hass.async_block_till_done()
    assert entry2.state is ConfigEntryState.LOADED
    assert set(entry2.runtime_data.loaded_platforms) == set(PLATFORMS)

    assert await hass.config_entries.async_unload(entry2.entry_id)
    await hass.async_block_till_done()
    assert entry2.state is ConfigEntryState.NOT_LOADED


async def test_a_slow_ingest_neither_holds_up_home_assistants_start_nor_outlives_the_entry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Home Assistant waits for every ordinary task before it reports "started"
    (`async_block_till_done`), and the first ingest after a real restart took 40 s. It must not
    be one of them, and unloading must stop it before the store closes."""
    ingesting = asyncio.Event()
    stopped = asyncio.Event()

    async def _never_ends(*_args: Any, **_kwargs: Any) -> None:
        ingesting.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr("custom_components.kibble.ingest.Ingestor.async_ingest", _never_ends)
    entry = _make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    async with asyncio.timeout(5):
        await ingesting.wait()
        await hass.async_block_till_done()
    assert not stopped.is_set()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert stopped.is_set()


async def test_after_a_restart_the_cats_show_their_saved_values_before_the_first_ingest_ends(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first ingest after a restart runs in the background and can take minutes. What the
    store already knows must not wait for it (seen live: the cat sensors were unavailable)."""
    saved = DeviceIdentitySummary(
        last_seen_pet="Kitty", last_seen_pet_ts=1_700_000_000, last_detection_thumb=None, cats={}
    )

    async def _saved(_store: KibbleStore) -> DeviceIdentitySummary:
        return saved

    async def _never_ends(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(KibbleStore, "async_identity_summary", _saved)
    monkeypatch.setattr("custom_components.kibble.ingest.Ingestor.async_ingest", _never_ends)
    entry = _make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _async_wait_until(lambda: entry.runtime_data.data is not None)
    assert entry.runtime_data.data.identity == saved


async def test_ingest_writes_real_store_files(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder
) -> None:
    """After setup, ingest has actually run: `kibble.db` and archived media exist as real
    files under `hass.config.path('kibble', entry_id)`, and the feeder was acknowledged."""
    root_path = Path(hass.config.path(DOMAIN, configured_entry.entry_id))
    assert (root_path / "kibble.db").is_file()
    media_files = list((root_path / "media").rglob("*.jpg"))
    assert media_files, "ingest should have archived at least one JPEG under media/"
    # every body/face/scene crop was fetched then acknowledged (DELETE /events/<name>)
    assert set(fake_agent.deleted_assets) >= {
        "e101-scene.jpg", "e101-s1-body.jpg", "e101-s1-face.jpg", "e101-s1-face.emb",
        "e102-scene.jpg", "e102-s1-body.jpg", "e102-s1-face.jpg", "e102-s1-face.emb",
    }


# --- hopper buttons/sensors (docs/37-hopper-level.md) ---------------------------------------


async def test_hopper_entities_created_and_level_reports_write_through(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder
) -> None:
    """The three hopper buttons and two hopper-remaining sensors exist (LibreFeed stack, per
    stacks.py's `_LIBREFEED_ONLY` gate) and show the feeder's own count, and both ways to report
    a level, a "full" button and the `kibble.set_hopper_level` action, really reach
    `POST /hopper/level`."""
    registry = er.async_get(hass)

    button_ids: dict[str, str] = {}
    for key in ("hopper_1_full", "hopper_2_full", "hopper_full"):
        entity_id = registry.async_get_entity_id("button", DOMAIN, f"{SERIAL}_{key}")
        assert entity_id is not None, f"missing button entity for {key}"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state != STATE_UNAVAILABLE
        button_ids[key] = entity_id

    remaining_1 = registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_hopper_1_remaining")
    remaining_2 = registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_hopper_2_remaining")
    assert remaining_1 is not None
    assert remaining_2 is not None
    assert hass.states.get(remaining_1).state == "40"
    assert hass.states.get(remaining_1).attributes["filled_percent"] == 50
    assert hass.states.get(remaining_2).state == STATE_UNKNOWN  # nobody has said how full it is

    await hass.services.async_call(
        "button", "press", {"entity_id": button_ids["hopper_full"]}, blocking=True
    )
    device_id = registry.async_get(remaining_2).device_id
    await hass.services.async_call(
        DOMAIN,
        "set_hopper_level",
        {"device_id": device_id, "hopper": "2", "percent": 55},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert fake_agent.hopper_level_calls == [
        {"hopper": "both", "percent": 100, "shared": False},
        {"hopper": "2", "percent": 55, "shared": False},
    ]
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "set_hopper_level",
            {"device_id": device_id, "hopper": "2", "percent": 101},
            blocking=True,
        )


async def test_a_hopper_running_out_reaches_the_phone_once_under_its_food_name(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hopper that is low when Home Assistant starts: the notice goes out once start-up is
    through and says the food's name, which is only restored by then, and the next start does not
    repeat it (docs/44-feeder-alerts.md)."""
    phone = async_mock_service(hass, "notify", "mobile_app_my_phone")
    food_id = er.async_get(hass).async_get_entity_id("text", DOMAIN, f"{SERIAL}_hopper_1_food")
    await hass.services.async_call(
        "text", "set_value", {"entity_id": food_id, "value": "Freeze-dried"}, blocking=True
    )
    low = fake_agent.state_json()
    low["hopper_fill"][0] |= {"portions_since": 42, "remaining": 1}
    monkeypatch.setattr(fake_agent, "state_json", lambda: low)

    for _start in range(2):
        assert await hass.config_entries.async_reload(configured_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(phone) == 1
    assert phone[0].data["title"] == configured_entry.title
    assert phone[0].data["message"].startswith("Freeze-dried ")


async def test_hopper_divider_defaults_to_two_compartments_and_survives_a_reload(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder
) -> None:
    """The divider is a remembered choice with no feeder behind it: on by default, turning it
    off sticks, and a config entry reload (as after an HA restart) restores it rather than
    snapping back to the default."""
    entity_id = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{SERIAL}_hopper_divider")
    assert entity_id is not None
    assert hass.states.get(entity_id).state == "on"

    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    assert hass.states.get(entity_id).state == "off"

    assert await hass.config_entries.async_reload(configured_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"


async def test_hopper_food_names_and_mode_are_recorded_per_feed_and_single_mode_routes_to_hopper_1(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    hass_ws_client,
) -> None:
    """Naming both hoppers (`text.py`'s local `KibbleHopperFoodText`) records into the
    coordinator immediately; a feed ingested while still in the default dual mode freezes its
    own amounts/food names/mode onto the `feeds` row (docs/37-hopper-level.md's "historical
    accuracy"), and the timeline's `feed.sides` reflects exactly that split. Flipping the
    divider afterward never rewrites that already-recorded row, and reroutes a `hopper="both"`
    feed onto dispenser 1 alone at the full amount."""
    entry_id = configured_entry.entry_id
    coordinator = configured_entry.runtime_data
    registry = er.async_get(hass)
    client = await hass_ws_client(hass)

    food1_id = registry.async_get_entity_id("text", DOMAIN, f"{SERIAL}_hopper_1_food")
    food2_id = registry.async_get_entity_id("text", DOMAIN, f"{SERIAL}_hopper_2_food")
    assert food1_id is not None and food2_id is not None
    await hass.services.async_call(
        "text", "set_value", {"entity_id": food1_id, "value": "Kibble"}, blocking=True
    )
    await hass.services.async_call(
        "text", "set_value", {"entity_id": food2_id, "value": "Freeze-Dried"}, blocking=True
    )
    assert coordinator.hopper_food(1) == "Kibble"
    assert coordinator.hopper_food(2) == "Freeze-Dried"

    dual_ts = fake_agent.feed_ts + 100
    fake_agent.add_feed(
        ts=dual_ts, id="f-dual", amount1=1, amount2=2, manual=True,
        before=None, after=None, confirmed=True,
    )
    await coordinator.async_request_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    stored = await coordinator.store.async_timeline_page(limit=30, cursor=None)
    [dual_row] = [i for i in stored["items"] if i.get("start") == dual_ts]
    assert (dual_row["feed"]["amount1"], dual_row["feed"]["amount2"]) == (1, 2)
    assert (dual_row["feed"]["food1"], dual_row["feed"]["food2"]) == ("Kibble", "Freeze-Dried")
    assert dual_row["feed"]["single"] is False  # dual was active at ingest

    await client.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry_id})
    timeline = await client.receive_json()
    assert timeline["success"]
    [dual_item] = [i for i in timeline["result"]["items"] if i.get("start") == dual_ts]
    assert dual_item["feed"] == {
        "portions": 3.0, "scheduled": False, "confirmed": True, "single": False,
        "sides": [
            {"hopper": 1, "portions": 1, "food": "Kibble"},
            {"hopper": 2, "portions": 2, "food": "Freeze-Dried"},
        ],
    }

    # Flip the divider to single mode -- the already-recorded row must not change.
    divider_id = registry.async_get_entity_id("switch", DOMAIN, f"{SERIAL}_hopper_divider")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": divider_id}, blocking=True
    )
    await hass.async_block_till_done()

    await client.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry_id})
    timeline_after = await client.receive_json()
    [dual_item_after] = [i for i in timeline_after["result"]["items"] if i.get("start") == dual_ts]
    assert dual_item_after["feed"] == dual_item["feed"]

    # "both" in single mode reaches the agent as dispenser 1 alone, at the full amount.
    await coordinator.async_feed(HOPPER_BOTH, 2)
    await hass.async_block_till_done()
    assert fake_agent.feed_calls[-1] == {"hopper": "1", "amount": 2}


async def test_hopper_entities_absent_on_vendor_stack(
    hass: HomeAssistant, enable_custom_integrations: None, vendor_fake_agent: FakeFeeder
) -> None:
    """kibbled (the vendor stack) has no `/hopper/level` route or `hopper_fill` `/state`
    field (docs/37-hopper-level.md) -- stacks.py's `ENTITY_STACKS` gates the three hopper
    buttons and two hopper-remaining sensors `_LIBREFEED_ONLY` specifically so they are never
    created there. Regression coverage for sensor.py's `async_setup_entry`: its
    `HOPPER_REMAINING_SENSORS` extend once built the entities unconditionally, skipping the
    `applies_to` gate every other stack-dependent list in the same function already used, so
    the two hopper-remaining sensors were created on the vendor stack too."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert set(entry.runtime_data.loaded_platforms) == set(PLATFORMS)

    registry = er.async_get(hass)
    for platform, key in (
        ("button", "hopper_1_full"), ("button", "hopper_2_full"), ("button", "hopper_full"),
        ("sensor", "hopper_1_remaining"), ("sensor", "hopper_2_remaining"),
    ):
        assert registry.async_get_entity_id(platform, DOMAIN, f"{SERIAL}_{key}") is None, (
            f"{platform}.{key} must not exist on the vendor stack"
        )

    # setup genuinely ran (not just an empty entity set): a both-stacks entity is present.
    assert registry.async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None


async def test_removed_bowl_fill_sensors_leave_the_registry_and_the_bowl_reads_in_portions(
    hass: HomeAssistant, enable_custom_integrations: None, fake_agent: FakeFeeder
) -> None:
    """An entry from before the feeder counted portions keeps the three old sensors in the
    registry, where they would sit "unavailable" for ever. The 1.1 -> 1.2 migration removes
    them and nothing else."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    removed = ("bowl_fill", "bowl_fill_calibration_hopper_1", "bowl_fill_calibration_hopper_2")
    for key in (*removed, "desiccant_days"):
        registry.async_get_or_create("sensor", DOMAIN, f"{SERIAL}_{key}", config_entry=entry)
    assert entry.minor_version == 1

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.minor_version == 2
    for key in removed:
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_{key}") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_desiccant_days") is not None

    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_bowl_portions")
    assert entity_id.endswith("_food_in_bowl")
    state = hass.states.get(entity_id)
    assert state.state == "2.5"
    assert state.attributes["unit_of_measurement"] == "portions"


# --- cat enrollment, labelling, and the per-cat entities it drives -------------------------


async def test_cat_labeling_workflow_through_websocket_and_entities(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    hass_ws_client,
) -> None:
    """`kibble/cats/add` creates the per-cat binary_sensor/sensor entities dynamically
    (binary_sensor.py/sensor.py's `_add_new_cats` listener); `kibble/label` marks both
    ingested events reviewed, copies their samples into training, answers at once, and the
    presence/last-seen/last-meal/meals-today entities reflect exactly that once the background
    identity-snapshot refresh (`async_schedule_identity_refresh`) has run -- consumer-observable
    state, not internals."""
    entry_id = configured_entry.entry_id
    client = await hass_ws_client(hass)
    registry = er.async_get(hass)

    await client.send_json_auto_id(
        {"type": "kibble/cats/add", "entry_id": entry_id, "name": CAT_NAME}
    )
    add_resp = await client.receive_json()
    assert add_resp["success"]
    await hass.async_block_till_done()

    present_id = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{SERIAL}_cat_present_{CAT_SLUG}"
    )
    last_seen_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{SERIAL}_cat_last_seen_{CAT_SLUG}"
    )
    last_meal_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{SERIAL}_cat_last_meal_{CAT_SLUG}"
    )
    meals_today_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{SERIAL}_cat_meals_today_{CAT_SLUG}"
    )
    assert present_id and last_seen_id and last_meal_id and meals_today_id
    # enrolled, but not yet identified in any event
    assert hass.states.get(present_id).state == "off"
    assert hass.states.get(meals_today_id).state == "0"

    await client.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry_id})
    timeline = await client.receive_json()
    assert timeline["success"]
    items = timeline["result"]["items"]
    assert len(items) == 3  # the eat, the still-open visit, and one feed record -- merged
    [feed_item] = [item for item in items if item["kind"] == "feed"]
    assert feed_item["feed"] == {
        "portions": 5.0, "scheduled": False, "confirmed": True, "single": False,
        "sides": [{"hopper": 1, "portions": 5, "food": None}],
    }
    event_items = [item for item in items if item["kind"] in ("visit", "eat")]
    assert len(event_items) == 2
    assert all(item["identity"] == "unknown" for item in event_items)  # no training yet
    assert all(item["thumb"] is not None for item in event_items)
    uids = [item["uid"] for item in event_items]

    await client.send_json_auto_id(
        {"type": "kibble/label", "entry_id": entry_id, "uids": uids, "label": CAT_NAME}
    )
    label_resp = await client.receive_json()
    assert label_resp["success"]
    labeled_events = label_resp["result"]["events"]
    assert len(labeled_events) == 2
    assert {e["cat"] for e in labeled_events} == {CAT_NAME}
    assert {e["identity"] for e in labeled_events} == {"reviewed"}
    # The reply never waited for the entities: the snapshot refresh is a background task of its
    # own (`async_block_till_done` does not wait for those), so wait for the entity to move.
    await _async_wait_until(lambda: hass.states.get(present_id).state == "on")  # the open "visit" is now Kitty's
    present_attrs = hass.states.get(present_id).attributes
    assert present_attrs["last_seen"] is not None
    assert present_attrs["last_ate"] is not None

    assert hass.states.get(last_seen_id).state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    assert hass.states.get(last_meal_id).state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    assert hass.states.get(meals_today_id).state == "1"  # exactly one labelled eat, today

    # The store told the learning job the gallery changed (no caller did); it is queued, not run.
    learning = configured_entry.runtime_data.learning
    await _async_wait_until(lambda: learning.status()["pending"] > 0)
    assert learning.status()["state"] == "waiting"

    # kibble/cats: the same roster, with real training/presence numbers behind it
    await client.send_json_auto_id({"type": "kibble/cats", "entry_id": entry_id})
    cats_resp = await client.receive_json()
    assert cats_resp["success"]
    [cat] = cats_resp["result"]["cats"]
    assert cat["name"] == CAT_NAME
    assert cat["present"] is True
    assert cat["training"] == {"total": 2, "face": 2, "body": 2}
    assert cats_resp["result"]["storage"]["device_spool"] == {
        "used_bytes": 4096, "cap_bytes": 8 * 1024 * 1024,
    }

    # kibble/review/photos: both events are now reviewed -> nothing left to review
    await client.send_json_auto_id({"type": "kibble/review/photos", "entry_id": entry_id})
    review_resp = await client.receive_json()
    assert review_resp["success"]
    assert review_resp["result"]["items"] == []
    assert review_resp["result"]["remaining"] == 0
    assert review_resp["result"]["has_more"] is False

    # kibble/event: full detail for one labelled event -- its sample now teaches CAT_NAME,
    # having followed the event's own label with no override of its own
    await client.send_json_auto_id(
        {"type": "kibble/event", "entry_id": entry_id, "uid": uids[0]}
    )
    detail_resp = await client.receive_json()
    assert detail_resp["success"]
    assert detail_resp["result"]["event"]["uid"] == uids[0]
    [sample] = detail_resp["result"]["samples"]
    assert sample["review"] is None
    assert sample["label"] == CAT_NAME
    assert sample["body"] is not None and sample["face"] is not None


async def _async_enrol_and_label_every_visit(client, entry_id: str) -> list[str]:
    """Adds `CAT_NAME` and labels both ingested visits with it, through the websocket API a
    card uses; returns their uids. Leaves two training photos behind."""
    await client.send_json_auto_id({"type": "kibble/cats/add", "entry_id": entry_id, "name": CAT_NAME})
    assert (await client.receive_json())["success"]
    await client.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry_id})
    items = (await client.receive_json())["result"]["items"]
    uids = [item["uid"] for item in items if item["kind"] in ("visit", "eat")]
    await client.send_json_auto_id(
        {"type": "kibble/label", "entry_id": entry_id, "uids": uids, "label": CAT_NAME}
    )
    assert (await client.receive_json())["success"]
    return uids


async def test_clear_training_service_clears_the_gallery_then_asks_for_a_refresh_and_never_rebuilds_inline(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    hass_ws_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`kibble.clear_training` writes through the store and then only schedules the identity
    snapshot refresh; the relearn is the learning job's (it hears about the change from the
    store), so the service itself never rebuilds or reclassifies on the call."""
    entry_id = configured_entry.entry_id
    client = await hass_ws_client(hass)
    await _async_enrol_and_label_every_visit(client, entry_id)
    await client.send_json_auto_id({"type": "kibble/cats", "entry_id": entry_id})
    [cat] = (await client.receive_json())["result"]["cats"]
    assert cat["training"]["total"] == 2

    coordinator = configured_entry.runtime_data
    refresh = Mock()
    monkeypatch.setattr(coordinator, "async_schedule_identity_refresh", refresh)
    rebuild = AsyncMock()
    reclassify = AsyncMock()
    monkeypatch.setattr(coordinator.engine, "async_rebuild", rebuild)
    monkeypatch.setattr(coordinator.engine, "async_reclassify_unreviewed", reclassify)

    await hass.services.async_call(DOMAIN, "clear_training", {"cat": CAT_NAME}, blocking=True)

    refresh.assert_called_once_with()
    rebuild.assert_not_called()
    reclassify.assert_not_called()
    await client.send_json_auto_id({"type": "kibble/cats", "entry_id": entry_id})
    [cat] = (await client.receive_json())["result"]["cats"]
    assert cat["training"] == {"total": 0, "face": 0, "body": 0}


async def test_clear_training_service_refuses_an_unknown_cat_without_touching_anything(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = configured_entry.runtime_data
    refresh = Mock()
    monkeypatch.setattr(coordinator, "async_schedule_identity_refresh", refresh)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "clear_training", {"cat": "Ghost"}, blocking=True)

    refresh.assert_not_called()


IDENTIFY_CALL = {"entity_id": "camera.litter_box", "area": {"left": 25, "top": 40, "width": 35, "height": 60}}


@pytest.mark.parametrize(
    ("verdict", "answer"),
    [
        (Verdict(True, "Kitty", 0.9, False, "tabby"), {"answered": True, "cat_present": True, "cat": "Kitty"}),
        (Verdict(True, "Kitty", 0.9, True, "two cats"), {"answered": True, "cat_present": True, "cat": None}),
        (Verdict(True, "unknown", 0.5, False, "blurry"), {"answered": True, "cat_present": True, "cat": None}),
        (Verdict(False, "none", 0.0, False, "empty"), {"answered": True, "cat_present": False, "cat": None}),
        (None, {"answered": False, "cat_present": None, "cat": None}),
    ],
)
async def test_identify_cat_names_only_one_cat_it_recognises(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
    verdict: Verdict | None,
    answer: dict[str, Any],
) -> None:
    judge = configured_entry.runtime_data.ingestor.vision_judge
    judge._base_url = "http://judge.local:9292/v1"
    asked = AsyncMock(return_value=verdict)
    monkeypatch.setattr(judge, "async_identify_photo", asked)
    buf = io.BytesIO()
    Image.new("RGB", (1000, 500)).save(buf, format="JPEG")
    monkeypatch.setattr(kibble_mod, "async_get_image", AsyncMock(return_value=CameraImage("image/jpeg", buf.getvalue())))

    result = await hass.services.async_call(
        DOMAIN, "identify_cat", IDENTIFY_CALL, blocking=True, return_response=True
    )

    assert {key: result[key] for key in answer} == answer
    assert Image.open(io.BytesIO(asked.await_args.args[0])).size == (350, 300)


async def test_identify_cat_tells_cats_apart_by_their_fur_at_night(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No vision judge is set up here: a night picture is answered without one, a colour picture is not."""

    async def look(fur: tuple[int, int, int] | None, **extra: Any) -> dict[str, Any]:
        picture = Image.new("RGB", (400, 300), (75, 75, 75))
        if fur:
            picture.paste(fur, (150, 100, 280, 220))
        buf = io.BytesIO()
        picture.save(buf, format="JPEG")
        monkeypatch.setattr(
            kibble_mod, "async_get_image", AsyncMock(return_value=CameraImage("image/jpeg", buf.getvalue()))
        )
        return await hass.services.async_call(
            DOMAIN, "identify_cat", {"entity_id": "camera.litter_box", **extra}, blocking=True, return_response=True
        )

    cats = {"fur_at_night": {"Kitty": 110, "Pancake": 40}}
    with pytest.raises(ServiceValidationError, match="vision judge"):
        await look((40, 40, 40), **cats)  # nothing to compare with yet

    assert (await look(None, empty=True))["cat_present"] is None
    dark, light, between, nobody = [
        await look(fur, **cats) for fur in ((40, 40, 40), (110, 110, 110), (95, 95, 95), None)
    ]
    assert (dark["cat"], light["cat"]) == ("Pancake", "Kitty")
    assert dark["brightness"] == pytest.approx(40, abs=2)
    assert light["confidence"] >= 0.7
    assert (between["cat_present"], between["cat"]) == (True, "Kitty")
    assert (nobody["cat_present"], nobody["cat"]) == (False, None)
    with pytest.raises(ServiceValidationError, match="vision judge"):
        await look((90, 60, 30), **cats)


async def test_unload_stops_the_vision_judge_before_its_store_closes(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = configured_entry.runtime_data
    judge, store = coordinator.ingestor.vision_judge, coordinator.store
    judge._base_url = "http://judge.local:9292/v1"
    judge.schedule_judge("an-event")
    [waiting] = judge._pending.values()
    close = store.async_close
    stopped: list[bool] = []

    async def closing() -> None:
        stopped.append(waiting.done())
        await close()

    monkeypatch.setattr(store, "async_close", closing)
    assert await hass.config_entries.async_unload(configured_entry.entry_id)
    assert stopped == [True]


async def test_identify_cat_says_when_no_vision_judge_is_set_up(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder
) -> None:
    with pytest.raises(ServiceValidationError, match="vision judge"):
        await hass.services.async_call(
            DOMAIN, "identify_cat", IDENTIFY_CALL, blocking=True, return_response=True
        )


async def test_setup_wires_the_learning_job_to_the_store_and_unload_stops_it(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    fake_agent: FakeFeeder,
    real_learning_worker: None,
    hass_ws_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`async_setup_entry` attaches a `LearningManager` as `coordinator.learning`, hands the
    store its `notify` (how a training change reaches it), starts it (`kibble/learning` then
    answers from memory, and `kibble/learning/subscribe` pushes the status at once), and unload
    stops it before the store closes."""
    listeners: list[Any] = []
    real_set_listener = KibbleStore.set_learning_listener

    def spy_set_listener(self: KibbleStore, listener: Any) -> None:
        listeners.append(listener)
        real_set_listener(self, listener)

    monkeypatch.setattr(KibbleStore, "set_learning_listener", spy_set_listener)
    stopped: list[LearningManager] = []
    real_stop = LearningManager.async_stop

    async def spy_stop(self: LearningManager) -> None:
        stopped.append(self)
        await real_stop(self)

    monkeypatch.setattr(LearningManager, "async_stop", spy_stop)

    entry = _make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    learning = entry.runtime_data.learning
    assert isinstance(learning, LearningManager)
    assert len(listeners) == 1 and callable(listeners[0])
    # Verify the store listener forwards gallery updates to learning.notify.
    seen_notifies: list[tuple[int, int]] = []
    real_notify = learning.notify
    monkeypatch.setattr(learning, "notify", lambda gen, answers: (seen_notifies.append((gen, answers)), real_notify(gen, answers)))
    listeners[0](0, 0)
    assert seen_notifies == [(0, 0)]

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "kibble/learning", "entry_id": entry.entry_id})
    resp = await client.receive_json()
    assert resp["success"]
    assert resp["result"] == learning.status()
    assert resp["result"]["state"] == "idle" and resp["result"]["pending"] == 0

    await client.send_json_auto_id({"type": "kibble/learning/subscribe", "entry_id": entry.entry_id})
    result = await client.receive_json()
    assert result["success"]
    event = await client.receive_json()
    assert event["type"] == "event" and event["id"] == result["id"]
    assert event["event"] == {"learning": learning.status()}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert stopped and all(manager is learning for manager in stopped)


# --- HTTP media view -------------------------------------------------------------------------


async def test_media_view_serves_archived_asset_and_blocks_traversal(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    hass_ws_client,
    hass_client,
) -> None:
    """GET /api/kibble/<entry_id>/media/<asset> for a real archived asset returns 200 with
    the exact bytes ingest wrote, immutably cacheable; a path-traversal attempt (an absolute-
    looking segment, or an encoded `..`) serves nothing."""
    entry_id = configured_entry.entry_id
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry_id})
    timeline = await ws.receive_json()
    [eat_item] = [i for i in timeline["result"]["items"] if i["kind"] == "eat"]
    thumb = eat_item["thumb"]
    assert thumb["id"].endswith("e101-s1-body.jpg")

    client = await hass_client()

    resp = await client.get(thumb["url"])
    assert resp.status == 200
    assert resp.content_type == "image/jpeg"
    assert resp.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    body = await resp.read()
    assert body == fake_agent.assets["e101-s1-body.jpg"]

    # an absolute-looking asset segment -- resolve_asset_path rejects a leading "/" outright
    traversal_resp = await client.get(f"/api/kibble/{entry_id}/media//etc/passwd")
    assert traversal_resp.status == 404

    # an encoded ".." -- aiohttp's own path normalization already 404s this before the view
    # handler (views.py's docstring) even runs, on top of resolve_asset_path's own rejection
    encoded_resp = await client.get(
        f"/api/kibble/{entry_id}/media/%2e%2e/%2e%2e/%2e%2e/etc/passwd"
    )
    assert encoded_resp.status == 404

    # a name that was never archived -- a clean 404, not an error
    missing_resp = await client.get(f"/api/kibble/{entry_id}/media/2020-01-01/nope.jpg")
    assert missing_resp.status == 404


# --- diagnostics -----------------------------------------------------------------------------


async def test_diagnostics_runs_clean_and_redacts_identifying_fields(
    hass: HomeAssistant, configured_entry: MockConfigEntry, fake_agent: FakeFeeder
) -> None:
    """diagnostics.py's async_get_config_entry_diagnostics runs against a real coordinator
    snapshot (asdict() over the live KibbleData, including the nested identity summary) and
    redacts the feeder's host/serial/Wi-Fi identifiers -- never raises, never leaks them."""
    from homeassistant.components.diagnostics import REDACTED

    from custom_components.kibble.diagnostics import async_get_config_entry_diagnostics

    diagnostics = await async_get_config_entry_diagnostics(hass, configured_entry)

    assert diagnostics["entry_data"][CONF_HOST] == REDACTED
    assert diagnostics["data"]["state"]["serial"] == REDACTED
    assert diagnostics["data"]["wifi"]["ssid"] == REDACTED
    assert set(diagnostics["coordinator"]["loaded_platforms"]) == {p.value for p in PLATFORMS}
    assert diagnostics["coordinator"]["feeder_reachable"] is True


# --- startup budget: setup returns fast whatever the feeder is doing -----------------------


class _FeederDoor:
    """A door in front of every read the fake feeder answers, for the tests that need it slow,
    absent or refusing. Closed, a `GET` simply waits (a feeder that never answers);
    `refuse_state_polls` fails that many `GET /state` calls with a connection error first (a
    feeder that is switched off). Every write is recorded, so a test can prove nothing was
    actuated."""

    def __init__(self) -> None:
        self.open = asyncio.Event()
        self.refuse_state_polls = 0
        self.state_polls = 0
        self.writes: list[tuple[str, str]] = []


@pytest.fixture
def feeder_door(monkeypatch: pytest.MonkeyPatch, fake_agent: FakeFeeder) -> _FeederDoor:
    door = _FeederDoor()
    answer = KibbleClient._request  # `fake_agent`'s canned feeder

    async def through_the_door(
        self: KibbleClient, method: str, path: str, *args: Any, **kwargs: Any
    ) -> Any:
        if method != "GET":
            door.writes.append((method, path))
            return await answer(self, method, path, *args, **kwargs)
        if path == "/state":
            door.state_polls += 1
            if door.refuse_state_polls:
                door.refuse_state_polls -= 1
                raise KibbleConnectionError("connection refused")
        await door.open.wait()
        return await answer(self, method, path, *args, **kwargs)

    monkeypatch.setattr(KibbleClient, "_request", through_the_door)
    return door


async def _setup_with_budget(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    budget: float,
    options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    """Sets the entry up under a short setup budget (each of these tests would otherwise wait
    the full five seconds). Setup must still succeed -- LOADED, never a retry -- whatever the
    feeder is doing."""
    monkeypatch.setattr(kibble_mod, "SETUP_BUDGET_SECONDS", budget)
    entry = _make_entry(options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def test_setup_returns_within_the_setup_budget_when_the_feeder_never_answers(
    hass: HomeAssistant, enable_custom_integrations: None, feeder_door: _FeederDoor
) -> None:
    """The measured problem: setup waited for the feeder's whole first poll (17.7 s at a real
    restart), and Home Assistant reports "started" only after every integration's setup has
    returned. A feeder that never answers (the door never opens) may now cost setup no more
    than `SETUP_BUDGET_SECONDS`. The component and its dependencies are set up before the
    clock starts, so the number is this entry's own `async_setup_entry`."""
    assert await async_setup_component(hass, DOMAIN, {})
    entry = _make_entry()
    entry.add_to_hass(hass)

    started = time.monotonic()
    assert await hass.config_entries.async_setup(entry.entry_id)
    elapsed = time.monotonic() - started

    assert elapsed < SETUP_BUDGET_SECONDS + 0.5
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    # Home Assistant requires every platform to be forwarded during setup, answered or not...
    assert set(coordinator.loaded_platforms) == set(PLATFORMS)
    # ...but the first poll is still going in the background, and nothing was invented meanwhile.
    assert coordinator.data is None
    assert not coordinator.startup_task.done()
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []


async def test_entities_appear_when_the_first_poll_lands_after_setup_returned(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every platform queued its entity creation while there was no data; when the feeder
    finally answers, each platform creates its entities against what that poll found -- the
    LibreFeed stack here, so the LibreFeed-only hopper entities exist -- and the push channel
    (which needs a snapshot to merge into) is started."""
    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    coordinator = entry.runtime_data
    registry = er.async_get(hass)
    assert coordinator.data is None
    assert er.async_entries_for_config_entry(registry, entry.entry_id) == []
    assert not coordinator.push_unsupported  # push has not even been tried yet

    feeder_door.open.set()  # the feeder finally answers
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.data is not None
    assert coordinator.startup_task.done()
    assert coordinator.consecutive_failures == 0
    for platform, key in (
        ("button", "feed"),  # on both stacks
        ("button", "hopper_full"),  # LibreFeed only
        ("sensor", "hopper_1_remaining"),  # LibreFeed only
        ("switch", "hopper_divider"),
    ):
        entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{SERIAL}_{key}")
        assert entity_id is not None, f"{platform}.{key} was never created"
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE
    assert coordinator.push_unsupported  # the fake agent offers none: it was tried, once data existed


async def test_nothing_is_written_to_the_feeder_when_it_answers_after_setup(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coming back from "no answer" must not actuate anything: no feed, no setting, no schedule
    write -- entities appearing and restoring their remembered values (the hopper divider, the
    food names) only touch Home Assistant. The one write the integration makes on its own is
    ingest acknowledging evidence it has already stored (`DELETE /events/...`)."""
    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    assert feeder_door.writes == []

    feeder_door.open.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.runtime_data.data is not None
    assert {(method, path.split("/")[1]) for method, path in feeder_door.writes} <= {
        ("DELETE", "events")
    }
    assert fake_agent.feed_calls == []
    assert fake_agent.hopper_level_calls == []


async def test_a_feeder_that_refuses_the_first_polls_is_retried_in_the_background(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A feeder that is switched off at Home Assistant's start used to fail setup with
    `ConfigEntryNotReady` and wait out Home Assistant's own retry delay (up to 80 s). Now setup
    succeeds, the first poll keeps trying on its own, and the entities appear as soon as one
    attempt gets through -- the entry is never in a setup-retry state."""
    monkeypatch.setattr(coordinator_mod, "FIRST_POLL_RETRY_MIN", 0.2)
    monkeypatch.setattr(coordinator_mod, "FIRST_POLL_RETRY_MAX", 0.2)
    feeder_door.open.set()
    feeder_door.refuse_state_polls = 2

    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    coordinator = entry.runtime_data
    assert coordinator.data is None  # still waiting out the first back-off
    async with asyncio.timeout(10):  # the first attempt follows the model build: wait for it
        while coordinator.consecutive_failures < 1:
            await asyncio.sleep(0.005)

    # Diagnostics -- what a user can still pull while the feeder has been unreachable since
    # boot -- works throughout, and says why.
    from custom_components.kibble.diagnostics import async_get_config_entry_diagnostics

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["data"] is None
    assert diagnostics["coordinator"]["feeder_reachable"] is False
    assert "connection refused" in diagnostics["coordinator"]["last_error"]

    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert feeder_door.state_polls == 3  # two refused, the third got through
    assert coordinator.data is not None
    assert coordinator.consecutive_failures == 0
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None


async def test_unloading_before_the_first_poll_lands_cancels_it_and_creates_nothing(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first poll still in flight when the entry is unloaded (a reload, an options change,
    removal) must be cancelled before the platforms are unloaded -- otherwise it could land in
    between and add entities to platforms that no longer exist."""
    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    coordinator = entry.runtime_data
    startup = coordinator.startup_task
    assert not startup.done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert startup.cancelled()

    feeder_door.open.set()  # too late: nothing is left to hear it
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data is None
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []


async def test_services_and_websocket_refuse_until_the_feeder_has_replied(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
    hass_ws_client,
) -> None:
    """Every service and websocket command reads or acts through the first poll's snapshot, so
    until it exists they say so instead of failing on a missing one -- the websocket with the
    answer an entry still being set up has always got -- and nothing reaches the feeder. Both
    work as soon as the feeder has answered."""
    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    client = await hass_ws_client(hass)

    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(DOMAIN, SERVICE_SET_DESICCANT, {"days_left": 5}, blocking=True)
    assert refused.value.translation_key == "feeder_not_ready"
    assert refused.value.translation_placeholders == {"name": entry.title}

    await client.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry.entry_id})
    early = await client.receive_json()
    assert not early["success"]
    assert early["error"]["code"] == "not_found"
    assert feeder_door.writes == []

    feeder_door.open.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    await client.send_json_auto_id({"type": "kibble/timeline", "entry_id": entry.entry_id})
    assert (await client.receive_json())["success"]
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, SERIAL), entry.entry_id)
    await hass.services.async_call(
        DOMAIN, SERVICE_FEED, {"device_id": device.id, "amount": 1}, blocking=True
    )
    await hass.async_block_till_done()  # the feed's own refresh and ingest pass
    assert len(fake_agent.feed_calls) == 1


async def test_a_stack_change_after_startup_still_reloads_into_the_new_stacks_entities(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reload-on-change contract (`stacks.py`) is unchanged by the background first poll:
    the poll that confirms the feeder is running the other stack reloads the entry, and the
    reloaded entry's platforms build their entities against the new stack -- the LibreFeed-only
    hopper entities are no longer provided, the both-stacks ones are."""
    registry = er.async_get(hass)
    hopper_full = registry.async_get_entity_id("button", DOMAIN, f"{SERIAL}_hopper_full")
    feed = registry.async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed")
    assert hass.states.get(hopper_full).state != STATE_UNAVAILABLE

    # Ingest is not what this test is about, and the old coordinator's own pass would still be
    # reading the store as the reload closes it.
    monkeypatch.setattr(configured_entry.runtime_data, "_schedule_ingest", lambda *args: None)
    fake_agent.stack = "vendor"
    await configured_entry.runtime_data.async_refresh()  # the poll that notices the switch
    await hass.async_block_till_done(wait_background_tasks=True)

    assert configured_entry.state is ConfigEntryState.LOADED
    assert hass.states.get(feed).state != STATE_UNAVAILABLE
    assert hass.states.get(hopper_full).state == STATE_UNAVAILABLE
    assert hass.states.get(hopper_full).attributes.get("restored") is True


# --- startup budget, part 2: nothing the model build or CoralHub does may hold setup ----------

_CORALHUB_OPTIONS = {CONF_CORALHUB_URL: "http://coralhub.invalid:8080"}


@pytest.fixture
def coralhub_never_answers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """A CoralHub whose health check is accepted and never answered -- the request the
    start-up rebuild opens with, and the one that used to hold setup. Every other request fails
    at once (as a real one would after its timeouts), so the first poll's ingest pass, which
    also asks CoralHub for embeddings, can finish and a test can wait for it. Returns the
    requests asked, in order."""
    asked: list[tuple[str, str]] = []

    async def health_hangs_the_rest_fail(
        self: CoralHubClient, method: str, path: str, payload: Any
    ) -> Any:
        asked.append((method, path))
        if path == "/api/v1/health":
            await asyncio.Event().wait()
        return None

    monkeypatch.setattr(CoralHubClient, "_request", health_hangs_the_rest_fail)
    return asked


async def test_setup_waits_for_the_feeders_first_data_but_not_for_the_start_up_sweeps(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setup used to wait for the whole start-up task, sweeps included, for as long as its budget
    allowed: a slow relink of unlinked clips held Home Assistant's start although the feeder had
    long answered. It now returns as soon as the feeder's entities exist, and diagnostics says
    when each step finished."""
    release = asyncio.Event()

    async def slow_sweep(self: Any) -> None:
        await release.wait()

    monkeypatch.setattr(kibble_mod.ClipLinker, "async_relink_recent", slow_sweep)
    entry = _make_entry()
    entry.add_to_hass(hass)

    async with asyncio.timeout(SETUP_BUDGET_SECONDS / 2):  # a regression waits out the budget
        assert await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None
    assert not coordinator.startup_task.done()  # the sweep is still going, in the background
    seconds = coordinator.setup_seconds
    assert seconds["store_open"] <= seconds["platforms_forwarded"] <= seconds["first_data"] <= seconds["setup_returned"]
    assert "startup_done" not in seconds

    release.set()
    await coordinator.startup_task
    assert coordinator.setup_seconds["startup_done"] >= seconds["setup_returned"]
    await hass.async_block_till_done()  # the first poll's ingest pass, which uses the store


async def test_while_home_assistant_is_starting_setup_does_not_wait_for_the_feeder(
    hass: HomeAssistant, enable_custom_integrations: None, feeder_door: _FeederDoor
) -> None:
    """At a real restart the feeder's first data landed 7.9 s after setup began (the model build
    comes first), so waiting out the 5 s budget only held Home Assistant's own start for nothing.
    While Home Assistant is starting, setup now returns as soon as its own local work is done;
    the entities still appear when the feeder answers."""
    assert await async_setup_component(hass, DOMAIN, {})
    hass.set_state(CoreState.not_running)  # as during Home Assistant's own start
    entry = _make_entry()
    entry.add_to_hass(hass)

    async with asyncio.timeout(SETUP_BUDGET_SECONDS / 2):  # a regression waits out the budget
        assert await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.data is None and not coordinator.startup_task.done()
    assert set(coordinator.loaded_platforms) == set(PLATFORMS)
    assert "first_data" not in coordinator.setup_seconds

    feeder_door.open.set()  # the feeder answers while Home Assistant is still starting
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.data is not None
    assert er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None
    assert coordinator.setup_seconds["first_data"] >= coordinator.setup_seconds["setup_returned"]
    hass.set_state(CoreState.running)


async def test_the_later_entry_syncs_the_households_cats_off_the_setup_path(
    hass: HomeAssistant, enable_custom_integrations: None, fake_agent: FakeFeeder
) -> None:
    """Feeder and Founty share one cat roster: the entry that comes up later copies the cats both
    ways. That was awaited inside setup (2.5 s at a real restart); it now runs in the start-up
    task -- after the platforms are forwarded, before the first poll creates the entities."""
    first = _make_entry()
    first.add_to_hass(hass)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    await first.runtime_data.store.async_add_cat("Kitty")

    second = _make_entry(entry_id=SECOND_ENTRY_ID, unique_id=SERIAL + "-2")
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)

    coordinator = second.runtime_data
    assert [cat["name"] for cat in await coordinator.store.async_cats()] == ["Kitty"]
    seconds = coordinator.setup_seconds
    assert seconds["platforms_forwarded"] <= seconds["peers_synced"] <= seconds["first_data"]
    await hass.async_block_till_done()


async def test_a_coralhub_that_never_answers_delays_neither_setup_nor_the_feeders_entities(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    fake_agent: FakeFeeder,
    coralhub_never_answers: list[tuple[str, str]],
) -> None:
    """CoralHub is optional, off-box and slow to fail: its health check alone is up to two 10 s
    attempts, and setup used to await it (inside the identity engine's rebuild) before it even
    began the feeder's poll. A CoralHub that accepts the request and never answers must now cost
    neither setup nor the feeder's entities anything: it is asked in a task of its own."""
    entry = _make_entry(options=_CORALHUB_OPTIONS)
    entry.add_to_hass(hass)

    async with asyncio.timeout(SETUP_BUDGET_SECONDS + 1):  # a regression fails, not hangs
        assert await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.data is not None  # the feeder's poll landed although CoralHub never answered
    assert er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None
    # ...and CoralHub really is being asked, in its own task, which is still waiting.
    assert coralhub_never_answers.count(("GET", "/api/v1/health")) == 1
    assert coordinator.coral_task is not None and not coordinator.coral_task.done()
    await hass.async_block_till_done()  # the first poll's ingest pass, which uses the store


async def test_unloading_while_coralhub_is_still_being_asked_cancels_its_task(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    fake_agent: FakeFeeder,
    coralhub_never_answers: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CoralHub task reads the store, which `async_unload_entry` closes -- so unloading
    cancels the task first rather than leaving it to Home Assistant's own cleanup afterwards."""
    entry = await _setup_with_budget(hass, monkeypatch, SETUP_BUDGET_SECONDS, _CORALHUB_OPTIONS)
    coordinator = entry.runtime_data
    coral = coordinator.coral_task
    assert coral is not None and not coral.done()
    await hass.async_block_till_done()  # the first poll's ingest pass: finish before the store closes

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert coral.cancelled()
    assert coordinator.coral_task is None


async def test_the_cat_recognition_model_is_built_before_the_first_poll(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first poll schedules the first ingest, and a verdict is silently skipped while there
    is no model -- so the model has to exist by then. Setup used to guarantee that by building
    it first; now the start-up task does, in that same order."""
    polls_when_the_build_finished: list[int] = []
    build = IdentityEngine.async_rebuild_histogram

    async def build_and_note_the_polls(self: IdentityEngine) -> None:
        await build(self)
        polls_when_the_build_finished.append(feeder_door.state_polls)

    monkeypatch.setattr(IdentityEngine, "async_rebuild_histogram", build_and_note_the_polls)
    feeder_door.open.set()

    entry = await _setup_with_budget(hass, monkeypatch, SETUP_BUDGET_SECONDS)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert polls_when_the_build_finished == [0]
    assert entry.runtime_data.engine._model is not None
    assert entry.runtime_data.data is not None


async def test_a_slow_model_build_never_holds_setup_and_the_feeders_entities_follow_it(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The histogram model's leave-one-out accuracy grows with the square of the training set
    (close to a minute at 1000 samples, measured with synthetic features), and setup used to
    await it. A build that has not finished costs setup nothing; the feeder's poll -- and so its
    entities -- follow the build, as they always did."""
    finish = asyncio.Event()

    async def slow_build(self: IdentityEngine) -> None:
        await finish.wait()

    monkeypatch.setattr(IdentityEngine, "async_rebuild_histogram", slow_build)
    feeder_door.open.set()  # the feeder itself answers at once

    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    coordinator = entry.runtime_data
    assert coordinator.data is None
    assert feeder_door.state_polls == 0  # the poll waits for the model: ingest needs it

    finish.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.data is not None
    assert er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None


async def test_a_failing_model_build_is_logged_and_the_feeder_still_comes_up(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The feeder, its schedule and its feed buttons matter more than cat recognition: a model
    build that raises must not leave the entry loaded with no entities and no explanation."""

    async def broken_build(self: IdentityEngine) -> None:
        raise RuntimeError("corrupt training row")

    monkeypatch.setattr(IdentityEngine, "async_rebuild_histogram", broken_build)
    feeder_door.open.set()

    entry = await _setup_with_budget(hass, monkeypatch, SETUP_BUDGET_SECONDS)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.runtime_data.data is not None
    assert er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{SERIAL}_feed") is not None
    assert "Building Kibble's cat-recognition model failed" in caplog.text
    assert "corrupt training row" in caplog.text


# --- a feeder that never answers: the repair issue -----------------------------------------------


async def test_a_feeder_that_never_answers_raises_the_repair_and_answering_clears_it(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Home Assistant started with the feeder switched off or unreachable: the entry loads (it
    no longer sits in a setup-retry state) and keeps trying, so the repair is how a user is
    told. Raised after the same three failed attempts as for a feeder that stopped answering;
    it survives every further failed attempt and goes only when the feeder really answers."""
    monkeypatch.setattr(coordinator_mod, "FIRST_POLL_RETRY_MIN", 0.02)
    monkeypatch.setattr(coordinator_mod, "FIRST_POLL_RETRY_MAX", 0.02)
    threshold = coordinator_mod.CONSECUTIVE_FAILURES_FOR_UNAVAILABLE
    feeder_door.open.set()
    feeder_door.refuse_state_polls = 10**9  # switched off

    entry = await _setup_with_budget(hass, monkeypatch, 0.05)
    coordinator = entry.runtime_data
    issues = ir.async_get(hass)
    issue_id = f"{ISSUE_FEEDER_UNRESPONSIVE}_{entry.entry_id}"

    async with asyncio.timeout(10):
        while coordinator.consecutive_failures < threshold:
            assert issues.async_get_issue(DOMAIN, issue_id) is None  # below the threshold: not yet
            await asyncio.sleep(0.005)

    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == ISSUE_FEEDER_UNRESPONSIVE_SINCE_START
    assert issue.severity is ir.IssueSeverity.WARNING and issue.is_fixable is False
    assert issue.translation_placeholders["name"] == entry.title
    assert "connection refused" in issue.translation_placeholders["error"]

    # Home Assistant can actually find that wording (a missing key renders as a bare id).
    wording = await async_get_translations(hass, "en", "issues", [DOMAIN])
    for part in ("title", "description"):
        assert f"component.{DOMAIN}.issues.{ISSUE_FEEDER_UNRESPONSIVE_SINCE_START}.{part}" in wording

    # Still failing: the issue stays.
    failures_so_far = coordinator.consecutive_failures
    async with asyncio.timeout(10):
        while coordinator.consecutive_failures < failures_so_far + 2:
            await asyncio.sleep(0.005)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    feeder_door.refuse_state_polls = 0  # the feeder is back
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.data is not None
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_the_first_answer_clears_a_repair_an_earlier_load_of_the_entry_left_behind(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    feeder_door: _FeederDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reloading the entry while the feeder is unreachable leaves the repair standing, and the
    replacement coordinator never failed itself -- its failure counter is zero when the feeder
    answers -- so only landing its first data can clear the issue."""
    issue_id = f"{ISSUE_FEEDER_UNRESPONSIVE}_{ENTRY_ID}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_FEEDER_UNRESPONSIVE_SINCE_START,
        translation_placeholders={"name": "Cat Feeder", "failures": "5", "error": "timed out"},
    )
    feeder_door.open.set()

    entry = await _setup_with_budget(hass, monkeypatch, SETUP_BUDGET_SECONDS)

    assert entry.runtime_data.data is not None
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.async_block_till_done()  # the first poll's ingest pass, which uses the store


# --- Home Assistant 2026.11: entity ids change in place; reloads come from the flows ---------------

# Home Assistant 2026.11 renames an entity in place; before that every rename removed the entity
# and added it again. The hook is what tells the two apart.
IN_PLACE_ENTITY_ID_CHANGE = hasattr(Entity, "async_entity_id_changed")


def _live_entity(hass: HomeAssistant, entity_id: str) -> Entity:
    """The entity object currently serving `entity_id` (there is no public lookup for it)."""
    [entity] = [
        platform.entities[entity_id]
        for platform in async_get_platforms(hass, DOMAIN)
        if entity_id in platform.entities
    ]
    return entity


@pytest.mark.parametrize(
    ("domain", "key"),
    [
        ("number", "feed_amount"),
        ("switch", "hopper_divider"),
        ("switch", "auto_learn"),
        ("text", "hopper_1_food"),
        ("media_player", "speaker"),
    ],
)
async def test_renaming_an_entity_id_is_done_in_place_where_home_assistant_supports_it(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    domain: str,
    key: str,
) -> None:
    """These five classes define `async_added_to_hass`/`async_will_remove_from_hass`, so from
    Home Assistant 2026.11 they only get the in-place rename once they implement
    `async_entity_id_changed` -- without it a rename keeps removing and re-adding them (and
    from 2027.11 would stop them working properly). Either way the entity must come out under
    the new id with its state intact and still follow the feeder's polls."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{SERIAL}_{key}")
    assert entity_id is not None
    entity = _live_entity(hass, entity_id)
    state_before = hass.states.get(entity_id)
    assert state_before is not None

    torn_down: list[str] = []
    real_will_remove = entity.async_will_remove_from_hass

    async def counting_will_remove() -> None:
        torn_down.append(entity.entity_id)
        await real_will_remove()

    # On the instance, not the class: Home Assistant decides from the class whether a rename
    # has to rebuild the entity, and this test must not change that decision. Taken off again
    # in the `finally` rather than by `monkeypatch`, whose undo would leave a method bound to
    # the entity in the entity's own `__dict__`: a reference cycle that outlives the test.
    entity.async_will_remove_from_hass = counting_will_remove
    new_entity_id = f"{domain}.renamed_{key}"
    try:
        registry.async_update_entity(entity_id, new_entity_id=new_entity_id)
        await hass.async_block_till_done()
    finally:
        del entity.async_will_remove_from_hass

    assert hass.states.get(entity_id) is None
    state_after = hass.states.get(new_entity_id)
    assert state_after is not None
    assert state_after.state == state_before.state
    assert entity.entity_id == new_entity_id
    assert _live_entity(hass, new_entity_id) is entity
    assert torn_down == ([] if IN_PLACE_ENTITY_ID_CHANGE else [entity_id])

    # Still wired to the coordinator: the next poll writes the state under the new id.
    await configured_entry.runtime_data.async_request_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(new_entity_id) is not None
    assert hass.states.get(entity_id) is None


class _SetupCounter:
    """Counts how often the entry is set up -- one per reload."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entry_ids: list[str] = []
        real_setup = kibble_mod.async_setup_entry

        async def counting_setup(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
            self.entry_ids.append(entry.entry_id)
            return await real_setup(hass, entry)

        monkeypatch.setattr(kibble_mod, "async_setup_entry", counting_setup)


async def test_saving_options_reloads_the_entry_once_and_no_update_listener_is_registered(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The options flow reloads the entry itself (`OptionsFlowWithReload`); a config entry
    update listener beside it is an error from Home Assistant 2026.12. So the entry carries no
    listener, and saving changed options still replaces the running coordinator exactly once.
    No camera is chosen here: the form must save with the camera picker left blank (it used to
    reject that, because the picker validated its own empty default)."""
    assert configured_entry.update_listeners == []
    coordinator_before = configured_entry.runtime_data
    setups = _SetupCounter(monkeypatch)

    result = await hass.config_entries.options.async_init(configured_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_ENABLE_SCHEDULE_WRITES: True, CONF_RETENTION_DAYS: 30},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)

    assert configured_entry.options[CONF_ENABLE_SCHEDULE_WRITES] is True
    assert configured_entry.options[CONF_RETENTION_DAYS] == 30
    assert configured_entry.options[CONF_STREAM_ENTITY] == ""
    assert configured_entry.state is ConfigEntryState.LOADED
    assert configured_entry.runtime_data is not coordinator_before
    assert setups.entry_ids == [configured_entry.entry_id]
    assert configured_entry.update_listeners == []


async def test_adding_the_same_feeder_at_a_new_address_updates_the_entry_and_reloads_it_once(
    hass: HomeAssistant,
    configured_entry: MockConfigEntry,
    fake_agent: FakeFeeder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feeder's serial identifies it, so adding it again under a new address just moves the
    existing entry (`_abort_if_unique_id_configured(updates=...)`), which core reloads by itself:
    the integration used to reload a second time through its own update listener."""
    coordinator_before = configured_entry.runtime_data
    setups = _SetupCounter(monkeypatch)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_HOST: "192.0.2.99", CONF_PORT: PORT}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    await hass.async_block_till_done(wait_background_tasks=True)

    assert configured_entry.data[CONF_HOST] == "192.0.2.99"
    assert configured_entry.state is ConfigEntryState.LOADED
    assert configured_entry.runtime_data is not coordinator_before
    assert setups.entry_ids == [configured_entry.entry_id]
