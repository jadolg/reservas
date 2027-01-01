"""Finds the upcoming appointments that a change of the settings makes impossible."""

from itertools import repeat

from django.utils import timezone

from .models import Appointment, Service, SpecialDay, WorkingHours
from .slots import opening_hours


def check_upcoming():
    """Return {appointment: checks}. Comparing the checks from before and after a
    change, instead of only looking at the result, spares the appointments that
    the manager booked outside the normal hours on purpose."""
    weekly = list(WorkingHours.objects.all())
    special = list(SpecialDay.objects.between(timezone.localdate()))
    places = set(Service.rooms.through.objects.values_list("service_id", "room_id"))
    result = {}
    for appointment in Appointment.objects.filter(
        status__in=Appointment.ACTIVE, start__gt=timezone.now()
    ).select_related("service", "room", "customer"):
        room = appointment.room
        day = timezone.localdate(appointment.start)
        fits = any(
            opens <= appointment.start and appointment.end <= closes
            for opens, closes in opening_hours(room, day, weekly, special)
        )
        is_special = any(
            rule.covers(day)
            and (not rule.room_ids or room.pk in rule.room_ids)
            for rule in special
        )
        result[appointment] = (
            appointment.customer.is_active,
            appointment.service.active,
            room.active,
            (appointment.service_id, room.pk) in places,
            fits or not is_special,
            fits or is_special,
        )
    return result


def made_impossible(before, after):
    return sorted(
        (
            appointment
            for appointment, checks in after.items()
            if any(
                was and not still
                for was, still in zip(before.get(appointment, repeat(True)), checks)
            )
        ),
        key=lambda appointment: (appointment.start, appointment.pk),
    )
