"""Decisions: the limit, when to write, and when to stay out of the way."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from evcc_smart_limit.decide import (
    Action,
    Memory,
    Parameters,
    charge_power_kw,
    decide,
    hours_wanted,
    limit_at,
    new_session,
    observe,
    round_up,
    transitions,
    urgency,
)
from evcc_smart_limit.prices import build_window

from .conftest import NOW, QUARTER, loadpoint, slots

#: A day of history at 0.30 with four cheap hours at 0.10, and a forecast with one cheap hour.
HISTORY = slots(NOW - timedelta(days=1), [0.10] * 16 + [0.30] * 80)
FORECAST = slots(NOW, [0.30] * 8 + [0.10] * 4 + [0.30] * 84)
WINDOW = build_window(HISTORY, FORECAST, NOW, days=1)
PARAMS = Parameters(window_days=1)


def test_limit_is_the_price_of_the_hours_the_vehicle_needs() -> None:
    # 50 kWh to go at 16 A x 3 x 230 V = 11.04 kW and 90% efficiency is 5.03 h: more than the five
    # cheap hours, so the limit rises to the next price.
    decision = decide(loadpoint(), WINDOW, Memory(), PARAMS, NOW)
    assert decision.action is Action.WRITE
    assert decision.energy_kwh == pytest.approx(50)
    assert decision.hours == pytest.approx(50 / (11.04 * 0.9))
    assert decision.limit == 0.3
    assert decision.window_hours == 48


def test_a_fuller_vehicle_waits_for_the_cheapest_slots() -> None:
    decision = decide(loadpoint(soc=80), WINDOW, Memory(), PARAMS, NOW)
    assert decision.limit == 0.1
    assert decision.next_slot is not None and decision.next_slot.start == NOW + timedelta(hours=2)


def test_min_hours_applies_when_little_is_needed() -> None:
    lp = loadpoint(soc=99.9)
    small = decide(lp, WINDOW, Memory(), replace(PARAMS, min_hours=0), NOW)
    assert small.hours == pytest.approx(0.1 / (11.04 * 0.9))
    full = decide(loadpoint(soc=100), WINDOW, Memory(), replace(PARAMS, min_hours=6), NOW)
    assert full.energy_kwh == 0
    assert full.hours == 6
    assert full.limit == 0.3


def test_factor_scales_the_hours_and_the_window_caps_them() -> None:
    eager = decide(loadpoint(soc=95), WINDOW, Memory(), replace(PARAMS, factor=3), NOW)
    assert eager.hours == pytest.approx(3 * 5 / (11.04 * 0.9))
    capped = decide(loadpoint(soc=0), WINDOW, Memory(), replace(PARAMS, factor=100), NOW)
    assert capped.hours == 48


def test_configured_capacity_and_power_override_evcc() -> None:
    params = replace(PARAMS, capacity_kwh=50, charge_power_kw=5, efficiency=1)
    decision = decide(loadpoint(capacity_kwh=None), WINDOW, Memory(), params, NOW)
    assert decision.energy_kwh == 25
    assert decision.hours == 5


@pytest.mark.parametrize(
    ("phases", "kw"), [(1, 3.68), (2, 7.36), (3, 11.04), (0, 11.04), (4, 11.04)]
)
def test_charge_power_follows_the_phases_and_assumes_three_for_automatic(
    phases: int, kw: float
) -> None:
    assert charge_power_kw(loadpoint(phases=phases), PARAMS) == pytest.approx(kw)


def test_round_up_keeps_slots_priced_at_the_limit() -> None:
    assert round_up(0.123451) == 0.12346
    assert round_up(0.25) == 0.25
    assert round_up(0.1 + 0.2) == 0.3


def test_close_enough_keeps_the_limit_and_adopts_it() -> None:
    decision = decide(loadpoint(smart_cost_limit=0.299), WINDOW, Memory(), PARAMS, NOW)
    assert decision.action is Action.KEEP
    assert decision.memory.last_written == 0.299


def test_close_enough_in_a_dry_run_adopts_nothing() -> None:
    params = replace(PARAMS, dry_run=True)
    decision = decide(loadpoint(smart_cost_limit=0.3), WINDOW, Memory(), params, NOW)
    assert decision.action is Action.KEEP
    assert decision.memory.last_written is None


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"heating": True}, "heating devices are not supported"),
        ({"mode": "pv"}, "mode is pv, not smart"),
        ({"plan_active": True}, "a charging plan is active"),
        ({"capacity_kwh": None}, "battery capacity unknown; set CAPACITY_KWH"),
    ],
)
def test_skips(overrides: dict, reason: str) -> None:
    decision = decide(loadpoint(**overrides), WINDOW, Memory(), PARAMS, NOW)
    assert decision.action is Action.SKIP
    assert decision.reason == reason
    assert decision.limit is None


def test_no_prices_skips() -> None:
    empty = build_window([], [], NOW, days=1)
    assert decide(loadpoint(), empty, Memory(), PARAMS, NOW).reason == "no prices in the window"


def test_a_manual_change_pauses_until_the_vehicle_is_unplugged() -> None:
    memory = Memory(last_written=0.3)
    changed = decide(loadpoint(smart_cost_limit=0.5), WINDOW, memory, PARAMS, NOW)
    assert changed.action is Action.SKIP
    assert "changed by hand" in changed.reason
    assert changed.memory.paused

    still = decide(loadpoint(smart_cost_limit=0.3), WINDOW, changed.memory, PARAMS, NOW)
    assert still.action is Action.SKIP
    assert still.reason.startswith("limit changed by hand; paused")

    # The unplug ends the pause, and the limit for a plug-in now replaces the manual one.
    unplugged = decide(
        loadpoint(connected=False, smart_cost_limit=0.5), WINDOW, still.memory, PARAMS, NOW
    )
    assert unplugged.action is Action.WRITE and unplugged.limit == 0.3
    assert not unplugged.memory.paused

    written = replace(unplugged.memory, last_written=0.3)
    plugged = decide(loadpoint(smart_cost_limit=0.3), WINDOW, written, PARAMS, NOW)
    assert plugged.action is Action.KEEP


#: A vehicle away from the charging point that is its default vehicle, as evcc shows it unplugged.
AWAY = {"connected": False, "vehicle": "db:1"}
#: The memory of a vehicle seen unplugged at the last look.
GONE = Memory(last_connected=False)


def test_an_unplugged_vehicle_gets_the_limit_a_plug_in_now_would_get() -> None:
    away = decide(loadpoint(**AWAY), WINDOW, GONE, PARAMS, NOW)
    plugged = decide(loadpoint(), WINDOW, Memory(), PARAMS, NOW)
    assert away.action is Action.WRITE
    assert away.limit == plugged.limit


def test_an_unplugged_urgent_vehicle_looks_ahead_from_now() -> None:
    decision = decide(loadpoint(**AWAY, soc=5), URGENT_WINDOW, GONE, URGENT, NOW)
    assert decision.limit == 0.2
    assert decision.target_by == NOW + timedelta(hours=12)


def test_off_with_a_default_vehicle_leaves_the_limit_alone_while_unplugged() -> None:
    decision = decide(loadpoint(**AWAY, mode="off"), WINDOW, GONE, PARAMS, NOW)
    assert decision.reason == "mode is off, not smart"


def test_without_a_default_vehicle_the_mode_of_the_last_connection_counts() -> None:
    smart = decide(
        loadpoint(connected=False, mode="off"),
        WINDOW,
        Memory(last_connected=False, last_connected_mode="smart"),
        PARAMS,
        NOW,
    )
    assert smart.action is Action.WRITE
    unknown = decide(loadpoint(connected=False, mode="off"), WINDOW, GONE, PARAMS, NOW)
    assert unknown.reason == "vehicle not connected, and no plug-in has been seen yet"


def test_a_manual_limit_set_while_unplugged_lasts_through_the_next_charge() -> None:
    ours = decide(loadpoint(**AWAY, smart_cost_limit=0.3), WINDOW, GONE, PARAMS, NOW)
    assert ours.memory.last_written == 0.3
    changed = decide(loadpoint(**AWAY, smart_cost_limit=0.5), WINDOW, ours.memory, PARAMS, NOW)
    assert changed.action is Action.SKIP
    assert changed.reason.endswith(
        "paused until it is removed, or the vehicle is plugged in and unplugged again"
    )
    later = decide(loadpoint(**AWAY, smart_cost_limit=0.5), WINDOW, changed.memory, PARAMS, NOW)
    assert later.reason.startswith("limit changed by hand; paused")
    charging = decide(loadpoint(smart_cost_limit=0.5), WINDOW, later.memory, PARAMS, NOW)
    assert charging.reason == (
        "limit changed by hand; paused until it is removed or the vehicle unplugged"
    )
    back = decide(loadpoint(**AWAY, smart_cost_limit=0.5), WINDOW, charging.memory, PARAMS, NOW)
    assert back.action is Action.WRITE and back.limit == 0.3


def test_a_failed_write_at_the_unplug_is_not_taken_for_a_manual_change() -> None:
    # Paused for 0.4 during the charge; at the unplug the write of 0.3 is sent but its answer is
    # lost and evcc still holds 0.4.
    paused = Memory(last_connected=True, last_written=0.3, paused=True)
    unplug = decide(loadpoint(**AWAY, smart_cost_limit=0.4), WINDOW, paused, PARAMS, NOW)
    assert unplug.action is Action.WRITE
    tried = replace(unplug.memory, pending=0.3)
    again = decide(loadpoint(**AWAY, smart_cost_limit=0.4), WINDOW, tried, PARAMS, NOW)
    assert again.action is Action.WRITE
    assert not again.memory.paused


def test_a_manual_limit_set_while_the_charge_level_is_unknown_is_kept() -> None:
    # evcc forgets the charge level at the unplug, so nothing is decided until it reads it again;
    # a limit set by hand meanwhile is still recognised.
    plugged = Memory(last_connected=True, last_written=0.3)
    unplug = decide(loadpoint(**AWAY, soc=None, smart_cost_limit=0.3), WINDOW, plugged, PARAMS, NOW)
    assert unplug.reason == "charge level unknown"
    changed = decide(
        loadpoint(**AWAY, soc=45, smart_cost_limit=0.5), WINDOW, unplug.memory, PARAMS, NOW
    )
    assert changed.action is Action.SKIP and changed.memory.paused


def test_the_first_charge_after_a_seen_plug_in_keeps_a_pause() -> None:
    # Set by hand while away, with evcc still showing the last session's 12 kWh; plugged in, the
    # first charge restarts the session energy without an unplug.
    away = Memory(last_connected=False, last_written=0.5, paused=True, last_session_kwh=12.0)
    plugged = observe(loadpoint(smart_cost_limit=0.5, session_kwh=12.0), away, NOW)
    assert plugged.plug_in_session_kwh == 12.0
    charging = observe(loadpoint(smart_cost_limit=0.5, session_kwh=0.0), plugged, NOW)
    assert charging.paused
    # A later drop in the same connection is a replug the looks missed.
    charged = observe(loadpoint(smart_cost_limit=0.5, session_kwh=8.0), charging, NOW)
    replugged = observe(loadpoint(smart_cost_limit=0.5, session_kwh=0.0), charged, NOW)
    assert not replugged.paused


def test_a_drive_seen_at_a_plug_in_is_not_another_session() -> None:
    away = Memory(last_connected=False, last_written=0.5, paused=True, last_odometer_km=1000)
    plugged = observe(loadpoint(smart_cost_limit=0.5, odometer_km=1040), away, NOW)
    assert plugged.paused


def test_a_limit_set_after_removing_one_while_the_level_is_unknown_is_kept() -> None:
    # A memory that holds the tool's limit without knowing that is all of evcc's state, as a memory
    # file from an earlier version does.
    held = Memory(last_connected=False, last_written=0.3)
    removed = decide(loadpoint(**AWAY, soc=None, smart_cost_limit=None), WINDOW, held, PARAMS, NOW)
    assert removed.memory.limit_known and removed.memory.last_written is None
    set_again = decide(
        loadpoint(**AWAY, soc=45, smart_cost_limit=0.245), WINDOW, removed.memory, PARAMS, NOW
    )
    assert set_again.action is Action.SKIP and set_again.memory.paused


def test_a_limit_set_after_a_start_with_none_in_evcc_is_kept() -> None:
    started = decide(
        loadpoint(**AWAY, soc=None, smart_cost_limit=None), WINDOW, Memory(), PARAMS, NOW
    )
    set_later = decide(
        loadpoint(**AWAY, soc=45, smart_cost_limit=0.245), WINDOW, started.memory, PARAMS, NOW
    )
    assert set_later.memory.paused


def test_a_dry_run_creates_no_pause() -> None:
    held = Memory(last_connected=False, last_written=0.3, limit_known=True)
    params = replace(PARAMS, dry_run=True)
    decision = decide(loadpoint(**AWAY, smart_cost_limit=0.5), WINDOW, held, params, NOW)
    assert not decision.memory.paused
    assert decision.action is Action.WRITE


def test_the_first_charge_after_a_plug_in_seen_by_a_drive_keeps_a_pause() -> None:
    # The odometer marks a new session (the plug-in fell between two looks), then a limit is set by
    # hand, then the first charge restarts the session energy.
    before = Memory(last_connected=True, last_odometer_km=1000, last_session_kwh=5.0)
    renewed = observe(
        loadpoint(smart_cost_limit=0.3, odometer_km=1040, session_kwh=5.0), before, NOW
    )
    assert renewed.plug_in_session_kwh == 5.0
    paused = replace(renewed, paused=True)
    charging = observe(
        loadpoint(smart_cost_limit=0.5, odometer_km=1040, session_kwh=0.0), paused, NOW
    )
    assert charging.paused


def test_an_unplug_forgets_the_plug_in_session_energy() -> None:
    plugged = Memory(last_connected=True, plug_in_session_kwh=5.0)
    assert observe(loadpoint(**AWAY), plugged, NOW).plug_in_session_kwh is None


def test_removing_a_manual_limit_while_unplugged_hands_control_back() -> None:
    paused = Memory(last_connected=False, last_written=0.3, paused=True)
    decision = decide(loadpoint(**AWAY, smart_cost_limit=None), WINDOW, paused, PARAMS, NOW)
    assert decision.action is Action.WRITE
    assert not decision.memory.paused


def test_a_restart_while_unplugged_keeps_a_pause() -> None:
    paused = Memory(last_connected=False, last_written=0.3, paused=True)
    kept = observe(loadpoint(**AWAY, smart_cost_limit=0.5), paused, NOW)
    assert kept.paused
    lost = observe(loadpoint(**AWAY, smart_cost_limit=0.5), Memory(paused=True), NOW)
    assert not lost.paused


def test_an_unplugged_vehicle_keeps_no_charge_level_from_before() -> None:
    memory = Memory(last_connected=False, last_soc=60.0, last_soc_at=NOW)
    gone = observe(loadpoint(**AWAY, soc=None), memory, NOW + timedelta(hours=1))
    assert gone.last_soc is None
    decision = decide(loadpoint(**AWAY, soc=None), WINDOW, memory, PARAMS, NOW)
    assert decision.reason == "charge level unknown"


def test_removing_the_limit_hands_control_back() -> None:
    decision = decide(
        loadpoint(smart_cost_limit=None), WINDOW, Memory(last_written=0.3), PARAMS, NOW
    )
    assert not decision.memory.paused
    assert decision.action is Action.WRITE and decision.limit == 0.3


def test_removing_the_limit_ends_a_pause() -> None:
    memory = Memory(last_written=0.3, paused=True)
    decision = decide(loadpoint(smart_cost_limit=None), WINDOW, memory, PARAMS, NOW)
    assert not decision.memory.paused and decision.memory.last_written is None
    assert decision.action is Action.WRITE


def test_a_removed_limit_with_nothing_written_is_just_unset() -> None:
    decision = decide(loadpoint(smart_cost_limit=None), WINDOW, Memory(), PARAMS, NOW)
    assert decision.action is Action.WRITE and not decision.memory.paused


def test_a_pending_write_and_a_removed_limit_hand_control_back() -> None:
    memory = Memory(pending=0.3)
    decision = decide(loadpoint(smart_cost_limit=None), WINDOW, memory, PARAMS, NOW)
    assert decision.memory.pending is None and decision.action is Action.WRITE


def test_observing_twice_changes_nothing_the_second_time() -> None:
    lp = loadpoint(smart_cost_limit=0.5, odometer_km=1012, session_kwh=0.0)
    memory = Memory(
        last_written=0.3,
        paused=True,
        last_odometer_km=1000,
        last_session_kwh=4.0,
        last_connected=True,
    )
    once = observe(lp, memory, NOW)
    assert observe(lp, once, NOW) == once
    assert not once.paused and once.last_connected is True


def test_the_limit_written_counts_as_unchanged() -> None:
    lp = loadpoint(smart_cost_limit=0.3 + 1e-9)
    decision = decide(lp, WINDOW, Memory(last_written=0.3), PARAMS, NOW)
    assert decision.action is Action.KEEP


def test_a_dry_run_respects_a_manual_pause() -> None:
    params = replace(PARAMS, dry_run=True)
    memory = Memory(last_written=0.3, paused=True)
    decision = decide(loadpoint(smart_cost_limit=0.5), WINDOW, memory, params, NOW)
    assert decision.action is Action.SKIP
    assert decision.reason.startswith("limit changed by hand; paused")


def test_the_charge_level_is_remembered_and_used_while_fresh() -> None:
    seen = decide(loadpoint(soc=80), WINDOW, Memory(), PARAMS, NOW)
    assert seen.memory.last_soc == 80
    assert seen.memory.last_soc_at == NOW

    later = NOW + timedelta(hours=5)
    unknown = decide(loadpoint(soc=None), WINDOW, seen.memory, PARAMS, later)
    assert unknown.action is Action.WRITE
    assert unknown.soc == 80

    stale = decide(loadpoint(soc=None), WINDOW, seen.memory, PARAMS, NOW + timedelta(hours=7))
    assert stale.reason == "charge level unknown"
    assert (
        decide(loadpoint(soc=None), WINDOW, Memory(), PARAMS, NOW).reason == "charge level unknown"
    )


@pytest.mark.parametrize(
    ("current", "action"),
    [
        (0.3, Action.KEEP),
        (0.3015, Action.KEEP),
        (0.299, Action.KEEP),
        (0.302, Action.WRITE),
        (0.297, Action.WRITE),
    ],
)
def test_changes_below_half_a_percent_are_not_written(current: float, action: Action) -> None:
    decision = decide(loadpoint(smart_cost_limit=current), WINDOW, Memory(), PARAMS, NOW)
    assert decision.limit == 0.3
    assert decision.action is action


def test_a_limit_of_zero_matches_a_current_zero() -> None:
    free = build_window(slots(NOW - timedelta(days=1), [0.0] * 96), [], NOW, days=1)
    decision = decide(loadpoint(smart_cost_limit=0.0), free, Memory(), PARAMS, NOW)
    assert (decision.limit, decision.action) == (0.0, Action.KEEP)


def test_a_pending_write_found_in_evcc_counts_as_written() -> None:
    memory = Memory(last_written=0.25, pending=0.3)
    decision = decide(loadpoint(smart_cost_limit=0.3), WINDOW, memory, PARAMS, NOW)
    assert decision.action is Action.KEEP
    assert (decision.memory.last_written, decision.memory.pending) == (0.3, None)


def test_the_old_limit_still_in_evcc_after_a_failed_write_is_not_a_manual_change() -> None:
    memory = Memory(last_written=0.25, pending=0.3)
    decision = decide(loadpoint(smart_cost_limit=0.25), WINDOW, memory, PARAMS, NOW)
    assert decision.action is Action.WRITE
    assert (decision.memory.last_written, decision.memory.pending) == (0.25, None)


def test_a_limit_matching_neither_written_nor_pending_pauses() -> None:
    memory = Memory(last_written=0.25, pending=0.3)
    decision = decide(loadpoint(smart_cost_limit=0.4), WINDOW, memory, PARAMS, NOW)
    assert decision.memory.paused and decision.memory.pending is None


def test_unplugging_forgets_the_charge_level() -> None:
    memory = Memory(last_soc=90, last_soc_at=NOW)
    gone = decide(loadpoint(connected=False, soc=None), WINDOW, memory, PARAMS, NOW)
    assert gone.memory.last_soc is None
    back = decide(loadpoint(soc=None), WINDOW, gone.memory, PARAMS, NOW + timedelta(hours=1))
    assert back.reason == "charge level unknown"


def test_a_drive_between_two_decisions_is_a_new_session() -> None:
    memory = Memory(
        last_written=0.3,
        paused=True,
        last_soc=90,
        last_soc_at=NOW,
        last_odometer_km=1000,
        last_connected=True,
    )
    lp = loadpoint(smart_cost_limit=0.5, soc=None, odometer_km=1012)
    decision = decide(lp, WINDOW, memory, PARAMS, NOW + timedelta(minutes=15))
    assert not decision.memory.paused
    assert decision.memory.last_soc is None and decision.memory.last_odometer_km == 1012
    assert decision.reason == "charge level unknown"


def test_a_restarted_session_energy_is_a_new_session() -> None:
    memory = Memory(last_written=0.3, paused=True, last_session_kwh=4.0, last_connected=True)
    decision = decide(loadpoint(smart_cost_limit=0.5, session_kwh=0.0), WINDOW, memory, PARAMS, NOW)
    assert not decision.memory.paused
    assert decision.action is Action.WRITE


def test_standing_still_is_the_same_session() -> None:
    memory = Memory(last_written=0.3, paused=True, last_odometer_km=1000, last_session_kwh=4.0)
    lp = loadpoint(smart_cost_limit=0.5, odometer_km=1000.3, session_kwh=4.2)
    decision = decide(lp, WINDOW, memory, PARAMS, NOW)
    assert decision.memory.paused
    assert decision.memory.last_odometer_km == 1000.3


def test_an_unknown_odometer_keeps_the_last_one() -> None:
    memory = Memory(last_odometer_km=1000)
    decision = decide(loadpoint(odometer_km=None), WINDOW, memory, PARAMS, NOW)
    assert decision.memory.last_odometer_km == 1000


def test_new_session_needs_a_connected_vehicle() -> None:
    memory = Memory(last_odometer_km=1000)
    assert not new_session(loadpoint(connected=False, odometer_km=2000), memory)


def test_a_vehicle_above_its_limit_needs_nothing() -> None:
    params = replace(PARAMS, min_hours=0)
    decision = decide(loadpoint(soc=90, limit_soc=80), WINDOW, Memory(), params, NOW)
    assert decision.energy_kwh == 0
    assert decision.hours == 0


def test_configured_capacity_wins_over_the_vehicle() -> None:
    params = replace(PARAMS, capacity_kwh=40)
    decision = decide(loadpoint(capacity_kwh=100), WINDOW, Memory(), params, NOW)
    assert decision.energy_kwh == 20


URGENT = replace(PARAMS, urgency_start=50, urgency_floor=20, min_hours=0)


@pytest.mark.parametrize(
    ("soc", "expected"), [(60, 0.0), (50, 0.0), (35, 0.5), (20, 1.0), (10, 1.0)]
)
def test_urgency_runs_from_the_start_to_the_floor(soc: float, expected: float) -> None:
    assert urgency(soc, URGENT) == pytest.approx(expected)


def test_urgency_is_off_unless_both_levels_are_set() -> None:
    assert urgency(10, PARAMS) == 0
    assert urgency(10, replace(PARAMS, urgency_start=50)) == 0
    assert urgency(10, replace(PARAMS, urgency_floor=20)) == 0


def test_hours_wanted_closes_the_gap_with_the_cube_of_urgency() -> None:
    # base 8 h of a 100 h window; halfway to the floor closes an eighth of the 92 h gap
    assert hours_wanted(8, 50, URGENT, 100) == 8
    assert hours_wanted(8, 35, URGENT, 100) == pytest.approx(8 + 92 / 8)
    assert hours_wanted(8, 20, URGENT, 100) == 100


def test_hours_wanted_keeps_factor_min_hours_and_the_window_cap() -> None:
    params = replace(PARAMS, factor=2, min_hours=3)
    assert hours_wanted(1, 70, params, 100) == 3
    assert hours_wanted(5, 70, params, 100) == 10
    assert hours_wanted(80, 70, params, 100) == 100


#: A car seen being plugged in at this look, which starts the urgency lookahead.
JUST_PLUGGED = Memory(last_connected=False)

#: A day of history at 0.30; ahead, four hours at 0.50, then four at 0.20, then 0.40.
URGENT_WINDOW = build_window(
    slots(NOW - timedelta(days=1), [0.30] * 96),
    slots(NOW, [0.50] * 16 + [0.20] * 16 + [0.40] * 64),
    NOW,
    days=1,
)


def test_an_empty_car_waits_for_the_cheapest_coming_hours() -> None:
    # Below the floor any price would pass, so the car would charge now at 0.50. Instead it waits
    # for the four hours at 0.20 that start in four hours.
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, JUST_PLUGGED, URGENT, NOW)
    assert decision.limit == 0.2
    assert decision.target_soc is not None and decision.target_soc >= 20
    assert decision.next_slot is not None
    assert decision.next_slot.start == NOW + timedelta(hours=4)
    assert decision.window_hours == 12


def test_the_target_stops_where_the_coming_hours_cost_more_than_the_limit_there() -> None:
    # The four hours at 0.20 add about 40%; past them the next price, 0.40, is above the limit for
    # a car at the levels beyond, so the target is what those four hours reach.
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, JUST_PLUGGED, URGENT, NOW)
    assert decision.target_soc == pytest.approx(44.5)
    assert decision.hours == pytest.approx(39.5 / (11.04 * 0.9), rel=1e-6)


def test_cheap_hours_beyond_the_lookahead_do_not_count() -> None:
    # With two hours of lookahead, only the hours at 0.50 are ahead: the car charges in them.
    params = replace(URGENT, urgency_lookahead=timedelta(hours=2))
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, JUST_PLUGGED, params, NOW)
    assert decision.limit == 0.5
    assert decision.next_slot is not None and decision.next_slot.start == NOW


def test_too_few_hours_ahead_to_reach_the_floor_means_charging_in_all_of_them() -> None:
    params = replace(URGENT, urgency_lookahead=timedelta(minutes=30))
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, JUST_PLUGGED, params, NOW)
    assert decision.limit == 0.5
    assert decision.target_soc is not None and decision.target_soc < 20


def test_without_a_forecast_ahead_the_floor_admits_any_price() -> None:
    history_only = build_window(
        slots(NOW - timedelta(days=1), [0.10] * 4 + [0.30] * 92), [], NOW, 1
    )
    decision = decide(loadpoint(soc=10), history_only, Memory(), URGENT, NOW)
    assert decision.target_soc is None
    assert decision.limit == 0.3


def test_above_the_floor_a_car_also_waits_for_the_cheapest_coming_hours() -> None:
    # At 30% the normal limit is 0.30; the coming hours at 0.20 are cheaper and reach further.
    decision = decide(loadpoint(soc=30), URGENT_WINDOW, JUST_PLUGGED, URGENT, NOW)
    assert decision.limit == 0.2
    assert decision.target_soc is not None and decision.target_soc > 30


def test_the_lookahead_counts_from_the_plug_in() -> None:
    # Plugged in ten hours ago, two hours of the lookahead are left: only the hours at 0.50.
    memory = Memory(plugged_in_at=NOW - timedelta(hours=10), last_connected=True)
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, memory, URGENT, NOW)
    assert decision.limit == 0.5
    assert decision.target_by == NOW + timedelta(hours=2)


def test_once_the_lookahead_has_passed_a_car_below_the_floor_charges_at_any_price() -> None:
    memory = Memory(plugged_in_at=NOW - timedelta(hours=13), last_connected=True)
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, memory, URGENT, NOW)
    assert decision.target_soc is None
    assert decision.limit == 0.5  # the window's highest price


def test_a_car_plugged_in_for_the_night_charges_before_the_next_days_cheap_hours() -> None:
    # Plugged in at 18:00 local; at 23:00 the next day's hours from 09:00 are the cheapest ahead,
    # but the lookahead ends at 06:00, so the car charges in the night's hours from 02:00. Counted
    # from 23:00 instead, the lookahead would reach 09:00 and the car would wait for those.
    evening = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)
    late = evening + timedelta(hours=5)
    prices = [0.40] * 96
    prices[16:24] = [0.30] * 8  # 02:00 to 04:00 local
    prices[44:52] = [0.10] * 8  # 09:00 to 11:00 local
    window = build_window(
        slots(late - timedelta(days=1), [0.25] * 96),
        slots(late - timedelta(hours=1), prices),
        late,
        1,
    )
    memory = Memory(plugged_in_at=evening, last_connected=True)
    decision = decide(loadpoint(soc=15), window, memory, URGENT, late)
    assert decision.limit == 0.3
    assert decision.next_slot is not None
    assert decision.next_slot.start == datetime(2026, 11, 16, 1, 0, tzinfo=UTC)


def test_observe_records_only_a_plug_in_it_sees() -> None:
    assert observe(loadpoint(), Memory(), NOW).plugged_in_at is None
    assert observe(loadpoint(), Memory(last_connected=True), NOW).plugged_in_at is None


def test_observe_records_the_plug_in_and_forgets_it_on_unplug() -> None:
    plugged = observe(loadpoint(), Memory(last_connected=False), NOW)
    assert plugged.plugged_in_at == NOW
    later = observe(loadpoint(), plugged, NOW + timedelta(hours=1))
    assert later.plugged_in_at == NOW
    answered = replace(later, answered_until=NOW + timedelta(hours=4))
    unplugged = observe(loadpoint(connected=False), answered, NOW + timedelta(hours=2))
    assert unplugged.plugged_in_at is None
    assert unplugged.answered_until is None
    driven = observe(
        loadpoint(odometer_km=1200.0),
        replace(later, last_odometer_km=1000.0),
        NOW + timedelta(hours=3),
    )
    assert driven.plugged_in_at == NOW + timedelta(hours=3)


def test_the_target_stops_where_the_limit_at_that_level_falls_below_the_price() -> None:
    # Twelve hours at 0.30 could reach far; by 28% the limit there has fallen below 0.30.
    window = build_window(
        slots(NOW - timedelta(days=1), [0.20] * 96), slots(NOW, [0.30] * 48 + [0.60] * 48), NOW, 1
    )
    decision = decide(loadpoint(soc=15), window, JUST_PLUGGED, URGENT, NOW)
    assert decision.target_soc == 27.5
    assert decision.limit == 0.3


def test_the_target_stays_at_or_below_the_charge_limit() -> None:
    plenty = build_window(
        slots(NOW - timedelta(days=1), [0.30] * 96), slots(NOW, [0.10] * 48 + [0.30] * 48), NOW, 1
    )
    decision = decide(loadpoint(soc=30, limit_soc=40), plenty, JUST_PLUGGED, URGENT, NOW)
    assert decision.target_soc == 40


def test_a_slot_starting_when_the_lookahead_ends_is_not_counted() -> None:
    # The lookahead ends exactly when the hours at 0.20 begin, so only the hours at 0.50 count,
    # and at 30% those are too dear: there is no target.
    memory = Memory(plugged_in_at=NOW - timedelta(hours=8), last_connected=True)
    decision = decide(loadpoint(soc=30), URGENT_WINDOW, memory, URGENT, NOW)
    assert decision.target_soc is None


def test_a_vehicle_found_connected_has_no_lookahead_and_charges_below_the_floor() -> None:
    # Already connected when the controller started, or with its memory lost: the plug-in time is
    # unknown, so the car below the floor charges at once rather than wait another twelve hours.
    for memory in (Memory(), Memory(last_connected=True)):
        decision = decide(loadpoint(soc=5), URGENT_WINDOW, memory, URGENT, NOW)
        assert decision.target_soc is None
        assert decision.memory.plugged_in_at is None
        assert decision.limit == 0.5


def test_a_plug_in_answering_a_reminder_charges_within_the_block_it_announced() -> None:
    # The reminder announced the hours at 0.50 up to NOW + 4 h; plugged in for it, the car charges
    # in them rather than wait for the cheaper hours after.
    announced = (NOW, NOW + timedelta(hours=4))
    memory = Memory(
        last_connected=False, pending_reminders=(NOW + QUARTER,), reminded_blocks=(announced,)
    )
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, memory, URGENT, NOW)
    assert decision.memory.answered_until == NOW + timedelta(hours=4)
    assert decision.target_by == NOW + timedelta(hours=4)
    assert decision.limit == 0.5


def test_a_plug_in_after_the_reminders_deadline_gets_the_whole_lookahead() -> None:
    # The announced block still runs, but its reminder stopped waiting half an hour ago.
    announced = (NOW - timedelta(hours=1), NOW + timedelta(hours=4))
    memory = Memory(
        last_connected=False,
        pending_reminders=(NOW - timedelta(minutes=30),),
        reminded_blocks=(announced,),
    )
    decision = decide(loadpoint(soc=5), URGENT_WINDOW, memory, URGENT, NOW)
    assert decision.memory.answered_until is None
    assert decision.target_by == NOW + timedelta(hours=12)
    assert decision.limit == 0.2


def test_the_limit_at_a_level_depends_on_the_energy_still_to_charge() -> None:
    # Five cheap hours in the window: a car needing a few fits them; one needing many does not.
    window = build_window(slots(NOW - timedelta(days=1), [0.10] * 20 + [0.30] * 76), [], NOW, 1)
    assert limit_at(80, loadpoint(), window, PARAMS, 100) == 0.1
    assert limit_at(20, loadpoint(), window, PARAMS, 100) == 0.3


def test_the_target_stays_within_the_urgency_band() -> None:
    # Twelve cheap hours ahead could take the car far past the start; the target stops at it.
    plenty = build_window(
        slots(NOW - timedelta(days=1), [0.30] * 96), slots(NOW, [0.10] * 48 + [0.30] * 48), NOW, 1
    )
    decision = decide(loadpoint(soc=40), plenty, JUST_PLUGGED, URGENT, NOW)
    assert decision.target_soc == 50
    assert decision.limit == 0.1


def test_above_the_start_urgency_changes_nothing() -> None:
    plain = decide(
        loadpoint(soc=80),
        WINDOW,
        Memory(),
        replace(URGENT, urgency_start=None, urgency_floor=None),
        NOW,
    )
    urgent = decide(loadpoint(soc=80), WINDOW, Memory(), URGENT, NOW)
    assert urgent.urgency == 0
    assert (urgent.hours, urgent.limit) == (plain.hours, plain.limit)


def test_transitions_on_the_first_look_are_silent() -> None:
    assert transitions(Memory(), loadpoint()) == []


def test_plug_in_and_unplug_are_reported() -> None:
    before = Memory(last_connected=False)
    assert transitions(before, loadpoint(connected=True)) == ["vehicle plugged in"]
    assert transitions(Memory(last_connected=True), loadpoint(connected=False)) == [
        "vehicle unplugged"
    ]


def test_mode_and_charging_changes_are_reported() -> None:
    before = Memory(last_mode="smart", last_charging=False)
    lp = loadpoint(mode="now", charging=True)
    assert transitions(before, lp) == ["mode changed: smart -> now", "charging started"]
    assert transitions(Memory(last_charging=True), loadpoint(charging=False)) == [
        "charging stopped"
    ]


def test_a_manual_limit_change_is_reported() -> None:
    before = Memory(last_seen_limit=0.25, last_written=0.25)
    assert transitions(before, loadpoint(smart_cost_limit=0.4)) == [
        "limit changed in evcc: 0.25 -> 0.4"
    ]
    removed = transitions(before, loadpoint(smart_cost_limit=None))
    assert removed == ["limit changed in evcc: 0.25 -> none"]


def test_a_limit_this_service_wrote_is_not_reported_as_a_change() -> None:
    before = Memory(last_seen_limit=0.25, pending=0.3)
    assert transitions(before, loadpoint(smart_cost_limit=0.3)) == []
    before = Memory(last_seen_limit=0.25, last_written=0.3)
    assert transitions(before, loadpoint(smart_cost_limit=0.3)) == []


def test_observe_records_mode_charging_and_limit() -> None:
    lp = loadpoint(mode="now", charging=True, smart_cost_limit=0.2)
    memory = observe(lp, Memory(), NOW)
    assert (memory.last_mode, memory.last_charging, memory.last_seen_limit) == ("now", True, 0.2)
