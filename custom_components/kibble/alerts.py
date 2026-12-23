"""The rules behind the feeder's and the fountain's "Problem" sensors -- pure, no Home Assistant.

Why this exists: on 2026-12-15 the feeder fell back from LibreFeed to the vendor software for
ten hours and the 12:00 AM meal (2 + 4 portions) never came out. Nothing in Home Assistant said so.
Three things are worth a loud, plain-language alert, and each one clears itself:

- `fallback_mode`: the device runs the vendor software although LibreFeed has run on it before
  (the user did not choose that; a deliberate switch resets the memory, see `AlertState.seen_librefeed`).
  Scheduled meals may then not match the user's schedule. Clears when LibreFeed is back.
- `meal_missed`: an enabled schedule entry came due more than ten minutes ago and nothing proves it
  was dispensed. Clears when a later meal is confirmed, the user clears the alerts, or after a day.
- `meal_short`: the meal was dispensed but fewer portions came out than the schedule asked for.

## How a meal is judged (stateless, re-derived every time)

For each enabled entry the latest due time (`HH:MM` in Home Assistant's time zone, today or
yesterday) is computed. An occurrence is *confirmed* when there is a stored feed within the
feeder's own two-hour grace window after it (`GRACE_S`; LibreFeed's scheduler still dispenses a
late meal inside that window) -- and, on LibreFeed, the scheduler's own `last_fired_outcome` for
that entry says `dispensed`. Each feed row confirms at most one occurrence. An occurrence that
was skipped on purpose (the entry's outcome, a pending skip, or the feeder's skip log) is never a
miss. Occurrences before the schedule was last edited, or before the user pressed "Clear alerts",
are never judged.

On the vendor stack the live schedule is not LibreFeed's, so the last LibreFeed schedule seen is
used (`AlertState.schedule`), and a feed row alone confirms a meal, manual or not.

Everything here works from what was last known: with the feeder unreachable at meal time the
meal still raises `meal_missed` ten minutes after it was due.

## Food running out

Not a problem but a heads-up, so it goes to the phone and leaves the Problem sensor alone
(`food_notice`). The feeder counts portions from the level a person last reported
(docs/37-hopper-level.md); one report earns at most one "runs out in about N days" and one "has
probably run out".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any

ALERT_FALLBACK_MODE = "fallback_mode"
ALERT_MEAL_MISSED = "meal_missed"
ALERT_MEAL_SHORT = "meal_short"

MISSED_AFTER_S = 600  # a meal is "missed" this long after it was due
EXPIRE_AFTER_S = 86400  # ...and the alert fades a day after it was due
GRACE_S = 7200  # the feeder scheduler's own window for a late dispense
EARLY_S = 120  # clock slack before the due time that still counts as this meal
SWITCH_REBOOT_S = 300  # LibreFeed may still answer this long after a switch to the vendor software
SKIP_MATCH_S = 90  # a skip's recorded due time may differ from ours by this much
FOOD_LOW_DAYS = 5  # days of scheduled meals left when the phone hears about it: time to buy more
_SKIP_OUTCOMES = frozenset({"skipped", "skipped_surplus"})
NOTIFIED_KEEP = 24

_MESSAGES = {
    ALERT_FALLBACK_MODE: "{device} is running its backup software. Scheduled meals may not match your schedule.",
    ALERT_MEAL_MISSED: "No record that the {meal} meal ({portions}) was dispensed.",
    ALERT_MEAL_SHORT: "The {meal} meal came out short: {given} of {total} portions.",
}


@dataclass(frozen=True, slots=True)
class MealEntry:
    """What the rules need to know of one enabled schedule entry."""

    id: str
    time: str  # "HH:MM"
    amount_l: int
    amount_r: int
    skipping_utc: tuple[int, ...] = ()
    #: LibreFeed's own record of its last attempt (absent on a persisted snapshot).
    fired_date: str | None = None
    fired_outcome: str | None = None
    fired_at_utc: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id, "time": self.time, "l": self.amount_l, "r": self.amount_r,
            "skip": list(self.skipping_utc),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> MealEntry:
        return cls(
            id=str(data.get("id", "")), time=str(data.get("time", "")),
            amount_l=int(data.get("l") or 0), amount_r=int(data.get("r") or 0),
            skipping_utc=tuple(int(t) for t in data.get("skip") or ()),
        )


@dataclass(frozen=True, slots=True)
class MealSchedule:
    entries: tuple[MealEntry, ...]
    last_modified: int = 0
    #: `(entry id, due_utc)` of occurrences the feeder logged as skipped on purpose.
    skips: tuple[tuple[str, int], ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "entries": [e.to_json() for e in self.entries],
            "modified": self.last_modified,
            "skips": [[eid, due] for eid, due in self.skips],
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any] | None) -> MealSchedule | None:
        if not data or not isinstance(data.get("entries"), list):
            return None
        return cls(
            entries=tuple(MealEntry.from_json(e) for e in data["entries"] if isinstance(e, dict)),
            last_modified=int(data.get("modified") or 0),
            skips=tuple((str(s[0]), int(s[1])) for s in data.get("skips") or () if len(s) == 2),
        )

    @classmethod
    def from_schedule_state(cls, schedule: Any) -> MealSchedule:
        """From `api.ScheduleState`: enabled entries only -- a disabled one never alerts."""
        return cls(
            entries=tuple(
                MealEntry(
                    id=e.id, time=e.time, amount_l=e.amount_l, amount_r=e.amount_r,
                    skipping_utc=tuple(e.skipping_utc), fired_date=e.last_fired_date,
                    fired_outcome=e.last_fired_outcome, fired_at_utc=e.last_fired_at_utc,
                )
                for e in schedule.entries
                if e.enabled
            ),
            last_modified=schedule.last_modified,
            skips=tuple((s.entry_id, s.due_utc) for s in schedule.skips),
        )

    def without_outcomes(self) -> MealSchedule:
        """The same schedule minus the scheduler's last-attempt fields: what is persisted, so it
        is rewritten only when the schedule itself changes."""
        return MealSchedule(
            tuple(MealEntry(e.id, e.time, e.amount_l, e.amount_r, e.skipping_utc) for e in self.entries),
            self.last_modified,
            self.skips,
        )


@dataclass(frozen=True, slots=True)
class MealFeed:
    """One dispense on record (a stored or just-polled feed)."""

    ts: int
    total: int  # portions that came out (amount1 + amount2)
    manual: bool


@dataclass(frozen=True, slots=True)
class MealProblem:
    code: str  # ALERT_MEAL_MISSED | ALERT_MEAL_SHORT
    entry_id: str
    time: str  # "HH:MM"
    due_utc: int
    amount_l: int
    amount_r: int
    given: int | None = None  # portions found (meal_short only)

    @property
    def total(self) -> int:
        return self.amount_l + self.amount_r

    @property
    def episode(self) -> str:
        return f"{self.code}:{self.entry_id}:{self.due_utc}"

    @property
    def label(self) -> str:
        return clock_label(self.time)

    @property
    def portions_text(self) -> str:
        return portions_text(self.amount_l, self.amount_r)


@dataclass(frozen=True, slots=True)
class HopperFood:
    """One hopper's count, as `food_notice` judges it."""

    name: str
    filled: int  # portions in it when a person last reported its level
    remaining: int
    capacity: int
    per_day: int  # scheduled portions a day out of this hopper


FOOD_LOW, FOOD_OUT = 1, 2


def food_notice(food: HopperFood) -> tuple[int, str] | None:
    """The phone notice this hopper has earned, `(FOOD_LOW | FOOD_OUT, text)`, or `None`.

    Low is `FOOD_LOW_DAYS` of scheduled meals, or a tenth of the hopper when that is more (or
    nothing is scheduled out of it). Whoever reported a level that was already that low, or
    empty, knows."""
    if food.filled == 0:
        return None
    if food.remaining == 0:
        return FOOD_OUT, f"{food.name} has probably run out. Refill it, then set its level on the feeder card."
    threshold = max(FOOD_LOW_DAYS * food.per_day, food.capacity // 10)
    if food.remaining > threshold or food.filled <= threshold:
        return None
    left = f"({food.remaining} portion{'' if food.remaining == 1 else 's'} left)"
    if not food.per_day:
        return FOOD_LOW, f"{food.name} is running low {left}."
    days = food.remaining // food.per_day
    when = "within a day" if days < 1 else f"in about {days} day{'' if days == 1 else 's'}"
    return FOOD_LOW, f"{food.name} runs out {when} {left}."


@dataclass(slots=True)
class AlertState:
    """The little that must survive a restart or a stack-change reload (persisted in the store's
    `meta` table, `KibbleStore.get_alert_state`)."""

    #: LibreFeed has been seen on this device -- what turns "vendor software" into a fallback.
    seen_librefeed: bool = False
    #: When the user last switched to the vendor software on purpose (unix seconds, 0 = never).
    #: LibreFeed answers for a little while after that request, before the reboot: not a sighting.
    vendor_chosen_at: int = 0
    #: When the current fallback began (unix seconds); `None` when there is none.
    fallback_since: int | None = None
    #: The user pressed "Clear alerts": meals due at or before this are no longer judged.
    ack_utc: int = 0
    #: Episode keys already announced with a notification, newest last.
    notified: list[str] = field(default_factory=list)
    #: The last LibreFeed schedule seen.
    schedule: MealSchedule | None = None
    #: Per hopper ("1"/"2"), the level report last told about on the phone and how far that got:
    #: `(filled_at, FOOD_LOW | FOOD_OUT)`.
    food: dict[str, tuple[int, int]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "seen": self.seen_librefeed, "since": self.fallback_since, "ack": self.ack_utc,
            "chosen": self.vendor_chosen_at,
            "notified": self.notified[-NOTIFIED_KEEP:],
            "schedule": self.schedule.to_json() if self.schedule else None,
            "food": {hopper: list(told) for hopper, told in self.food.items()},
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any] | None) -> AlertState:
        data = data or {}
        since = data.get("since")
        return cls(
            seen_librefeed=bool(data.get("seen")),
            fallback_since=int(since) if since is not None else None,
            ack_utc=int(data.get("ack") or 0),
            vendor_chosen_at=int(data.get("chosen") or 0),
            notified=[str(k) for k in data.get("notified") or ()][-NOTIFIED_KEEP:],
            schedule=MealSchedule.from_json(data.get("schedule")),
            food={str(k): (int(v[0]), int(v[1])) for k, v in (data.get("food") or {}).items()},
        )


@dataclass(frozen=True, slots=True)
class AlertSnapshot:
    """The answer: what is wrong right now."""

    fallback_since: int | None = None
    meals: tuple[MealProblem, ...] = ()

    @property
    def codes(self) -> list[str]:
        out = [ALERT_FALLBACK_MODE] if self.fallback_since is not None else []
        out.extend(sorted({m.code for m in self.meals}, key=(ALERT_MEAL_MISSED, ALERT_MEAL_SHORT).index))
        return out

    def __bool__(self) -> bool:
        return self.fallback_since is not None or bool(self.meals)


def clock_label(hhmm: str) -> str:
    """`"00:00"` -> `"12:00 AM"`, the way the card prints a meal time."""
    try:
        hour, minute = (int(p) for p in hhmm.split(":")[:2])
    except ValueError:
        return hhmm
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def portions_text(left: int, right: int) -> str:
    """`(2, 4)` -> `"2 + 4 portions"`; one hopper only -> `"4 portions"` (`"1 portion"`)."""
    if left and right:
        return f"{left} + {right} portions"
    n = left or right
    return f"{n} portion" if n == 1 else f"{n} portions"


def alert_message(code: str, *, device: str = "The feeder", problem: MealProblem | None = None) -> str:
    """The plain sentence for one alert (`problem` carries the meal for the two meal alerts)."""
    if problem is None:
        return _MESSAGES[code].format(device=device)
    return _MESSAGES[code].format(
        meal=problem.label, portions=problem.portions_text, given=problem.given, total=problem.total,
    )


def latest_due(hhmm: str, now: int, tz: tzinfo) -> int | None:
    """The most recent moment (at or before `now`) the local wall-clock time `hhmm` occurred, or
    `None` for an unreadable time. Built from the local calendar date, so a DST change never
    shifts it by an hour."""
    try:
        hour, minute = (int(p) for p in hhmm.split(":")[:2])
    except ValueError:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    local_now = datetime.fromtimestamp(now, tz)
    for back in (0, 1):
        day = local_now.date() - timedelta(days=back)
        due = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        if due.timestamp() <= now:
            return int(due.timestamp())
    return None


def _fired_for(entry: MealEntry, due: int, tz: tzinfo) -> bool:
    """Does the scheduler's last attempt on `entry` belong to the occurrence due at `due`?"""
    if entry.fired_at_utc is not None:
        return due - EARLY_S <= entry.fired_at_utc <= due + GRACE_S + 300
    if entry.fired_date:
        return entry.fired_date == datetime.fromtimestamp(due, tz).strftime("%Y-%m-%d")
    return False


def _has_record(entry: MealEntry) -> bool:
    """An agent that predates the `last_fired_*` fields reports none; a feed row then stands alone."""
    return entry.fired_outcome is not None or entry.fired_at_utc is not None or entry.fired_date is not None


def _skipped_on_purpose(entry: MealEntry, due: int, schedule: MealSchedule, tz: tzinfo) -> bool:
    if entry.fired_outcome in _SKIP_OUTCOMES and _fired_for(entry, due, tz):
        return True
    if any(abs(t - due) <= SKIP_MATCH_S for t in entry.skipping_utc):
        return True
    return any(eid == entry.id and abs(t - due) <= SKIP_MATCH_S for eid, t in schedule.skips)


def evaluate_meals(
    schedule: MealSchedule,
    feeds: Iterable[MealFeed],
    *,
    now: int,
    tz: tzinfo,
    ack_utc: int = 0,
    scheduler_outcomes: bool = True,
) -> list[MealProblem]:
    """The meal alerts for `now`. `scheduler_outcomes` is True when `schedule` is LibreFeed's live
    one (its `last_fired_outcome` must also say `dispensed`); False when it is the remembered
    schedule on the vendor stack or while the device is unreachable, where a feed row (manual or
    not) is the only proof available."""
    rows = sorted(feeds, key=lambda f: f.ts)
    used: set[int] = set()
    occurrences: list[tuple[int, MealEntry]] = []
    for entry in schedule.entries:
        due = latest_due(entry.time, now, tz)
        if due is not None:
            occurrences.append((due, entry))
    occurrences.sort(key=lambda o: o[0])

    # (due, entry, matched feed or None), in due order, each feed claimed once.
    judged: list[tuple[int, MealEntry, MealFeed | None]] = []
    for due, entry in occurrences:
        match: MealFeed | None = None
        for idx, row in enumerate(rows):
            if idx in used or (scheduler_outcomes and row.manual):
                continue
            if due - EARLY_S <= row.ts <= due + GRACE_S + 300:
                used.add(idx)
                match = row
                break
        if match is not None and scheduler_outcomes and _has_record(entry) and not (
            entry.fired_outcome == "dispensed" and _fired_for(entry, due, tz)
        ):
            match = None  # a feed row alone does not satisfy LibreFeed's own record
        judged.append((due, entry, match))

    last_confirmed = max((due for due, _, m in judged if m is not None), default=0)
    problems: list[MealProblem] = []
    for due, entry, match in judged:
        age = now - due
        if age >= EXPIRE_AFTER_S or due <= schedule.last_modified or due <= ack_utc:
            continue
        if match is not None:
            if match.total < entry.amount_l + entry.amount_r:
                problems.append(MealProblem(
                    ALERT_MEAL_SHORT, entry.id, entry.time, due, entry.amount_l, entry.amount_r, match.total,
                ))
            continue
        if age <= MISSED_AFTER_S or due < last_confirmed:
            continue  # not due long enough yet, or a later meal went fine (the miss is history)
        if _skipped_on_purpose(entry, due, schedule, tz):
            continue
        problems.append(MealProblem(ALERT_MEAL_MISSED, entry.id, entry.time, due, entry.amount_l, entry.amount_r))
    return problems


def evaluate(
    state: AlertState,
    *,
    stack: str | None,
    live_schedule: MealSchedule | None,
    feeds: Sequence[MealFeed],
    now: int,
    tz: tzinfo,
) -> AlertSnapshot:
    """Folds one look at the device into `state` (mutated: `seen_librefeed`, `fallback_since`,
    `schedule`) and returns what is wrong. `stack` is the confirmed stack value (`"librefeed"`,
    `"vendor"`) or `None` while undetermined or unreachable; `live_schedule` is the schedule the
    device just reported, or `None` when there is none to trust."""
    if stack == "librefeed":
        if now - state.vendor_chosen_at >= SWITCH_REBOOT_S:
            state.seen_librefeed = True
        state.fallback_since = None
        if live_schedule is not None:
            state.schedule = live_schedule.without_outcomes()
    elif stack == "vendor" and state.seen_librefeed:
        if state.fallback_since is None:
            state.fallback_since = now
    # Undetermined/unreachable: neither starts nor ends a fallback -- we do not know.

    meals: list[MealProblem] = []
    if stack == "librefeed" and live_schedule is not None:
        meals = evaluate_meals(live_schedule, feeds, now=now, tz=tz, ack_utc=state.ack_utc)
    elif state.schedule is not None:
        meals = evaluate_meals(
            state.schedule, feeds, now=now, tz=tz, ack_utc=state.ack_utc, scheduler_outcomes=False,
        )
    return AlertSnapshot(state.fallback_since, tuple(meals))
