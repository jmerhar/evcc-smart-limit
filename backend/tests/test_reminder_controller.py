"""Plug-in reminders through the controller, against a stand-in evcc and a fake notifier."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from evcc_smart_limit import controller as controller_module
from evcc_smart_limit import memory as store
from evcc_smart_limit.controller import MEMORY_FILE, Controller
from evcc_smart_limit.decide import Memory, Parameters
from evcc_smart_limit.evcc import Evcc
from evcc_smart_limit.reminders import ReminderParameters

from .conftest import NOW, QUARTER, FakeEvcc, evcc_loadpoint, history_rows, rate_rows

ZONE = ZoneInfo("Europe/Amsterdam")
#: 02:00 local on the night after NOW; its reminder is due at 18:00 local the evening before.
NIGHT = datetime(2026, 11, 16, 1, 0, tzinfo=UTC)
DUE = datetime(2026, 11, 15, 17, 0, tzinfo=UTC)


class Notifier:
    """Records what the controller asks to send, and answers with ``accept``."""

    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.bodies: list[str] = []

    async def __call__(self, title: str, body: str) -> bool:
        self.bodies.append(body)
        return self.accept


def night_fake(**loadpoint: object) -> FakeEvcc:
    """An unplugged car at 80% with a cheap block from 02:00 to 06:00 local in the forecast."""
    prices = [0.30] * 144
    for i in range(52, 68):
        prices[i] = 0.10
    # As with a default vehicle: evcc keeps it assigned, in its own Smart mode, while unplugged.
    values: dict[str, object] = {"connected": False, "mode": "smart", "vehicleSoc": 80}
    values.update(loadpoint)
    return FakeEvcc(
        loadpoints=[evcc_loadpoint(**values)],
        vehicles={"db:1": {"title": "Car", "capacity": 100}},
        history=history_rows(NOW - timedelta(days=1), [0.30] * 96),
        rates=rate_rows(NOW, prices),
    )


def controller(  # noqa: ANN201
    fake: FakeEvcc,
    client,  # noqa: ANN001
    tmp_path: Path,
    clock: list[datetime],
    notifier: Notifier | None,
):
    reminders = ReminderParameters(zone=ZONE) if notifier else None
    return Controller(
        Evcc(client, "http://evcc.test"),
        1,
        Parameters(),
        tmp_path,
        clock=lambda: clock[0],
        reminders=reminders,
        notify=notifier,
    )


def remember_smart(tmp_path: Path, **fields: object) -> None:
    """The memory a car last plugged in Smart mode leaves behind."""
    memory = Memory(last_connected_mode="smart", **fields)  # type: ignore[arg-type]
    store.save(tmp_path / MEMORY_FILE, memory, 1)


async def test_a_due_window_is_announced_once(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [NOW]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        assert notifier.bodies == []

        clock[0] = DUE
        await ctl.tick()
        clock[0] = DUE + timedelta(minutes=15)
        await ctl.tick()

    assert len(notifier.bodies) == 1
    assert notifier.bodies[0].startswith("Cheap charging hours tonight from 02:00.")
    saved = store.load(tmp_path / MEMORY_FILE, 1)
    assert saved.reminded_blocks == ((NIGHT, NIGHT + timedelta(hours=4)),)
    assert saved.reminders_sent == 1


async def test_a_failed_send_is_tried_again_at_the_next_cycle(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(accept=False), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        assert store.load(tmp_path / MEMORY_FILE, 1).reminded_blocks == ()

        clock[0] = DUE + timedelta(minutes=15)
        await ctl.tick()
    assert len(notifier.bodies) == 2


@pytest.mark.parametrize(
    "change",
    ["window started", "car plugged in", "charged", "block gone"],
)
async def test_a_failed_send_is_not_retried_once_the_window_is_no_longer_relevant(
    tmp_path: Path, change: str
) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(accept=False), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        assert len(notifier.bodies) == 1

        clock[0] = DUE + timedelta(minutes=15)
        if change == "window started":
            clock[0] = NIGHT + timedelta(minutes=15)
        elif change == "car plugged in":
            fake.loadpoints[0].update(connected=True, mode="smart")
        elif change == "charged":
            fake.loadpoints[0]["vehicleSoc"] = 99
        else:
            # Every future price above the history, so no block is left to charge in.
            fake.rates = rate_rows(NOW, [0.50] * 144)
        await ctl.tick()
    assert len(notifier.bodies) == 1


async def test_a_dry_run_says_so_in_the_reminder(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            Parameters(dry_run=True),
            tmp_path,
            clock=lambda: clock[0],
            reminders=ReminderParameters(zone=ZONE),
            notify=notifier,
        )
        await ctl.tick()
    assert len(notifier.bodies) == 1
    assert notifier.bodies[0].endswith(
        "Dry run: this tool does not set evcc's limit, so the car will not charge in this block "
        "because of it."
    )
    assert store.load(tmp_path / MEMORY_FILE, 1).reminded_blocks == (
        (NIGHT, NIGHT + timedelta(hours=4)),
    )


async def test_a_window_passed_over_for_the_day_limit_is_remembered(tmp_path: Path) -> None:
    remember_smart(tmp_path, reminders_day="2026-11-15", reminders_sent=2)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        await controller(fake, client, tmp_path, clock, notifier).tick()

    assert notifier.bodies == []
    saved = store.load(tmp_path / MEMORY_FILE, 1)
    assert saved.reminded_blocks == ((NIGHT, NIGHT + timedelta(hours=4)),)
    assert saved.reminders_sent == 2


async def test_a_plugged_in_car_is_not_reminded(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake(connected=True, mode="smart")
    async with fake.client() as client:
        await controller(fake, client, tmp_path, clock, notifier).tick()
    assert notifier.bodies == []


async def test_no_reminders_without_a_notifier(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    clock = [DUE]
    fake = night_fake()
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, clock, None).tick()
    assert decision is not None
    assert store.load(tmp_path / MEMORY_FILE, 1).reminded_blocks == ()


async def test_a_planner_tariff_other_than_the_grid_gets_no_reminder(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    fake.planner = rate_rows(NOW, [0.50] * 144)
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, clock, notifier).tick()
    assert decision is not None and "planner tariff" in decision.reason
    assert notifier.bodies == []


async def test_a_notifier_that_raises_does_not_stop_the_cycle(tmp_path: Path) -> None:
    remember_smart(tmp_path)

    async def broken(title: str, body: str) -> bool:
        raise RuntimeError("the service fell over")

    clock = [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            Parameters(),
            tmp_path,
            clock=lambda: clock[0],
            reminders=ReminderParameters(zone=ZONE),
            notify=broken,
        )
        result = await ctl.tick()
    assert result is not None
    assert store.load(tmp_path / MEMORY_FILE, 1).reminded_blocks == ()


async def test_a_missed_reminder_is_recorded_and_a_long_silence_mutes_the_next(
    tmp_path: Path,
) -> None:
    """A reminder the car is not plugged in for lapses at its block's start; reminders that have
    gone unanswered for three days stop."""
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        assert len(notifier.bodies) == 1

        clock[0] = NIGHT + timedelta(minutes=15)
        await ctl.tick()
        assert store.load(tmp_path / MEMORY_FILE, 1).missed_since == NIGHT

    # A memory whose first miss is three days old, at a time when a block is due: the mute holds
    # it back.
    muted_dir = tmp_path / "muted"
    muted_dir.mkdir()
    remember_smart(muted_dir, missed_since=DUE - timedelta(days=3))
    notifier.bodies.clear()
    fake = night_fake()
    async with fake.client() as client:
        clock[0] = DUE
        await controller(fake, client, muted_dir, clock, notifier).tick()
    assert notifier.bodies == []


async def test_the_auto_mute_is_logged_when_it_starts_and_when_it_lifts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    first_miss = NIGHT - timedelta(days=3)
    notifier, clock = Notifier(), [NIGHT - QUARTER]
    remember_smart(tmp_path, missed_since=first_miss)
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        # The first check after a start only learns the state; it is not a change to report.
        assert "reminders muted" not in caplog.text
        assert "reminders resumed" not in caplog.text
        clock[0] = NIGHT
        await ctl.tick()
        assert "reminders muted: none answered for 3 days" in caplog.text

        caplog.clear()
        fake.loadpoints[0].update(connected=True, mode="smart")
        clock[0] = NIGHT + QUARTER
        await ctl.tick()
    assert "reminders resumed: the car was plugged in" in caplog.text


async def test_a_missed_reminder_is_recorded_when_the_planner_tariff_stops_the_decision(
    tmp_path: Path,
) -> None:
    notifier, clock = Notifier(), [NIGHT + timedelta(hours=1)]
    remember_smart(tmp_path, pending_reminders=(NIGHT,))
    fake = night_fake()
    fake.planner = rate_rows(NOW, [0.50] * 144)
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, clock, notifier).tick()
    assert decision is not None and "planner tariff" in decision.reason
    saved = store.load(tmp_path / MEMORY_FILE, 1)
    assert (saved.pending_reminders, saved.missed_since) == ((), NIGHT)


async def test_the_reminder_plan_is_logged_once_when_it_changes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [NOW]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        clock[0] = NOW + timedelta(minutes=15)
        await ctl.tick()
    assert caplog.text.count("reminder plan: wait") == 1


async def test_a_block_in_progress_is_logged_once_although_its_start_moves(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The window's oldest prices leave every check, moving the block's start; one log line."""
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path)
    notifier, clock = Notifier(accept=False), [DUE]
    fake = night_fake(vehicleSoc=2)
    fake.rates = rate_rows(NOW, [0.45] * 144)
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            Parameters(urgency_start=50, urgency_floor=20),
            tmp_path,
            clock=lambda: clock[0],
            reminders=ReminderParameters(zone=ZONE),
            notify=notifier,
        )
        for step in range(4):
            clock[0] = DUE + step * timedelta(minutes=15)
            await ctl.tick()
    assert len(notifier.bodies) == 4
    assert caplog.text.count("reminder plan: send") == 1


async def test_a_block_whose_start_creeps_earlier_is_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Cheap from 19:00 to 21:00 local and slightly dearer from 18:00: as the charge level drops,
    # the block starts an hour earlier and its reminder is due an hour earlier, on the same day.
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path)
    prices = [0.30] * 144
    prices[20:24] = [0.15] * 4
    prices[24:32] = [0.10] * 8
    fake = night_fake(vehicleSoc=90)
    fake.rates = rate_rows(NOW, prices)
    notifier, clock = Notifier(), [NOW]
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        fake.loadpoints[0]["vehicleSoc"] = 75
        clock[0] = NOW + timedelta(minutes=15)
        await ctl.tick()
    assert "reminder due at 2026-11-15T16:00+01:00" in caplog.text
    assert caplog.text.count("reminder plan: wait") == 1
    assert notifier.bodies == []


def noisy_night_fake() -> FakeEvcc:
    """The night block with one dearer quarter in the middle, as a noisy tariff gives it."""
    fake = night_fake()
    prices = [0.30] * 144
    for i in range(52, 68):
        prices[i] = 0.10
    prices[59] = 0.12
    fake.rates = rate_rows(NOW, prices)
    return fake


async def test_a_noisy_night_gets_one_reminder_and_one_miss(tmp_path: Path) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]
    fake = noisy_night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        for step in range(48):  # 18:00 to 06:00 local, every quarter
            clock[0] = DUE + step * QUARTER
            await ctl.tick()
    assert len(notifier.bodies) == 1
    assert store.load(tmp_path / MEMORY_FILE, 1).missed_since == NIGHT


async def test_a_block_that_creeps_earlier_after_its_reminder_gets_no_second_one(
    tmp_path: Path,
) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        prices = [0.30] * 144
        for i in range(48, 68):  # cheap from 01:00 local now, an hour earlier
            prices[i] = 0.10
        fake.rates = rate_rows(NOW, prices)
        clock[0] = DUE + QUARTER
        await ctl.tick()
    assert len(notifier.bodies) == 1


async def test_a_memory_that_cannot_be_saved_stops_the_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [DUE]

    def fail(*args: object) -> None:
        raise OSError("read-only file system")

    fake = night_fake()
    async with fake.client() as client:
        # A dry run writes no limit, so the reminder is the first thing to save the memory.
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            Parameters(dry_run=True),
            tmp_path,
            clock=lambda: clock[0],
            reminders=ReminderParameters(zone=ZONE),
            notify=notifier,
        )
        monkeypatch.setattr(store, "save", fail)
        with pytest.raises(OSError):
            await ctl.tick()
    assert notifier.bodies == []
    assert "the memory file cannot be saved" in caplog.text


async def test_a_send_that_times_out_stays_recorded_and_is_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A timed-out send carries on in its thread and may arrive, so it must not be repeated."""
    remember_smart(tmp_path)
    monkeypatch.setattr(controller_module, "NOTIFY_TIMEOUT_SECONDS", 0.01)
    calls: list[str] = []

    async def hang(title: str, body: str) -> bool:
        calls.append(body)
        await asyncio.sleep(10)
        return True

    clock = [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            Parameters(),
            tmp_path,
            clock=lambda: clock[0],
            reminders=ReminderParameters(zone=ZONE),
            notify=hang,
        )
        await ctl.tick()
        clock[0] = DUE + QUARTER
        await ctl.tick()
    assert len(calls) == 1
    assert store.load(tmp_path / MEMORY_FILE, 1).pending_reminders == (NIGHT,)
    assert "may still arrive" in caplog.text


async def test_the_plan_is_logged_again_after_a_plug_in(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path)
    notifier, clock = Notifier(), [NOW]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        fake.loadpoints[0].update(connected=True, mode="smart")
        clock[0] = NOW + QUARTER
        await ctl.tick()
        fake.loadpoints[0].update(connected=False, mode="smart")
        clock[0] = NOW + 2 * QUARTER
        await ctl.tick()
    assert caplog.text.count("reminder plan: wait") == 2


async def test_a_dropped_block_is_logged_in_local_time(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path, reminders_day="2026-11-15", reminders_sent=2)
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        await controller(fake, client, tmp_path, clock, notifier).tick()
    assert "block from 2026-11-16T02:00+01:00 not announced" in caplog.text


async def test_a_car_plugged_in_for_a_reminder_charges_in_the_hours_it_named(
    tmp_path: Path,
) -> None:
    """Reminded at 18:00 of the night's cheap hours and plugged in at 01:45, while the reminder is
    still waiting: the car charges in those hours, not in cheaper ones the next midday, when it may
    have been driven off."""
    remember_smart(tmp_path)
    prices = [0.45] * 144
    for i in range(52, 60):  # 02:00 to 04:00 local
        prices[i] = 0.25
    for i in range(88, 96):  # 11:00 to 13:00 local the next day
        prices[i] = 0.10
    fake = night_fake(vehicleSoc=10)
    fake.rates = rate_rows(NOW, prices)
    notifier, clock = Notifier(), [DUE]
    params = Parameters(urgency_start=50, urgency_floor=20)
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            params,
            tmp_path,
            clock=lambda: clock[0],
            reminders=ReminderParameters(zone=ZONE),
            notify=notifier,
        )
        await ctl.tick()
        assert notifier.bodies and "tonight from 02:00" in notifier.bodies[0]
        fake.loadpoints[0].update(connected=True)
        clock[0] = NIGHT - QUARTER
        decision = await ctl.tick()
    assert decision is not None and decision.limit == 0.25


async def test_a_start_while_muted_logs_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path, missed_since=DUE - timedelta(days=4))
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        await controller(fake, client, tmp_path, clock, notifier).tick()
    assert "reminders muted: none answered for" not in caplog.text
    assert "reminders resumed" not in caplog.text
    assert notifier.bodies == []


async def test_a_mute_lifted_without_a_plug_in_does_not_claim_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    remember_smart(tmp_path, missed_since=DUE - timedelta(days=4))
    notifier, clock = Notifier(), [DUE]
    fake = night_fake()
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, clock, notifier)
        await ctl.tick()
        # The memory is lost while the car is away.
        (tmp_path / MEMORY_FILE).unlink()
        remember_smart(tmp_path)
        clock[0] = DUE + QUARTER
        await ctl.tick()
    assert "reminders resumed" in caplog.text
    assert "plugged in" not in caplog.text.split("reminders resumed", 1)[1].splitlines()[0]


async def test_a_plug_in_seen_by_a_look_lifts_the_mute_even_when_the_decision_fails(
    tmp_path: Path,
) -> None:
    remember_smart(tmp_path, missed_since=DUE - timedelta(days=4))
    notifier, clock = Notifier(), [DUE]
    fake = night_fake(connected=True, mode="smart")
    fake.fail["/api/tariff"] = 500
    async with fake.client() as client:
        await controller(fake, client, tmp_path, clock, notifier).look()
    saved = store.load(tmp_path / MEMORY_FILE, 1)
    assert (saved.last_connected, saved.missed_since) == (True, None)
