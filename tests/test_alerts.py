"""The feeder alert rules (`alerts.py`): when `fallback_mode`, `meal_missed` and `meal_short` raise
and clear. Pure -- no Home Assistant, no clock: every test names the moment it is judged at.

The scenario behind them is 2026-12-15: the feeder fell back to the vendor software and the
00:00 meal (2 + 4 portions) never came out while nothing in Home Assistant said so.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from kibble.alerts import (
    ALERT_FALLBACK_MODE,
    ALERT_MEAL_MISSED,
    ALERT_MEAL_SHORT,
    FOOD_LOW,
    FOOD_OUT,
    AlertState,
    HopperFood,
    MealEntry,
    MealFeed,
    MealSchedule,
    alert_message,
    clock_label,
    evaluate,
    evaluate_meals,
    food_notice,
    latest_due,
    portions_text,
)

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


def at(text: str, tz: ZoneInfo = UTC) -> int:
    """`"2026-12-16 00:11"` in `tz` -> unix seconds."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=tz).timestamp())


def meal(time: str = "00:00", l: int = 2, r: int = 4, **kw) -> MealEntry:
    return MealEntry(id="m1", time=time, amount_l=l, amount_r=r, **kw)


def dispensed(entry: MealEntry, due: int, when: int | None = None) -> MealEntry:
    """`entry` as LibreFeed reports it after it fed the occurrence due at `due`."""
    when = due + 5 if when is None else when
    return MealEntry(
        entry.id, entry.time, entry.amount_l, entry.amount_r, entry.skipping_utc,
        fired_date=datetime.fromtimestamp(due, UTC).strftime("%Y-%m-%d"),
        fired_outcome="dispensed", fired_at_utc=when,
    )


def run(entries, feeds, now, **kw):
    return evaluate_meals(MealSchedule(tuple(entries)), feeds, now=now, tz=UTC, **kw)


DUE = at("2026-12-16 00:00")


# --- meal_missed: raise ------------------------------------------------------------------------


def test_a_meal_nobody_dispensed_raises_meal_missed_after_ten_minutes_not_before() -> None:
    assert run([meal()], [], DUE + 599) == []
    assert run([meal()], [], DUE + 600) == []  # "more than" ten minutes
    [problem] = run([meal()], [], DUE + 601)
    assert (problem.code, problem.entry_id, problem.due_utc) == (ALERT_MEAL_MISSED, "m1", DUE)
    assert (problem.amount_l, problem.amount_r) == (2, 4)


def test_a_missed_meal_fades_a_day_after_it_was_due() -> None:
    assert run([meal()], [], DUE + 86399) != []
    # a day on, the *next* occurrence is the one being judged (and is itself missed, 10 min in)
    assert [p.due_utc for p in run([meal()], [], DUE + 86400 + 300)] == []
    assert [p.due_utc for p in run([meal()], [], DUE + 86400 + 601)] == [DUE + 86400]


def test_a_disabled_entry_is_not_in_the_schedule_and_so_never_alerts() -> None:
    class Entry:
        id, time, amount_l, amount_r = "m1", "00:00", 2, 4
        enabled, skipping_utc = False, ()
        last_fired_date = last_fired_outcome = last_fired_at_utc = None

    class Schedule:
        entries, last_modified, skips = (Entry(),), 0, ()

    assert MealSchedule.from_schedule_state(Schedule()).entries == ()


# --- meal_missed: clear ------------------------------------------------------------------------


def test_librefeed_confirms_a_meal_with_its_own_dispensed_record_and_a_feed_row() -> None:
    entry = dispensed(meal(), DUE)
    feed = MealFeed(DUE + 7, 6, manual=False)
    assert run([entry], [feed], DUE + 3600) == []


def test_a_dispensed_record_without_a_feed_row_is_not_confirmation() -> None:
    assert [p.code for p in run([dispensed(meal(), DUE)], [], DUE + 3600)] == [ALERT_MEAL_MISSED]


def test_a_feed_row_without_the_dispensed_record_is_not_confirmation_on_librefeed() -> None:
    failed = MealEntry("m1", "00:00", 2, 4, fired_date="2026-12-16", fired_outcome="failed", fired_at_utc=DUE + 5)
    assert [p.code for p in run([failed], [MealFeed(DUE + 7, 6, False)], DUE + 3600)] == [ALERT_MEAL_MISSED]


def test_yesterdays_dispensed_record_does_not_confirm_todays_meal() -> None:
    yesterday = dispensed(meal(), DUE - 86400)
    assert [p.due_utc for p in run([yesterday], [MealFeed(DUE + 7, 6, False)], DUE + 3600)] == [DUE]


def test_a_manual_feed_does_not_confirm_a_meal_on_librefeed() -> None:
    assert [p.code for p in run([dispensed(meal(), DUE)], [MealFeed(DUE + 7, 6, True)], DUE + 3600)] == [
        ALERT_MEAL_MISSED
    ]


def test_a_late_dispense_inside_the_feeders_two_hour_grace_still_confirms() -> None:
    entry = dispensed(meal(), DUE, when=DUE + 6000)
    assert run([entry], [MealFeed(DUE + 6000, 6, False)], DUE + 7200) == []


def test_an_agent_that_does_not_report_the_dispensed_record_is_judged_by_its_feed_row() -> None:
    assert run([meal()], [MealFeed(DUE + 7, 6, False)], DUE + 3600) == []


def test_a_later_confirmed_meal_clears_the_earlier_miss() -> None:
    noon = MealEntry("m2", "12:00", 2, 4)
    noon_done = dispensed(noon, DUE + 43200)
    feeds = [MealFeed(DUE + 43200 + 7, 6, False)]
    assert [p.entry_id for p in run([meal(), noon], [], DUE + 43200 + 3600)] == ["m1", "m2"]
    assert run([meal(), noon_done], feeds, DUE + 43200 + 3600) == []


def test_each_feed_row_confirms_at_most_one_meal() -> None:
    a, b = meal("00:00"), MealEntry("m2", "00:05", 2, 4)
    feeds = [MealFeed(DUE + 400, 6, False)]
    problems = run([dispensed(a, DUE, DUE + 400), b], feeds, DUE + 3600)
    assert [p.entry_id for p in problems] == ["m2"]


# --- meal_missed: what is not a miss -------------------------------------------------------------


def test_an_occurrence_skipped_on_purpose_is_not_a_miss_however_the_skip_is_recorded() -> None:
    by_outcome = MealEntry("m1", "00:00", 2, 4, fired_date="2026-12-16", fired_outcome="skipped", fired_at_utc=DUE + 1)
    surplus = MealEntry("m1", "00:00", 2, 4, fired_outcome="skipped_surplus", fired_at_utc=DUE + 1)
    pending = meal(skipping_utc=(DUE,))
    assert run([by_outcome], [], DUE + 3600) == []
    assert run([surplus], [], DUE + 3600) == []
    assert run([pending], [], DUE + 3600) == []
    logged = MealSchedule((meal(),), skips=(("m1", DUE),))
    assert evaluate_meals(logged, [], now=DUE + 3600, tz=UTC) == []


def test_a_skip_only_excuses_its_own_occurrence() -> None:
    skipped_yesterday = meal(skipping_utc=(DUE - 86400,))
    assert [p.due_utc for p in run([skipped_yesterday], [], DUE + 3600)] == [DUE]


def test_a_meal_due_before_the_schedule_was_last_edited_is_not_judged() -> None:
    schedule = MealSchedule((meal(),), last_modified=DUE + 5)
    assert evaluate_meals(schedule, [], now=DUE + 3600, tz=UTC) == []


def test_clear_alerts_stops_judging_meals_due_up_to_then_but_not_the_next_one() -> None:
    assert run([meal()], [], DUE + 3600, ack_utc=DUE + 3600) == []
    assert [p.due_utc for p in run([meal()], [], DUE + 86400 + 3600, ack_utc=DUE + 3600)] == [DUE + 86400]


# --- meal_short ----------------------------------------------------------------------------------


def test_a_meal_that_dispensed_fewer_portions_than_scheduled_raises_meal_short() -> None:
    [problem] = run([dispensed(meal(), DUE)], [MealFeed(DUE + 7, 3, False)], DUE + 300)
    assert (problem.code, problem.given, problem.total) == (ALERT_MEAL_SHORT, 3, 6)


def test_a_full_meal_is_not_short_and_the_short_alert_fades_a_day_later() -> None:
    assert run([dispensed(meal(), DUE)], [MealFeed(DUE + 7, 6, False)], DUE + 300) == []
    short = [MealFeed(DUE + 7, 3, False)]
    assert run([dispensed(meal(), DUE)], short, DUE + 86399) != []
    assert run([meal()], short, DUE + 86400 + 300) == []  # the next occurrence is not due long enough


# --- the clock -----------------------------------------------------------------------------------


def test_latest_due_is_today_or_yesterday_in_the_local_time_zone() -> None:
    assert latest_due("00:00", at("2026-12-16 00:05", NY), NY) == at("2026-12-16 00:00", NY)
    assert latest_due("23:30", at("2026-12-16 00:05", NY), NY) == at("2026-12-15 23:30", NY)
    assert latest_due("12:00", at("2026-12-16 12:00", NY), NY) == at("2026-12-16 12:00", NY)
    assert latest_due("nonsense", 1_800_000_000, NY) is None
    assert latest_due("24:00", 1_800_000_000, NY) is None


def test_latest_due_follows_the_wall_clock_across_a_daylight_saving_change() -> None:
    # 2026-03-08: New York springs forward at 02:00. Midnight that day is still EST (UTC-5)
    # while 12:00 is EDT (UTC-4): a fixed 24 h step from yesterday would be an hour off.
    now = at("2026-03-08 12:30", NY)
    assert latest_due("00:00", now, NY) == at("2026-03-08 00:00", NY)
    assert latest_due("12:00", now, NY) == at("2026-03-08 12:00", NY)
    assert latest_due("12:00", now, NY) - latest_due("00:00", now, NY) == 11 * 3600


# --- fallback_mode and the remembered schedule ----------------------------------------------------


def _fold(state: AlertState, stack, now, live=None, feeds=()):
    return evaluate(state, stack=stack, live_schedule=live, feeds=list(feeds), now=now, tz=UTC)


def test_vendor_software_is_a_fallback_only_once_librefeed_has_been_seen() -> None:
    state = AlertState()
    assert not _fold(state, "vendor", DUE)  # a device that never ran librefeed: nothing to fall back from
    _fold(state, "librefeed", DUE + 10)
    snapshot = _fold(state, "vendor", DUE + 20)
    assert snapshot.codes == [ALERT_FALLBACK_MODE]
    assert snapshot.fallback_since == DUE + 20


def test_a_fallback_keeps_its_start_time_and_clears_when_librefeed_is_back() -> None:
    state = AlertState(seen_librefeed=True)
    _fold(state, "vendor", DUE)
    assert _fold(state, "vendor", DUE + 500).fallback_since == DUE
    assert not _fold(state, "librefeed", DUE + 900)
    assert state.fallback_since is None


def test_an_unreachable_or_undetermined_device_neither_starts_nor_ends_a_fallback() -> None:
    state = AlertState(seen_librefeed=True)
    assert not _fold(state, None, DUE)
    _fold(state, "vendor", DUE + 1)
    assert _fold(state, None, DUE + 2).fallback_since == DUE + 1


def test_on_the_vendor_stack_the_remembered_librefeed_schedule_is_judged_by_feed_rows_alone() -> None:
    """The incident itself: vendor software at midnight, no feed at 00:00, only a stale feed hours
    before -- then a meal the vendor software did dispense on time counts as a meal."""
    state = AlertState(seen_librefeed=True, schedule=MealSchedule((meal(),)))
    snapshot = _fold(state, "vendor", DUE + 3600, feeds=[MealFeed(DUE - 6 * 3600, 1, True)])
    assert snapshot.codes == [ALERT_FALLBACK_MODE, ALERT_MEAL_MISSED]
    fed = _fold(state, "vendor", DUE + 3600, feeds=[MealFeed(DUE + 30, 6, True)])
    assert fed.codes == [ALERT_FALLBACK_MODE]


def test_with_the_feeder_unreachable_the_last_known_schedule_still_raises_the_miss() -> None:
    state = AlertState(seen_librefeed=True, schedule=MealSchedule((meal(),)))
    assert _fold(state, None, DUE + 300).codes == []
    assert _fold(state, None, DUE + 601).codes == [ALERT_MEAL_MISSED]


def test_librefeed_remembers_its_schedule_without_the_last_attempt_fields() -> None:
    state = AlertState()
    live = MealSchedule((dispensed(meal(), DUE),), last_modified=7)
    _fold(state, "librefeed", DUE + 10, live=live, feeds=[MealFeed(DUE + 7, 6, False)])
    assert state.schedule == MealSchedule((meal(),), last_modified=7)


def test_alert_state_survives_a_json_round_trip() -> None:
    state = AlertState(
        seen_librefeed=True, fallback_since=5, ack_utc=9, notified=["a", "b"],
        schedule=MealSchedule((meal(skipping_utc=(3,)),), last_modified=7, skips=(("m1", 4),)),
        food={"2": (1798003320, FOOD_LOW)},
    )
    assert AlertState.from_json(state.to_json()) == state
    assert AlertState.from_json(None) == AlertState()
    assert AlertState.from_json({"schedule": {"entries": "junk"}}).schedule is None


# --- food running out ------------------------------------------------------------------------------


def kibble(remaining: int, *, filled: int = 125, per_day: int = 4) -> HopperFood:
    return HopperFood("Kibble", filled=filled, remaining=remaining, capacity=125, per_day=per_day)


def test_food_is_low_five_days_of_meals_before_it_runs_out() -> None:
    assert food_notice(kibble(21)) is None
    assert food_notice(kibble(20)) == (FOOD_LOW, "Kibble runs out in about 5 days (20 portions left).")
    assert food_notice(kibble(7)) == (FOOD_LOW, "Kibble runs out in about 1 day (7 portions left).")
    assert food_notice(kibble(1)) == (FOOD_LOW, "Kibble runs out within a day (1 portion left).")
    assert food_notice(kibble(0)) == (
        FOOD_OUT, "Kibble has probably run out. Refill it, then set its level on the feeder card."
    )


def test_a_hopper_with_no_scheduled_meals_is_low_at_a_tenth() -> None:
    assert food_notice(kibble(13, per_day=0)) is None
    assert food_notice(kibble(12, per_day=0)) == (FOOD_LOW, "Kibble is running low (12 portions left).")


def test_whoever_reported_a_low_or_empty_hopper_is_not_told_it_is_low() -> None:
    assert food_notice(kibble(20, filled=20)) is None
    assert food_notice(kibble(0, filled=0)) is None
    # ...but the last few portions running out is news.
    assert food_notice(kibble(0, filled=20))[0] == FOOD_OUT


# --- the words -------------------------------------------------------------------------------------


def test_the_alert_sentences_read_plainly() -> None:
    assert alert_message(ALERT_FALLBACK_MODE, device="Cat Feeder") == (
        "Cat Feeder is running its backup software. Scheduled meals may not match your schedule."
    )
    [missed] = run([meal()], [], DUE + 3600)
    assert alert_message(ALERT_MEAL_MISSED, problem=missed) == "No record that the 12:00 AM meal (2 + 4 portions) was dispensed."
    [short] = run([dispensed(meal(), DUE)], [MealFeed(DUE + 7, 3, False)], DUE + 300)
    assert alert_message(ALERT_MEAL_SHORT, problem=short) == "The 12:00 AM meal came out short: 3 of 6 portions."
    assert clock_label("13:05") == "1:05 PM"
    assert portions_text(0, 1) == "1 portion"
    assert portions_text(3, 0) == "3 portions"
