from collections import defaultdict
from datetime import UTC, datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from . import gcal
from .models import Appointment, Business, SpecialDay, User, WorkingHours
from .notifications import notify_manager


class SlotTaken(Exception):
    pass


class LimitReached(Exception):
    pass


def _at(day, moment):
    """Local wall time as UTC, so that adding minutes stays correct on the days
    the clock changes."""
    local = datetime.combine(day, moment, tzinfo=timezone.get_default_timezone())
    return local.astimezone(UTC)


def _merge(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def opening_hours(room, day, weekly, special):
    """The most specific rule wins: special day for the room, special day for
    all rooms, hours of the room, general hours. Of the special days, those of
    this year win over those of every year."""
    today = [s for s in special if s.covers(day)]
    for rules in (
        [
            s
            for s in today
            if s.repeats == yearly
            and (room.pk in s.room_ids if own_room else not s.room_ids)
        ]
        for own_room in (True, False)
        for yearly in (False, True)
    ):
        if rules:
            if any(rule.opens is None for rule in rules):
                return []
            break
    else:
        own = [hours for hours in weekly if hours.room_id == room.pk]
        general = [hours for hours in weekly if hours.room_id is None]
        rules = [h for h in own or general if day.weekday() in h.weekdays]
    return _merge(
        (
            _at(day, rule.opens),
            _at(day + timedelta(days=rule.closes == time(0)), rule.closes),
        )
        for rule in rules
    )


def free_slots(service, first_day, last_day, fresh=False, staff=False, room=None):
    """Return {day: {start: [free rooms]}} with an entry for every day.

    The notice and the booking window are only for customers. With a room, its free
    times, also when the service does not normally take place there."""
    business = Business.get()
    now = timezone.now()
    earliest, latest_day = now, last_day
    if not staff:
        earliest += timedelta(hours=business.booking_notice_hours)
        latest_day = timezone.localdate() + timedelta(days=business.booking_window_days)
    duration = timedelta(minutes=service.duration_minutes)
    step = timedelta(minutes=business.slot_minutes)

    range_start = _at(first_day, time(0))
    range_end = _at(last_day + timedelta(days=1), time(0))
    rooms = [room] if room else list(service.rooms.filter(active=True))
    weekly = list(WorkingHours.objects.all())
    special = list(SpecialDay.objects.between(first_day, last_day))
    blocked = gcal.busy_times(range_start, range_end, fresh=fresh)
    booked = defaultdict(list)
    for room_id, start, end in Appointment.objects.filter(
        holds_time=True, start__lt=range_end, end__gt=range_start
    ).values_list("room_id", "start", "end"):
        booked[room_id].append((start, end))

    result = {}
    for offset in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        slots = defaultdict(list)
        midnight, next_midnight = _at(day, time(0)), _at(day + timedelta(1), time(0))
        for room in rooms if day <= latest_day else []:
            busy = [
                (busy_start, busy_end)
                for busy_start, busy_end in blocked + booked[room.pk]
                if busy_start < next_midnight and midnight < busy_end
            ]
            for start, closes in opening_hours(room, day, weekly, special):
                while start + duration <= closes:
                    end = start + duration
                    if start >= earliest and not any(
                        busy_start < end and start < busy_end
                        for busy_start, busy_end in busy
                    ):
                        slots[start].append(room)
                    start += step
        result[day] = dict(sorted(slots.items()))
    return result


def by_part_of_day(starts):
    times = {_("Morning"): [], _("Afternoon"): []}
    morning, afternoon = times.values()
    for start in starts:
        (morning if timezone.localtime(start).hour < 12 else afternoon).append(start)
    return times


@transaction.atomic
def _reserve(customer, service, start, notes, rooms):
    # Locked, so that bookings sent at the same time cannot pass the limit together.
    customer = User.objects.select_for_update().get(pk=customer.pk)
    status = Appointment.Status
    # Sent twice: a request that does not take the time would be stored twice.
    same = customer.appointments.filter(
        service=service, start=start, status=status.PENDING, holds_time=False
    ).first()
    if same:
        return same
    if customer.at_booking_limit:
        raise LimitReached
    for room in rooms:
        try:
            with transaction.atomic():
                appointment = Appointment.objects.create(
                    customer=customer,
                    service=service,
                    room=room,
                    start=start,
                    notes=notes,
                    booked_online=True,
                    status=status.PENDING
                    if service.requires_approval or customer.requires_approval
                    else status.CONFIRMED,
                )
                notify_manager(appointment)
                return appointment
        except IntegrityError:
            # Somebody else booked this room since we checked: the database
            # constraint refused it, so try the next room.
            continue
    raise SlotTaken


def book(customer, service, start, notes=""):
    """Reserve the first free room for a customer on the site.

    Raises SlotTaken, LimitReached or gcal.CalendarError."""
    day = timezone.localdate(start)
    rooms = free_slots(service, day, day, fresh=True)[day].get(start, [])
    return _reserve(customer, service, start, notes, rooms)


def free_rooms(appointment):
    """Other rooms where it could take place at the same time."""
    start, end = appointment.start, appointment.end
    taken = (
        Appointment.objects.filter(holds_time=True, start__lt=end, end__gt=start)
        .exclude(pk=appointment.pk)
        .values("room")
    )
    day = timezone.localdate(start)
    weekly = list(WorkingHours.objects.all())
    special = list(SpecialDay.objects.between(day, day))
    rooms = appointment.service.rooms.filter(active=True)
    return [
        room
        for room in rooms.exclude(pk__in=taken).exclude(pk=appointment.room_id)
        if any(
            opens <= start and end <= closes
            for opens, closes in opening_hours(room, day, weekly, special)
        )
    ]


def room_to_confirm(appointment):
    """Its room or, when that was taken meanwhile, another one for the service."""
    taken = Appointment.objects.filter(
        room=appointment.room,
        holds_time=True,
        start__lt=appointment.end,
        end__gt=appointment.start,
    ).exclude(pk=appointment.pk)
    if appointment.holds_time or not taken.exists():
        return appointment.room
    return next(iter(free_rooms(appointment)), None)


def confirm(appointment):
    """Raises SlotTaken or gcal.CalendarError."""
    if not appointment.holds_time:
        room = room_to_confirm(appointment)
        if room is None or gcal.busy_times(
            appointment.start, appointment.end, fresh=True
        ):
            raise SlotTaken
        appointment.room = room
    appointment.status = Appointment.Status.CONFIRMED
    appointment.decline_reason = ""
    try:
        with transaction.atomic():
            appointment.save()
    except IntegrityError:
        raise SlotTaken from None
