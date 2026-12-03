"""The controller run against Frank Energie's real prices.

The fixture holds Frank's published all-in electricity prices (hourly before October 2025, then
quarter-hourly). A simulation drives :class:`Controller` every 15 minutes with a stand-in evcc
that shows a week of those prices as history and the day-ahead forecast as published at 13:00,
a car that drives on most days, and an owner who plugs in whenever the car is home, only when
reminded, or never.
"""

from __future__ import annotations

import csv
import lzma
import random
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

from evcc_smart_limit import memory as store
from evcc_smart_limit.controller import MEMORY_FILE, Controller
from evcc_smart_limit.decide import Memory, Parameters
from evcc_smart_limit.evcc import Evcc
from evcc_smart_limit.reminders import ReminderParameters, in_quiet

from .conftest import FakeEvcc, evcc_loadpoint

FIXTURE = Path(__file__).with_name("fixtures") / "frank-electricity-prices.csv.xz"
ZONE = ZoneInfo("Europe/Amsterdam")
QUARTER = timedelta(minutes=15)
CAPACITY_KWH = 99.8
TARGET = 80.0
#: Charge added per quarter hour at 11 kW and 90% efficiency, in percent of the battery.
STEP = 11.04 * 0.9 * 0.25 / CAPACITY_KWH * 100

#: The production settings the simulations use.
REMINDERS = ReminderParameters(
    quiet_start=time(0), quiet_end=time(9), max_per_day=2, auto_mute_after=2, zone=ZONE
)
PARAMS = Parameters(factor=2, urgency_start=50, urgency_floor=20)


class Owner(StrEnum):
    """When the simulated owner plugs the car in."""

    ALWAYS = "always"  # whenever the car is home
    REMINDED = "reminded"  # only when a reminder says so
    NEVER = "never"


@cache
def prices() -> tuple[tuple[datetime, ...], tuple[float, ...]]:
    """Quarter-hour start times (UTC) and prices; an hourly price covers its four quarters."""
    times: list[datetime] = []
    values: list[float] = []
    with lzma.open(FIXTURE, "rt") as f:
        for row in csv.DictReader(f):
            start = datetime.fromisoformat(row["start_utc"])
            for i in range(int(row["minutes"]) // 15):
                times.append(start + i * QUARTER)
                values.append(float(row["price_eur_kwh"]))
    return tuple(times), tuple(values)


@dataclass
class Result:
    """What a simulation saw."""

    #: (local time, message) of every reminder sent.
    reminders: list[tuple[datetime, str]] = field(default_factory=list)
    #: Reminders sent in quiet hours, while connected, over the day's cap, or while the last one
    #: was still waiting for a plug-in.
    violations: list[str] = field(default_factory=list)
    plug_ins: int = 0
    #: How often the limit in evcc was changed, and over how many days.
    limit_writes: int = 0
    days: float = 0.0
    #: The car's charge level at every quarter hour of the run.
    levels: list[float] = field(default_factory=list)
    lowest_soc: float = 100.0
    charged_kwh: float = 0.0
    paid: float = 0.0
    #: The average price over every quarter of the run, for comparison with what was paid.
    average_price: float = 0.0

    @property
    def price_paid(self) -> float:
        return self.paid / self.charged_kwh if self.charged_kwh else 0.0

    def share_below(self, level: float) -> float:
        """The share of the run the car spent below ``level``."""
        return sum(x < level for x in self.levels) / len(self.levels) if self.levels else 0.0


def _between(a: datetime, b: datetime) -> tuple[tuple[datetime, ...], tuple[float, ...]]:
    times, values = prices()
    i, j = bisect_left(times, a), bisect_left(times, b)
    return times[i:j], values[i:j]


def _plug_in_time(body: str, now: datetime) -> datetime:
    """When a following owner plugs in: just before the block, or soon if it runs."""
    if "have started" in body:
        return now + timedelta(minutes=30)
    clock = body.split(" from ")[1][:5]
    local = now.astimezone(ZONE)
    day = local.date()
    if "tomorrow" in body or ("tonight" in body and int(clock[:2]) < 6):
        day += timedelta(days=1)
    start = datetime.combine(day, time(int(clock[:2]), int(clock[3:])), ZONE)
    return max(now, start.astimezone(UTC) - QUARTER)


async def simulate(
    start: datetime,
    end: datetime,
    data_dir: Path,
    *,
    owner: Owner = Owner.REMINDED,
    seed: int = 1,
    reminders: ReminderParameters = REMINDERS,
) -> Result:
    """Run the controller from ``start`` to ``end`` (UTC) and report what happened."""
    rnd = random.Random(seed)
    store.save(data_dir / MEMORY_FILE, Memory(last_connected_mode="smart"), 1)
    fake = FakeEvcc(
        loadpoints=[evcc_loadpoint(connected=False, vehicleSoc=60, effectiveLimitSoc=TARGET)],
        vehicles={"db:1": {"title": "Car", "capacity": CAPACITY_KWH}},
    )
    result = Result()
    clock = [start]
    sent: list[str] = []

    async def notify(title: str, body: str) -> bool:
        sent.append(body)
        return True

    soc, connected, plug_at, driving = 60.0, False, None, False
    #: When the last reminder stops waiting for a plug-in: its block's start, or the lead time.
    waiting_until: datetime | None = None
    total, quarters = 0.0, 0
    async with fake.client() as client:
        controller = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            PARAMS,
            data_dir,
            clock=lambda: clock[0],
            reminders=reminders,
            notify=notify,
        )
        now = start
        while now < end:
            local = now.astimezone(ZONE)
            past_t, past_p = _between(now - timedelta(days=7, minutes=15), now)
            fake.history = [
                {"start": t.isoformat(), "grid": p, "feedIn": None}
                for t, p in zip(past_t, past_p, strict=True)
            ]
            midnight = datetime.combine(local.date() + timedelta(days=1), time(0), ZONE)
            horizon = midnight + timedelta(days=1) if local.time() >= time(13) else midnight
            ahead_t, ahead_p = _between(now, horizon.astimezone(UTC))
            fake.rates = [
                {"start": t.isoformat(), "end": (t + QUARTER).isoformat(), "value": p}
                for t, p in zip(ahead_t, ahead_p, strict=True)
            ]
            price = ahead_p[0]
            total, quarters = total + price, quarters + 1

            if local.time() == time(0):
                driving = rnd.random() < (0.75 if local.weekday() < 5 else 0.4)
            away = driving and time(8) <= local.time() < time(18)
            if local.time() == time(18) and driving and soc >= 15:
                soc = max(5.0, soc - rnd.uniform(10, 60) * 0.22 / CAPACITY_KWH * 100)
            if connected and away:
                connected = False
            wants_plug = owner is Owner.ALWAYS or (plug_at is not None and now >= plug_at)
            if not connected and not away and wants_plug:
                connected, plug_at = True, None
                result.plug_ins += 1
            if connected:
                waiting_until = None
            fake.loadpoints[0].update(connected=connected, mode="smart", vehicleSoc=round(soc, 1))

            before = len(sent)
            await controller.tick()
            limit = fake.loadpoints[0].get("smartCostLimit")
            if connected and soc < TARGET and limit is not None and price <= limit:
                added = min(STEP, TARGET - soc)
                soc += added
                kwh = added / 100 * CAPACITY_KWH / 0.9
                result.charged_kwh += kwh
                result.paid += kwh * price
            result.lowest_soc = min(result.lowest_soc, soc)
            result.levels.append(soc)

            for body in sent[before:]:
                result.reminders.append((local, body))
                if in_quiet(local.time(), reminders.quiet_start, reminders.quiet_end):
                    result.violations.append(f"{local:%Y-%m-%d %H:%M} sent in quiet hours")
                if connected:
                    result.violations.append(f"{local:%Y-%m-%d %H:%M} sent while connected")
                today = [r for r in result.reminders if r[0].date() == local.date()]
                if len(today) > reminders.max_per_day:
                    result.violations.append(f"{local:%Y-%m-%d} over the day's cap")
                if waiting_until is not None and now < waiting_until:
                    result.violations.append(f"{local:%Y-%m-%d %H:%M} sent while one was waiting")
                if "have started" in body:
                    waiting_until = now + reminders.lead
                else:
                    waiting_until = _plug_in_time(body, now) + QUARTER
                if owner is Owner.REMINDED:
                    plug_at = _plug_in_time(body, now)
            now += QUARTER
            clock[0] = now
    result.average_price = total / quarters if quarters else 0.0
    result.limit_writes = len(fake.posts)
    result.days = (end - start).total_seconds() / 86400
    return result
