"""Runs the alert rules (`alerts.py`) for one config entry and turns the answer into what the user
sees: the `Problem` binary sensor, a Repairs issue and one persistent notification per episode, and
a phone notice when a hopper is about to run out.

It re-evaluates after every poll/push frame (`request_evaluate`) and on a 60 s timer -- the timer
is what raises "meal not dispensed" ten minutes after a meal was due while the feeder is
unreachable and no poll comes in at all. The durable bits (`AlertState`) live in the store, so a
restart or the reload a stack change triggers does not forget that LibreFeed was seen, which
alerts were already announced, or what the schedule was.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .alerts import (
    ALERT_FALLBACK_MODE,
    ALERT_MEAL_MISSED,
    ALERT_MEAL_SHORT,
    EXPIRE_AFTER_S,
    GRACE_S,
    AlertSnapshot,
    AlertState,
    HopperFood,
    MealFeed,
    MealProblem,
    NOTIFIED_KEEP,
    MealSchedule,
    alert_message,
    evaluate,
    food_notice,
)
from .const import (
    CONF_LOW_FOOD_NOTIFY,
    DEFAULT_LOW_FOOD_NOTIFY,
    DOMAIN,
    ISSUE_FALLBACK_MODE,
    ISSUE_MEAL_MISSED,
    ISSUE_MEAL_SHORT,
)
from .phone_notice import async_send_phone_notice, notify_service

if TYPE_CHECKING:
    from .coordinator import KibbleCoordinator

_LOGGER = logging.getLogger(__name__)

EVALUATE_INTERVAL = timedelta(seconds=60)

_ISSUE_KEYS = {
    ALERT_FALLBACK_MODE: ISSUE_FALLBACK_MODE,
    ALERT_MEAL_MISSED: ISSUE_MEAL_MISSED,
    ALERT_MEAL_SHORT: ISSUE_MEAL_SHORT,
}
_SEVERITY = {
    ALERT_FALLBACK_MODE: ir.IssueSeverity.WARNING,
    ALERT_MEAL_MISSED: ir.IssueSeverity.ERROR,
    ALERT_MEAL_SHORT: ir.IssueSeverity.WARNING,
}


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


class AlertManager:
    """One per config entry; `snapshot` is what the Problem sensor reads."""

    def __init__(self, hass: Any, coordinator: KibbleCoordinator) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self.state = AlertState()
        self.snapshot = AlertSnapshot()
        self._unsub: Any = None
        self._task: asyncio.Task[None] | None = None
        self._again = False
        self._raised: dict[str, str] = {}  # alert code -> episode key of its open issue
        self._saved: dict[str, Any] | None = None
        self._unsent_logged = False

    # --- lifecycle ---------------------------------------------------------------------------

    async def async_start(self) -> None:
        self.state = AlertState.from_json(await self._coordinator.store.async_get_alert_state())
        self._saved = self.state.to_json()
        self._unsub = async_track_time_interval(self._hass, self._on_timer, EVALUATE_INTERVAL)
        self.request_evaluate()

    async def async_stop(self) -> None:
        unsub, self._unsub = self._unsub, None
        if unsub is not None:
            unsub()
        task, self._task = self._task, None
        self._again = False
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})

    # --- triggers ----------------------------------------------------------------------------

    async def _on_timer(self, _now: datetime) -> None:
        self.request_evaluate()

    def request_evaluate(self) -> None:
        """Asks for a fresh evaluation; one runs at a time, and a request made while it runs
        makes it run once more afterwards."""
        if self._unsub is None:
            return
        if self._task is not None and not self._task.done():
            self._again = True
            return
        self._task = self._hass.async_create_background_task(self._run(), "kibble alert evaluation")

    async def _run(self) -> None:
        while True:
            self._again = False
            try:
                await self.async_evaluate()
            except Exception:  # noqa: BLE001 -- a failed evaluation is retried on the next trigger
                _LOGGER.exception("Kibble alert evaluation failed")
            if not self._again:
                return

    # --- user actions --------------------------------------------------------------------------

    async def async_acknowledge(self) -> None:
        """"Clear alerts": meals due up to now are no longer judged; the fallback alert is not
        touched (it is true until LibreFeed is back)."""
        self.state.ack_utc = int(time.time())
        await self.async_evaluate()

    def forget_librefeed(self) -> None:
        """The user switched to the vendor software on purpose: that is not a fallback."""
        self.state.seen_librefeed = False
        self.state.fallback_since = None
        self.state.vendor_chosen_at = int(time.time())
        self.request_evaluate()

    # --- evaluation ----------------------------------------------------------------------------

    async def async_evaluate(self) -> None:
        coordinator = self._coordinator
        now = int(time.time())
        data = coordinator.data
        stack = data.detected_stack.value if data is not None and data.detected_stack else None
        live: MealSchedule | None = None
        if data is not None and data.schedule is not None and not data.state.is_fountain:
            schedule = data.schedule
            if schedule.entries or schedule.last_modified:
                live = MealSchedule.from_schedule_state(schedule)
        feeds = await self._feeds(now, data)
        snapshot = evaluate(
            self.state, stack=stack, live_schedule=live, feeds=feeds, now=now,
            tz=dt_util.get_default_time_zone(),
        )
        self._reconcile(snapshot)
        if data is not None:
            await self._notify_food(data.state, live or self.state.schedule)
        await self._persist()
        if snapshot != self.snapshot:
            self.snapshot = snapshot
            coordinator.async_update_listeners()

    async def _feeds(self, now: int, data: Any) -> list[MealFeed]:
        since = now - EXPIRE_AFTER_S - GRACE_S - 3600
        feeds: dict[int, MealFeed] = {}
        for row in await self._coordinator.store.async_feed_rows_since(since):
            a1, a2 = row["amount1"], row["amount2"]
            total = (a1 or 0) + (a2 or 0) if (a1 is not None or a2 is not None) else int(row["portions"] or 0)
            feeds[row["ts"]] = MealFeed(row["ts"], total, not row["scheduled"])
        if data is not None:
            for feed in data.feeds:
                if feed.ts >= since and feed.ts not in feeds:
                    feeds[feed.ts] = MealFeed(feed.ts, (feed.amount1 or 0) + (feed.amount2 or 0), feed.manual)
        return list(feeds.values())

    async def _persist(self) -> None:
        current = self.state.to_json()
        if current != self._saved:
            await self._coordinator.store.async_set_alert_state(current)
            self._saved = current

    # --- food running out ------------------------------------------------------------------------

    async def _notify_food(self, state: Any, schedule: MealSchedule | None) -> None:
        """Tells the phone, once per level report and stage, that a hopper is running out. One
        that could not be sent (the notify service may start after us) is tried again on the next
        evaluation.

        Not before start-up is through: the food names and the divider are restored by entities
        that the first poll creates."""
        coordinator = self._coordinator
        if not coordinator.entry.options.get(CONF_LOW_FOOD_NOTIFY, DEFAULT_LOW_FOOD_NOTIFY):
            return
        if coordinator.startup_task is None or not coordinator.startup_task.done():
            return
        meals = schedule.entries if schedule else ()
        per_day = (sum(m.amount_l for m in meals), sum(m.amount_r for m in meals))
        # With the divider out there is one bin, and hopper 1 counts it.
        hoppers = (1,) if coordinator.single_hopper else (1, 2)
        for n in hoppers:
            fill = state.hopper_fill[n - 1]
            if fill is None:
                continue
            food = HopperFood(
                name="Food" if coordinator.single_hopper else coordinator.hopper_food(n) or f"Hopper {n}",
                filled=round(fill.capacity * fill.percent / 100),
                remaining=fill.remaining,
                capacity=fill.capacity,
                per_day=sum(per_day) if coordinator.single_hopper else per_day[n - 1],
            )
            notice = food_notice(food)
            told_at, told_stage = self.state.food.get(str(n), (0, 0))
            if notice is None or (told_at == fill.at and told_stage >= notice[0]):
                continue
            stage, message = notice
            if await async_send_phone_notice(self._hass, coordinator.entry, self._device_name(), message):
                self.state.food[str(n)] = (fill.at, stage)
            elif not self._unsent_logged:
                self._unsent_logged = True
                _LOGGER.warning(
                    "Low food notice waiting: no service %s", notify_service(coordinator.entry)
                )

    # --- Repairs and notifications ---------------------------------------------------------------

    def _device_name(self) -> str:
        title = getattr(self._coordinator.entry, "title", None)
        return title.strip() if isinstance(title, str) and title.strip() else "The feeder"

    def _reconcile(self, snapshot: AlertSnapshot) -> None:
        hass = self._hass
        entry_id = self._coordinator.entry.entry_id
        name = self._device_name()
        wanted: dict[str, tuple[str, dict[str, str], str]] = {}
        if snapshot.fallback_since is not None:
            wanted[ALERT_FALLBACK_MODE] = (
                f"{ALERT_FALLBACK_MODE}:{snapshot.fallback_since}", {"name": name},
                alert_message(ALERT_FALLBACK_MODE, device=name),
            )
        for code in (ALERT_MEAL_MISSED, ALERT_MEAL_SHORT):
            problems = [m for m in snapshot.meals if m.code == code]
            if problems:
                first = problems[0]
                wanted[code] = (
                    ",".join(m.episode for m in problems),
                    _meal_placeholders(name, first),
                    f"{name}: " + " ".join(alert_message(code, problem=m) for m in problems),
                )
        for code, (episode, placeholders, message) in wanted.items():
            if self._raised.get(code) != episode:
                ir.async_create_issue(
                    hass, DOMAIN, f"{_ISSUE_KEYS[code]}_{entry_id}", is_fixable=False,
                    severity=_SEVERITY[code], translation_key=_ISSUE_KEYS[code],
                    translation_placeholders=placeholders,
                )
                self._raised[code] = episode
            if episode not in self.state.notified:
                self.state.notified.append(episode)
                del self.state.notified[:-NOTIFIED_KEEP]
                persistent_notification.async_create(
                    hass, message, title=f"{name}: {_TITLES[code]}",
                    notification_id=f"{DOMAIN}_{code}_{entry_id}",
                )
        for code in [c for c in self._raised if c not in wanted]:
            del self._raised[code]
            ir.async_delete_issue(hass, DOMAIN, f"{_ISSUE_KEYS[code]}_{entry_id}")
            persistent_notification.async_dismiss(hass, f"{DOMAIN}_{code}_{entry_id}")

    def message(self, device: str | None = None) -> str | None:
        """The current meal/fallback alerts as plain sentences, joined (`None` when fine)."""
        parts: list[str] = []
        if self.snapshot.fallback_since is not None:
            parts.append(alert_message(ALERT_FALLBACK_MODE, device=device or self._device_name()))
        parts.extend(alert_message(m.code, problem=m) for m in self.snapshot.meals)
        return " ".join(parts) or None

    def attributes(self) -> dict[str, Any]:
        """The meal/fallback part of the Problem sensor's attributes."""
        snapshot = self.snapshot
        out: dict[str, Any] = {}
        if snapshot.meals:
            meals = [
                {
                    "code": m.code, "time": m.time, "label": m.label, "amount_l": m.amount_l,
                    "amount_r": m.amount_r, "portions": m.total, "dispensed": m.given,
                    "due_utc": _iso(m.due_utc),
                }
                for m in snapshot.meals
            ]
            out["meal"] = {k: v for k, v in meals[0].items() if k != "code"}
            out["meals"] = meals
        since = [snapshot.fallback_since] if snapshot.fallback_since is not None else []
        since.extend(m.due_utc for m in snapshot.meals)
        if since:
            out["since"] = _iso(min(since))
        return out


_TITLES = {
    ALERT_FALLBACK_MODE: "running its backup software",
    ALERT_MEAL_MISSED: "a meal was not confirmed",
    ALERT_MEAL_SHORT: "a meal came out short",
}


def _meal_placeholders(name: str, m: MealProblem) -> dict[str, str]:
    return {
        "name": name, "meal": m.label, "portions": m.portions_text,
        "given": str(m.given if m.given is not None else 0), "total": str(m.total),
    }
