"""The memory file."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from evcc_smart_limit import memory as store
from evcc_smart_limit.decide import Memory

from .conftest import NOW


def test_round_trip(tmp_path: Path) -> None:
    memory = Memory(
        last_written=0.25,
        pending=0.26,
        paused=True,
        last_soc=61.0,
        last_soc_at=NOW,
        last_odometer_km=1200.5,
        last_session_kwh=3.2,
        last_connected=False,
        plugged_in_at=NOW,
        answered_until=NOW,
        plug_in_session_kwh=12.5,
        limit_known=True,
        last_mode="now",
        last_charging=True,
        last_seen_limit=0.31,
        last_connected_mode="smart",
        reminded_blocks=((NOW, NOW + timedelta(hours=1)),),
        reminders_day="2026-11-15",
        reminders_sent=1,
        pending_reminders=(NOW,),
        missed_since=NOW,
    )
    path = tmp_path / "sub" / "memory.json"
    store.save(path, memory, 2)
    assert store.load(path, 2) == memory
    assert not path.with_suffix(".tmp").exists()


def test_round_trip_of_an_empty_memory(tmp_path: Path) -> None:
    store.save(tmp_path / "m.json", Memory(), 1)
    assert store.load(tmp_path / "m.json", 1) == Memory()


def test_missing_file_is_a_fresh_memory(tmp_path: Path) -> None:
    assert store.load(tmp_path / "none.json", 1) == Memory()


def test_another_charging_points_memory_is_not_used(tmp_path: Path, caplog) -> None:  # noqa: ANN001
    caplog.set_level("INFO")
    store.save(tmp_path / "m.json", Memory(last_written=0.3, paused=True), 1)
    assert store.load(tmp_path / "m.json", 2) == Memory()
    assert "another charging point" in caplog.text


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        '{"loadpoint": 1, "last_written": "0.3"}',
        '{"loadpoint": 1, "last_soc": true}',
        '{"loadpoint": 1, "last_connected": "yes"}',
        '{"loadpoint": 1, "last_mode": 3}',
        '{"loadpoint": 1, "last_charging": "yes"}',
        '{"loadpoint": 1, "last_seen_limit": "0.3"}',
        '{"loadpoint": 1, "last_soc_at": "2026-11-15T12:00:00"}',
        '{"loadpoint": 1, "last_soc_at": 5}',
        "[]",
    ],
)
def test_malformed_file_is_a_fresh_memory(tmp_path: Path, caplog, content: str) -> None:  # noqa: ANN001
    path = tmp_path / "m.json"
    path.write_text(content, encoding="utf-8")
    assert store.load(path, 1) == Memory()
    assert "starting with a fresh memory" in caplog.text


def test_paused_must_be_true_not_merely_truthy(tmp_path: Path) -> None:
    path = tmp_path / "m.json"
    path.write_text(json.dumps({"loadpoint": 1, "paused": "yes"}), encoding="utf-8")
    assert store.load(path, 1).paused is False


@pytest.mark.parametrize(
    ("fields", "reset"),
    [
        ({"reminders_sent": "Infinity"}, "reminders_sent"),
        ({"reminders_sent": -1}, "reminders_sent"),
        ({"reminders_sent": 1.5}, "reminders_sent"),
        ({"missed_since": "2026-11-16T01:00:00"}, "missed_since"),
        ({"reminded_blocks": "not a list"}, "reminded_blocks"),
        ({"pending_reminders": "not a list"}, "pending_reminders"),
        ({"reminded_blocks": [["2026-11-16T01:00:00", "2026-11-16T02:00:00"]]}, "reminded_blocks"),
        ({"reminded_blocks": [["2026-11-16T01:00:00+00:00"]]}, "reminded_blocks"),
        ({"reminded_blocks": ["2026-11-16T01:00:00+00:00"]}, "reminded_blocks"),
        ({"pending_reminders": ["2026-11-16T01:00:00"]}, "pending_reminders"),
        ({"pending_reminders": [7]}, "pending_reminders"),
        ({"reminders_day": 5}, "reminders_day"),
        ({"last_connected_mode": 5}, "last_connected_mode"),
    ],
)
def test_a_malformed_reminder_field_is_forgotten_on_its_own(
    tmp_path: Path,
    caplog,
    fields: dict,
    reset: str,  # noqa: ANN001
) -> None:
    path = tmp_path / "memory.json"
    stored = {
        "loadpoint": 1,
        "paused": True,
        "last_written": 0.25,
        "reminders_sent": 2,
        "missed_since": "2026-11-15T12:00:00+00:00",
        "last_connected_mode": "smart",
        **fields,
    }
    path.write_text(json.dumps(stored), encoding="utf-8")
    memory = store.load(path, 1)
    # The control fields always survive a malformed reminder field.
    assert memory.paused is True
    assert memory.last_written == 0.25
    # Only the malformed field is forgotten; the others keep their stored values.
    defaults = {
        "reminders_sent": 0,
        "missed_since": None,
        "reminded_blocks": (),
        "pending_reminders": (),
    }
    defaults |= {"reminders_day": None, "last_connected_mode": None}
    kept = {"reminders_sent": 2, "missed_since": NOW, "last_connected_mode": "smart"}
    assert getattr(memory, reset) == defaults[reset]
    for name, value in kept.items():
        if name != reset:
            assert getattr(memory, name) == value
    assert "malformed" in caplog.text
