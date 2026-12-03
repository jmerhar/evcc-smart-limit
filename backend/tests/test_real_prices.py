"""Plug-in reminders over stretches of Frank Energie's real prices.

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

from .real_prices import REMINDERS, prices, simulate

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


async def test_an_owner_who_never_plugs_in_is_muted_after_two_misses(tmp_path: Path) -> None:
    start, end = STRETCHES["winter peaks, hourly prices"]
    result = await simulate(day(start), day(end), tmp_path, follow=False)
    assert result.violations == []
    assert len(result.reminders) == REMINDERS.auto_mute_after
    assert store.load(tmp_path / MEMORY_FILE, 1).missed_reminders == REMINDERS.auto_mute_after


async def test_a_car_left_to_drain_is_told_to_plug_in_now_once_a_day(tmp_path: Path) -> None:
    # Without the auto-mute, an unplugged car runs down past the urgency floor, where every price
    # passes and the cheap hours are always under way.
    start, end = STRETCHES["winter peaks, hourly prices"]
    unmuted = replace(REMINDERS, auto_mute_after=0)
    result = await simulate(day(start), day(end), tmp_path, follow=False, reminders=unmuted)
    assert result.violations == []
    now = [at for at, body in result.reminders if "have started" in body]
    assert len(now) >= 5
    gaps = [b - a for a, b in zip(now, now[1:], strict=False)]
    assert all(timedelta(hours=20) <= gap <= timedelta(hours=27) for gap in gaps)


@pytest.mark.skipif(not os.environ.get("REAL_PRICES_FULL"), reason="set REAL_PRICES_FULL=1")
async def test_the_whole_price_history(tmp_path: Path) -> None:
    result = await simulate(day("2023-06-06"), day("2026-12-03"), tmp_path)
    assert result.violations == []
    assert result.lowest_soc >= 10
    assert result.price_paid < result.average_price
