"""One cycle: read evcc, decide, write the limit when the decision says so."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from evcc_smart_limit import memory as memory_store
from evcc_smart_limit.decide import (
    Action,
    Decision,
    Loadpoint,
    Memory,
    Parameters,
    decide,
    observe,
    same_limit,
    transitions,
)
from evcc_smart_limit.evcc import OPTIMIZER_CONFLICT, Evcc, EvccError
from evcc_smart_limit.prices import HISTORY_SLOT, Slot, Window, build_window
from evcc_smart_limit.reminders import (
    ReminderAction,
    ReminderParameters,
    is_muted,
    plan_reminder,
    record_dropped,
    record_sent,
    reminder_text,
    settle,
)

logger = logging.getLogger(__name__)

#: Seconds between decisions: one per slot of evcc's price history.
INTERVAL_SECONDS = 900
#: Seconds between looks at the charging point, short enough to notice a quick unplug and replug
#: or a changed limit, while the prices are read only once per decision.
LOOK_SECONDS = 60

#: Seconds a reminder may take to send before it counts as failed, so a hung notification service
#: cannot hold up the checks and the heartbeat.
NOTIFY_TIMEOUT_SECONDS = 60

#: The service's own log, in the data volume (rotated by size).
LOG_FILE = "evcc-smart-limit.log"

MEMORY_FILE = "memory.json"
#: Written after every cycle of the running service that reached evcc; the container's health
#: probe checks its age.
STATUS_FILE = "status.json"


def describe(decision: Decision) -> str:
    """One log line for a decision."""
    parts = [f"{decision.action.value}: {decision.reason}"]
    if decision.limit is not None:
        parts.append(f"limit {decision.limit:g}")
    if decision.soc is not None and decision.energy_kwh is not None:
        parts.append(f"charge level {decision.soc:g}% ({decision.energy_kwh:.1f} kWh to go)")
    if decision.target_soc is not None and decision.target_by is not None:
        parts.append(
            f"cheapest {decision.hours:.1f} h before "
            f"{decision.target_by.astimezone().isoformat(timespec='minutes')} "
            f"to reach {decision.target_soc:g}%, urgency {decision.urgency:.0%}"
        )
    elif decision.hours is not None and decision.window_hours is not None:
        urgency = f", urgency {decision.urgency:.0%}" if decision.urgency else ""
        parts.append(f"cheapest {decision.hours:.1f} h of {decision.window_hours:.0f} h{urgency}")
    if decision.limit is not None:
        slot = decision.next_slot
        parts.append(
            f"next slot at or below it {slot.start.isoformat(timespec='minutes')} ({slot.price:g})"
            if slot
            else "no forecast slot at or below it"
        )
    return " | ".join(parts)


#: Sends a title and a body to the reminder destinations, and returns whether one accepted them.
Notify = Callable[[str, str], Awaitable[bool]]


@dataclass(frozen=True)
class _Reading:
    """What one cycle read from evcc, before deciding."""

    lp: Loadpoint
    #: The price window, or None when the prices cannot be used; then ``reason`` says why.
    window: Window | None
    memory: Memory
    reason: str = ""


def same_rates(a: list[Slot], b: list[Slot]) -> bool:
    """Whether two forecasts give the same price wherever both have one."""
    prices = {(s.start, s.end): s.price for s in b}
    common = [(s, prices[(s.start, s.end)]) for s in a if (s.start, s.end) in prices]
    return bool(common) and all(abs(s.price - p) < 1e-9 for s, p in common)


class Controller:
    """Keeps one charging point's smart cost limit up to date, one :meth:`tick` at a time."""

    def __init__(
        self,
        evcc: Evcc,
        loadpoint: int,
        params: Parameters,
        data_dir: Path,
        *,
        on_success: Callable[[], None] = lambda: None,
        record_status: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reminders: ReminderParameters | None = None,
        notify: Notify | None = None,
    ) -> None:
        self._evcc = evcc
        self._loadpoint = loadpoint
        self._params = params
        self._data_dir = data_dir
        self._on_success = on_success
        self._record_status = record_status
        self._clock = clock
        self._reminders = reminders
        #: The last reminder plan logged, so a plan is logged once, when it changes.
        self._reminder_note: str | None = None
        #: Whether reminders were muted at the last check, to log when that changes.
        self._muted: bool | None = None
        self._notify = notify
        self._next_decision: datetime | None = None

    @property
    def _memory_path(self) -> Path:
        return self._data_dir / MEMORY_FILE

    async def decide(self) -> Decision:
        """Read evcc and decide, without writing anything or touching the memory file."""
        now = self._clock()
        return self._decide(await self._read(now), now)

    async def _read(self, now: datetime) -> _Reading:
        """The charging point, the prices and the memory, as evcc and the memory file have them."""
        memory = memory_store.load(self._memory_path, self._loadpoint)
        lp = await self._evcc.loadpoint(self._loadpoint)
        forecast = await self._evcc.forecast()
        try:
            planner = await self._evcc.forecast("planner")
        except EvccError as error:
            if error.status != 404:
                raise
            planner = []
        if not same_rates(forecast, planner):
            # evcc compares the smart cost limit with its planner tariff, so a limit ranked from
            # grid prices would mean something else there.
            return _Reading(
                lp,
                None,
                memory,
                "evcc charges by a planner tariff that isn't the grid price; not supported",
            )
        since = now - timedelta(days=self._params.window_days) - HISTORY_SLOT
        history = await self._evcc.history(since)
        return _Reading(lp, build_window(history, forecast, now, self._params.window_days), memory)

    def _decide(self, reading: _Reading, now: datetime) -> Decision:
        """The decision for one reading."""
        if reading.window is None:
            return Decision(Action.SKIP, reading.reason, reading.memory)
        return decide(reading.lp, reading.window, reading.memory, self._params, now)

    async def look(self) -> None:
        """Look at the charging point, and decide when one is due or something changed.

        A decision is due every INTERVAL_SECONDS, and straight away when a vehicle is plugged in or
        unplugged, when evcc knows an unplugged vehicle's charge level again, or when the limit in
        evcc no longer is the one this tool set (a manual change, or its removal handing control
        back). What the look saw is saved first, a plug-in answering the reminders included, so it
        counts even when the decision then fails.
        """
        now = self._clock()
        before = memory_store.load(self._memory_path, self._loadpoint)
        try:
            lp = await self._evcc.loadpoint(self._loadpoint)
        except EvccError as error:
            logger.warning("evcc: %s", error)
            return
        for message in transitions(before, lp):
            logger.info("%s", message)
        memory = observe(lp, before, now)
        if self._reminders and lp.connected:
            memory = self._settle(memory, True, now)
        memory_store.save(self._memory_path, memory, self._loadpoint)
        seen = before.last_connected
        plugged = seen is not None and lp.connected != seen
        # evcc forgets the charge level at an unplug and reads it again later.
        soc_back = not lp.connected and seen is False and before.last_soc is None and lp.soc
        written = memory.last_written if memory.last_written is not None else memory.pending
        if memory.paused:
            # Only removing the limit ends a pause, so only that needs a decision now.
            limit_changed = lp.smart_cost_limit is None
        else:
            # Any other limit than the one this tool holds was set by hand, or removed.
            tracked = memory.limit_known or written is not None
            limit_changed = tracked and not same_limit(lp.smart_cost_limit, written)
            # A write evcc doesn't hold yet (its request failed) is tried again at once.
            if memory.pending is not None and not same_limit(lp.smart_cost_limit, memory.pending):
                limit_changed = True
        if self._params.dry_run:
            # A dry run writes nothing, so evcc's limit differing from its own is no news.
            limit_changed = False
        due = self._next_decision is None or now >= self._next_decision
        if due or plugged or limit_changed or soc_back:
            if await self.tick():
                self._next_decision = now + timedelta(seconds=INTERVAL_SECONDS)
            return
        if self._record_status:
            self._write_status("look")
        self._on_success()

    async def tick(self) -> Decision | None:
        """One cycle. A failure to reach evcc is logged and leaves everything as it was."""
        now = self._clock()
        try:
            reading = await self._read(now)
            decision = self._decide(reading, now)
            if decision.action is Action.WRITE and not self._params.dry_run:
                decision = await self._write(decision)
            if self._reminders:
                decision = replace(
                    decision, memory=self._settle(decision.memory, reading.lp.connected, now)
                )
            if reading.lp.connected:
                self._reminder_note = None
            if self._reminders and self._notify and not reading.lp.connected and reading.window:
                decision = await self._reminder(reading, decision, now)
        except EvccError as error:
            logger.warning("evcc: %s", error)
            return None

        prefix = "dry run, " if self._params.dry_run and decision.action is Action.WRITE else ""
        logger.info("%s%s", prefix, describe(decision))
        memory_store.save(self._memory_path, decision.memory, self._loadpoint)
        if self._record_status:
            self._write_status(decision.action.value)
        self._on_success()
        return decision

    async def _write(self, decision: Decision) -> Decision:
        """Write the decision's limit, remembering it first so a lost answer is recognised."""
        assert decision.limit is not None
        pending: Memory = replace(decision.memory, pending=decision.limit)
        memory_store.save(self._memory_path, pending, self._loadpoint)
        try:
            await self._evcc.set_smart_cost_limit(self._loadpoint, decision.limit)
        except EvccError as error:
            if error.status != OPTIMIZER_CONFLICT:
                raise
            return replace(
                decision,
                action=Action.SKIP,
                reason="evcc's optimizer controls this charging point",
                memory=replace(decision.memory, pending=None),
            )
        written = replace(pending, last_written=decision.limit, pending=None, limit_known=True)
        return replace(decision, memory=written)

    def _settle(self, memory: Memory, connected: bool, now: datetime) -> Memory:
        """Settle the reminders answered or missed, logging when the auto-mute starts or lifts.

        A mute starts as time passes rather than at an event, so the state at the previous check
        is kept to notice the change.
        """
        assert self._reminders is not None
        settled = settle(memory, connected, now)
        muted = is_muted(settled, self._reminders, now)
        if self._muted is not None and muted != self._muted:
            if muted:
                days = self._reminders.auto_mute.total_seconds() / 86400
                logger.info(
                    "reminders muted: none answered for %g days; they resume when the car is "
                    "plugged in",
                    days,
                )
            elif connected:
                logger.info("reminders resumed: the car was plugged in")
            else:
                logger.info("reminders resumed")
        self._muted = muted
        return settled

    async def _reminder(self, reading: _Reading, decision: Decision, now: datetime) -> Decision:
        """Announce the block that is due, if one is, and remember what was announced.

        The reminder is recorded in the memory file before it is sent, so a memory that cannot be
        saved stops the send rather than repeating it. If the send fails, the cycle saves the memory
        without the record, and the next cycle tries again. A block passed over for the day's limit
        is remembered, so it is not announced late.
        """
        assert self._reminders is not None and self._notify is not None
        assert reading.window is not None
        zone = self._reminders.zone
        plan = plan_reminder(
            reading.lp, reading.window, decision.memory, self._params, self._reminders, now
        )
        if plan.action is ReminderAction.DROP and plan.announcement:
            logger.info(
                "block from %s not announced: the day's reminders are used up",
                plan.announcement.start.astimezone(zone).isoformat(timespec="minutes"),
            )
            return replace(decision, memory=record_dropped(decision.memory, plan.announcement, now))
        # Keyed by the block's local day rather than the wording, so a start and due time that move
        # with the charge level, or with the window for a block in progress, are logged once.
        block = plan.announcement
        if block is None:
            key = plan.reason
        elif block.start <= now:
            key = "in progress"
        else:
            key = block.start.astimezone(zone).date().isoformat()
        note = f"{plan.action.value}: {key}"
        if note != self._reminder_note:
            logger.info("reminder plan: %s: %s", plan.action.value, plan.reason)
            self._reminder_note = note
        if plan.action is not ReminderAction.SEND or plan.announcement is None:
            return decision
        sent_memory = record_sent(decision.memory, plan.announcement, now, self._reminders)
        try:
            memory_store.save(self._memory_path, sent_memory, self._loadpoint)
        except OSError as error:
            logger.error("reminder not sent: the memory file cannot be saved (%s)", error)
            return decision
        title, body = reminder_text(plan.announcement, now, self._reminders, self._params.dry_run)
        try:
            sent = await asyncio.wait_for(self._notify(title, body), NOTIFY_TIMEOUT_SECONDS)
        except TimeoutError:
            # The send carries on in its own thread and may still arrive, so it stays recorded
            # rather than being sent again.
            logger.warning(
                "reminder took over %ds to send and may still arrive", NOTIFY_TIMEOUT_SECONDS
            )
            return replace(decision, memory=sent_memory)
        except Exception:  # a notifier must never stop the decision loop
            logger.exception("reminder could not be sent")
            sent = False
        if not sent:
            logger.warning("reminder not sent; trying again at the next check")
            return decision
        logger.info("reminder sent: %s", body)
        return replace(decision, memory=sent_memory)

    def _write_status(self, action: str) -> None:
        """Record a look or decision that reached evcc, for the health probe."""
        status = {"at": self._clock().isoformat(), "action": action}
        path = self._data_dir / STATUS_FILE
        path.write_text(json.dumps(status), encoding="utf-8")
