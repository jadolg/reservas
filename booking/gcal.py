"""Google Calendar: busy times block bookings, appointments are added to a calendar
of their own."""

import logging
from datetime import datetime
from urllib.parse import quote, urlencode

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from django.utils import timezone, translation

from .models import Appointment, Business, CalendarConnection
from .notifications import notify_calendar_disconnected

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"
# With access to the events of other calendars, Google warns that it has not
# verified the app.
SCOPES = (
    "https://www.googleapis.com/auth/calendar.app.created "
    "https://www.googleapis.com/auth/calendar.events.freebusy "
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
)
CALENDAR_NAME = "Reservas"
TOKEN_CACHE_KEY = "gcal-access-token"
TIMEOUT = 10


class CalendarError(Exception):
    pass


def redirect_uri():
    return settings.SITE_URL + reverse("admin:calendar_callback")


def authorization_url(state):
    return f"{AUTH_URL}?" + urlencode(
        {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "scope": SCOPES,
            "state": state,
            # Both are needed to receive a refresh token every time.
            "access_type": "offline",
            "prompt": "consent",
        }
    )


def _token_request(**data):
    try:
        response = requests.post(
            TOKEN_URL,
            data={
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                **data,
            },
            timeout=TIMEOUT,
        )
        result = response.json()
    except requests.RequestException as error:
        raise CalendarError(f"Google is not reachable: {error}") from error
    if not response.ok:
        raise CalendarError(result.get("error", f"HTTP {response.status_code}"))
    return result


def connect(code):
    token = _token_request(
        grant_type="authorization_code", code=code, redirect_uri=redirect_uri()
    )
    # Google lets people untick single permissions on its consent page.
    if not set(SCOPES.split()) <= set(token.get("scope", "").split()):
        raise CalendarError("Not all calendar permissions were granted")
    cache.delete(TOKEN_CACHE_KEY)
    connection = CalendarConnection.objects.first() or CalendarConnection(
        busy_calendars=["primary"]
    )
    connection.refresh_token = token["refresh_token"]
    connection.last_error = ""
    connection.calendar_id = _own_calendar(connection)
    # Keep the chosen calendars, unless this is another account without them.
    available = {calendar for calendar, _name in list_calendars(connection)}
    connection.busy_calendars = [
        calendar for calendar in connection.busy_calendars if calendar in available
    ]
    connection.save()


def disconnect(connection):
    cache.delete(TOKEN_CACHE_KEY)
    try:
        requests.post(
            REVOKE_URL, data={"token": connection.refresh_token}, timeout=TIMEOUT
        )
    except requests.RequestException:
        log.warning("Could not revoke the Google token", exc_info=True)


def _record_error(connection, message, disconnected=False):
    # update() because save() marks every appointment for a new sync.
    changed = (
        CalendarConnection.objects.filter(pk=connection.pk)
        .exclude(last_error=message)
        .update(last_error=message)
    )
    if changed and disconnected:
        notify_calendar_disconnected()


def _access_token(connection):
    # The refresh token is part of the entry so that other processes do not
    # keep using the previous account after a reconnect.
    cached = cache.get(TOKEN_CACHE_KEY)
    if cached and cached[0] == connection.refresh_token:
        return cached[1]
    try:
        token = _token_request(
            grant_type="refresh_token", refresh_token=connection.refresh_token
        )
    except CalendarError as error:
        _record_error(connection, str(error), disconnected=str(error) == "invalid_grant")
        raise
    cache.set(
        TOKEN_CACHE_KEY,
        (connection.refresh_token, token["access_token"]),
        token["expires_in"] - 60,
    )
    return token["access_token"]


def _call(connection, method, path, ok=(), **kwargs):
    token = _access_token(connection)
    try:
        response = requests.request(
            method,
            API + path,
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as error:
        _record_error(connection, f"Google is not reachable: {error}")
        raise CalendarError(str(error)) from error
    if not response.ok and response.status_code not in ok:
        if response.status_code == 401:
            cache.delete(TOKEN_CACHE_KEY)
        message = f"HTTP {response.status_code}: {response.text[:300]}"
        _record_error(connection, message)
        raise CalendarError(message)
    if connection.last_error:
        _record_error(connection, "")
    return response


def _calendar_list(connection):
    return _call(
        connection, "GET", "/users/me/calendarList", params={"maxResults": 250}
    ).json().get("items", [])


def list_calendars(connection):
    """(id, name) of each calendar that can block time."""
    return [
        # "primary" and the address are the same calendar.
        (
            "primary" if item.get("primary") else item["id"],
            item.get("summaryOverride") or item["summary"],
        )
        for item in _calendar_list(connection)
        # Our appointments occupy one room, not the whole place.
        if item["id"] != connection.calendar_id
    ]


def _own_calendar(connection):
    """The id of the calendar for appointments, which is created if necessary."""
    for item in _calendar_list(connection):
        # The address tells apart several sites that use the same account.
        if item.get("description") == settings.SITE_URL:
            path = f"/calendars/{quote(item['id'], safe='')}"
            if _call(connection, "GET", path, ok=(403, 404)).ok:
                return item["id"]
    calendar = {
        "summary": CALENDAR_NAME,
        "description": settings.SITE_URL,
        "timeZone": settings.TIME_ZONE,
    }
    return _call(connection, "POST", "/calendars", json=calendar).json()["id"]


def _events_path(calendar_id):
    return f"/calendars/{quote(calendar_id, safe='')}/events"


def busy_times(start, end, fresh=False):
    """Blockers in the chosen calendars as (start, end) pairs."""
    connection = CalendarConnection.objects.first()
    if connection is None or not connection.busy_calendars:
        return []
    calendars = sorted(connection.busy_calendars)
    key = f"gcal-busy-{hash((*calendars, start, end))}"
    if not fresh and (cached := cache.get(key)) is not None:
        return cached
    query = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "items": [{"id": calendar} for calendar in calendars],
    }
    answers = _call(connection, "POST", "/freeBusy", json=query).json()["calendars"]
    errors = {name: a["errors"] for name, a in answers.items() if a.get("errors")}
    if errors or len(answers) < len(calendars):
        message = f"Busy times are missing: {errors}"
        _record_error(connection, message)
        raise CalendarError(message)
    busy = [
        (datetime.fromisoformat(block["start"]), datetime.fromisoformat(block["end"]))
        for answer in answers.values()
        for block in answer["busy"]
    ]
    cache.set(key, busy, 60)
    return busy


def _push(connection, appointment):
    path = _events_path(connection.calendar_id)
    event_id = appointment.uid.hex
    if appointment.event_calendar not in ("", connection.calendar_id):
        # 403 and 404 also mean a calendar of an account used before.
        old_path = _events_path(appointment.event_calendar)
        _call(connection, "DELETE", f"{old_path}/{event_id}", ok=(403, 404, 410))
    if not appointment.holds_time:
        # 404 and 410: it never got there or is already gone.
        _call(connection, "DELETE", f"{path}/{event_id}", ok=(404, 410))
        return
    customer = appointment.customer
    title = f"{appointment.service} – {customer.get_full_name() or customer.email}"
    if appointment.status == Appointment.Status.PENDING:
        title = f"[{appointment.get_status_display()}] {title}"
    event = {
        "id": event_id,
        "status": "confirmed",
        "summary": title,
        "location": str(appointment.room),
        "description": "\n".join(
            filter(
                None,
                [
                    customer.email,
                    customer.phone,
                    appointment.notes,
                    settings.SITE_URL
                    + reverse(
                        "admin:booking_appointment_change", args=[appointment.pk]
                    ),
                ],
            )
        ),
        "start": {"dateTime": appointment.start.isoformat()},
        "end": {"dateTime": appointment.end.isoformat()},
        "extendedProperties": {"private": {"reservas": "1"}},
    }
    # Choosing the event id ourselves makes a retry update the same event.
    response = _call(connection, "PUT", f"{path}/{event_id}", ok=(404,), json=event)
    if response.status_code == 404:
        response = _call(connection, "POST", path, ok=(404,), json=event)
    if response.status_code == 404:
        # The calendar was deleted in Google. Saving also sends the other
        # appointments again.
        connection.calendar_id = _own_calendar(connection)
        connection.save(update_fields=["calendar_id"])
        _call(connection, "POST", _events_path(connection.calendar_id), json=event)


def push_changes():
    connection = CalendarConnection.objects.first()
    dirty = Appointment.objects.filter(calendar_dirty=True, end__gte=timezone.now())
    if connection is None or not dirty.exists():
        return
    try:
        _access_token(connection)
    except CalendarError:
        return
    language = Business.get().default_language
    for pk in list(dirty.order_by("pk").values_list("pk", flat=True)):
        # The lock keeps a change made during the request from being marked as
        # synced.
        with transaction.atomic(), translation.override(language):
            appointment = (
                dirty.select_for_update(skip_locked=True).filter(pk=pk).first()
            )
            if appointment is None:
                continue
            # Read again: it may have been changed since the last appointment.
            connection = CalendarConnection.objects.first()
            if connection is None:
                return
            try:
                _push(connection, appointment)
            except CalendarError as error:
                log.warning("Calendar sync of appointment %s: %s", pk, error)
                continue
            Appointment.objects.filter(pk=pk).update(
                calendar_dirty=False, event_calendar=connection.calendar_id
            )
