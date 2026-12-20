"""The controller's cycle against a stand-in evcc."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx2
import pytest

from evcc_smart_limit import memory as store
from evcc_smart_limit.controller import MEMORY_FILE, STATUS_FILE, Controller, describe
from evcc_smart_limit.decide import Action, Decision, Memory, Parameters
from evcc_smart_limit.evcc import Evcc

from .conftest import NOW, FakeEvcc, history_rows, rate_rows, slots


def controller(  # noqa: ANN201
    fake: FakeEvcc,
    client,  # noqa: ANN001
    tmp_path: Path,
    beats: list,
    record_status: bool = False,
    **params,  # noqa: ANN003
):
    return Controller(
        Evcc(client, "http://evcc.test"),
        1,
        Parameters(**params),
        tmp_path,
        on_success=lambda: beats.append(1),
        record_status=record_status,
        clock=lambda: NOW,
    )


async def test_writes_the_limit_and_remembers_it(fake: FakeEvcc, tmp_path: Path) -> None:
    fake.history = history_rows(NOW - timedelta(days=1), [0.10] * 8 + [0.30] * 88)
    beats: list = []
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, beats, record_status=True).tick()
    assert decision is not None and decision.action is Action.WRITE
    assert fake.posts == ["/api/loadpoints/1/smartcostlimit/0.30000"]
    assert store.load(tmp_path / MEMORY_FILE, 1).last_written == 0.3
    assert json.loads((tmp_path / STATUS_FILE).read_text())["action"] == "write"
    assert beats == [1]


async def test_the_next_cycle_keeps_what_it_wrote(fake: FakeEvcc, tmp_path: Path) -> None:
    beats: list = []
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.tick()
        second = await ctl.tick()
    assert second is not None and second.action is Action.KEEP
    assert len(fake.posts) == 1


async def test_a_dry_run_writes_nothing_to_evcc(fake: FakeEvcc, tmp_path: Path, caplog) -> None:  # noqa: ANN001
    caplog.set_level("INFO")
    beats: list = []
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, beats, dry_run=True).tick()
    assert decision is not None and decision.action is Action.WRITE
    assert fake.posts == []
    assert store.load(tmp_path / MEMORY_FILE, 1).last_written is None
    assert "dry run, write: new limit" in caplog.text


async def test_evcc_failing_leaves_everything_as_it_was(
    fake: FakeEvcc,
    tmp_path: Path,
    caplog,  # noqa: ANN001
) -> None:
    fake.fail = {"/api/tariff": 500}
    beats: list = []
    async with fake.client() as client:
        assert await controller(fake, client, tmp_path, beats).tick() is None
    assert beats == [] and fake.posts == []
    assert not (tmp_path / STATUS_FILE).exists()
    assert "evcc: GET /api/tariff/grid: HTTP 500" in caplog.text


async def test_a_failed_write_stays_pending(fake: FakeEvcc, tmp_path: Path) -> None:
    fake.fail = {"/api/loadpoints": 500}
    beats: list = []
    async with fake.client() as client:
        assert await controller(fake, client, tmp_path, beats).tick() is None
    memory = store.load(tmp_path / MEMORY_FILE, 1)
    assert (memory.last_written, memory.pending) == (None, 0.3)
    assert beats == []


async def test_a_write_whose_answer_was_lost_is_not_a_manual_change(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    # evcc applies the limit but the answer never arrives.
    def applied_then_lost(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            fake.handler(request)
            raise httpx2.ReadTimeout("lost", request=request)
        return fake.handler(request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(applied_then_lost)) as client:
        ctl = controller(fake, client, tmp_path, [])
        assert await ctl.tick() is None
        second = await ctl.tick()
    assert second is not None and second.action is Action.KEEP
    memory = store.load(tmp_path / MEMORY_FILE, 1)
    assert (memory.last_written, memory.pending, memory.paused) == (0.3, None, False)


async def test_the_optimizer_owning_the_limit_is_a_skip(fake: FakeEvcc, tmp_path: Path) -> None:
    fake.fail = {"/api/loadpoints": 409}
    beats: list = []
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, beats).tick()
    assert decision is not None and decision.action is Action.SKIP
    assert decision.reason == "evcc's optimizer controls this charging point"
    assert store.load(tmp_path / MEMORY_FILE, 1).pending is None
    assert beats == [1]


async def test_a_planner_tariff_other_than_the_grid_price_is_a_skip(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    fake.planner = rate_rows(NOW, [500.0] * 96)  # e.g. CO2 in g/kWh
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, []).decide()
    assert decision.action is Action.SKIP
    assert "planner tariff" in decision.reason
    assert fake.posts == []


async def test_no_planner_tariff_is_a_skip(fake: FakeEvcc, tmp_path: Path) -> None:
    fake.fail = {"/api/tariff/planner": 404}
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, []).decide()
    assert decision.action is Action.SKIP and "planner tariff" in decision.reason


async def test_the_planner_tariff_failing_otherwise_is_an_error(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    fake.fail = {"/api/tariff/planner": 500}
    async with fake.client() as client:
        assert await controller(fake, client, tmp_path, []).tick() is None


async def test_only_the_service_records_its_status(fake: FakeEvcc, tmp_path: Path) -> None:
    async with fake.client() as client:
        await controller(fake, client, tmp_path, []).tick()
    assert not (tmp_path / STATUS_FILE).exists()


async def test_decide_reads_the_memory_file(fake: FakeEvcc, tmp_path: Path) -> None:
    store.save(tmp_path / MEMORY_FILE, Memory(last_written=0.25), 1)
    fake.loadpoints[0]["smartCostLimit"] = 0.4
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, []).decide()
    assert decision.action is Action.SKIP and decision.memory.paused


async def test_history_is_fetched_from_a_slot_before_the_window(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    async with fake.client() as client:
        await controller(fake, client, tmp_path, [], window_days=2).decide()
    since = [r for r in fake.requests if r.url.path == "/api/history/tariffs"][0].url.params["from"]
    assert since == (NOW - timedelta(days=2, minutes=15)).isoformat()


def test_describe_a_write() -> None:
    slot = slots(NOW, [0.2])[0]
    text = describe(
        Decision(
            Action.WRITE,
            "new limit",
            Memory(),
            limit=0.2,
            soc=60,
            energy_kwh=40,
            hours=4.03,
            window_hours=190,
            next_slot=slot,
        )
    )
    assert text == (
        "write: new limit | limit 0.2 | charge level 60% (40.0 kWh to go) | cheapest 4.0 h of "
        "190 h | next slot at or below it 2026-11-15T12:00+00:00 (0.2)"
    )


def test_describe_without_a_coming_slot_and_a_skip() -> None:
    write = describe(Decision(Action.WRITE, "new limit", Memory(), limit=0.2))
    assert write.endswith("no forecast slot at or below it")
    assert describe(Decision(Action.SKIP, "vehicle not connected", Memory())) == (
        "skip: vehicle not connected"
    )


@pytest.mark.parametrize("hours", [24])
async def test_forecast_hours_reach_the_window(fake: FakeEvcc, tmp_path: Path, hours: int) -> None:
    fake.rates = rate_rows(NOW, [0.30] * (hours * 4))
    async with fake.client() as client:
        decision = await controller(fake, client, tmp_path, [], window_days=1).decide()
    assert decision.window_hours == 24 + hours


def test_describe_shows_urgency_when_there_is_some() -> None:
    text = describe(
        Decision(
            Action.WRITE,
            "new limit",
            Memory(),
            limit=0.3,
            hours=63.4,
            urgency=0.6667,
            window_hours=190,
        )
    )
    assert "cheapest 63.4 h of 190 h, urgency 67%" in text


async def test_look_decides_first_then_only_when_due(fake: FakeEvcc, tmp_path: Path) -> None:
    clock = [NOW]
    beats: list = []
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"),
            1,
            Parameters(),
            tmp_path,
            on_success=lambda: beats.append(1),
            record_status=True,
            clock=lambda: clock[0],
        )
        await ctl.look()
        assert fake.posts == ["/api/loadpoints/1/smartcostlimit/0.30000"]
        history_reads = sum(r.url.path == "/api/history/tariffs" for r in fake.requests)
        clock[0] = NOW + timedelta(minutes=1)
        await ctl.look()
        assert sum(r.url.path == "/api/history/tariffs" for r in fake.requests) == history_reads
        assert json.loads((tmp_path / STATUS_FILE).read_text())["action"] == "look"
        clock[0] = NOW + timedelta(minutes=15)
        await ctl.look()
        assert sum(r.url.path == "/api/history/tariffs" for r in fake.requests) > history_reads
    assert beats == [1, 1, 1]


async def test_look_decides_at_once_after_a_plug_in(fake: FakeEvcc, tmp_path: Path) -> None:
    clock = [NOW]
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"), 1, Parameters(), tmp_path, clock=lambda: clock[0]
        )
        fake.loadpoints[0]["connected"] = False
        await ctl.look()
        fake.loadpoints[0]["connected"] = True
        clock[0] = NOW + timedelta(minutes=1)
        await ctl.look()
    assert fake.posts == ["/api/loadpoints/1/smartcostlimit/0.30000"]


async def test_look_catches_a_quick_unplug_and_replug(fake: FakeEvcc, tmp_path: Path) -> None:
    clock = [NOW]
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"), 1, Parameters(), tmp_path, clock=lambda: clock[0]
        )
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5  # changed by hand
        clock[0] = NOW + timedelta(minutes=1)
        await ctl.look()
        assert store.load(tmp_path / MEMORY_FILE, 1).paused
        fake.loadpoints[0]["connected"] = False
        clock[0] = NOW + timedelta(minutes=2)
        await ctl.look()
        fake.loadpoints[0]["connected"] = True
        clock[0] = NOW + timedelta(minutes=3)
        await ctl.look()
    assert fake.posts[-1] == "/api/loadpoints/1/smartcostlimit/0.30000"
    assert not store.load(tmp_path / MEMORY_FILE, 1).paused


async def test_look_hands_back_when_the_limit_is_removed(fake: FakeEvcc, tmp_path: Path) -> None:
    clock = [NOW]
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"), 1, Parameters(), tmp_path, clock=lambda: clock[0]
        )
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5
        clock[0] = NOW + timedelta(minutes=1)
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = None  # "Remove limit" in evcc
        clock[0] = NOW + timedelta(minutes=2)
        await ctl.look()
    assert len(fake.posts) == 2 and fake.loadpoints[0]["smartCostLimit"] == 0.3


async def test_look_survives_evcc_failing(fake: FakeEvcc, tmp_path: Path, caplog) -> None:  # noqa: ANN001
    fake.fail = {"/api/state": 503}
    beats: list = []
    async with fake.client() as client:
        await controller(fake, client, tmp_path, beats).look()
    assert beats == [] and "evcc: GET /api/state: HTTP 503" in caplog.text


async def test_a_failed_decision_is_retried_at_the_next_look(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    clock = [NOW]
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"), 1, Parameters(), tmp_path, clock=lambda: clock[0]
        )
        fake.fail = {"/api/tariff/grid": 500}
        await ctl.look()
        fake.fail = {}
        clock[0] = NOW + timedelta(minutes=1)
        await ctl.look()
    assert fake.posts == ["/api/loadpoints/1/smartcostlimit/0.30000"]


async def test_look_logs_what_changed_since_the_last_look(
    fake: FakeEvcc,
    tmp_path: Path,
    caplog,  # noqa: ANN001
) -> None:
    caplog.set_level("INFO", logger="evcc_smart_limit.controller")
    clock = [NOW]
    async with fake.client() as client:
        ctl = Controller(
            Evcc(client, "http://evcc.test"), 1, Parameters(), tmp_path, clock=lambda: clock[0]
        )
        await ctl.look()
        assert "plugged in" not in caplog.text  # the first look has nothing to compare with
        fake.loadpoints[0]["connected"] = False
        clock[0] = NOW + timedelta(minutes=1)
        await ctl.look()
        fake.loadpoints[0]["connected"] = True
        fake.loadpoints[0]["mode"] = "now"
        fake.loadpoints[0]["charging"] = True
        clock[0] = NOW + timedelta(minutes=2)
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5
        clock[0] = NOW + timedelta(minutes=3)
        await ctl.look()
    text = caplog.text
    assert "vehicle unplugged" in text
    assert "vehicle plugged in" in text
    assert "mode changed: smart -> now" in text
    assert "charging started" in text
    assert "limit changed in evcc" in text


def test_describe_an_urgent_charge_aimed_at_a_target() -> None:
    decision = Decision(
        Action.WRITE,
        "new limit",
        Memory(),
        limit=0.2,
        soc=5.0,
        energy_kwh=95.0,
        hours=4.0,
        urgency=1.0,
        window_hours=12.0,
        target_soc=44.5,
        target_by=NOW + timedelta(hours=12),
    )
    by = (NOW + timedelta(hours=12)).astimezone().isoformat(timespec="minutes")
    assert f"cheapest 4.0 h before {by} to reach 44.5%, urgency 100%" in describe(decision)


async def test_look_decides_at_once_after_an_unplug(fake: FakeEvcc, tmp_path: Path) -> None:
    beats: list = []
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()
        # A limit set by hand during the charge, then the unplug a minute later.
        fake.loadpoints[0]["smartCostLimit"] = 0.5
        await ctl.look()
        fake.loadpoints[0].update(connected=False, vehicleName="db:1", smartCostLimit=0.5)
        posts = len(fake.posts)
        await ctl.look()
    assert len(fake.posts) == posts + 1
    assert fake.loadpoints[0]["smartCostLimit"] == 0.3


async def test_look_hands_back_when_a_limit_is_removed_while_unplugged(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    fake.loadpoints[0].update(connected=False, vehicleName="db:1")
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5
        await ctl.look()  # changed by hand while unplugged: paused
        fake.loadpoints[0]["smartCostLimit"] = None
        posts = len(fake.posts)
        await ctl.look()
    assert len(fake.posts) == posts + 1
    assert fake.loadpoints[0]["smartCostLimit"] == 0.3


async def test_a_quiet_look_without_a_status_file_only_saves_and_beats(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()
        posts = len(fake.posts)
        await ctl.look()
    assert len(fake.posts) == posts
    assert beats == [1, 1]
    assert not (tmp_path / STATUS_FILE).exists()


async def test_look_decides_when_evcc_knows_the_charge_level_again(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    fake.loadpoints[0].update(connected=False, vehicleName="db:1", vehicleSoc=0)
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()  # unplugged, charge level unknown: nothing to decide
        assert fake.posts == []
        fake.loadpoints[0]["vehicleSoc"] = 45
        await ctl.look()
    assert len(fake.posts) == 1


async def test_a_pause_while_unplugged_does_not_decide_every_minute(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    fake.loadpoints[0].update(connected=False, vehicleName="db:1")
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5
        await ctl.look()  # paused
        history = sum(r.url.path == "/api/history/tariffs" for r in fake.requests)
        for _ in range(5):
            await ctl.look()
    assert sum(r.url.path == "/api/history/tariffs" for r in fake.requests) == history


async def test_a_known_charge_level_does_not_decide_every_minute(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    fake.loadpoints[0].update(connected=False, vehicleName="db:1")
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()
        history = sum(r.url.path == "/api/history/tariffs" for r in fake.requests)
        for _ in range(5):
            await ctl.look()
    assert sum(r.url.path == "/api/history/tariffs" for r in fake.requests) == history


async def test_a_failed_write_at_the_unplug_is_retried_at_the_next_look(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats)
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5  # set by hand during the charge
        await ctl.look()
        fake.loadpoints[0].update(connected=False, vehicleName="db:1")
        fake.fail["/api/loadpoints"] = 500
        await ctl.look()  # the unplug: the write fails
        del fake.fail["/api/loadpoints"]
        await ctl.look()
    assert fake.loadpoints[0]["smartCostLimit"] == 0.3


async def test_a_dry_run_does_not_decide_every_minute_on_a_limit_set_by_hand(
    fake: FakeEvcc, tmp_path: Path
) -> None:
    beats: list = []
    fake.loadpoints[0].update(connected=False, vehicleName="db:1")
    async with fake.client() as client:
        ctl = controller(fake, client, tmp_path, beats, dry_run=True)
        await ctl.look()
        fake.loadpoints[0]["smartCostLimit"] = 0.5
        history = sum(r.url.path == "/api/history/tariffs" for r in fake.requests)
        for _ in range(5):
            await ctl.look()
    assert sum(r.url.path == "/api/history/tariffs" for r in fake.requests) == history
    assert fake.posts == []
