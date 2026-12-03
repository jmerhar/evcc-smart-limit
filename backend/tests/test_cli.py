"""The command line: run, once, settings errors."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import httpx2
import pytest
from pydantic import ValidationError

from evcc_smart_limit import cli
from evcc_smart_limit.controller import LOG_FILE
from evcc_smart_limit.prices import slot_start
from evcc_smart_limit.settings import Settings

from .conftest import FakeEvcc, history_rows, rate_rows


@pytest.fixture
def wired(fake: FakeEvcc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeEvcc:
    """Route the command's HTTP client to the fake evcc, with its data in a temporary directory.

    The commands read the real clock, so the fake's prices are moved to the current slot.
    """
    now = slot_start(datetime.now(UTC))
    fake.history = history_rows(now - timedelta(days=1), [0.30] * 96)
    fake.rates = rate_rows(now, [0.30] * 96)
    transport = httpx2.MockTransport(fake.handler)
    real = httpx2.AsyncClient
    monkeypatch.setattr(cli.httpx2, "AsyncClient", lambda: real(transport=transport))
    monkeypatch.setenv("EVCC_URL", "http://evcc.test")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return fake


def test_once_prints_the_decision_and_writes_nothing(wired: FakeEvcc, capsys) -> None:  # noqa: ANN001
    assert cli.main(["once"]) == 0
    assert capsys.readouterr().out.startswith("write: new limit | limit 0.3")
    assert wired.posts == []


def test_once_apply_writes(wired: FakeEvcc) -> None:
    assert cli.main(["once", "--apply"]) == 0
    assert wired.posts == ["/api/loadpoints/1/smartcostlimit/0.30000"]


def test_once_apply_reports_a_failure(wired: FakeEvcc) -> None:
    wired.fail = {"/api/state": 500}
    assert cli.main(["once", "--apply"]) == 1


def test_once_reports_evcc_failing(wired: FakeEvcc, capsys) -> None:  # noqa: ANN001
    wired.fail = {"/api/state": 500}
    assert cli.main(["once"]) == 1
    assert "evcc: GET /api/state: HTTP 500" in capsys.readouterr().err


def test_invalid_settings(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setenv("LOADPOINT", "0")
    assert cli.main(["once"]) == 2
    assert "invalid settings" in capsys.readouterr().err


def test_backtest_is_dispatched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = {}

    async def fake_main(settings: Settings, args) -> int:  # noqa: ANN001
        seen["soc"] = args.soc
        return 7

    monkeypatch.setattr(cli.backtest, "main", fake_main)
    argv = ["backtest", "--from", "2026-11-01", "--to", "2026-11-02", "--soc", str(tmp_path)]
    assert cli.main(argv) == 7
    assert seen["soc"] == tmp_path


@pytest.mark.parametrize("heartbeat", [False, True])
async def test_run_ticks_until_sigterm(
    wired: FakeEvcc, monkeypatch: pytest.MonkeyPatch, heartbeat: bool
) -> None:
    if heartbeat:
        monkeypatch.setenv("HEARTBEAT_URL", "http://kuma.test/push")
    task = asyncio.create_task(cli.run(Settings()))
    for _ in range(200):
        if wired.posts and (
            not heartbeat or any(r.url.host == "kuma.test" for r in wired.requests)
        ):
            break
        await asyncio.sleep(0.01)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 5)
    assert wired.posts == ["/api/loadpoints/1/smartcostlimit/0.30000"]
    assert any(r.url.host == "kuma.test" for r in wired.requests) is heartbeat


def test_main_run_calls_run(monkeypatch: pytest.MonkeyPatch) -> None:
    called = []

    async def fake_run(settings: Settings) -> None:
        called.append(settings.dry_run)

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setenv("DRY_RUN", "true")
    assert cli.main(["run"]) == 0
    assert called == [True]


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"URGENCY_START": "50"}, "set both URGENCY_START and URGENCY_FLOOR"),
        ({"URGENCY_FLOOR": "20"}, "set both URGENCY_START and URGENCY_FLOOR"),
        ({"URGENCY_START": "20", "URGENCY_FLOOR": "20"}, "URGENCY_FLOOR must be below"),
    ],
)
def test_urgency_settings_are_checked(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    env: dict,
    message: str,  # noqa: ANN001
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert cli.main(["once"]) == 2
    assert message in capsys.readouterr().err


def test_urgency_settings_reach_the_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("URGENCY_START", "50")
    monkeypatch.setenv("URGENCY_FLOOR", "20")
    params = Settings().parameters()
    assert (params.urgency_start, params.urgency_floor) == (50, 20)


def test_run_refuses_a_data_directory_it_cannot_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys,  # noqa: ANN001
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    monkeypatch.setenv("DATA_DIR", str(locked))
    ran = []
    monkeypatch.setattr(cli, "run", lambda settings: ran.append(1))
    try:
        assert cli.main(["run"]) == 2
    finally:
        locked.chmod(0o700)
    assert ran == []
    assert f"cannot write to {locked}" in capsys.readouterr().err


def test_run_removes_a_stale_status_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "status.json").write_text('{"at": "2026-11-15T12:00:00+00:00"}')
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    async def fake_run(settings: Settings) -> None:
        pass

    monkeypatch.setattr(cli, "run", fake_run)
    assert cli.main(["run"]) == 0
    assert not (tmp_path / "status.json").exists()
    assert not (tmp_path / ".write-test").exists()


async def test_run_looks_every_minute(wired: FakeEvcc, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    real = cli.TickLoop

    def spy(tick, interval, **kwargs):  # noqa: ANN001, ANN003, ANN202
        seen.update(tick=tick.__name__, interval=interval)
        return real(tick, interval, **kwargs)

    monkeypatch.setattr(cli, "TickLoop", spy)
    task = asyncio.create_task(cli.run(Settings()))
    for _ in range(200):
        if wired.posts:
            break
        await asyncio.sleep(0.01)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 5)
    assert seen == {"tick": "look", "interval": 60}


def test_run_keeps_its_log_in_the_data_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    async def fake_run(settings: Settings) -> None:
        logging.getLogger("evcc_smart_limit").info("a decision")

    monkeypatch.setattr(cli, "run", fake_run)
    assert cli.main(["run"]) == 0
    assert "a decision" in (tmp_path / LOG_FILE).read_text(encoding="utf-8")


def test_once_does_not_write_the_service_log(
    wired: FakeEvcc,
    tmp_path: Path,
    capsys,  # noqa: ANN001
) -> None:
    assert cli.main(["once"]) == 0
    assert not (tmp_path / LOG_FILE).exists()


def test_reminders_are_off_without_an_reminder_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REMINDERS_URL", raising=False)
    assert Settings().reminder_parameters() is None
    assert cli._reminder_kwargs(Settings()) == {}


def test_reminder_settings_reach_the_reminder_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    monkeypatch.setenv("REMINDERS_EVENING_TIME", "19:30")
    monkeypatch.setenv("REMINDERS_LEAD_HOURS", "2")
    monkeypatch.setenv("REMINDERS_QUIET_START", "23:00")
    monkeypatch.setenv("REMINDERS_QUIET_END", "06:30")
    monkeypatch.setenv("REMINDERS_MIN_CHARGE_PERCENT", "10")
    monkeypatch.setenv("REMINDERS_MAX_PER_DAY", "2")
    reminders = Settings().reminder_parameters()
    assert reminders is not None
    assert reminders.evening == time(19, 30)
    assert reminders.lead == timedelta(hours=2)
    assert (reminders.quiet_start, reminders.quiet_end) == (time(23), time(6, 30))
    assert (reminders.min_charge_percent, reminders.max_per_day) == (10, 2)
    assert str(reminders.zone) == "Europe/Amsterdam"


def test_the_reminder_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    reminders = Settings().reminder_parameters()
    assert reminders is not None
    assert reminders.min_charge_percent == 5
    assert reminders.evening == time(18)
    assert reminders.lead == timedelta(hours=3)
    assert (reminders.quiet_start, reminders.quiet_end) == (time(22), time(7))
    assert reminders.max_per_day == 2


def test_the_reminder_zone_defaults_to_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.delenv("TZ", raising=False)
    reminders = Settings().reminder_parameters()
    assert reminders is not None and str(reminders.zone) == "UTC"


def test_an_unknown_time_zone_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Nowhere/Land")
    with pytest.raises(ValidationError, match="unknown time zone"):
        Settings()


def test_the_reminder_url_may_come_from_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = tmp_path / "reminders_url"
    secret.write_text("ntfy://example.test/from-file\n", encoding="utf-8")
    monkeypatch.setenv("REMINDERS_URL_FILE", str(secret))
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    assert Settings().reminders_url == "ntfy://example.test/from-file"


async def test_reminders_go_to_the_reminder_url(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple] = []

    async def fake_send(self, urls: list[str], title: str, body: str) -> bool:  # noqa: ANN001
        sent.append((urls, title, body))
        return True

    monkeypatch.setattr("jigkit.notify.AppriseSender.send", fake_send)
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    kwargs = cli._reminder_kwargs(Settings())
    assert await kwargs["notify"]("title", "body") is True  # type: ignore[index]
    assert sent == [(["ntfy://example.test/topic"], "title", "body")]


def test_the_evening_reminder_time_must_be_outside_the_quiet_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    monkeypatch.setenv("REMINDERS_EVENING_TIME", "23:00")
    with pytest.raises(ValidationError, match="quiet hours"):
        Settings()


def test_the_reminder_threshold_must_be_above_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDERS_MIN_CHARGE_PERCENT", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_reminders_warn_when_tz_is_not_set(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.delenv("TZ", raising=False)
    cli._reminder_kwargs(Settings())
    assert "reminder times are in UTC" in caplog.text


def test_auto_mute_defaults_to_three_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    reminders = Settings().reminder_parameters()
    assert reminders is not None and reminders.auto_mute == timedelta(days=3)


def test_auto_mute_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    monkeypatch.setenv("REMINDERS_AUTO_MUTE_DAYS", "0")
    reminders = Settings().reminder_parameters()
    assert reminders is not None and reminders.auto_mute == timedelta(0)


@pytest.mark.parametrize("days", ["-1", "1e9", "inf"])
def test_auto_mute_days_out_of_range_are_refused(
    monkeypatch: pytest.MonkeyPatch, days: str
) -> None:
    monkeypatch.setenv("REMINDERS_AUTO_MUTE_DAYS", days)
    with pytest.raises(ValidationError):
        Settings()


def test_the_evening_time_check_applies_only_when_reminders_are_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("REMINDERS_URL", raising=False)
    monkeypatch.setenv("REMINDERS_EVENING_TIME", "23:00")
    assert Settings().reminders_evening_time == time(23)


def test_a_reminder_url_apprise_cannot_use_is_reported_at_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("REMINDERS_URL", "notaurl")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    cli._reminder_kwargs(Settings())
    assert "REMINDERS_URL is not a URL Apprise can send to" in caplog.text


def test_a_reminder_url_apprise_can_use_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("REMINDERS_URL", "ntfy://example.test/topic")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    cli._reminder_kwargs(Settings())
    assert "REMINDERS_URL" not in caplog.text
    assert "reminder times are in UTC" not in caplog.text


def test_the_urgency_lookahead_reaches_the_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().parameters().urgency_lookahead == timedelta(hours=12)
    monkeypatch.setenv("URGENCY_LOOKAHEAD_HOURS", "6")
    assert Settings().parameters().urgency_lookahead == timedelta(hours=6)
