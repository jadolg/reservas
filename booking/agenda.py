from datetime import time, timedelta
from math import ceil

from django.utils import timezone

from . import gcal
from .models import Appointment, Room, SpecialDay, WorkingHours
from .slots import _at, _merge, opening_hours


def appointments_between(start, end):
    return (
        Appointment.objects.filter(
            status__in=Appointment.ACTIVE, start__lt=end, end__gt=start
        )
        .select_related("service", "room", "customer")
        .order_by("start")
    )


def room_agendas(day):
    """One entry per room: its appointments, calendar blockers and the free time
    that can still be booked, in order."""
    midnight, next_midnight = _at(day, time(0)), _at(day + timedelta(days=1), time(0))
    weekly = list(WorkingHours.objects.all())
    special = list(SpecialDay.objects.between(day, day))
    try:
        blocked = _merge(gcal.busy_times(midnight, next_midnight))
    except gcal.CalendarError:
        blocked = []  # the page already warns about the broken connection
    booked = {room: [] for room in Room.objects.filter(active=True)}
    for appointment in appointments_between(midnight, next_midnight):
        booked.setdefault(appointment.room, []).append(appointment)

    now = timezone.now()
    bookable_from = now.replace(second=0, microsecond=0) + timedelta(
        minutes=-now.minute % 15
    )
    result = []
    for room, appointments in booked.items():
        hours = opening_hours(room, day, weekly, special)
        entries = [
            {"start": a.start, "end": a.end, "appointment": a} for a in appointments
        ]
        busy = _merge(
            blocked + [(a.start, a.end) for a in appointments if a.holds_time]
        )
        for opens, closes in hours:
            entries += [
                {"start": max(start, opens), "end": min(end, closes), "blocked": True}
                for start, end in blocked
                if start < closes and opens < end
            ]
            free = max(opens, bookable_from)
            for start, end in [*busy, (closes, closes)]:
                if free < min(start, closes):
                    entries.append({"start": free, "end": min(start, closes)})
                free = max(free, end)
        entries.sort(key=lambda entry: entry["start"])
        never_open = not any(rule.room_id in (None, room.pk) for rule in weekly)
        result.append(
            {
                "room": room,
                "hours": hours,
                "entries": entries,
                "never_open": never_open,
            }
        )
    return result


def timeline(agendas):
    """Place the entries on a common scale of full hours. Returns its labels and
    the position of the current time, or None when nothing happens that day."""
    spans = [span for agenda in agendas for span in agenda["hours"]]
    spans += [(e["start"], e["end"]) for a in agendas for e in a["entries"]]
    if not spans:
        return None
    hour = timedelta(hours=1)
    first = min(start for start, _end in spans).replace(minute=0)
    hours = ceil((max(end for _start, end in spans) - first) / hour)

    # Text, because a template would write the decimal point as a comma.
    def percent(length):
        return f"{length / (hours * hour) * 100:.3f}%"

    for agenda in agendas:
        for entry in agenda["entries"]:
            left = percent(entry["start"] - first)
            width = percent(entry["end"] - entry["start"])
            entry["style"] = f"left: {left}; width: {width}"
    now = timezone.now()
    return {
        "labels": [
            (first + offset * hour, percent(offset * hour))
            for offset in range(0, hours, ceil(hours / 6))
        ],
        "now": percent(now - first) if first <= now < first + hours * hour else None,
    }


def week(day):
    """The days from Monday to Sunday around a day, with their appointments."""
    monday = day - timedelta(days=day.weekday())
    days = {monday + timedelta(days=offset): 0 for offset in range(7)}
    for appointment in appointments_between(
        _at(monday, time(0)), _at(monday + timedelta(days=7), time(0))
    ):
        start = timezone.localdate(appointment.start)
        if start in days:
            days[start] += 1
    return days
