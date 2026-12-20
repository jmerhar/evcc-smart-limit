"""The controller's memory, kept in a small JSON file in the data directory.

It survives restarts so a manual override stays respected and the last known charge level stays
usable. A missing, unreadable or malformed file, or one written for another charging point, means
starting fresh, which costs at most one overwritten manual limit.
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from evcc_smart_limit.decide import Memory

logger = logging.getLogger(__name__)


def _number(data: dict, key: str) -> float | None:
    """A numeric field, or None; anything else is malformed."""
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{key} is not a number")
    return float(value)


def _text(data: dict, key: str) -> str | None:
    """A text field, or None; anything else is malformed."""
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} is not text")
    return value


def _flag(data: dict, key: str) -> bool | None:
    """A true/false field, or None; anything else is malformed."""
    value = data.get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"{key} is not true or false")
    return value


def _time(data: dict, key: str) -> datetime | None:
    """A time with its UTC offset, or None; anything else is malformed."""
    value = data.get(key)
    if value is None:
        return None
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError(f"{key} has no UTC offset")
    return at


def _guarded[T](read: Callable[[], T], default: T, key: str) -> T:
    """What ``read`` gives, or ``default`` when the stored value is malformed.

    Each reminder field is guarded on its own, so one bad entry forgets only itself.
    """
    try:
        return read()
    except ArithmeticError, AttributeError, TypeError, ValueError:
        logger.warning("%s is malformed; forgetting it", key, exc_info=True)
        return default


def _reminder_fields(data: dict) -> dict[str, object]:
    """The reminder fields of the memory, each defaulted on its own when malformed.

    Kept apart from the control fields, so a bad reminder entry never costs a manual limit that the
    controller has been holding off for.
    """
    return {
        "last_connected_mode": _guarded(
            lambda: _text(data, "last_connected_mode"), None, "last_connected_mode"
        ),
        "reminded_blocks": _guarded(lambda: _spans(data, "reminded_blocks"), (), "reminded_blocks"),
        "pending_reminders": _guarded(
            lambda: _times(data, "pending_reminders"), (), "pending_reminders"
        ),
        "reminders_day": _guarded(lambda: _text(data, "reminders_day"), None, "reminders_day"),
        "reminders_sent": _guarded(lambda: _count(data, "reminders_sent"), 0, "reminders_sent"),
        "missed_since": _guarded(lambda: _time(data, "missed_since"), None, "missed_since"),
    }


def _times(data: dict, key: str) -> tuple[datetime, ...]:
    """A list of times with UTC offsets, or an empty tuple when the key is absent."""
    values = data.get(key) or []
    if not isinstance(values, list):
        raise ValueError(f"{key} is not a list")
    return tuple(_time_value(v, key) for v in values)


def _spans(data: dict, key: str) -> tuple[tuple[datetime, datetime], ...]:
    """A list of [start, end] time pairs, or an empty tuple when the key is absent."""
    values = data.get(key) or []
    if not isinstance(values, list):
        raise ValueError(f"{key} is not a list")
    spans = []
    for pair in values:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f"{key} holds something other than a [start, end] pair")
        spans.append((_time_value(pair[0], key), _time_value(pair[1], key)))
    return tuple(spans)


def _count(data: dict, key: str) -> int:
    """A whole, non-negative count, or 0 when the key is absent."""
    count = _number(data, key) or 0.0
    if not (math.isfinite(count) and count >= 0 and count.is_integer()):
        raise ValueError(f"{key} is not a count")
    return int(count)


def _time_value(value: object, key: str) -> datetime:
    """A time with its UTC offset, from a stored string; anything else is malformed."""
    if not isinstance(value, str):
        raise ValueError(f"{key} holds something other than a time")
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError(f"{key} has no UTC offset")
    return at


def load(path: Path, loadpoint: int) -> Memory:
    """The memory stored at ``path`` for charging point ``loadpoint``, or a fresh one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("loadpoint") != loadpoint:
            logger.info("%s belongs to another charging point; starting fresh", path)
            return Memory()
        return Memory(
            last_written=_number(data, "last_written"),
            pending=_number(data, "pending"),
            limit_known=data.get("limit_known") is True,
            paused=data.get("paused") is True,
            last_soc=_number(data, "last_soc"),
            last_soc_at=_time(data, "last_soc_at"),
            last_odometer_km=_number(data, "last_odometer_km"),
            last_session_kwh=_number(data, "last_session_kwh"),
            last_connected=_flag(data, "last_connected"),
            plugged_in_at=_time(data, "plugged_in_at"),
            answered_until=_time(data, "answered_until"),
            plug_in_session_kwh=_number(data, "plug_in_session_kwh"),
            last_mode=_text(data, "last_mode"),
            last_charging=_flag(data, "last_charging"),
            last_seen_limit=_number(data, "last_seen_limit"),
            **_reminder_fields(data),  # type: ignore[arg-type]
        )
    except FileNotFoundError:
        return Memory()
    except OSError, ValueError, TypeError, AttributeError:
        logger.warning("could not read %s; starting with a fresh memory", path, exc_info=True)
        return Memory()


def save(path: Path, memory: Memory, loadpoint: int) -> None:
    """Store ``memory`` for charging point ``loadpoint`` at ``path``, replacing it in one step."""
    data = {
        "loadpoint": loadpoint,
        "last_written": memory.last_written,
        "pending": memory.pending,
        "limit_known": memory.limit_known,
        "paused": memory.paused,
        "last_soc": memory.last_soc,
        "last_soc_at": memory.last_soc_at.isoformat() if memory.last_soc_at else None,
        "last_odometer_km": memory.last_odometer_km,
        "last_session_kwh": memory.last_session_kwh,
        "last_connected": memory.last_connected,
        "plugged_in_at": memory.plugged_in_at.isoformat() if memory.plugged_in_at else None,
        "answered_until": memory.answered_until.isoformat() if memory.answered_until else None,
        "plug_in_session_kwh": memory.plug_in_session_kwh,
        "last_mode": memory.last_mode,
        "last_charging": memory.last_charging,
        "last_seen_limit": memory.last_seen_limit,
        "last_connected_mode": memory.last_connected_mode,
        "reminded_blocks": [[s.isoformat(), e.isoformat()] for s, e in memory.reminded_blocks],
        "reminders_day": memory.reminders_day,
        "reminders_sent": memory.reminders_sent,
        "pending_reminders": [s.isoformat() for s in memory.pending_reminders],
        "missed_since": memory.missed_since.isoformat() if memory.missed_since else None,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)
