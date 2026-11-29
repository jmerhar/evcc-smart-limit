"""Plug-in reminders: a message to the owner when a cheap window is coming and the car is unplugged.

The tool charges the car only while it is plugged in. While it is unplugged, the same decision is
run as if it were connected, and every window it would charge in is announced, so the owner can
plug in before the window starts.

Pure, like :mod:`evcc_smart_limit.decide`: :func:`plan_reminder` says what to do, and
:func:`reminder_text` words the message. The controller does the sending.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum

from evcc_smart_limit.decide import Loadpoint, Memory, Parameters, charge_power_kw, decide
from evcc_smart_limit.prices import Slot, Window

#: Windows starting before this time of day belong to the night, and are announced in the evening.
NOON = time(12)
#: A block starting before this time of day, on the next day, is called "tonight" in the message.
DAWN = time(6)

#: The title of every reminder.
TITLE = "Cheap car charging coming up"


class ReminderAction(StrEnum):
    """What the controller does with a reminder plan."""

    SEND = "send"  # announce the window now
    WAIT = "wait"  # the window is known, but its reminder time has not come yet
    SKIP = "skip"  # nothing to announce, for the reason
    DROP = "drop"  # the window is passed over, because the day's reminders are used up


@dataclass(frozen=True)
class ReminderParameters:
    """The settings that shape the reminders. Times are wall-clock times in ``zone``."""

    #: The smallest energy to the charge limit worth a reminder, as a share of the battery.
    min_charge_percent: float = 5.0
    #: When the reminder for a window that starts before noon is due, on the evening before.
    evening: time = time(18)
    #: How long before a window starting at or after noon its reminder is due.
    lead: timedelta = timedelta(hours=3)
    #: No reminder is due between these times; one that falls inside is due at the end of the quiet.
    quiet_start: time = time(22)
    quiet_end: time = time(7)
    #: The most reminders sent on one local day.
    max_per_day: int = 2
    #: Missed reminders after which reminders stop until the car is plugged in; 0 never stops them.
    auto_mute_after: int = 2
    zone: tzinfo = UTC


@dataclass(frozen=True)
class Announcement:
    """A block of cheap hours the tool would charge in, and how far the car would get in it."""

    #: The block's start, which is also the time to plug in by.
    start: datetime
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
    """Consecutive slots, all at or below the limit, that form one block of cheap hours."""

    slots: tuple[Slot, ...]

    @property
    def start(self) -> datetime:
        return self.slots[0].start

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


def reminder_due(start: datetime, params: ReminderParameters) -> datetime:
    """When the reminder for a window starting at ``start`` is due.

    A window that starts before noon is announced on the evening before, when the next day's prices
    are published. Later windows are announced ``lead`` before they start. A time that falls in the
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


def cheap_windows(future: tuple[Slot, ...], limit: float, now: datetime) -> list[_Group]:
    """The runs of consecutive future slots priced at or below ``limit`` that start after ``now``.

    A slot in progress at ``now`` belongs to a window that has already begun, so it is not
    returned.
    """
    groups: list[list[Slot]] = []
    for slot in future:
        if slot.price > limit:
            continue
        if groups and groups[-1][-1].end == slot.start:
            groups[-1].append(slot)
        else:
            groups.append([slot])
    return [_Group(tuple(g)) for g in groups if g[0].start > now]


def plan_reminder(
    lp: Loadpoint,
    window: Window,
    memory: Memory,
    params: Parameters,
    reminder: ReminderParameters,
    now: datetime,
) -> ReminderPlan:
    """Whether to announce a block of cheap hours now, wait for its reminder time, or let it go.

    The car is treated as connected in Smart mode, the mode it had when it was last connected,
    since evcc reports Off while it is unplugged. The decision then gives the limit, and every
    slot at or below it is a slot the car would charge in. Blocks are handled in start order: only
    the first one that has not been announced is considered, so a later block waits for an
    earlier one. When the day's reminders are used up, the block is dropped rather than sent late.
    """
    if memory.last_connected_mode is None:
        return ReminderPlan(ReminderAction.SKIP, "no plug-in has been seen yet")
    if memory.last_connected_mode != "smart":
        return ReminderPlan(
            ReminderAction.SKIP,
            f"charging point was in {memory.last_connected_mode} when the car was last connected",
        )
    if is_muted(memory, reminder):
        return ReminderPlan(
            ReminderAction.SKIP,
            f"reminders muted after {memory.missed_reminders} missed; until the car is plugged in",
        )

    assumed = replace(lp, connected=True, mode="smart", charging=False)
    # A fresh memory keeps a pause or a pending write of the connection that has ended from
    # deciding for the next one; only the last known charge level carries over.
    fresh = Memory(last_soc=memory.last_soc, last_soc_at=memory.last_soc_at)
    decision = decide(assumed, window, fresh, params, now)
    if decision.limit is None or decision.soc is None or decision.energy_kwh is None:
        return ReminderPlan(ReminderAction.SKIP, decision.reason)

    capacity = params.capacity_kwh or lp.capacity_kwh or 0.0
    if decision.energy_kwh < reminder.min_charge_percent / 100 * capacity:
        return ReminderPlan(
            ReminderAction.SKIP, f"needs less than {reminder.min_charge_percent:g}% of the battery"
        )

    new = [
        g
        for g in cheap_windows(window.future, decision.limit, now)
        if g.start not in memory.reminded_starts
    ]
    if not new:
        return ReminderPlan(ReminderAction.SKIP, "no new cheap window ahead")

    first = new[0]
    # What the car gets in the cheap hours of the forecast. Hours past the forecast are not counted,
    # so this is a conservative figure. It is capped at the target, which is the energy needed.
    cheap_kwh = (
        sum(s.hours for s in window.future if s.price <= decision.limit)
        * charge_power_kw(assumed, params)
        * params.efficiency
    )
    capacity = params.capacity_kwh or lp.capacity_kwh or 0.0
    announcement = Announcement(
        start=first.start,
        price=first.price,
        soc=decision.soc,
        expected_soc=min(lp.limit_soc, decision.soc + cheap_kwh / capacity * 100),
        target=lp.limit_soc,
        currency=lp.currency,
    )
    due = reminder_due(first.start, reminder)
    if now < due:
        return ReminderPlan(
            ReminderAction.WAIT, f"reminder due at {due.isoformat()}", announcement, due
        )
    local_now = now.astimezone(reminder.zone)
    if in_quiet(local_now.time(), reminder.quiet_start, reminder.quiet_end):
        # Nothing is sent in quiet hours. The block is announced at their end if it has not
        # started by then, and is otherwise past its time and lapses.
        end = _quiet_end_after(local_now, reminder)
        return ReminderPlan(
            ReminderAction.WAIT, f"reminder due at {end.isoformat()}", announcement, end
        )
    used = (
        memory.reminders_sent if memory.reminders_day == _day(now, reminder.zone).isoformat() else 0
    )
    if used >= reminder.max_per_day:
        return ReminderPlan(ReminderAction.DROP, "the day's reminders are used up", announcement)
    return ReminderPlan(ReminderAction.SEND, "window due", announcement)


def _remembered(memory: Memory, start: datetime, now: datetime) -> tuple[datetime, ...]:
    """The window starts remembered after ``start`` was handled.

    Starts that began more than a day ago are forgotten: no window is considered once it has begun.
    """
    kept = (s for s in (*memory.reminded_starts, start) if s > now - timedelta(days=1))
    return tuple(sorted(set(kept)))


def record_sent(
    memory: Memory, start: datetime, now: datetime, reminder: ReminderParameters
) -> Memory:
    """The memory after a reminder for the window starting at ``start`` was sent."""
    day = _day(now, reminder.zone).isoformat()
    used = memory.reminders_sent if memory.reminders_day == day else 0
    return replace(
        memory,
        reminded_starts=_remembered(memory, start, now),
        reminders_day=day,
        reminders_sent=used + 1,
        pending_reminders=tuple(sorted({*memory.pending_reminders, start})),
    )


def is_muted(memory: Memory, reminder: ReminderParameters) -> bool:
    """Whether the missed reminders have reached ``auto_mute_after``, which 0 turns off."""
    return bool(reminder.auto_mute_after) and memory.missed_reminders >= reminder.auto_mute_after


def settle(memory: Memory, connected: bool, now: datetime) -> Memory:
    """The memory with the reminders answered or missed by now.

    A plug-in answers every pending reminder and clears the count of missed ones. While the car
    stays unplugged, a pending reminder whose window has begun is missed.
    """
    if connected:
        return replace(memory, pending_reminders=(), missed_reminders=0)
    began = [s for s in memory.pending_reminders if s <= now]
    return replace(
        memory,
        pending_reminders=tuple(s for s in memory.pending_reminders if s > now),
        missed_reminders=memory.missed_reminders + len(began),
    )


def record_dropped(memory: Memory, start: datetime, now: datetime) -> Memory:
    """The memory after the window starting at ``start`` was passed over without a reminder."""
    return replace(memory, reminded_starts=_remembered(memory, start, now))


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
    charge in the window because of it.
    """
    zone = reminder.zone
    start = announcement.start.astimezone(zone)
    today = _day(now, zone)
    if start.date() == today:
        when = "today"
    elif start.date() == today + timedelta(days=1):
        # Only a block that starts after midnight is "tonight"; one in the morning is "tomorrow".
        when = "tonight" if start.time() < DAWN else "tomorrow"
    else:
        when = f"on {start.date().isoformat()}"
    body = (
        f"Cheap charging hours {when} from {start:%H:%M}. Plug in before then. "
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
