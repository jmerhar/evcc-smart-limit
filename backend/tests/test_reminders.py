"""Plug-in reminders: when a window is announced, what the message says, and what is remembered."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from evcc_smart_limit.decide import Memory, Parameters, observe
from evcc_smart_limit.prices import Slot, Window
from evcc_smart_limit.reminders import (
    Announcement,
    ReminderAction,
    ReminderParameters,
    cheap_blocks,
    plan_reminder,
    record_dropped,
    record_sent,
    reminder_due,
    reminder_text,
    settle,
)

from .conftest import NOW, QUARTER, loadpoint, slots

ZONE = ZoneInfo("Europe/Amsterdam")
#: Local time is one hour ahead of UTC in these tests (November), so NOW is 13:00 local.
NIGHT = datetime(2026, 11, 16, 1, 0, tzinfo=UTC)  # 02:00 local, the night after NOW
DAYTIME = datetime(2026, 11, 16, 12, 30, tzinfo=UTC)  # 13:30 local


def reminder_params(**overrides: object) -> ReminderParameters:
    """Reminder settings in the test zone, with the defaults unless overridden."""
    return ReminderParameters(zone=ZONE, **overrides)  # type: ignore[arg-type]


def forecast(cheap_at: list[int], cheap: float = 0.10, base: float = 0.30) -> Window:
    """Thirty-six hours from NOW, at ``base`` except for the slots at the given indexes."""
    prices = [base] * 144
    for i in cheap_at:
        prices[i] = cheap
    return Window((), tuple(slots(NOW, prices)))


#: The cheap block from 02:00 to 06:00 local on the night after NOW: slots 52 to 67.
NIGHT_BLOCK = list(range(52, 68))
#: The car at 80%, so 20 kWh to 100% and about two hours at 11 kW, all in the cheap block.
UNPLUGGED = {"connected": False, "mode": "off", "soc": 80.0, "currency": "EUR"}


def smart_memory(**overrides: object) -> Memory:
    """A memory of a car last plugged in Smart mode."""
    return Memory(last_connected_mode="smart", **overrides)  # type: ignore[arg-type]


# --- when a reminder is due --------------------------------------------------------------------


def test_an_overnight_window_is_due_on_the_evening_before() -> None:
    assert reminder_due(NIGHT, reminder_params()) == datetime(2026, 11, 15, 17, 0, tzinfo=UTC)


def test_a_daytime_window_is_due_lead_hours_before() -> None:
    assert reminder_due(DAYTIME, reminder_params()) == DAYTIME - timedelta(hours=3)


def test_a_window_starting_at_noon_is_a_daytime_window() -> None:
    noon = datetime(2026, 11, 16, 11, 0, tzinfo=UTC)  # 12:00 local
    assert reminder_due(noon, reminder_params()) == noon - timedelta(hours=3)


def test_the_evening_time_is_in_the_zone_of_the_reminder() -> None:
    due = reminder_due(NIGHT, reminder_params(evening=time(20)))
    assert due == datetime(2026, 11, 15, 19, 0, tzinfo=UTC)


def test_a_due_time_in_quiet_hours_moves_to_their_end() -> None:
    # 13:30 less seven hours is 06:30 local, inside the quiet hours that end at 07:00.
    due = reminder_due(DAYTIME, reminder_params(lead=timedelta(hours=7)))
    assert due == datetime(2026, 11, 16, 6, 0, tzinfo=UTC)


def test_an_evening_due_time_in_quiet_hours_moves_to_the_next_morning() -> None:
    # 23:00 is inside the quiet hours that start at 22:00; the end is 07:00 the next morning.
    due = reminder_due(NIGHT, reminder_params(evening=time(23)))
    assert due == datetime(2026, 11, 16, 6, 0, tzinfo=UTC)


def test_quiet_hours_that_do_not_span_midnight() -> None:
    params = reminder_params(quiet_start=time(1), quiet_end=time(6), lead=timedelta(hours=8))
    # 13:30 less eight hours is 05:30 local, inside the quiet hours that end at 06:00.
    assert reminder_due(DAYTIME, params) == datetime(2026, 11, 16, 5, 0, tzinfo=UTC)


def test_quiet_hours_that_do_not_span_midnight_leave_other_times_alone() -> None:
    params = reminder_params(quiet_start=time(1), quiet_end=time(6))
    assert reminder_due(NIGHT, params) == datetime(2026, 11, 15, 17, 0, tzinfo=UTC)


def test_equal_quiet_start_and_end_mean_no_quiet_hours() -> None:
    params = reminder_params(quiet_start=time(7), quiet_end=time(7))
    assert reminder_due(DAYTIME, params) == DAYTIME - timedelta(hours=3)


def test_the_evening_rule_holds_across_the_spring_change() -> None:
    # Clocks go forward at 02:00 local on 29 Mar 2026; a window at 03:30 that morning is announced
    # at 18:00 local on the 28th, which is still winter time.
    start = datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    assert reminder_due(start, reminder_params()) == datetime(2026, 3, 28, 17, 0, tzinfo=UTC)


# --- cheap windows ------------------------------------------------------------------------------


def test_cheap_blocks_group_consecutive_slots_and_keep_the_one_in_progress() -> None:
    window = slots(NOW, [0.10, 0.10, 0.50, 0.10])
    groups = cheap_blocks(window, 0.20, NOW + timedelta(minutes=1))
    assert [g.start for g in groups] == [NOW, NOW + 3 * QUARTER]


def test_cheap_blocks_leave_out_a_block_that_has_ended() -> None:
    window = slots(NOW, [0.10, 0.50, 0.10])
    groups = cheap_blocks(window, 0.20, NOW + QUARTER)
    assert [g.start for g in groups] == [NOW + 2 * QUARTER]


def test_a_window_price_is_the_average_weighted_by_length() -> None:
    quarter_hour = slots(NOW + QUARTER, [0.10])
    three_quarters = slots(NOW + 2 * QUARTER, [0.30, 0.30, 0.30])
    hour = [Slot(NOW + 5 * QUARTER, NOW + 9 * QUARTER, 0.20)]
    groups = cheap_blocks((*quarter_hour, *three_quarters, *hour), 1.0, NOW)
    assert len(groups) == 1
    expected = (0.10 * 0.25 + 0.30 * 0.75 + 0.20 * 1.0) / 2.0
    assert abs(groups[0].price - expected) < 1e-9


# --- the plan -----------------------------------------------------------------------------------


def test_a_car_never_seen_plugged_in_gets_no_reminder() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        Memory(),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.action is ReminderAction.SKIP
    assert "no plug-in" in plan.reason


def test_a_charging_point_not_in_smart_mode_when_the_car_left_gets_no_reminder() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        Memory(last_connected_mode="now"),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.action is ReminderAction.SKIP
    assert "was in now" in plan.reason


def test_a_decision_that_gives_no_limit_gets_no_reminder() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED, heating=True),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.action is ReminderAction.SKIP
    assert plan.reason == "heating devices are not supported"


def test_a_small_top_up_gets_no_reminder() -> None:
    plan = plan_reminder(
        loadpoint(**{**UNPLUGGED, "soc": 97.0}),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.action is ReminderAction.SKIP
    assert plan.reason == "needs less than 5% of the battery"


def test_a_top_up_at_the_threshold_is_worth_an_reminder() -> None:
    plan = plan_reminder(
        loadpoint(**{**UNPLUGGED, "soc": 95.0}),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.action is ReminderAction.WAIT


def test_a_window_is_waited_for_until_its_reminder_is_due() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.action is ReminderAction.WAIT
    assert plan.due == datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    assert plan.announcement is not None
    assert plan.announcement.start == NIGHT


def test_a_due_window_is_announced_with_its_numbers() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        datetime(2026, 11, 15, 17, 0, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SEND
    announcement = plan.announcement
    assert announcement is not None
    assert announcement.start == NIGHT
    assert announcement.price == 0.10
    assert announcement.soc == 80.0
    assert announcement.target == 100.0
    assert announcement.currency == "EUR"
    # Four hours of cheap forecast at 11 kW and 90% efficiency cover the 20 kWh needed.
    assert announcement.expected_soc == 100.0


def test_the_expected_charge_stops_at_the_cheap_hours_in_the_forecast() -> None:
    # Eight cheap hours in the past make 0.10 the limit, but the forecast has only four cheap
    # hours ahead, which is about 40 kWh. The car needs 60 kWh from 40%, so it reaches about 80%.
    past = tuple(slots(NOW - timedelta(hours=8), [0.10] * 32))
    future = tuple(slots(NOW, [0.30] * 8 + [0.10] * 16 + [0.30] * 12))
    plan = plan_reminder(
        loadpoint(**{**UNPLUGGED, "soc": 40.0}),
        Window(past, future),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NOW,
    )
    assert plan.announcement is not None
    assert plan.announcement.start == NOW + 2 * timedelta(hours=1)
    assert abs(plan.announcement.expected_soc - 79.8) < 0.1


def test_a_block_in_progress_during_quiet_hours_waits_for_their_end() -> None:
    # 02:15 local, inside the quiet hours; the block runs to 06:00 and has ended by 07:00.
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NIGHT + QUARTER,
    )
    assert plan.action is ReminderAction.WAIT
    assert plan.due == datetime(2026, 11, 16, 6, 0, tzinfo=UTC)


def test_a_block_starting_exactly_now_counts_as_in_progress() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        NIGHT,
    )
    assert plan.action is ReminderAction.WAIT
    assert plan.announcement is not None and plan.announcement.start == NIGHT


#: A daytime block from 15:00 to 17:00 local on the day of NOW: slots 8 to 15.
DAY_BLOCK = list(range(8, 16))
#: 15:30 local, half an hour into the daytime block and outside the quiet hours.
IN_DAY_BLOCK = NOW + timedelta(hours=2, minutes=30)
#: A car at 90%, which needs about an hour, so the daytime block alone sets the limit.
NEARLY_FULL = {**UNPLUGGED, "soc": 90.0}


def test_a_block_in_progress_is_announced_at_once() -> None:
    plan = plan_reminder(
        loadpoint(**NEARLY_FULL),
        forecast(DAY_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        IN_DAY_BLOCK,
    )
    assert plan.action is ReminderAction.SEND
    assert plan.announcement is not None
    assert plan.announcement.start == NOW + timedelta(hours=2)


def test_a_block_in_progress_is_priced_by_the_hours_still_to_come() -> None:
    prices = [0.30] * 144
    prices[8:16] = [0.01, 0.01, 0.10, 0.10, 0.10, 0.10, 0.10, 0.10]
    window = Window((), tuple(slots(NOW, prices)))
    plan = plan_reminder(
        loadpoint(**NEARLY_FULL),
        window,
        smart_memory(),
        Parameters(),
        reminder_params(),
        IN_DAY_BLOCK,
    )
    assert plan.announcement is not None
    assert abs(plan.announcement.price - 0.10) < 1e-9


def test_an_empty_car_that_accepts_any_price_is_reminded_to_plug_in_now() -> None:
    # At the urgency floor every price passes, so the whole window is one block, in progress.
    past = tuple(slots(NOW - timedelta(days=1), [0.20] * 96))
    future = tuple(slots(NOW, [0.45] * 48))
    plan = plan_reminder(
        loadpoint(**{**UNPLUGGED, "soc": 2.0}),
        Window(past, future),
        smart_memory(),
        Parameters(urgency_start=50, urgency_floor=20),
        reminder_params(),
        NOW + timedelta(minutes=5),
    )
    assert plan.action is ReminderAction.SEND
    assert plan.announcement is not None
    assert plan.announcement.start == NOW - timedelta(days=1)
    assert abs(plan.announcement.price - 0.45) < 1e-9


def test_a_block_in_progress_is_not_announced_again_as_it_goes_on() -> None:
    # The block's start moves later as old prices leave the window, but the mark stays inside it.
    sent = record_sent(smart_memory(), NOW + timedelta(hours=2), IN_DAY_BLOCK, reminder_params())
    later = IN_DAY_BLOCK + timedelta(minutes=45)
    # The window begins a quarter before the mark, so the block's start is not the mark itself.
    window = Window(
        (), tuple(slots(NOW + timedelta(hours=2, minutes=15), [0.10] * 7 + [0.30] * 90))
    )
    plan = plan_reminder(
        loadpoint(**NEARLY_FULL), window, sent, Parameters(), reminder_params(), later
    )
    assert plan.action is ReminderAction.SKIP
    assert plan.reason == "no new cheap block ahead"


def test_a_reminder_for_a_block_in_progress_is_missed_only_after_the_lead_time() -> None:
    sent = record_sent(smart_memory(), NOW + timedelta(hours=2), IN_DAY_BLOCK, reminder_params())
    assert sent.pending_reminders == (IN_DAY_BLOCK + timedelta(hours=3),)
    soon = settle(sent, False, IN_DAY_BLOCK + timedelta(hours=1))
    assert soon.missed_reminders == 0
    late = settle(sent, False, IN_DAY_BLOCK + timedelta(hours=3))
    assert (late.pending_reminders, late.missed_reminders) == ((), 1)


def test_a_message_for_a_block_in_progress_says_to_plug_in_now() -> None:
    _, body = reminder_text(_announcement(NOW), NOW + QUARTER, reminder_params())
    assert body.startswith("Cheap charging hours have started. Plug in now. Car at 48%")


def test_an_announced_window_is_not_announced_again() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(reminded_starts=(NIGHT,)),
        Parameters(),
        reminder_params(),
        datetime(2026, 11, 15, 17, 0, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SKIP


def test_the_day_limit_drops_a_window_that_is_due() -> None:
    now = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(reminders_day="2026-11-15", reminders_sent=2),
        Parameters(),
        reminder_params(),
        now,
    )
    assert plan.action is ReminderAction.DROP
    assert plan.announcement is not None and plan.announcement.start == NIGHT


def test_the_day_limit_counts_only_reminders_sent_today() -> None:
    now = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(reminders_day="2026-11-14", reminders_sent=1),
        Parameters(),
        reminder_params(),
        now,
    )
    assert plan.action is ReminderAction.SEND


def test_an_earlier_window_is_announced_before_a_later_one() -> None:
    # A second cheap block from 09:00 local, seven hours after the first: it is later, so it waits.
    later = list(range(80, 96))
    window = forecast(sorted(NIGHT_BLOCK + later))
    now = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    first = plan_reminder(
        loadpoint(**UNPLUGGED),
        window,
        smart_memory(),
        Parameters(),
        reminder_params(max_per_day=1),
        now,
    )
    assert first.announcement is not None and first.announcement.start == NIGHT

    capped = reminder_params(max_per_day=1)
    sent = record_sent(smart_memory(), NIGHT, now, capped)
    second = plan_reminder(loadpoint(**UNPLUGGED), window, sent, Parameters(), capped, now)
    # With one reminder a day, the later window cannot be sent, so it is passed over.
    assert second.action is ReminderAction.DROP
    assert second.announcement is not None
    assert second.announcement.start == NIGHT + timedelta(hours=7)


def test_a_later_window_waits_while_an_earlier_one_is_not_yet_due() -> None:
    later = list(range(80, 96))
    window = forecast(sorted(NIGHT_BLOCK + later))
    plan = plan_reminder(
        loadpoint(**UNPLUGGED), window, smart_memory(), Parameters(), reminder_params(), NOW
    )
    assert plan.action is ReminderAction.WAIT
    assert plan.announcement is not None and plan.announcement.start == NIGHT


# --- memory -------------------------------------------------------------------------------------


def test_sent_reminders_are_counted_per_local_day() -> None:
    memory = record_sent(Memory(), NIGHT, NOW, reminder_params())
    assert (memory.reminded_starts, memory.reminders_day, memory.reminders_sent) == (
        (NIGHT,),
        "2026-11-15",
        1,
    )
    again = record_sent(memory, NIGHT + timedelta(hours=8), NOW, reminder_params())
    assert again.reminders_sent == 2
    next_day = record_sent(again, NIGHT, NOW + timedelta(days=1), reminder_params())
    assert (next_day.reminders_day, next_day.reminders_sent) == ("2026-11-16", 1)


def test_a_dropped_window_is_remembered_without_counting_an_reminder() -> None:
    memory = record_dropped(Memory(reminders_day="2026-11-15", reminders_sent=1), NIGHT, NOW)
    assert memory.reminded_starts == (NIGHT,)
    assert memory.reminders_sent == 1


def test_observe_remembers_the_mode_while_connected_and_keeps_it_when_unplugged() -> None:
    connected = observe(loadpoint(mode="smart"), Memory(), NOW)
    assert connected.last_connected_mode == "smart"
    unplugged = observe(loadpoint(**UNPLUGGED), connected, NOW)
    assert unplugged.last_connected_mode == "smart"
    assert unplugged.last_mode == "off"


# --- the message --------------------------------------------------------------------------------


def _announcement(
    start: datetime,
    price: float = 0.1,
    currency: str | None = "EUR",
) -> Announcement:
    return Announcement(
        start=start,
        price=price,
        soc=48.0,
        expected_soc=63.6,
        target=80.0,
        currency=currency,
    )


def test_a_message_for_a_block_tonight() -> None:
    title, body = reminder_text(_announcement(NIGHT), NOW, reminder_params())
    assert title == "Cheap car charging coming up"
    assert body == (
        "Cheap charging hours tonight from 02:00. Plug in before then. "
        "Car at 48%, expected to charge to about 64% (target 80%). "
        "Average price €0.10/kWh."
    )


def test_a_message_gives_the_price_to_two_decimals() -> None:
    _, body = reminder_text(_announcement(NIGHT, price=0.2149), NOW, reminder_params())
    assert "Average price €0.21/kWh." in body


def test_a_message_without_a_currency_gives_no_symbol() -> None:
    _, body = reminder_text(_announcement(NIGHT, currency=None), NOW, reminder_params())
    assert "Average price 0.10/kWh." in body


def test_a_message_in_another_currency_writes_the_code() -> None:
    _, body = reminder_text(_announcement(NIGHT, currency="SEK"), NOW, reminder_params())
    assert "Average price 0.10 SEK/kWh." in body


def test_a_message_for_a_block_today() -> None:
    start = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    _, body = reminder_text(_announcement(start), NOW, reminder_params())
    assert body.startswith("Cheap charging hours today from 18:00.")


def test_a_message_for_a_daytime_block_tomorrow() -> None:
    start = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    _, body = reminder_text(_announcement(start), NOW, reminder_params())
    assert body.startswith("Cheap charging hours tomorrow from 13:00.")


def test_a_message_for_a_block_on_a_later_day() -> None:
    start = datetime(2026, 11, 18, 1, 0, tzinfo=UTC)
    _, body = reminder_text(_announcement(start), NOW, reminder_params())
    assert body.startswith("Cheap charging hours on 2026-11-18 from 02:00.")


def test_a_dry_run_message_says_the_car_will_not_charge() -> None:
    _, body = reminder_text(_announcement(NIGHT), NOW, reminder_params(), dry_run=True)
    assert body.endswith(
        "Dry run: this tool does not set evcc's limit, so the car will not charge in this block "
        "because of it."
    )


def test_the_sent_reminder_is_recorded_on_the_local_day() -> None:
    # 00:30 local on the 16th is the 15th in UTC; the count belongs to the local day.
    memory = record_sent(
        Memory(), NIGHT, datetime(2026, 11, 15, 23, 30, tzinfo=UTC), reminder_params()
    )
    assert memory.reminders_day == "2026-11-16"


def test_a_sent_reminder_whose_window_begins_unplugged_is_missed() -> None:
    sent = record_sent(smart_memory(), NIGHT, NOW, reminder_params())
    before = settle(sent, False, NIGHT - timedelta(minutes=1))
    assert (before.pending_reminders, before.missed_reminders) == ((NIGHT,), 0)
    after = settle(before, False, NIGHT + timedelta(minutes=15))
    assert (after.pending_reminders, after.missed_reminders) == ((), 1)


def test_a_plug_in_answers_the_pending_reminders_and_clears_the_misses() -> None:
    memory = replace(record_sent(smart_memory(), NIGHT, NOW, reminder_params()), missed_reminders=2)
    plugged = settle(memory, True, NIGHT - timedelta(hours=1))
    assert (plugged.pending_reminders, plugged.missed_reminders) == ((), 0)


def test_missed_reminders_mute_further_reminders() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(missed_reminders=2),
        Parameters(),
        reminder_params(auto_mute_after=2),
        datetime(2026, 11, 15, 17, 0, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SKIP
    assert plan.reason.startswith("reminders muted after 2 missed")


def test_fewer_missed_reminders_than_the_limit_do_not_mute() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(missed_reminders=1),
        Parameters(),
        reminder_params(auto_mute_after=2),
        datetime(2026, 11, 15, 17, 0, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SEND


def test_zero_never_mutes() -> None:
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(missed_reminders=50),
        Parameters(),
        reminder_params(auto_mute_after=0),
        datetime(2026, 11, 15, 17, 0, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SEND


def test_a_block_first_seen_in_quiet_hours_waits_and_lapses_if_it_starts() -> None:
    # 23:30 local, after the evening reminder time has passed; the block starts at 02:00, in quiet.
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        datetime(2026, 11, 15, 22, 30, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.WAIT
    assert plan.due == datetime(2026, 11, 16, 6, 0, tzinfo=UTC)
    # At 07:00 local the block has begun, so there is nothing left to announce.
    later = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(),
        Parameters(),
        reminder_params(),
        datetime(2026, 11, 16, 6, 0, tzinfo=UTC),
    )
    assert later.action is ReminderAction.SKIP
    assert later.reason == "no new cheap block ahead"


def test_a_block_starting_after_the_quiet_hours_waits_for_their_end() -> None:
    # A cheap block from 10:00 local on the 16th, first seen at 23:30 on the 15th.
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(list(range(84, 100))),
        smart_memory(),
        Parameters(),
        reminder_params(),
        datetime(2026, 11, 15, 22, 30, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.WAIT
    assert plan.due == datetime(2026, 11, 16, 6, 0, tzinfo=UTC)


def test_an_earlier_block_is_announced_after_a_later_one_was() -> None:
    # The block at 22:00 local on the 15th is earlier than the one already announced for the
    # night, and still ahead, so it is due now.
    window = forecast(sorted(list(range(36, 52)) + NIGHT_BLOCK))
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        window,
        smart_memory(reminded_starts=(NIGHT,)),
        Parameters(),
        reminder_params(),
        datetime(2026, 11, 15, 19, 0, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SEND
    assert plan.announcement is not None
    assert plan.announcement.start == datetime(2026, 11, 15, 21, 0, tzinfo=UTC)


def test_the_day_limit_counts_the_local_day_not_the_utc_day() -> None:
    # 00:30 local on the 16th is still the 15th in UTC. No quiet hours here, so the day is the only
    # thing that decides.
    params = reminder_params(quiet_start=time(0), quiet_end=time(0))
    plan = plan_reminder(
        loadpoint(**UNPLUGGED),
        forecast(NIGHT_BLOCK),
        smart_memory(reminders_day="2026-11-15", reminders_sent=1),
        Parameters(),
        params,
        datetime(2026, 11, 15, 23, 30, tzinfo=UTC),
    )
    assert plan.action is ReminderAction.SEND


def test_a_sub_cent_price_is_shown_with_more_decimals() -> None:
    _, body = reminder_text(_announcement(NIGHT, price=0.0049), NOW, reminder_params())
    assert "Average price €0.0049/kWh." in body


def test_a_block_starting_in_the_morning_on_the_next_day_is_tomorrow() -> None:
    start = datetime(2026, 11, 16, 6, 0, tzinfo=UTC)  # 07:00 local
    _, body = reminder_text(_announcement(start), NOW, reminder_params())
    assert body.startswith("Cheap charging hours tomorrow from 07:00.")


def test_a_negative_price_has_its_sign_before_the_symbol() -> None:
    _, body = reminder_text(_announcement(NIGHT, price=-0.12), NOW, reminder_params())
    assert "Average price -€0.12/kWh." in body


def test_a_zero_price_keeps_two_decimals() -> None:
    _, body = reminder_text(_announcement(NIGHT, price=0.0), NOW, reminder_params())
    assert "Average price €0.00/kWh." in body


def test_a_lowercase_currency_code_is_shown_in_capitals() -> None:
    _, body = reminder_text(_announcement(NIGHT, currency="eur"), NOW, reminder_params())
    assert "Average price €0.10/kWh." in body
    _, body = reminder_text(_announcement(NIGHT, currency="sek"), NOW, reminder_params())
    assert "Average price 0.10 SEK/kWh." in body


def test_a_daytime_block_and_the_night_block_both_get_an_reminder_with_two_a_day() -> None:
    # A daytime block at 15:00 local on the 15th, then the night block, whose reminder is due at
    # 18:00
    # that evening. With a cap of two, the night block is not lost to the daytime one.
    window = forecast(sorted(list(range(8, 16)) + NIGHT_BLOCK))
    daytime = datetime(2026, 11, 15, 14, 0, tzinfo=UTC)
    first = plan_reminder(
        loadpoint(**UNPLUGGED), window, smart_memory(), Parameters(), reminder_params(), NOW
    )
    assert first.action is ReminderAction.SEND
    assert first.announcement is not None and first.announcement.start == daytime

    sent = record_sent(smart_memory(), daytime, NOW, reminder_params())
    evening = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    second = plan_reminder(
        loadpoint(**UNPLUGGED), window, sent, Parameters(), reminder_params(), evening
    )
    assert second.action is ReminderAction.SEND
    assert second.announcement is not None and second.announcement.start == NIGHT


def test_the_price_covers_only_the_hours_the_car_needs() -> None:
    # A car at 90% needs about an hour; the block runs four hours, cheap at first and dearer later.
    prices = [0.30] * 144
    prices[8:24] = [0.05] * 4 + [0.20] * 12
    window = Window((), tuple(slots(NOW, prices)))
    plan = plan_reminder(
        loadpoint(**NEARLY_FULL),
        window,
        smart_memory(),
        Parameters(factor=3),
        reminder_params(),
        NOW,
    )
    assert plan.announcement is not None
    assert plan.announcement.start == NOW + timedelta(hours=2)
    # About 1.01 hours: four slots at 0.05 and one at 0.20.
    assert abs(plan.announcement.price - 0.08) < 1e-9


def _empty_car_plan(memory: Memory, now: datetime):  # noqa: ANN202
    """The plan for a car at 2% that urgency lets accept any price, with two days of history."""
    past = tuple(slots(now - timedelta(days=2), [0.20] * 192))
    future = tuple(slots(now, [0.45] * 48))
    return plan_reminder(
        loadpoint(**{**UNPLUGGED, "soc": 2.0}),
        Window(past, future),
        memory,
        Parameters(urgency_start=50, urgency_floor=20),
        reminder_params(),
        now,
    )


def test_an_old_mark_inside_a_block_in_progress_does_not_silence_it() -> None:
    # A mark left more than a day ago, inside the block, without any later reminder to prune it.
    stale = smart_memory(reminded_starts=(NOW - timedelta(hours=25),))
    assert _empty_car_plan(stale, NOW).action is ReminderAction.SEND


def test_a_recent_mark_inside_a_block_in_progress_keeps_it_announced() -> None:
    recent = smart_memory(reminded_starts=(NOW - timedelta(hours=10),))
    assert _empty_car_plan(recent, NOW).action is ReminderAction.SKIP


def test_a_plug_in_forgets_the_blocks_handled() -> None:
    memory = smart_memory(reminded_starts=(NOW,), pending_reminders=(NOW,), missed_reminders=1)
    assert settle(memory, True, NOW).reminded_starts == ()
