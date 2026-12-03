"""The controller over stretches of Frank Energie's real prices.

Each case is a few weeks of real tariff history, chosen for its shape. ``REAL_PRICES_FULL=1``
(``make simulate``) also runs the whole history, which takes a few minutes.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from evcc_smart_limit import memory as store
from evcc_smart_limit.controller import MEMORY_FILE
from evcc_smart_limit.prices import Slot, build_window, slot_start

from .real_prices import QUARTER, REMINDERS, Owner, prices, simulate

ZONE = ZoneInfo("Europe/Amsterdam")


def day(text: str) -> datetime:
    """09:00 local on a day, as UTC: the start or end of a simulation."""
    return datetime.combine(datetime.fromisoformat(text).date(), time(9), ZONE).astimezone(UTC)


STRETCHES = {
    "summer, hourly prices": ("2024-06-24", "2024-07-15"),
    "winter peaks, hourly prices": ("2025-01-06", "2025-01-27"),
    "the switch to quarter-hour prices": ("2025-09-22", "2025-10-13"),
    "the autumn clock change": ("2025-10-13", "2025-11-03"),
    "the spring clock change": ("2026-03-16", "2026-04-06"),
    "rising prices": ("2026-11-09", "2026-11-30"),
}


def test_the_fixture_covers_years_of_quarter_hours_without_gaps() -> None:
    times, values = prices()
    assert times[0] < day("2023-06-01") and times[-1] > day("2026-12-01")
    gaps = [b - a for a, b in zip(times, times[1:], strict=False) if (b - a).total_seconds() != 900]
    assert gaps == []
    assert all(-1 < v < 2 for v in values)


@pytest.mark.parametrize("name", STRETCHES)
async def test_an_owner_who_plugs_in_only_when_reminded(name: str, tmp_path: Path) -> None:
    start, end = STRETCHES[name]
    result = await simulate(day(start), day(end), tmp_path)
    assert result.violations == []
    assert result.reminders, "no reminder in three weeks"
    assert result.plug_ins >= len(result.reminders) - 2
    # Urgency keeps the car above its floor; plugging in when reminded is enough to keep it there.
    assert result.lowest_soc >= 10
    assert result.price_paid < result.average_price


@pytest.mark.parametrize("name", STRETCHES)
async def test_a_car_left_plugged_in_charges_cheaply_and_stays_above_the_floor(
    name: str, tmp_path: Path
) -> None:
    start, end = STRETCHES[name]
    result = await simulate(day(start), day(end), tmp_path, owner=Owner.ALWAYS)
    assert result.violations == []
    assert result.price_paid < 0.9 * result.average_price
    # Below the floor the car charges back within the urgency lookahead, at the cheapest time, so a
    # day's driving in between can take it somewhat lower.
    assert result.lowest_soc >= 10
    # The limit follows the charge level and the prices without being rewritten every check.
    assert result.limit_writes / result.days < 6


@pytest.mark.parametrize(
    "moment",
    [
        "2025-10-01T13:20:00+02:00",  # a week of history that changes from hourly to quarter-hour
        "2025-10-26T14:05:00+01:00",  # the day the clocks went back
        "2026-03-29T14:10:00+02:00",  # the day the clocks went forward
        "2026-03-30T08:07:00+02:00",  # before the day's prices, with a short day in the history
    ],
)  # Each between two quarter hours, as most checks are, so the current slot is in the history.
def test_the_price_window_has_no_gaps_or_overlaps(moment: str) -> None:
    now = datetime.fromisoformat(moment).astimezone(UTC)
    times, values = prices()
    history = [
        Slot(t, t + QUARTER, v)
        for t, v in zip(times, values, strict=True)
        if now - timedelta(days=7, minutes=15) <= t < now
    ]
    local = now.astimezone(ZONE)
    midnight = datetime.combine(local.date() + timedelta(days=1), time(0), ZONE)
    horizon = (midnight + timedelta(days=1) if local.time() >= time(13) else midnight).astimezone(
        UTC
    )
    forecast = [
        Slot(t, t + QUARTER, v)
        for t, v in zip(times, values, strict=True)
        if slot_start(now) <= t < horizon
    ]
    window = build_window(history, forecast, now, 7)
    slots = window.slots
    assert all(a.end == b.start for a, b in zip(slots, slots[1:], strict=False))
    assert slots[0].start == slot_start(now) - timedelta(days=7)
    assert slots[-1].end == horizon


async def test_an_owner_who_never_plugs_in_is_muted_after_three_days(tmp_path: Path) -> None:
    start, end = STRETCHES["winter peaks, hourly prices"]
    result = await simulate(day(start), day(end), tmp_path, owner=Owner.NEVER)
    assert result.violations == []
    missed_since = store.load(tmp_path / MEMORY_FILE, 1).missed_since
    assert missed_since is not None
    times = [at for at, _ in result.reminders]
    assert len(times) >= 2
    # Every reminder came before the reminders had gone unanswered for the mute time.
    assert all(at - missed_since < REMINDERS.auto_mute for at in times)


async def test_a_car_left_to_drain_is_reminded_of_the_cheapest_coming_hours_every_day(
    tmp_path: Path,
) -> None:
    # Without the auto-mute, an unplugged car runs down past the urgency floor. It then waits for
    # the cheapest hours within the lookahead, and every day brings a reminder of them.
    start, end = STRETCHES["winter peaks, hourly prices"]
    unmuted = replace(REMINDERS, auto_mute=timedelta(0))
    result = await simulate(day(start), day(end), tmp_path, owner=Owner.NEVER, reminders=unmuted)
    assert result.violations == []
    times = [at for at, _ in result.reminders]
    assert len(times) >= 14
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert max(gaps) <= timedelta(hours=27)


@pytest.mark.skipif(not os.environ.get("REAL_PRICES_FULL"), reason="set REAL_PRICES_FULL=1")
@pytest.mark.parametrize("owner", [Owner.REMINDED, Owner.ALWAYS])
async def test_the_whole_price_history(owner: Owner, tmp_path: Path) -> None:
    result = await simulate(day("2023-06-06"), day("2026-12-03"), tmp_path, owner=owner)
    assert result.violations == []
    # Over years, an owner who plugs in only when reminded can miss a reminder for cheap midday
    # hours while out driving; the car may then dip below 10%, but only briefly and rarely.
    assert result.share_below(10) < 0.001
    assert result.lowest_soc >= 5
    assert result.price_paid < result.average_price
