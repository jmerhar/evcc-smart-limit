"""One decision: which smart cost limit a charging point should have right now.

Pure, so it is tested without evcc and the backtest replays exactly what the controller does. The
caller reads evcc, calls :func:`decide`, and writes the limit when the decision says so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from evcc_smart_limit.prices import Slot, Window, cheapest_hours_price, next_slot_at_or_below

#: Decimals of a written limit. Rounding is upwards, so a slot priced at the limit still passes.
LIMIT_DECIMALS = 5

#: Volts per phase, for estimating the charging power from the charging point's current.
PHASE_VOLTS = 230.0

#: A drive of more than this many kilometres between two looks means the vehicle was away.
ODOMETER_STEP_KM = 0.5

#: A drop of more than this in the energy charged in the session means a new session began.
SESSION_ENERGY_STEP_KWH = 0.05


class Action(StrEnum):
    """What the caller does with a decision."""

    WRITE = "write"  # set the limit to Decision.limit
    KEEP = "keep"  # the current limit is close enough
    SKIP = "skip"  # leave the limit alone, for Decision.reason


@dataclass(frozen=True)
class Loadpoint:
    """What a decision needs to know about the charging point and its vehicle."""

    mode: str
    connected: bool
    plan_active: bool
    heating: bool
    soc: float | None
    limit_soc: float
    smart_cost_limit: float | None
    capacity_kwh: float | None
    max_current: float
    phases: int
    odometer_km: float | None = None
    session_kwh: float | None = None
    #: Whether the charger is delivering energy right now.
    charging: bool = False
    #: The tariff's currency, as an ISO 4217 code, from evcc; None when evcc does not report one.
    currency: str | None = None
    #: The vehicle evcc has on the charging point, even while unplugged when it is the default one.
    vehicle: str | None = None


@dataclass(frozen=True)
class Parameters:
    """The settings that shape a decision."""

    window_days: float = 7.0
    min_hours: float = 1.0
    factor: float = 1.0
    efficiency: float = 0.9
    capacity_kwh: float | None = None
    charge_power_kw: float | None = None
    #: Changes smaller than this share of the limit are not written.
    min_change_ratio: float = 0.005
    soc_max_age: timedelta = timedelta(hours=6)
    #: Urgency, on when both are set: below ``urgency_start`` the hours asked for grow towards the
    #: whole window, which they reach at ``urgency_floor``.
    urgency_start: float | None = None
    urgency_floor: float | None = None
    #: With urgency on, how far ahead the cheapest hours for an urgent charge are looked for.
    urgency_lookahead: timedelta = timedelta(hours=12)
    dry_run: bool = False


@dataclass(frozen=True)
class Memory:
    """What the controller remembers between decisions (and restarts).

    ``last_written`` is the limit that is the controller's to change: the one it last set, or the
    one evcc held when a connection ended. ``pending`` is one it is about to set, whose answer from
    evcc may be lost. A limit in evcc that matches neither means someone changed it, and the
    controller then stays out of the way (``paused``) until the limit is removed or the vehicle is
    unplugged (for a limit set while it was unplugged, after its next charge). The other fields
    recognise a new connection and keep the vehicle's last known charge level.
    """

    last_written: float | None = None
    pending: float | None = None
    #: Whether ``last_written`` is known to be what evcc holds, None (no limit) included, so that
    #: any other limit there is a change by hand.
    limit_known: bool = False
    paused: bool = False
    last_soc: float | None = None
    last_soc_at: datetime | None = None
    last_odometer_km: float | None = None
    last_session_kwh: float | None = None
    #: Whether the vehicle was connected at the last look at evcc.
    last_connected: bool | None = None
    #: When the vehicle was seen being plugged in; None while it is unplugged, or when it was
    #: already connected when the controller started.
    plugged_in_at: datetime | None = None
    #: The session energy evcc showed at that plug-in. evcc keeps the last session's energy until
    #: the vehicle charges, so its drop then starts the new session rather than mark another.
    plug_in_session_kwh: float | None = None
    #: For a plug-in that answered a reminder still waiting for one, the end of the block it
    #: announced: the urgency lookahead ends there at the latest.
    answered_until: datetime | None = None
    #: The charging point's mode, charging state and price limit at the last look (for transitions).
    last_mode: str | None = None
    last_charging: bool | None = None
    last_seen_limit: float | None = None
    #: The charging point's mode while the vehicle was last connected. A reminder uses it when evcc
    #: shows Off while the vehicle is unplugged.
    last_connected_mode: str | None = None
    #: The spans of the blocks announced or passed over, as (start, end), until they end.
    reminded_blocks: tuple[tuple[datetime, datetime], ...] = ()
    #: The local day of the reminders sent, and how many were sent on it.
    reminders_day: str | None = None
    reminders_sent: int = 0
    #: The starts of windows reminded and not yet answered by a plug-in.
    pending_reminders: tuple[datetime, ...] = ()
    #: When the first reminder since the car was last plugged in went unanswered.
    missed_since: datetime | None = None


@dataclass(frozen=True)
class Decision:
    """The outcome of :func:`decide`, with what led to it for the log."""

    action: Action
    reason: str
    memory: Memory
    limit: float | None = None
    soc: float | None = None
    energy_kwh: float | None = None
    hours: float | None = None
    urgency: float = 0.0
    window_hours: float | None = None
    next_slot: Slot | None = None
    #: For an urgent charge, the charge level it is aimed at in the cheapest coming hours, and the
    #: time those hours must come before.
    target_soc: float | None = None
    target_by: datetime | None = None


#: The step, in percent of the battery, by which :func:`urgent_target` searches charge levels.
TARGET_STEP = 0.5


def charge_power_kw(lp: Loadpoint, params: Parameters) -> float:
    """The charging power: the configured one, else the maximum current on the active phases."""
    if params.charge_power_kw:
        return params.charge_power_kw
    phases = lp.phases if lp.phases in (1, 2, 3) else 3
    return lp.max_current * phases * PHASE_VOLTS / 1000


def round_up(price: float) -> float:
    """``price`` rounded up to LIMIT_DECIMALS, the precision a limit is written with."""
    scale = 10**LIMIT_DECIMALS
    # The small allowance keeps a price that is already exact (0.25 stored as 0.25000000000000006)
    # from being bumped to the next step.
    return math.ceil(price * scale - 1e-6) / scale


def urgency(soc: float, params: Parameters) -> float:
    """How far the charge level has fallen from ``urgency_start`` towards ``urgency_floor``.

    0 at or above the start (and whenever urgency is off), 1 at or below the floor.
    """
    start, floor = params.urgency_start, params.urgency_floor
    if start is None or floor is None or soc >= start:
        return 0.0
    return min(1.0, (start - soc) / (start - floor))


def hours_wanted(needed: float, soc: float, params: Parameters, window_hours: float) -> float:
    """The hours whose price becomes the limit.

    The charging time ``needed``, times ``factor`` and at least ``min_hours``. With urgency, the
    gap between that and the whole window closes with the cube of :func:`urgency`: little at
    first, then quickly near the floor, where the whole window is asked for and any known price
    passes.
    """
    base = min(max(params.min_hours, needed * params.factor), window_hours)
    return base + (window_hours - base) * urgency(soc, params) ** 3


def limit_at(
    level: float, lp: Loadpoint, window: Window, params: Parameters, capacity: float
) -> float:
    """The limit for a car at charge level ``level``: the price of its cheapest hours in the window.

    The charging time to the charge limit, through :func:`hours_wanted`, so urgency applies.
    """
    energy = max(0.0, lp.limit_soc - level) / 100 * capacity
    needed = energy / (charge_power_kw(lp, params) * params.efficiency)
    price = cheapest_hours_price(window.slots, hours_wanted(needed, level, params, window.hours))
    assert price is not None  # the caller checks that the window has slots
    return price


def urgent_target(
    soc: float,
    lp: Loadpoint,
    window: Window,
    params: Parameters,
    capacity: float,
    since: datetime,
    until: datetime | None = None,
) -> tuple[float, float, float] | None:
    """For a car in the urgency band, the charge level to reach in the cheapest coming hours.

    Urgency lets an emptier car accept dearer prices, so charging from ``soc`` up to some level is
    worth it at prices that would not be worth it above that level. The target is the highest level
    the cheapest forecast hours within ``urgency_lookahead`` of ``since`` can reach while their
    price stays within :func:`limit_at` that level; below the floor that limit admits any price,
    so the target is at least the floor when the hours allow. ``since`` is the plug-in, not now, so
    a car plugged in for the night is not kept waiting for the next day's cheap hours, when it may
    have been driven off; ``until``, when given, ends the lookahead earlier. Returns (target, the
    price that admits those hours, the hours), or None outside the band or without forecast hours
    left before the lookahead ends.
    """
    start, floor = params.urgency_start, params.urgency_floor
    if start is None or floor is None:
        return None
    horizon = since + params.urgency_lookahead
    if until is not None:
        horizon = min(horizon, until)
    ahead = tuple(slot for slot in window.future if slot.start < horizon)
    available = sum(slot.hours for slot in ahead)
    rate = charge_power_kw(lp, params) * params.efficiency
    top = min(lp.limit_soc, start)
    best: tuple[float, float, float] | None = None
    level = soc
    while level < top:
        level = min(level + TARGET_STEP, top)
        hours = (level - soc) / 100 * capacity / rate
        if hours > available + 1e-9:
            break
        price = cheapest_hours_price(ahead, hours)
        assert price is not None  # there are hours ahead
        if price > limit_at(level, lp, window, params, capacity):
            break
        best = (level, price, hours)
    return best


def same_limit(a: float | None, b: float | None) -> bool:
    """Whether two limits are the same, allowing for float round trips through evcc's JSON."""
    if a is None or b is None:
        return a is b
    return abs(a - b) < 1e-6


def _close_enough(limit: float, current: float, ratio: float) -> bool:
    """Whether ``current`` is within ``ratio`` of ``limit``, so writing would change little.

    Relative, so the same setting suits any currency's price scale.
    """
    return abs(limit - current) <= ratio * max(abs(limit), abs(current))


def new_session(lp: Loadpoint, memory: Memory) -> bool:
    """Whether the vehicle has been away since the last look, though it was connected at both.

    evcc reports no session identifier, and a quick unplug and replug can fall between two looks,
    so a drive (the odometer moved) or a restarted session energy counts as well. A plug-in the
    last look saw is not one: its first charge restarts the session energy without an unplug.
    """
    if not lp.connected or memory.last_connected is not True:
        return False
    first_charge = memory.plug_in_session_kwh is not None and same_limit(
        memory.last_session_kwh, memory.plug_in_session_kwh
    )
    drove = (
        lp.odometer_km is not None
        and memory.last_odometer_km is not None
        and lp.odometer_km - memory.last_odometer_km > ODOMETER_STEP_KM
    )
    restarted = (
        not first_charge
        and lp.session_kwh is not None
        and memory.last_session_kwh is not None
        and memory.last_session_kwh - lp.session_kwh > SESSION_ENERGY_STEP_KWH
    )
    return drove or restarted


def _session_ended(memory: Memory, held: float | None) -> Memory:
    """The memory with everything that belongs to one connection forgotten.

    A manual override ends with the connection, and the charge level of a vehicle that has been
    driven (or of another vehicle) no longer applies. The limit evcc ``held`` becomes the
    controller's to change, so a manual limit released here is replaced rather than taken for a
    change, and a change made afterwards is recognised even before the next decision can be made.
    """
    return replace(
        memory,
        last_written=held,
        limit_known=True,
        pending=None,
        paused=False,
        last_soc=None,
        last_soc_at=None,
        plugged_in_at=None,
        answered_until=None,
        plug_in_session_kwh=None,
    )


def _answered_until(memory: Memory, now: datetime) -> datetime | None:
    """For a plug-in at ``now`` answering a reminder still waiting for one, its block's end.

    The reminder is still waiting while its deadline is ahead; its block is the remembered span
    that ends last.
    """
    if not any(deadline >= now for deadline in memory.pending_reminders):
        return None
    ends = [end for _, end in memory.reminded_blocks if end > now]
    return max(ends) if ends else None


def observe(lp: Loadpoint, memory: Memory, now: datetime) -> Memory:
    """The memory after a look at the charging point, without deciding anything.

    Ends what belongs to a connection when the vehicle is unplugged or was away, and keeps the
    vehicle's charge level, odometer and session energy for the next looks. A connection ends at
    the unplug, not at every look while unplugged, so a limit set by hand while the vehicle is
    away lasts through its next charge. Looking twice at the same state changes nothing the second
    time, so the controller can look often and decide less often.
    """
    renewed = lp.connected and new_session(lp, memory)
    unplugged = not lp.connected and memory.last_connected is not False
    if unplugged or renewed:
        memory = _session_ended(memory, lp.smart_cost_limit)
    if not lp.connected:
        # A charge level from before a drive no longer applies.
        memory = replace(memory, last_soc=None, last_soc_at=None)
    # Only a plug-in seen happening starts the urgency lookahead. A vehicle found connected at
    # start, or with the memory lost, may have been waiting for longer already.
    if (
        lp.connected
        and memory.plugged_in_at is None
        and (renewed or memory.last_connected is False)
    ):
        memory = replace(
            memory,
            plugged_in_at=now,
            answered_until=_answered_until(memory, now),
            plug_in_session_kwh=lp.session_kwh,
        )
    memory = replace(
        memory,
        last_odometer_km=lp.odometer_km if lp.odometer_km is not None else memory.last_odometer_km,
        last_session_kwh=lp.session_kwh,
        last_connected=lp.connected,
    )
    if lp.soc is not None:
        memory = replace(memory, last_soc=lp.soc, last_soc_at=now)
    return replace(
        memory,
        last_mode=lp.mode,
        last_charging=lp.charging,
        last_seen_limit=lp.smart_cost_limit,
        last_connected_mode=lp.mode if lp.connected else memory.last_connected_mode,
    )


def _format_limit(limit: float | None) -> str:
    return "none" if limit is None else f"{limit:g}"


def transitions(before: Memory, lp: Loadpoint) -> list[str]:
    """What changed since the last look, as log lines.

    Nothing is reported on the first look, when there is no earlier state. A limit that matches what
    this service wrote is not reported, since its decision line already says so.
    """
    messages = []
    if before.last_connected is not None and before.last_connected != lp.connected:
        messages.append("vehicle plugged in" if lp.connected else "vehicle unplugged")
    if before.last_mode is not None and before.last_mode != lp.mode:
        messages.append(f"mode changed: {before.last_mode} -> {lp.mode}")
    if before.last_charging is not None and before.last_charging != lp.charging:
        messages.append("charging started" if lp.charging else "charging stopped")
    if before.last_seen_limit is not None and not same_limit(
        before.last_seen_limit, lp.smart_cost_limit
    ):
        ours = [v for v in (before.pending, before.last_written) if v is not None]
        if not any(same_limit(lp.smart_cost_limit, v) for v in ours):
            messages.append(
                f"limit changed in evcc: {_format_limit(before.last_seen_limit)} -> "
                f"{_format_limit(lp.smart_cost_limit)}"
            )
    return messages


def next_mode(lp: Loadpoint, memory: Memory) -> str | None:
    """The mode the vehicle charges in now, or, while it is unplugged, at the next plug-in.

    While the vehicle is unplugged, evcc applies the charging point's default vehicle, if it has
    one, with that vehicle's mode, so the mode it shows is the one the next plug-in uses, Off
    included. Without a default vehicle it shows its default mode, often Off, and applies a
    vehicle's own mode only once the vehicle is recognised again; then the mode from the last
    connection counts.
    """
    if lp.connected or lp.vehicle or (lp.mode and lp.mode != "off"):
        return lp.mode or None
    return memory.last_connected_mode


def decide(
    lp: Loadpoint, window: Window, memory: Memory, params: Parameters, now: datetime
) -> Decision:
    """Decide the charging point's smart cost limit.

    The limit is the price of the cheapest N hours in the window, where N is the time the vehicle
    needs to charge to its limit (times ``factor``, at least ``min_hours``). With the window a week
    of history plus the forecast, a coming slot passes when it is among the week's cheapest N
    hours, so a vehicle that needs N hours gets about that many over a week of similar prices.

    Below ``urgency_start``, for ``urgency_lookahead`` after a plug-in (and no longer than the
    block of a reminder it answered), the limit instead admits the cheapest coming hours that
    reach :func:`urgent_target`.

    While the vehicle is unplugged, the decision is the one for plugging it in now, in the mode
    the next plug-in would charge in, so evcc shows the limit a plug-in would get.
    """
    memory = observe(lp, memory, now)

    def skip(reason: str) -> Decision:
        return Decision(Action.SKIP, reason, memory)

    if lp.heating:
        return skip("heating devices are not supported")
    mode = next_mode(lp, memory)
    if mode is None:
        return skip("vehicle not connected, and no plug-in has been seen yet")
    if mode != "smart":
        return skip(f"mode is {mode}, not smart")
    if lp.plan_active:
        return skip("a charging plan is active")

    current = lp.smart_cost_limit
    if current is None and (
        memory.paused or memory.last_written is not None or memory.pending is not None
    ):
        # Removing the limit in evcc hands control back: Smart mode without a limit never charges
        # from the grid, which is not something to protect while this tool runs. evcc holding no
        # limit is then known, so a limit set afterwards is recognised as set by hand.
        memory = replace(memory, paused=False, last_written=None, pending=None, limit_known=True)
    # A pause ends at the next unplug: for a limit set while unplugged, after the next charge.
    pause_ends = (
        "removed or the vehicle unplugged"
        if lp.connected
        else "removed, or the vehicle is plugged in and unplugged again"
    )
    if memory.paused:
        return skip(f"limit changed by hand; paused until it is {pause_ends}")
    expected = [memory.pending] if memory.pending is not None else []
    if memory.limit_known or memory.last_written is not None:
        expected.append(memory.last_written)
    if any(same_limit(current, v) for v in expected):
        # Whichever matched is what evcc holds, including a write whose answer was lost.
        memory = replace(memory, last_written=current, pending=None, limit_known=True)
    elif expected and not params.dry_run:
        # A dry run changes nothing in evcc, so it has no limit of its own to defend.
        memory = replace(memory, paused=True, pending=None)
        return Decision(
            Action.SKIP,
            f"limit changed by hand (expected {_format_limit(expected[-1])}, found "
            f"{_format_limit(current)}); paused until it is {pause_ends}",
            memory,
        )

    soc = lp.soc
    if (
        soc is None
        and memory.last_soc is not None
        and memory.last_soc_at is not None
        and now - memory.last_soc_at <= params.soc_max_age
    ):
        soc = memory.last_soc
    if soc is None:
        return skip("charge level unknown")

    capacity = params.capacity_kwh or lp.capacity_kwh
    if not capacity:
        return skip("battery capacity unknown; set CAPACITY_KWH")

    if not window.slots:
        return skip("no prices in the window")

    energy = max(0.0, lp.limit_soc - soc) / 100 * capacity
    # Unplugged, the lookahead counts from now, as it would from a plug-in now.
    since, until = (memory.plugged_in_at, memory.answered_until) if lp.connected else (now, None)
    target = (
        None if since is None else urgent_target(soc, lp, window, params, capacity, since, until)
    )
    if target is not None and since is not None:
        # An urgent charge waits for the cheapest coming hours that reach the target.
        target_soc, price, hours = target
        target_by = since + params.urgency_lookahead
        if until is not None:
            target_by = min(target_by, until)
        window_hours = params.urgency_lookahead.total_seconds() / 3600
    else:
        target_soc = target_by = None
        needed = energy / (charge_power_kw(lp, params) * params.efficiency)
        hours = hours_wanted(needed, soc, params, window.hours)
        found = cheapest_hours_price(window.slots, hours)
        assert found is not None  # the window has slots
        price = found
        window_hours = window.hours
    limit = round_up(price)

    common = {
        "limit": limit,
        "soc": soc,
        "energy_kwh": energy,
        "hours": hours,
        "urgency": urgency(soc, params),
        "window_hours": window_hours,
        "next_slot": next_slot_at_or_below(window.future, limit),
        "target_soc": target_soc,
        "target_by": target_by,
    }
    current = lp.smart_cost_limit
    if current is not None and _close_enough(limit, current, params.min_change_ratio):
        # The limit in evcc stands in for the one this would write, so treat it as written.
        if not params.dry_run:
            memory = replace(memory, last_written=current, limit_known=True)
        return Decision(Action.KEEP, "current limit is close enough", memory, **common)
    return Decision(Action.WRITE, "new limit", memory, **common)
