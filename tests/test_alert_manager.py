"""`AlertManager`: the alert rules wired to the store, Repairs, notifications and the Problem
sensor -- raise, clear, an unreachable feeder at meal time, "Clear alerts", a restart and the
deliberate switch to the vendor software -- and to the phone when a hopper is running out."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from kibble import alert_manager
from kibble.alert_manager import AlertManager
from kibble.alerts import ALERT_FALLBACK_MODE, ALERT_MEAL_MISSED, ALERT_MEAL_SHORT
from kibble.api import HopperFill, ScheduleState
from kibble.binary_sensor import KibbleProblemSensor
from kibble.const import CONF_LOW_FOOD_NOTIFY, CONF_NOTIFY_SERVICE
from kibble.stacks import Stack

DUE = int(datetime(2026, 12, 16, 0, 0, tzinfo=UTC).timestamp())


class _Store:
    """The three store calls the manager makes, in memory."""

    def __init__(self) -> None:
        self.alert_state: dict = {}
        self.feeds: list[dict] = []
        self.writes = 0

    async def async_get_alert_state(self) -> dict:
        return self.alert_state

    async def async_set_alert_state(self, state) -> None:
        self.alert_state = dict(state)
        self.writes += 1

    async def async_feed_rows_since(self, since: int) -> list[dict]:
        return [f for f in self.feeds if f["ts"] >= since]


def _schedule(*, outcome: str | None = None, at_utc: int | None = None, skipping: tuple[int, ...] = ()) -> ScheduleState:
    entry = {
        "id": "m1", "time": "00:00", "amount_l": 2, "amount_r": 4, "enabled": True,
        "skipping_utc": list(skipping),
    }
    if outcome:
        entry.update(last_fired_date="2026-12-16", last_fired_outcome=outcome, last_fired_at_utc=at_utc)
    return ScheduleState.from_json({"entries": [entry], "last_modified": 100})


def _fill(remaining: int, *, at: int = 1, percent: int = 100, capacity: int = 125) -> HopperFill:
    return HopperFill(at, percent, capacity * percent // 100 - remaining, capacity, False, remaining)


def _data(
    stack: Stack | None, schedule: ScheduleState | None = None, *, fountain: bool = False,
    fills: tuple[HopperFill | None, HopperFill | None] = (None, None),
):
    return SimpleNamespace(
        detected_stack=stack,
        schedule=schedule or ScheduleState.from_json({"entries": []}),
        feeds=[],
        state=SimpleNamespace(is_fountain=fountain, raw={}, hopper_fill=fills),
    )


class _World:
    """One manager with fakes around it, and a clock the test moves."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, store: _Store | None = None) -> None:
        self.now = DUE
        self.store = store or _Store()
        self.issues: dict[str, dict] = {}
        self.notifications: dict[str, str] = {}
        self.created = Mock()
        self.coordinator = SimpleNamespace(
            store=self.store, data=None,
            entry=SimpleNamespace(entry_id="entry1", title="Cat Feeder", options={}),
            async_update_listeners=Mock(), alerts=None, single_hopper=False,
            hopper_food=lambda n: ("Freeze-dried", "Kibble")[n - 1],
            startup_task=SimpleNamespace(done=lambda: True),
        )
        self.notify = SimpleNamespace(
            has_service=Mock(return_value=True), async_call=AsyncMock()
        )
        self.hass = SimpleNamespace(
            async_create_background_task=lambda coro, name: asyncio.get_running_loop().create_task(coro),
            services=self.notify,
        )
        monkeypatch.setattr(alert_manager, "time", SimpleNamespace(time=lambda: self.now))
        monkeypatch.setattr(alert_manager, "async_track_time_interval", lambda *a, **k: Mock())
        monkeypatch.setattr(alert_manager.ir, "async_create_issue", self._create_issue)
        monkeypatch.setattr(alert_manager.ir, "async_delete_issue", lambda _h, _d, iid: self.issues.pop(iid, None))
        monkeypatch.setattr(
            alert_manager.persistent_notification, "async_create",
            lambda _h, message, title=None, notification_id=None: self.notifications.__setitem__(notification_id, message),
        )
        monkeypatch.setattr(
            alert_manager.persistent_notification, "async_dismiss",
            lambda _h, notification_id: self.notifications.pop(notification_id, None),
        )
        self.manager = self.make_manager()

    def _create_issue(self, _hass, _domain, issue_id, **kwargs) -> None:
        self.created(issue_id)
        self.issues[issue_id] = kwargs

    def make_manager(self) -> AlertManager:
        manager = AlertManager(self.hass, self.coordinator)
        self.coordinator.alerts = manager
        return manager

    async def start(self) -> None:
        await self.manager.async_start()
        await self.settle()

    async def settle(self) -> None:
        task = self.manager._task
        if task is not None:
            await task

    async def at(self, seconds_after_due: int) -> None:
        self.now = DUE + seconds_after_due
        await self.manager.async_evaluate()

    async def fill(self, *fills: HopperFill | None) -> None:
        """The feeder reports these counts (2 + 4 portions a day are scheduled), judged now."""
        self.coordinator.data = _data(Stack.LIBREFEED, _schedule(), fills=fills)
        await self.manager.async_evaluate()

    def phone(self) -> list[str]:
        """What the phone was sent, oldest first."""
        return [call.args[2]["message"] for call in self.notify.async_call.call_args_list]

    def sensor(self) -> KibbleProblemSensor:
        sensor = object.__new__(KibbleProblemSensor)
        sensor.coordinator = self.coordinator
        return sensor


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def test_a_missed_meal_raises_one_issue_one_notification_and_turns_the_sensor_on(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule())

    await world.at(300)
    assert not world.sensor().is_on

    await world.at(601)
    sensor = world.sensor()
    assert sensor.is_on
    assert sensor.extra_state_attributes["alerts"] == [ALERT_MEAL_MISSED]
    assert sensor.extra_state_attributes["message"] == "No record that the 12:00 AM meal (2 + 4 portions) was dispensed."
    assert sensor.extra_state_attributes["meal"] == {
        "time": "00:00", "label": "12:00 AM", "amount_l": 2, "amount_r": 4, "portions": 6,
        "dispensed": None, "due_utc": "2026-12-16T00:00:00+00:00",
    }
    assert sensor.extra_state_attributes["meals"] == [
        {"code": ALERT_MEAL_MISSED, **sensor.extra_state_attributes["meal"]},
    ]
    assert sensor.extra_state_attributes["since"] == "2026-12-16T00:00:00+00:00"
    assert list(world.issues) == ["meal_missed_entry1"]
    assert world.issues["meal_missed_entry1"]["translation_placeholders"]["meal"] == "12:00 AM"
    assert world.issues["meal_missed_entry1"]["is_fixable"] is False
    assert list(world.notifications.values()) == ["Cat Feeder: No record that the 12:00 AM meal (2 + 4 portions) was dispensed."]
    world.coordinator.async_update_listeners.assert_called()

    await world.at(1200)  # still the same episode: nothing is raised or announced twice
    assert world.created.call_count == 1


async def test_the_alert_clears_with_its_issue_and_notification_when_a_later_meal_is_confirmed(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule())
    await world.at(700)
    assert world.sensor().is_on

    world.coordinator.data = _data(Stack.LIBREFEED, _schedule(outcome="dispensed", at_utc=DUE + 800))
    world.store.feeds.append({"ts": DUE + 800, "amount1": 2, "amount2": 4, "portions": 6.0, "scheduled": 1})
    await world.at(900)

    assert not world.sensor().is_on
    assert world.sensor().extra_state_attributes["alerts"] == []
    assert world.issues == {} and world.notifications == {}


async def test_clear_alerts_acknowledges_a_missed_meal_and_survives_the_next_evaluation(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule())
    await world.at(700)
    assert world.sensor().is_on

    await world.manager.async_acknowledge()
    assert not world.sensor().is_on
    await world.at(900)
    assert not world.sensor().is_on
    assert world.issues == {}


async def test_an_unreachable_feeder_still_raises_the_miss_from_the_last_known_schedule(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule())
    await world.at(-3600)  # judged while healthy, an hour before the meal
    world.coordinator.last_update_success = False  # ...then the feeder stops answering

    await world.at(601)  # the data the sensor holds is the last poll's
    assert world.sensor().is_on
    assert [m.code for m in world.manager.snapshot.meals] == [ALERT_MEAL_MISSED]


async def test_after_a_restart_with_the_feeder_still_down_the_remembered_schedule_raises_the_miss(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule())
    await world.at(-3600)

    restarted = _World(monkeypatch, world.store)  # nothing in memory but what the store holds; no poll yet
    restarted.now = DUE + 601
    await restarted.start()

    assert [m.code for m in restarted.manager.snapshot.meals] == [ALERT_MEAL_MISSED]
    assert list(restarted.issues) == ["meal_missed_entry1"]


async def test_a_skipped_occurrence_raises_nothing(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule(skipping=(DUE,)))
    await world.at(3600)
    assert not world.sensor().is_on
    assert world.issues == {}


async def test_a_short_meal_raises_meal_short_with_how_much_came_out(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule(outcome="dispensed", at_utc=DUE + 20))
    world.store.feeds.append({"ts": DUE + 20, "amount1": 1, "amount2": 2, "portions": 3.0, "scheduled": 1})
    await world.at(120)

    assert world.sensor().extra_state_attributes["alerts"] == [ALERT_MEAL_SHORT]
    assert world.sensor().extra_state_attributes["meal"]["dispensed"] == 3
    assert world.sensor().extra_state_attributes["message"] == "The 12:00 AM meal came out short: 3 of 6 portions."
    assert list(world.issues) == ["meal_short_entry1"]


async def test_fallback_mode_raises_once_librefeed_has_been_seen_and_clears_when_it_is_back(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.VENDOR)
    await world.at(0)
    assert not world.sensor().is_on  # never saw librefeed on this device

    world.coordinator.data = _data(Stack.LIBREFEED)
    await world.at(10)
    world.coordinator.data = _data(Stack.VENDOR)
    await world.at(20)

    sensor = world.sensor()
    assert sensor.is_on and sensor.extra_state_attributes["alerts"] == [ALERT_FALLBACK_MODE]
    assert sensor.extra_state_attributes["message"] == (
        "Cat Feeder is running its backup software. Scheduled meals may not match your schedule."
    )
    assert list(world.issues) == ["fallback_mode_entry1"]
    assert world.issues["fallback_mode_entry1"]["translation_placeholders"] == {"name": "Cat Feeder"}

    world.coordinator.data = _data(Stack.LIBREFEED)
    await world.at(500)
    assert not world.sensor().is_on
    assert world.issues == {} and world.notifications == {}


async def test_a_restart_remembers_librefeed_and_does_not_announce_the_same_episode_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED)
    await world.at(10)
    world.coordinator.data = _data(Stack.VENDOR)
    await world.at(20)
    assert len(world.notifications) == 1
    world.notifications.clear()  # persistent notifications do not survive a Home Assistant restart

    # The stack change reloaded the entry: a brand-new manager over the same store.
    reloaded = _World(monkeypatch, world.store)
    reloaded.now = world.now
    reloaded.coordinator.data = _data(Stack.VENDOR)
    await reloaded.start()
    await reloaded.at(30)

    assert reloaded.sensor().is_on  # the fallback is still on: librefeed is remembered
    assert list(reloaded.issues) == ["fallback_mode_entry1"]  # the Repairs issue is raised again...
    assert reloaded.notifications == {}  # ...but the owner is not notified a second time


async def test_switching_to_the_vendor_software_on_purpose_is_not_a_fallback(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED)
    await world.at(10)

    world.manager.forget_librefeed()
    await world.settle()
    world.coordinator.data = _data(Stack.VENDOR)
    await world.at(20)

    assert not world.sensor().is_on
    assert world.issues == {}


async def test_the_state_is_only_written_when_it_changes(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED, _schedule())
    await world.at(10)
    writes = world.store.writes
    await world.at(20)
    await world.at(30)
    assert world.store.writes == writes


LOW = "Kibble runs out in about 5 days (20 portions left)."
OUT = "Kibble has probably run out. Refill it, then set its level on the feeder card."


async def test_the_phone_hears_once_that_food_is_low_and_once_that_it_ran_out(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.start()
    await world.fill(None, _fill(21))
    assert world.phone() == []
    await world.fill(None, _fill(20))
    await world.fill(None, _fill(16))  # the next day: already told
    assert world.phone() == [LOW]
    assert world.notify.async_call.call_args.args[:2] == ("notify", "mobile_app_my_phone")
    assert world.notify.async_call.call_args.args[2]["title"] == "Cat Feeder"
    assert not world.sensor().is_on  # a heads-up, not a problem

    # Home Assistant restarts: a new manager over the same store does not repeat it.
    restarted = _World(monkeypatch, world.store)
    await restarted.start()
    await restarted.fill(None, _fill(16))
    assert restarted.phone() == []
    await restarted.fill(None, _fill(0))
    await restarted.fill(None, _fill(0))
    assert restarted.phone() == [OUT]

    # Refilled: a new report starts over.
    await restarted.fill(None, _fill(125, at=2))
    assert restarted.phone() == [OUT]
    await restarted.fill(None, _fill(20, at=2))
    assert restarted.phone() == [OUT, LOW]


async def test_both_hoppers_are_told_apart(world: _World) -> None:
    await world.start()
    await world.fill(_fill(10, capacity=85), _fill(20))
    assert world.phone() == ["Freeze-dried runs out in about 5 days (10 portions left).", LOW]


async def test_with_the_divider_out_the_one_bin_is_judged_by_everything_scheduled(world: _World) -> None:
    await world.start()
    world.coordinator.single_hopper = True
    # Hopper 2's count is left over from before the divider came out.
    await world.fill(_fill(30, capacity=210), _fill(0))
    assert world.phone() == ["Food runs out in about 5 days (30 portions left)."]


async def test_a_low_food_notice_waits_for_the_phone_and_for_start_up(world: _World) -> None:
    await world.start()
    world.coordinator.startup_task = SimpleNamespace(done=lambda: False)  # names not restored yet
    await world.fill(None, _fill(20))
    world.coordinator.startup_task = SimpleNamespace(done=lambda: True)
    world.notify.has_service.return_value = False  # the phone's integration has not started yet
    await world.fill(None, _fill(20))
    assert world.phone() == []
    world.notify.has_service.return_value = True
    await world.fill(None, _fill(20))
    assert world.phone() == [LOW]


async def test_the_low_food_notice_can_be_turned_off_or_sent_elsewhere(world: _World) -> None:
    await world.start()
    world.coordinator.entry.options = {CONF_LOW_FOOD_NOTIFY: False}
    await world.fill(None, _fill(20))
    assert world.phone() == []
    world.coordinator.entry.options = {CONF_NOTIFY_SERVICE: "notify.mobile_app_other"}
    await world.fill(None, _fill(20))
    assert world.notify.async_call.call_args.args[:2] == ("notify", "mobile_app_other")


async def test_the_fountain_problem_sensor_adds_fallback_to_its_own_codes_and_exposes_the_watchdog(
    world: _World,
) -> None:
    await world.start()
    world.coordinator.last_update_success = True
    data = _data(Stack.LIBREFEED, fountain=True)
    data.fountain = SimpleNamespace(alerts=("pump_fault",))
    world.coordinator.data = data
    await world.at(10)
    data = _data(Stack.VENDOR, fountain=True)
    data.fountain = SimpleNamespace(alerts=("pump_fault",))
    data.state.raw = {"watchdog": {"proven": True, "daemon_restarts": 3, "last_heal": "network"}}
    world.coordinator.data = data
    await world.at(20)

    attrs = world.sensor().extra_state_attributes
    assert attrs["alerts"] == [ALERT_FALLBACK_MODE, "pump_fault"]
    assert attrs["message"].endswith("The fountain pump is not running. It may be blocked.")
    assert (attrs["daemon_restarts"], attrs["last_heal"]) == (3, "network")

    # An unreachable fountain keeps reporting its own fallback but not stale device codes.
    world.coordinator.last_update_success = False
    assert world.sensor().extra_state_attributes["alerts"] == [ALERT_FALLBACK_MODE]
    assert world.sensor().available is True


async def test_a_feeder_without_a_watchdog_object_has_no_watchdog_attributes(world: _World) -> None:
    await world.start()
    world.coordinator.data = _data(Stack.LIBREFEED)
    await world.at(10)
    assert "daemon_restarts" not in world.sensor().extra_state_attributes


async def test_a_deliberate_mode_switch_to_the_vendor_software_resets_the_fallback_memory() -> None:
    from kibble.coordinator import KibbleCoordinator

    coord = object.__new__(KibbleCoordinator)
    coord.client = SimpleNamespace(set_mode=Mock(side_effect=lambda mode: asyncio.sleep(0)))
    coord.alerts = SimpleNamespace(forget_librefeed=Mock())

    await coord.async_set_mode("librefeed")
    coord.alerts.forget_librefeed.assert_not_called()
    await coord.async_set_mode("vendor")
    coord.alerts.forget_librefeed.assert_called_once_with()


def test_the_schedule_entry_reads_what_the_feeder_last_did_with_it() -> None:
    entry = ScheduleState.from_json({"entries": [{
        "id": "m1", "time": "00:00", "amount_l": 2, "amount_r": 4, "enabled": True,
        "last_fired_date": "2026-12-16", "last_fired_outcome": "dispensed", "last_fired_at_utc": 1797373521,
    }, {"id": "m2", "time": "12:00", "amount_l": 1, "amount_r": 0}]}).entries
    assert (entry[0].last_fired_date, entry[0].last_fired_outcome, entry[0].last_fired_at_utc) == (
        "2026-12-16", "dispensed", 1797373521,
    )
    assert (entry[1].last_fired_date, entry[1].last_fired_outcome, entry[1].last_fired_at_utc) == (None, None, None)


def test_the_store_keeps_the_alert_state_and_lists_feeds_by_time(tmp_path) -> None:
    from kibble.store import _SyncStore

    store = _SyncStore(tmp_path, "entry1")
    assert store.get_alert_state() == {}
    store.set_alert_state({"seen": True, "notified": ["a"]})
    store.set_alert_state({"seen": True, "notified": ["a", "b"]})
    assert store.get_alert_state() == {"seen": True, "notified": ["a", "b"]}
    for ts, scheduled in ((100, 1), (300, 0), (200, 1)):
        store.upsert_feed(
            uid=f"f{ts}", device_feed_id=str(ts), ts=ts, portions=3.0, scheduled=bool(scheduled), confirmed=True,
            before=None, after=None, amount1=1, amount2=2, food1=None, food2=None, single=None,
        )
    rows = store.feed_rows_since(150)
    assert [(r["ts"], r["scheduled"], r["amount1"], r["amount2"]) for r in rows] == [(200, 1, 1, 2), (300, 0, 1, 2)]
