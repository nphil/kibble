"""Skipping scheduled feeds, as far as Home Assistant is concerned: reading the feeder's skip
fields, asking it to skip or cancel, keeping a skip across an edit, and showing a skipped feed on
the timeline without ever treating it as a feed that happened. The skipping itself (the countdown,
"a manual feed is untouched", surviving a restart) is the feeder's and is tested in librefeed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from kibble.api import KibbleClient, ScheduleEntry, ScheduleState
from kibble.const import CONF_ENABLE_SCHEDULE_WRITES
from kibble.coordinator import KibbleCoordinator
from kibble.sensor import KibbleScheduleSensor, next_feed_at
from kibble.store import _SyncStore
from kibble.websocket import _feed_view, _render_feeds

# What librefeedd answers on `GET /schedule` after "skip the next 2 of the noon feed".
_SKIPPING = {
    "entries": [
        {
            "id": "noon", "time": "12:00", "amount_l": 1, "amount_r": 3, "enabled": True,
            "next_fire_utc": 1_800_300_000, "skip_left": 2,
            "skipping_utc": [1_800_127_200, 1_800_213_600],
        },
        {
            "id": "night", "time": "00:00", "amount_l": 2, "amount_r": 4, "enabled": True,
            "next_fire_utc": 1_800_100_000, "skip_left": 0, "skipping_utc": [],
        },
    ],
    "last_modified": 5,
    "skip_max": 14,
    "skips": [
        {"entry_id": "noon", "date": "2026-12-05", "due_utc": 1_800_041_000, "at_utc": 1_800_041_015,
         "amount_l": 1, "amount_r": 3},
    ],
}


def test_the_feeders_skip_fields_are_read() -> None:
    state = ScheduleState.from_json(_SKIPPING)
    noon, night = state.entries
    assert (noon.skip_left, noon.skipping_utc) == (2, (1_800_127_200, 1_800_213_600))
    assert (night.skip_left, night.skipping_utc) == (0, ())
    assert state.skip_supported and state.skip_max == 14
    assert [(s.entry_id, s.date, s.due_utc, s.amount_l + s.amount_r) for s in state.skips] == [
        ("noon", "2026-12-05", 1_800_041_000, 4)
    ]


def test_a_feeder_without_skip_support_reads_as_unsupported_not_as_zero_skips() -> None:
    """An older feeder has no `skip_max`; the card must be able to tell that from "supported,
    nothing skipped" so it hides the controls instead of offering a button that 404s."""
    state = ScheduleState.from_json(
        {"entries": [{"id": "a", "time": "07:00", "amount_l": 1, "amount_r": 1, "enabled": True}]}
    )
    assert not state.skip_supported
    assert state.entries[0].skip_left == 0 and state.skips == ()


async def test_the_client_sends_a_count_or_a_date_to_the_skip_route() -> None:
    client = object.__new__(KibbleClient)
    client._request = AsyncMock(return_value=_SKIPPING)
    state = await client.schedule_skip("noon", count=2)
    client._request.assert_awaited_with("POST", "/schedule/entry/skip", {"id": "noon", "count": 2})
    assert state.entries[0].skip_left == 2
    await client.schedule_skip("noon", until="2026-12-24")
    client._request.assert_awaited_with("POST", "/schedule/entry/skip", {"id": "noon", "until": "2026-12-24"})
    await client.schedule_skip("noon", count=0)  # cancel: the number zero must not be dropped as "falsy"
    client._request.assert_awaited_with("POST", "/schedule/entry/skip", {"id": "noon", "count": 0})


def _fake_coordinator(entries: list[ScheduleEntry], *, skip_max: int = 14, writes: bool = True) -> SimpleNamespace:
    data = SimpleNamespace(schedule=ScheduleState(entries=tuple(entries), last_modified=0, raw={}, skip_max=skip_max))
    me = SimpleNamespace(
        data=data,
        client=AsyncMock(),
        entry=SimpleNamespace(options={CONF_ENABLE_SCHEDULE_WRITES: writes}),
        single_hopper=False,
        async_request_refresh=AsyncMock(),
        async_update_listeners=lambda: None,
    )
    me.card_entries = lambda: KibbleCoordinator.card_entries(me)
    me.resolve_card_entry_id = lambda card_id: KibbleCoordinator.resolve_card_entry_id(me, card_id)
    me.card_amounts = lambda amount: KibbleCoordinator.card_amounts(me, amount)
    me._require_schedule_writes_enabled = lambda: KibbleCoordinator._require_schedule_writes_enabled(me)
    me._restore_skip = lambda entry_id, left: KibbleCoordinator._restore_skip(me, entry_id, left)
    return me


def _entry(id: str, time: str, skip_left: int = 0, enabled: bool = True) -> ScheduleEntry:
    return ScheduleEntry(id=id, time=time, amount_l=1, amount_r=1, enabled=enabled, skip_left=skip_left)


async def test_skipping_goes_to_the_feeder_and_refreshes() -> None:
    me = _fake_coordinator([_entry("a", "07:00"), _entry("b", "19:00")])
    await KibbleCoordinator.async_schedule_skip(me, "1", count=3)  # the card's own index scheme
    me.client.schedule_skip.assert_awaited_once_with("b", count=3, until=None)
    me.async_request_refresh.assert_awaited_once()


async def test_skipping_is_refused_with_a_plain_message_on_a_feeder_too_old_for_it() -> None:
    me = _fake_coordinator([_entry("a", "07:00")], skip_max=0)
    with pytest.raises(ServiceValidationError) as err:
        await KibbleCoordinator.async_schedule_skip(me, "a", count=1)
    assert err.value.translation_key == "schedule_skip_unsupported"
    me.client.schedule_skip.assert_not_awaited()


async def test_a_skip_survives_editing_the_entry_which_is_remove_then_add() -> None:
    me = _fake_coordinator([_entry("a", "07:00", skip_left=2)])
    await KibbleCoordinator.async_schedule_card_edit(me, "a", "08:30", 4)
    me.client.remove_schedule_entry.assert_awaited_once_with("a")
    me.client.add_schedule_entry.assert_awaited_once_with("08:30", 4, 4, True, "a")
    me.client.schedule_skip.assert_awaited_once_with("a", count=2)


async def test_editing_an_entry_with_no_skip_does_not_start_one() -> None:
    me = _fake_coordinator([_entry("a", "07:00")])
    await KibbleCoordinator.async_schedule_card_edit(me, "a", "08:30", 4)
    me.client.schedule_skip.assert_not_awaited()


def test_the_next_feed_sensor_value_is_already_the_feed_after_the_skips() -> None:
    state = ScheduleState.from_json(_SKIPPING)
    # night (1_800_100_000) is sooner than noon's first feed after its skips (1_800_300_000):
    assert next_feed_at(state.entries) == 1_800_100_000
    only_noon = ScheduleState.from_json({**_SKIPPING, "entries": _SKIPPING["entries"][:1]})
    assert next_feed_at(only_noon.entries) == 1_800_300_000


def test_the_schedule_sensor_tells_the_card_what_is_skipped_and_whether_it_can_be() -> None:
    sensor = object.__new__(KibbleScheduleSensor)
    sensor.coordinator = SimpleNamespace(data=SimpleNamespace(schedule=ScheduleState.from_json(_SKIPPING)))
    attrs = sensor.extra_state_attributes
    noon = attrs["entries"][0]
    assert noon["skip_left"] == 2 and len(noon["skipping"]) == 2
    assert noon["skipping"][0].startswith("2027-")  # ISO text, not a bare number
    assert noon["next_fire"] > noon["skipping"][1]  # the real next feed comes after the skipped ones
    assert attrs["skip_supported"] is True and attrs["skip_max"] == 14


# --- the timeline ------------------------------------------------------------------------------


def test_a_skipped_feed_is_on_the_timeline_but_never_counts_as_food(tmp_path: Path) -> None:
    store = _SyncStore(tmp_path, "entry1")
    store.upsert_feed(
        uid="f1", device_feed_id="1", ts=2000, portions=4.0, scheduled=True, confirmed=True,
        before=None, after=None, amount1=1, amount2=3, food1=None, food2=None, single=False,
    )
    store.ingest_skips([("skip-noon-2026-12-05", 3000, 1, 3)])
    store.ingest_skips([("skip-noon-2026-12-05", 3000, 1, 3)])  # the feeder repeats its log every poll

    items = store.timeline_page(limit=10, cursor=None)["items"]
    assert [i["uid"] for i in items] == ["skip-noon-2026-12-05", "f1"]  # newest first, one row each
    skipped = items[0]
    assert skipped["kind"] == "feed" and skipped["start"] == 3000
    assert skipped["feed"]["skipped"] is True and skipped["feed"]["portions"] == 4
    assert "skipped" not in items[1]["feed"]
    # Nothing was dispensed, so it must not be in the table every feed-derived estimate reads.
    assert store.conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0] == 1


def test_skipped_feeds_page_with_the_rest_and_age_out_with_them(tmp_path: Path) -> None:
    store = _SyncStore(tmp_path, "entry1")
    store.ingest_skips([(f"skip-a-{d}", 1000 + d, 1, 1) for d in range(5)])
    first = store.timeline_page(limit=2, cursor=None)
    second = store.timeline_page(limit=2, cursor=first["cursor"])
    assert [i["start"] for i in first["items"] + second["items"]] == [1004, 1003, 1002, 1001]
    store._purge_older_than(1003)
    assert [i["start"] for i in store.timeline_page(limit=10, cursor=None)["items"]] == [1004, 1003]


def test_the_timeline_feed_view_marks_a_skipped_feed_and_leaves_normal_ones_alone() -> None:
    coordinator = SimpleNamespace(single_hopper=False, hopper_food=lambda n: None)
    stored = {
        "portions": 4, "scheduled": True, "confirmed": False, "amount1": 1, "amount2": 3,
        "food1": None, "food2": None, "single": None,
    }
    assert "skipped" not in _feed_view(coordinator, stored)
    view = _feed_view(coordinator, {**stored, "skipped": True})
    assert view["skipped"] is True and view["confirmed"] is False
    assert view["sides"] == []  # nothing was dispensed, so no per-hopper split for the bowl picture
    assert _render_feeds(coordinator, [{"uid": "x", "feed": {**stored, "skipped": True}}])[0]["feed"]["skipped"]
