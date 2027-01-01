"""Google Calendar: busy times block bookings, appointments appear as events."""

import logging
from datetime import UTC, date, datetime, time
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
SCOPES = (
    "https://www.googleapis.com/auth/calendar.events "
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
)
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
    connection = CalendarConnection.objects.first() or CalendarConnection()
    connection.refresh_token = token["refresh_token"]
    connection.last_error = ""
    # Keep the chosen calendars, unless this is another account without them.
    available = {calendar for calendar, _name, _writable in list_calendars(connection)}
    if connection.calendar_id not in available:
        connection.calendar_id = "primary"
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


def list_calendars(connection):
    """(id, name, whether events can be added) of each calendar."""
    response = _call(
        connection,
        "GET",
        "/users/me/calendarList",
        params={"minAccessRole": "reader", "maxResults": 250},
    )
    return [
        # "primary" and the address are the same calendar.
        (
            "primary" if item.get("primary") else item["id"],
            item.get("summaryOverride") or item["summary"],
            item["accessRole"] in ("writer", "owner"),
        )
        for item in response.json().get("items", [])
    ]


def _events_path(calendar_id):
    return f"/calendars/{quote(calendar_id, safe='')}/events"


def _moment(value):
    if "dateTime" in value:
        return datetime.fromisoformat(value["dateTime"]).astimezone(UTC)
    midnight = datetime.combine(date.fromisoformat(value["date"]), time(0))
    return timezone.make_aware(midnight, timezone.get_default_timezone()).astimezone(
        UTC
    )


def _blocks(event):
    ours = event.get("extendedProperties", {}).get("private", {}).get("reservas")
    declined = any(
        guest.get("self") and guest.get("responseStatus") == "declined"
        for guest in event.get("attendees", [])
    )
    return not (
        ours
        or declined
        or event.get("status") == "cancelled"
        or event.get("transparency") == "transparent"
        or event.get("eventType") in ("workingLocation", "birthday")
    )


def busy_times(start, end, fresh=False):
    """Blockers in the chosen calendars as (start, end) pairs. Our own events are
    left out: they occupy one room, not the whole place."""
    connection = CalendarConnection.objects.first()
    if connection is None:
        return []
    calendars = sorted({connection.calendar_id, *connection.busy_calendars})
    key = f"gcal-busy-{hash((*calendars, start, end))}"
    if not fresh and (cached := cache.get(key)) is not None:
        return cached
    busy = [
        (_moment(event["start"]), _moment(event["end"]))
        for calendar in calendars
        for event in _events(connection, calendar, start, end)
        if _blocks(event)
    ]
    cache.set(key, busy, 60)
    return busy


def _events(connection, calendar_id, start, end):
    params = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "singleEvents": "true",
        "maxResults": 2500,
    }
    while True:
        data = _call(
            connection, "GET", _events_path(calendar_id), params=params
        ).json()
        yield from data.get("items", [])
        if not data.get("nextPageToken"):
            return
        params = {**params, "pageToken": data["nextPageToken"]}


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
        _call(connection, "POST", path, json=event)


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
