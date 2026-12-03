"""Plug-in reminders: a message to the owner when a cheap block is coming and the car is unplugged.

The tool charges the car only while it is plugged in. While it is unplugged, the same decision is
run as if it were connected, and every block it would charge in is announced, so the owner can
plug in before the block starts.

Pure, like :mod:`evcc_smart_limit.decide`: :func:`plan_reminder` says what to do, and
:func:`reminder_text` words the message. The controller does the sending.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum

from evcc_smart_limit.decide import Loadpoint, Memory, Parameters, charge_power_kw, decide
from evcc_smart_limit.prices import Slot, Window

#: Blocks starting before this time of day belong to the night, and are announced in the evening.
NOON = time(12)
#: A block starting before this time of day, on the next day, is called "tonight" in the message.
DAWN = time(6)
#: A block starting at or after this time of day, on the same day, is called "tonight" too.
DUSK = time(18)

#: Cheap slots this close together form one block: the car charges in each of them, and one plug-in
#: covers them all, so a short dearer stretch does not make a new reason to plug in.
JOIN_GAP = timedelta(hours=1)

#: How long a reminder for a block already in progress covers it, so a block still in progress
#: after this is announced again.
REMEMBER_FOR = timedelta(days=1)

#: The title of every reminder.
TITLE = "Cheap car charging coming up"


class ReminderAction(StrEnum):
    """What the controller does with a reminder plan."""

    SEND = "send"  # announce the block now
    WAIT = "wait"  # the block is known, but its reminder time has not come yet
    SKIP = "skip"  # nothing to announce, for the reason
    DROP = "drop"  # the block is passed over, because the day's reminders are used up


@dataclass(frozen=True)
class ReminderParameters:
    """The settings that shape the reminders. Times are wall-clock times in ``zone``."""

    #: The smallest energy to the charge limit worth a reminder, as a share of the battery.
    min_charge_percent: float = 5.0
    #: When the reminder for a block that starts before noon is due, on the evening before.
    evening: time = time(18)
    #: How long before a block starting at or after noon its reminder is due.
    lead: timedelta = timedelta(hours=3)
    #: No reminder is due between these times; one that falls inside is due at the end of the quiet.
    quiet_start: time = time(22)
    quiet_end: time = time(7)
    #: The most reminders sent on one local day.
    max_per_day: int = 2
    #: How long reminders may go unanswered before they stop until the car is plugged in; zero
    #: never stops them.
    auto_mute: timedelta = timedelta(days=3)
    zone: tzinfo = UTC


@dataclass(frozen=True)
class Announcement:
    """A block of cheap hours the tool would charge in, and how far the car would get in it."""

    #: The block's start, which is also the time to plug in by.
    start: datetime
    #: The block's end, as far as the forecast shows it.
    end: datetime
    #: The average price over the block, in the tariff's currency per kWh.
    price: float
    #: The car's charge level now.
    soc: float
    #: The charge level the car is expected to reach in the cheap hours of the forecast.
    expected_soc: float
    #: The charge level the car would charge to.
    target: float
    #: The tariff's currency as an ISO 4217 code, or None when evcc does not report one.
    currency: str | None


@dataclass(frozen=True)
class ReminderPlan:
    """The outcome of :func:`plan_reminder`."""

    action: ReminderAction
    reason: str
    announcement: Announcement | None = None
    #: When the reminder for the announcement is due, for a WAIT.
    due: datetime | None = None


@dataclass(frozen=True)
class _Group:
    """The slots at or below the limit that form one block of cheap hours, in time order."""

    slots: tuple[Slot, ...]

    @property
    def start(self) -> datetime:
        return self.slots[0].start

    @property
    def end(self) -> datetime:
        return self.slots[-1].end

    @property
    def price(self) -> float:
        """The average price, weighted by the length of each slot."""
        hours = sum(s.hours for s in self.slots)
        return sum(s.price * s.hours for s in self.slots) / hours


def _day(at: datetime, zone: tzinfo) -> date:
    """The local calendar day of ``at``."""
    return at.astimezone(zone).date()


def _at(day: date, clock: time, zone: tzinfo) -> datetime:
    """The wall-clock time ``clock`` on ``day`` in ``zone``."""
    return datetime.combine(day, clock, tzinfo=zone)


def in_quiet(clock: time, start: time, end: time) -> bool:
    """Whether a wall-clock time falls in the quiet hours from ``start`` to ``end``.

    The hours may span midnight. Equal start and end mean there are no quiet hours.
    """
    if start == end:
        return False
    if start < end:
        return start <= clock < end
    return clock >= start or clock < end


def _quiet_end_after(local: datetime, params: ReminderParameters) -> datetime:
    """The first end of the quiet hours after ``local``, a wall-clock time in the zone."""
    due = _at(local.date(), params.quiet_end, params.zone)
    if due <= local:
        due = _at(local.date() + timedelta(days=1), params.quiet_end, params.zone)
    return due


def _local(at: datetime, reminder: ReminderParameters) -> str:
    """``at`` as a local time to the minute, for the log."""
    return at.astimezone(reminder.zone).isoformat(timespec="minutes")


def reminder_due(start: datetime, params: ReminderParameters) -> datetime:
    """When the reminder for a block starting at ``start`` is due.

    A block that starts before noon is announced on the evening before, when the next day's prices
    are published. Later blocks are announced ``lead`` before they start. A time that falls in the
    quiet hours moves to their end.
    """
    local = start.astimezone(params.zone)
    if local.time() < NOON:
        due = _at(local.date() - timedelta(days=1), params.evening, params.zone)
    else:
        due = start - params.lead
    local_due = due.astimezone(params.zone)
    if in_quiet(local_due.time(), params.quiet_start, params.quiet_end):
        due = _quiet_end_after(local_due, params)
    return due


def cheap_blocks(slots: tuple[Slot, ...], limit: float, now: datetime) -> list[_Group]:
    """The blocks of slots priced at or below ``limit`` that have not ended by ``now``.

    Cheap slots up to ``JOIN_GAP`` apart belong to one block. ``slots`` is the whole price window,
    past and forecast, so a block that began before ``now`` keeps its real start and is returned
    as in progress. A car that urgency lets accept any price has one such block, covering the
    whole window.
    """
    groups: list[list[Slot]] = []
    for slot in slots:
        if slot.price > limit:
            continue
        if groups and slot.start - groups[-1][-1].end <= JOIN_GAP:
            groups[-1].append(slot)
        else:
            groups.append([slot])
    return [_Group(tuple(g)) for g in groups if g[-1].end > now]


def _first_hours(slots: tuple[Slot, ...], hours: float) -> tuple[Slot, ...]:
    """The leading ``slots`` that add up to ``hours``, or all of them when they add up to less."""
    taken: list[Slot] = []
    total = 0.0
    for slot in slots:
        taken.append(slot)
        total += slot.hours
        if total >= hours - 1e-9:
            break
    return tuple(taken)


def _announced(block: _Group, spans: tuple[tuple[datetime, datetime], ...], now: datetime) -> bool:
    """Whether ``block`` overlaps a span remembered within ``REMEMBER_FOR``.

    Overlap rather than an exact match, because a block's start and end move as the limit changes
    with the charge level and as prices enter and leave the window, and a block announced before
    the next day's prices are known was remembered only up to the end of the forecast. A long block
    in progress, such as a nearly empty car's, therefore gets a reminder at most once in
    ``REMEMBER_FOR``.
    """
    recent = now - REMEMBER_FOR
    return any(start < block.end and block.start < end and start > recent for start, end in spans)


def _mode(lp: Loadpoint, memory: Memory) -> str | None:
    """The mode the next plug-in would charge in.

    While the car is unplugged, evcc applies the charging point's default vehicle, if it has one,
    with that vehicle's mode, so the mode it shows is the one the next plug-in uses, Off included.
    Without a default vehicle it shows its default mode, often Off, and applies a car's own mode
    only once the car is recognised again; then the mode from the last connection counts.
    """
    if lp.vehicle or (lp.mode and lp.mode != "off"):
        return lp.mode or None
    return memory.last_connected_mode


def plan_reminder(
    lp: Loadpoint,
    window: Window,
    memory: Memory,
    params: Parameters,
    reminder: ReminderParameters,
    now: datetime,
) -> ReminderPlan:
    """Whether to announce a block of cheap hours now, wait for its reminder time, or let it go.

    The car is treated as connected in the mode the next plug-in would charge in (see
    :func:`_mode`), which must be Smart. The decision then gives the limit, and every slot at or
    below it is a slot the car would charge in. One reminder is outstanding at a time: none is
    sent until the last one has been answered by a plug-in or has passed. Blocks are handled in
    start order, so a later block waits for an earlier one. When the day's reminders are used up,
    the block is dropped rather than sent late.
    """
    mode = _mode(lp, memory)
    if mode is None:
        return ReminderPlan(ReminderAction.SKIP, "no plug-in has been seen yet")
    if mode != "smart":
        return ReminderPlan(ReminderAction.SKIP, f"the next plug-in would charge in {mode}")
    if is_muted(memory, reminder, now):
        assert memory.missed_since is not None  # a mute starts from a missed reminder
        return ReminderPlan(
            ReminderAction.SKIP,
            f"reminders muted: none answered since {_local(memory.missed_since, reminder)}; "
            "until the car is plugged in",
        )
    if any(deadline > now for deadline in memory.pending_reminders):
        return ReminderPlan(ReminderAction.SKIP, "the last reminder is still waiting for a plug-in")

    assumed = replace(lp, connected=True, mode="smart", charging=False)
    # A fresh memory keeps a pause, a pending write or a charge level of the connection that has
    # ended from deciding for the next one. It is plugged in now, so the urgency lookahead counts
    # from now.
    decision = decide(assumed, window, Memory(plugged_in_at=now, last_connected=True), params, now)
    if decision.limit is None or decision.soc is None or decision.energy_kwh is None:
        return ReminderPlan(ReminderAction.SKIP, decision.reason)

    capacity = params.capacity_kwh or lp.capacity_kwh or 0.0
    if decision.energy_kwh < reminder.min_charge_percent / 100 * capacity:
        return ReminderPlan(
            ReminderAction.SKIP, f"needs less than {reminder.min_charge_percent:g}% of the battery"
        )

    new = [
        g
        for g in cheap_blocks(window.slots, decision.limit, now)
        if not _announced(g, memory.reminded_blocks, now)
    ]
    if not new:
        return ReminderPlan(ReminderAction.SKIP, "no new cheap block ahead")

    first = new[0]
    # What the car gets in the cheap hours of the forecast. Hours past the forecast are not counted,
    # so this is a conservative figure. It is capped at the target, which is the energy needed.
    cheap_kwh = (
        sum(s.hours for s in window.future if s.price <= decision.limit)
        * charge_power_kw(assumed, params)
        * params.efficiency
    )
    capacity = params.capacity_kwh or lp.capacity_kwh or 0.0
    # The price of the hours the car would charge in: the block's hours still to come, as many as
    # the car needs to reach its target.
    needed = decision.energy_kwh / (charge_power_kw(assumed, params) * params.efficiency)
    ahead = _Group(_first_hours(tuple(slot for slot in first.slots if slot.end > now), needed))
    announcement = Announcement(
        start=first.start,
        end=first.end,
        price=ahead.price,
        soc=decision.soc,
        # An urgent charge aims at its target in the coming hours rather than the charge limit.
        expected_soc=decision.target_soc
        if decision.target_soc is not None
        else min(lp.limit_soc, decision.soc + cheap_kwh / capacity * 100),
        target=lp.limit_soc,
        currency=lp.currency,
    )
    due = reminder_due(first.start, reminder)
    if now < due:
        return ReminderPlan(
            ReminderAction.WAIT, f"reminder due at {_local(due, reminder)}", announcement, due
        )
    local_now = now.astimezone(reminder.zone)
    if in_quiet(local_now.time(), reminder.quiet_start, reminder.quiet_end):
        # Nothing is sent in quiet hours. The block is announced at their end if it has not ended
        # by then, as "plug in now" if it has begun.
        end = _quiet_end_after(local_now, reminder)
        return ReminderPlan(
            ReminderAction.WAIT, f"reminder due at {_local(end, reminder)}", announcement, end
        )
    used = (
        memory.reminders_sent if memory.reminders_day == _day(now, reminder.zone).isoformat() else 0
    )
    if used >= reminder.max_per_day:
        return ReminderPlan(ReminderAction.DROP, "the day's reminders are used up", announcement)
    return ReminderPlan(ReminderAction.SEND, "block due", announcement)


def _span(announcement: Announcement, now: datetime) -> tuple[datetime, datetime]:
    """The span remembered for a handled block.

    A block ahead is remembered as it is. A block already in progress is remembered from ``now``
    for at most ``REMEMBER_FOR``, so a block still in progress after that is announced again.
    """
    if announcement.start > now:
        return announcement.start, announcement.end
    return now, min(announcement.end, now + REMEMBER_FOR)


def _remembered(
    memory: Memory, announcement: Announcement, now: datetime
) -> tuple[tuple[datetime, datetime], ...]:
    """The spans remembered after ``announcement`` was handled, without those too old to count."""
    spans = (*memory.reminded_blocks, _span(announcement, now))
    return tuple(sorted({span for span in spans if span[0] > now - REMEMBER_FOR}))


def record_sent(
    memory: Memory, announcement: Announcement, now: datetime, reminder: ReminderParameters
) -> Memory:
    """The memory after the reminder for ``announcement`` was sent.

    The reminder is answered by a plug-in before the block starts, or, for a block already in
    progress, within ``lead`` of the reminder; otherwise it is missed.
    """
    day = _day(now, reminder.zone).isoformat()
    used = memory.reminders_sent if memory.reminders_day == day else 0
    start = announcement.start
    deadline = start if start > now else now + reminder.lead
    return replace(
        memory,
        reminded_blocks=_remembered(memory, announcement, now),
        reminders_day=day,
        reminders_sent=used + 1,
        pending_reminders=tuple(sorted({*memory.pending_reminders, deadline})),
    )


def is_muted(memory: Memory, reminder: ReminderParameters, now: datetime) -> bool:
    """Whether reminders have gone unanswered for ``auto_mute``, which zero turns off."""
    since = memory.missed_since
    return bool(reminder.auto_mute) and since is not None and now - since >= reminder.auto_mute


def settle(memory: Memory, connected: bool, now: datetime) -> Memory:
    """The memory with the reminders answered or missed by now.

    A plug-in answers every pending reminder and forgets that any were missed. The blocks handled
    stay remembered, so a block announced before a short plug-in is not announced again after it.
    While the car stays unplugged, a pending reminder whose deadline has passed is missed, and the
    first miss is when the reminders started going unanswered.
    """
    if connected:
        return replace(memory, pending_reminders=(), missed_since=None)
    missed = [s for s in memory.pending_reminders if s <= now]
    since = memory.missed_since
    if since is None and missed:
        since = min(missed)
    return replace(
        memory,
        pending_reminders=tuple(s for s in memory.pending_reminders if s > now),
        missed_since=since,
    )


def record_dropped(memory: Memory, announcement: Announcement, now: datetime) -> Memory:
    """The memory after the block of ``announcement`` was passed over without a reminder."""
    return replace(memory, reminded_blocks=_remembered(memory, announcement, now))


#: Currency symbols for the codes evcc reports most often; other codes are written after the amount.
_SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}


def _money(amount: float, currency: str | None) -> str:
    """An amount of ``currency`` for the message, with the sign first.

    Two decimals, or four below one cent (zero stays at two). Codes are shown in capitals.
    """
    sign = "-" if amount < 0 else ""
    size = abs(amount)
    text = f"{size:.4f}" if 0 < size < 0.01 else f"{size:.2f}"
    if currency is None:
        return f"{sign}{text}"
    code = currency.upper()
    symbol = _SYMBOLS.get(code)
    return f"{sign}{symbol}{text}" if symbol else f"{sign}{text} {code}"


def reminder_text(
    announcement: Announcement, now: datetime, reminder: ReminderParameters, dry_run: bool = False
) -> tuple[str, str]:
    """The title and body of the reminder for ``announcement``, as read in the zone of the reminder.

    In a dry run the message says so, since the tool does not set the limit and the car will not
    charge in the block because of it.
    """
    zone = reminder.zone
    start = announcement.start.astimezone(zone)
    today = _day(now, zone)
    if announcement.start <= now:
        lead = "Cheap charging hours have started. Plug in now. "
    else:
        lead = (
            f"Cheap charging hours {_when(start, today)} from {start:%H:%M}. Plug in before then. "
        )
    body = (
        f"{lead}"
        f"Car at {announcement.soc:.0f}%, expected to charge to about "
        f"{announcement.expected_soc:.0f}% (target {announcement.target:.0f}%). "
        f"Average price {_money(announcement.price, announcement.currency)}/kWh."
    )
    if dry_run:
        body += (
            " Dry run: this tool does not set evcc's limit, so the car will not charge in this"
            " block because of it."
        )
    return TITLE, body


def _when(start: datetime, today: date) -> str:
    """The day of a block starting at ``start`` (local), as the message says it."""
    if start.date() == today:
        return "tonight" if start.time() >= DUSK else "today"
    if start.date() == today + timedelta(days=1):
        # Only a block that starts after midnight is "tonight"; one in the morning is "tomorrow".
        return "tonight" if start.time() < DAWN else "tomorrow"
    return f"on {start.date().isoformat()}"
