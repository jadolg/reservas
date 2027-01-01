import re
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from . import gcal
from .models import (
    Appointment,
    Business,
    CalendarConnection,
    Notification,
    Room,
    Service,
    SpecialDay,
    User,
    WorkingHours,
)
from .notifications import send_due
from .slots import LimitReached, SlotTaken, book, confirm, free_slots

BERLIN = ZoneInfo("Europe/Berlin")
# A Monday. "Now" is the Friday before.
MONDAY = date(2027, 3, 15)
NOW = datetime(2027, 3, 12, 9, tzinfo=UTC)
ALL_DAYS = list(range(7))
GOOGLE = {
    "google": {
        **settings.SOCIALACCOUNT_PROVIDERS.get("google", {}),
        "APPS": [{"client_id": "id", "secret": "secret"}],
        "EMAIL_AUTHENTICATION": True,
        "EMAIL_AUTHENTICATION_AUTO_CONNECT": True,
    }
}

# What the page of a room sends about its working hours when there are none.
NO_HOURS = {
    "workinghours_set-TOTAL_FORMS": 0,
    "workinghours_set-INITIAL_FORMS": 0,
}


def at(hour, minute=0, day=MONDAY):
    return datetime.combine(day, time(hour, minute), tzinfo=BERLIN)


@override_settings(
    TIME_ZONE="Europe/Berlin",
    LANGUAGE_CODE="en",
    SITE_URL="http://test",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class Base(TestCase):
    def setUp(self):
        cache.clear()
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.business = Business.get()
        self.business.email = "boss@example.com"
        self.business.save()
        self.red, self.blue = (Room.objects.create(name=n) for n in ("Red", "Blue"))
        self.service = Service.objects.create(
            name_en="Massage", name_es="Masaje", duration_minutes=60, price=50
        )
        self.service.rooms.add(self.red)
        WorkingHours.objects.create(
            weekdays=[0, 1, 2, 3, 4], opens=time(9), closes=time(12)
        )
        self.ana = User.objects.create_user("Ana@Example.com", "pw", language="es")
        self.boss = User.objects.create_superuser("root@example.com", "pw")

    def times(self, day=MONDAY, service=None):
        slots = free_slots(service or self.service, day, day)[day]
        return [f"{timezone.localtime(start):%H:%M}" for start in slots]

    def google_login(self, email, next_url=""):
        """Go through the whole sign-in, with Google's answers replaced."""
        page = self.client.get(f"{reverse('account_login')}?next={quote(next_url)}")
        action = re.search(r'action="(/accounts/google/[^"]+)"', page.content.decode())
        answer = self.client.post(unescape(action[1]))
        state = parse_qs(urlsplit(answer.url).query)["state"][0]

        def complete_login(adapter, request, app, token, **kwargs):
            person = {
                "sub": email,
                "email": email,
                "email_verified": True,
                "given_name": "New",
                "family_name": "Person",
            }
            return adapter.get_provider().sociallogin_from_response(request, person)

        oauth2 = "allauth.socialaccount.providers.oauth2.client.OAuth2Client"
        google = "allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter"
        with (
            patch(f"{oauth2}.get_access_token", return_value={"access_token": "t"}),
            patch(f"{google}.complete_login", complete_login),
        ):
            return self.client.get(
                reverse("google_callback"), {"state": state, "code": "c"}
            )

    def ticked(self, page, name):
        boxes = re.findall(rf'<input[^>]*name="{name}"[^>]*>', page.content.decode())
        # Not the "checked:" of the style classes.
        return [bool(re.search(r"\schecked[\s>]", box)) for box in boxes]

    def connect_calendar(self):
        return_value = CalendarConnection(
            refresh_token="refresh", calendar_id="own", busy_calendars=["primary"]
        )
        return_value.save()
        return return_value


class SlotTests(Base):
    def test_weekly_hours(self):
        self.assertEqual(self.times(), ["09:00", "09:30", "10:00", "10:30", "11:00"])
        self.assertEqual(self.times(MONDAY + timedelta(days=5)), [])

    def test_break_and_adjacent_hours(self):
        WorkingHours.objects.all().delete()
        for opens, closes in ((9, 10), (10, 11), (13, 14)):
            WorkingHours.objects.create(
                weekdays=ALL_DAYS, opens=time(opens), closes=time(closes)
            )
        self.assertEqual(self.times(), ["09:00", "09:30", "10:00", "13:00"])

    def test_closing_at_midnight(self):
        WorkingHours.objects.all().delete()
        WorkingHours.objects.create(weekdays=[0], opens=time(22), closes=time(0))
        self.assertEqual(self.times(), ["22:00", "22:30", "23:00"])

    def test_room_hours_replace_general_hours(self):
        WorkingHours.objects.create(
            weekdays=[1], opens=time(15), closes=time(16), room=self.red
        )
        self.assertEqual(self.times(), [])
        self.assertEqual(self.times(MONDAY + timedelta(days=1)), ["15:00"])

    def test_special_days(self):
        closed = SpecialDay.objects.create(first_day=MONDAY)
        self.assertEqual(self.times(), [])
        evening = SpecialDay.objects.create(
            first_day=MONDAY, opens=time(18), closes=time(19)
        )
        evening.rooms.set([self.red, self.blue])
        self.assertEqual(self.times(), ["18:00"])
        closed.delete()
        saturday = MONDAY + timedelta(days=5)
        SpecialDay.objects.create(first_day=saturday, opens=time(10), closes=time(11))
        self.assertEqual(self.times(saturday), ["10:00"])

    def test_special_day_every_year(self):
        def covered(first, last, *days):
            special = SpecialDay(first_day=first, last_day=last, repeats=True)
            return [special.covers(day) for day in days]

        christmas = date(2027, 12, 25)
        self.assertEqual(
            covered(
                christmas,
                christmas,
                date(2026, 12, 25),
                christmas,
                date(2030, 12, 25),
                date(2030, 12, 26),
            ),
            [True, True, True, False],
        )
        self.assertEqual(
            covered(
                date(2027, 12, 24),
                date(2028, 1, 2),
                date(2027, 1, 1),
                date(2028, 1, 2),
                date(2030, 1, 1),
                date(2030, 1, 3),
                date(2030, 12, 24),
            ),
            [True, True, True, False, True],
        )
        self.assertEqual(
            str(SpecialDay(first_day=christmas, last_day=christmas, repeats=True)),
            "December 25",
        )
        yearly = SpecialDay.objects.create(first_day=date(2035, 3, 15), repeats=True)
        self.assertEqual(self.times(), [])
        # An exception in one year, also when it is only for everybody.
        SpecialDay.objects.create(first_day=MONDAY, opens=time(10), closes=time(11))
        self.assertEqual(self.times(), ["10:00"])
        yearly.rooms.add(self.red)
        self.assertEqual(self.times(), [])
        yearly.last_day = date(2036, 3, 15)
        with self.assertRaises(ValidationError):
            yearly.clean()

    def test_clock_change(self):
        WorkingHours.objects.all().delete()
        WorkingHours.objects.create(weekdays=[6], opens=time(1), closes=time(5))
        # 2:00 to 3:00 does not exist on this day.
        self.assertEqual(
            self.times(date(2027, 3, 28)), ["01:00", "01:30", "03:00", "03:30", "04:00"]
        )

    def test_notice_and_window(self):
        self.business.booking_notice_hours = 72
        self.business.save()
        self.assertEqual(self.times(), ["10:00", "10:30", "11:00"])
        self.business.booking_window_days = 2
        self.business.save()
        self.assertEqual(self.times(), [])

    def test_booked_room_is_not_offered(self):
        book(self.ana, self.service, at(10))
        self.assertEqual(self.times(), ["09:00", "11:00"])
        self.service.rooms.add(self.blue)
        self.assertEqual(len(self.times()), 5)

    def test_inactive_room_is_not_offered(self):
        Room.objects.update(active=False)
        self.assertEqual(self.times(), [])


class BookingTests(Base):
    def test_uses_all_rooms_then_refuses(self):
        self.service.rooms.add(self.blue)
        rooms = {book(self.ana, self.service, at(9)).room for _ in range(2)}
        self.assertEqual(rooms, {self.red, self.blue})
        with self.assertRaises(SlotTaken):
            book(self.ana, self.service, at(9))

    def test_refuses_times_that_were_not_offered(self):
        for start in (at(9, 10), at(20), at(9, day=MONDAY + timedelta(days=5))):
            with self.assertRaises(SlotTaken):
                book(self.ana, self.service, start)

    def test_lost_race_uses_the_next_room(self):
        self.service.rooms.add(self.blue)
        stale = free_slots(self.service, MONDAY, MONDAY)
        first = book(self.ana, self.service, at(9))
        with patch("booking.slots.free_slots", return_value=stale):
            second = book(self.ana, self.service, at(9))
            self.assertNotEqual(first.room, second.room)
            with self.assertRaises(SlotTaken):
                book(self.ana, self.service, at(9))

    def test_database_refuses_overlap(self):
        book(self.ana, self.service, at(9))
        values = {"customer": self.ana, "service": self.service, "room": self.red}
        with self.assertRaises(IntegrityError), transaction.atomic():
            Appointment.objects.create(start=at(9, 30), **values)
        Appointment.objects.create(start=at(9, 30), status="cancelled", **values)
        Appointment.objects.create(start=at(10), **values)

    def request_time(self, customer=None, start=None):
        self.service.requires_approval = True
        self.service.requests_hold_time = False
        self.service.save()
        return book(customer or self.ana, self.service, start or at(9))

    def test_who_decides_if_requests_take_the_time(self):
        self.service.requires_approval = True
        for business, service, holds in (
            (True, None, True),
            (False, None, False),
            (True, False, False),
            (False, True, True),
        ):
            with self.subTest(business=business, service=service):
                self.business.requests_hold_time = business
                self.business.save()
                self.service.requests_hold_time = service
                self.service.save()
                appointment = book(self.ana, self.service, at(9))
                self.assertEqual(appointment.holds_time, holds)
                self.assertEqual("09:00" in self.times(), not holds)
                appointment.status = "cancelled"
                appointment.save()
                self.assertFalse(appointment.holds_time)
                self.assertIn("09:00", self.times())

    def test_without_approval_the_time_is_always_taken(self):
        self.service.requests_hold_time = False
        self.service.save()
        self.assertTrue(book(self.ana, self.service, at(9)).holds_time)
        self.assertNotIn("09:00", self.times())

    def test_requests_for_the_same_time(self):
        first = self.request_time()
        self.assertEqual(self.request_time(), first)
        second, third = self.request_time(self.boss), self.request_time(
            User.objects.create_user("eva@example.com")
        )
        self.assertEqual({second.room, third.room}, {self.red})
        confirm(first)
        self.assertEqual((first.status, first.holds_time), ("confirmed", True))
        self.assertNotIn("09:00", self.times())
        with self.assertRaises(SlotTaken):
            confirm(second)
        second.refresh_from_db()
        self.assertEqual(second.status, "pending")
        self.service.rooms.add(self.blue)
        confirm(second)
        self.assertEqual(second.room, self.blue)
        with self.assertRaises(SlotTaken):
            confirm(third)

    def test_a_setting_changed_later_keeps_what_was_promised(self):
        appointment = self.request_time()
        self.service.requests_hold_time = True
        self.service.save()
        appointment = Appointment.objects.get(pk=appointment.pk)
        appointment.notes = "x"
        appointment.save()
        self.assertFalse(appointment.holds_time)

    def test_price_is_kept(self):
        appointment = book(self.ana, self.service, at(9))
        self.service.price = 99
        self.service.save()
        appointment.refresh_from_db()
        appointment.save()
        self.assertEqual((appointment.price, appointment.currency), (50, "EUR"))


class NotificationTests(Base):
    def sent_to(self, address):
        messages = Notification.objects.filter(to=address).order_by("pk")
        return list(messages.values_list("subject", flat=True))

    def test_approval_in_the_customers_language(self):
        self.service.requires_approval = True
        self.service.save()
        appointment = book(self.ana, self.service, at(9))
        self.assertEqual(appointment.status, "pending")
        self.assertEqual(self.sent_to(self.boss.email), ["New booking to approve"])
        appointment.status = "confirmed"
        appointment.save()
        appointment.save()
        self.assertEqual(
            self.sent_to("ana@example.com"),
            ["Hemos recibido tu solicitud de reserva", "Tu cita está confirmada"],
        )
        body = Notification.objects.filter(to="ana@example.com").first().body
        self.assertIn("Masaje", body)
        self.assertIn("lunes", body.lower())
        self.assertIn("09:00–10:00", body)

    def test_moving_an_appointment(self):
        appointment = book(self.ana, self.service, at(9))
        appointment.start = at(10)
        appointment.save()
        self.assertEqual(self.sent_to("ana@example.com")[-1], "Tu cita ha cambiado")

    def test_failed_email_is_retried(self):
        book(self.ana, self.service, at(9))
        with patch("booking.notifications._send", side_effect=OSError("down")):
            send_due()
        message = Notification.objects.get(to="ana@example.com")
        self.assertEqual((message.attempts, message.error), (1, "down"))
        send_due()
        self.assertEqual(len(mail.outbox), 0)
        Notification.objects.update(next_attempt=NOW)
        send_due()
        send_due()
        self.assertEqual(len(mail.outbox), 2)

    def test_html_email_with_logo(self):
        with TemporaryDirectory() as folder, self.settings(MEDIA_ROOT=folder):
            self.business.logo.save("logo.png", ContentFile(b"image"))
            appointment = book(self.ana, self.service, at(9), notes="<b>hi</b>")
            send_due()
            self.business.logo.storage.delete(self.business.logo.name)
            appointment.status = "cancelled"
            appointment.save()
            send_due()
        email = next(m for m in mail.outbox if m.to == [self.ana.email])
        self.assertIn("Masaje", email.body)
        html = email.alternatives[0].content
        self.assertIn("&lt;b&gt;hi&lt;/b&gt;", html)
        self.assertIn("cid:logo", html)
        parts = {p.get_content_type(): p for p in email.message().walk()}
        self.assertEqual(parts["image/png"]["Content-ID"], "<logo>")
        self.assertEqual(parts["image/png"].get_content(), b"image")
        # A missing file must not stop the email.
        self.assertEqual(mail.outbox[-1].to, [self.ana.email])
        self.assertEqual(mail.outbox[-1].attachments, [])


def response(status=200, **data):
    return Mock(status_code=status, ok=status < 400, json=lambda: data, text="")


def busy(*blocks):
    blocks = [{"start": s.isoformat(), "end": e.isoformat()} for s, e in blocks]
    return response(calendars={"primary": {"busy": blocks}})


@patch("booking.gcal.requests.post", return_value=response(access_token="t", expires_in=3600))
class CalendarTests(Base):
    def setUp(self):
        super().setUp()
        self.connection = self.connect_calendar()

    def test_blockers(self, _post):
        blocked = busy((at(9), at(10)), (at(0) + timedelta(days=1), at(0) + timedelta(days=2)))
        with patch("booking.gcal.requests.request", return_value=blocked):
            slots = free_slots(self.service, MONDAY, MONDAY + timedelta(days=1))
        self.assertEqual(
            [timezone.localtime(s).hour for s in slots[MONDAY]], [10, 10, 11]
        )
        self.assertEqual(slots[MONDAY + timedelta(days=1)], {})

    def test_blocker_added_after_the_page_was_shown(self, _post):
        with patch("booking.gcal.requests.request", return_value=busy()):
            self.assertIn("09:00", self.times())
        blocked = busy((at(9), at(12)))
        with patch("booking.gcal.requests.request", return_value=blocked):
            with self.assertRaises(SlotTaken):
                book(self.ana, self.service, at(9))

    def test_no_booking_without_an_answer_from_google(self, post):
        post.return_value = response(400, error="invalid_grant")
        for _ in range(2):
            with self.assertRaises(gcal.CalendarError):
                book(self.ana, self.service, at(9))
        self.assertEqual(Appointment.objects.count(), 0)
        self.assertEqual(Notification.objects.get().to, self.boss.email)
        page = self.client.get(reverse("choose_time", args=[self.service.pk]))
        self.assertContains(page, "cannot check free times")

    def test_every_calendar_has_to_answer(self, _post):
        self.connection.busy_calendars = ["primary", "team"]
        self.connection.save()
        free, taken = {"busy": []}, busy((at(10), at(11))).json()["calendars"]["primary"]
        answer = response(calendars={"primary": free, "team": taken})
        with patch("booking.gcal.requests.request", return_value=answer) as request:
            self.assertEqual(self.times(), ["09:00", "11:00"])
        items = request.call_args.kwargs["json"]["items"]
        self.assertEqual(items, [{"id": "primary"}, {"id": "team"}])
        # One of them cannot be read: nobody may book over a blocker in it.
        unknown = {"busy": [], "errors": [{"reason": "notFound"}]}
        for calendars in ({"primary": free, "team": unknown}, {"primary": free}):
            cache.clear()
            answer = response(calendars=calendars)
            with patch("booking.gcal.requests.request", return_value=answer):
                with self.assertRaises(gcal.CalendarError):
                    self.times()
        self.connection.refresh_from_db()
        self.assertIn("missing", self.connection.last_error)

    def test_deleted_calendar_is_created_again(self, _post):
        with patch("booking.gcal.requests.request", return_value=busy()):
            first = book(self.ana, self.service, at(9))
            second = book(self.ana, self.service, at(10))
        gone, new = response(404), response(id="new")
        answers = [gone, gone, response(items=[]), new, response()]  # first
        answers += [gone, response()]  # second
        answers += [response()] * 4  # both again, as saving marks them
        with patch("booking.gcal.requests.request", side_effect=answers) as request:
            gcal.push_changes()
            gcal.push_changes()
        created = [
            c.kwargs["json"]
            for c in request.call_args_list
            if c.args[1].endswith("/calendars")
        ]
        self.assertEqual(
            [(c["summary"], c["description"]) for c in created],
            [("Reservas", settings.SITE_URL)],
        )
        for appointment in (first, second):
            appointment.refresh_from_db()
            self.assertEqual(appointment.event_calendar, "new")
            self.assertFalse(appointment.calendar_dirty)

    def test_choosing_calendars(self, _post):
        self.client.force_login(self.boss)
        url = reverse("admin:booking_calendarconnection_change", args=[1])
        listed = response(
            items=[
                {"id": "me@x", "summary": "Me", "primary": True},
                {"id": "own", "summary": "Reservas", "description": settings.SITE_URL},
                {"id": "team", "summary": "Team"},
            ]
        )
        data = {"busy_calendars": ["primary", "team"]}
        with patch("booking.gcal.requests.request", return_value=listed):
            field = self.client.get(url).context["adminform"].form.fields["busy_calendars"]
            self.client.post(url, data)
        self.assertEqual(field.choices, [("primary", "Me"), ("team", "Team")])
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.busy_calendars, ["primary", "team"])

        # Google does not answer: saving must not lose what was chosen.
        with patch("booking.gcal.requests.request", return_value=response(503)):
            page = self.client.get(url)
            self.client.post(url, data)
        self.assertEqual(self.ticked(page, "busy_calendars"), [True, True])
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.busy_calendars, ["primary", "team"])

        # Connecting again keeps the calendars as far as the account has them.
        token = {"refresh_token": "new", "scope": gcal.SCOPES}
        token |= {"access_token": "t", "expires_in": 3600}
        less = response(items=listed.json()["items"][:2])
        with (
            patch("booking.gcal._token_request", return_value=token),
            patch("booking.gcal.requests.request", return_value=less) as request,
        ):
            gcal.connect("code")
        self.assertEqual({c.args[0] for c in request.call_args_list}, {"GET"})
        self.connection.refresh_from_db()
        self.assertEqual(
            (self.connection.refresh_token, self.connection.calendar_id),
            ("new", "own"),
        )
        self.assertEqual(self.connection.busy_calendars, ["primary"])

    def test_request_is_in_the_calendar_once_confirmed(self, _post):
        self.service.requires_approval = True
        self.service.requests_hold_time = False
        self.service.save()
        with patch("booking.gcal.requests.request", return_value=busy()):
            appointment = book(self.ana, self.service, at(9))
        with patch("booking.gcal.requests.request", return_value=response(404)) as request:
            gcal.push_changes()
        self.assertEqual([c.args[0] for c in request.call_args_list], ["DELETE"])
        blocked = busy((at(9), at(12)))
        with patch("booking.gcal.requests.request", return_value=blocked):
            with self.assertRaises(SlotTaken):
                confirm(Appointment.objects.get(pk=appointment.pk))
        with patch("booking.gcal.requests.request", return_value=busy()):
            confirm(Appointment.objects.get(pk=appointment.pk))
        with patch("booking.gcal.requests.request", return_value=response()) as request:
            gcal.push_changes()
        self.assertEqual([c.args[0] for c in request.call_args_list], ["PUT"])

    def test_push(self, _post):
        self.ana.phone = "+53 5540 2920"
        self.ana.save()
        with patch("booking.gcal.requests.request", return_value=busy()):
            appointment = book(self.ana, self.service, at(9))
        answers = [response(404), response()]
        with patch("booking.gcal.requests.request", side_effect=answers) as request:
            gcal.push_changes()
            gcal.push_changes()
        self.assertEqual([c.args[0] for c in request.call_args_list], ["PUT", "POST"])
        sent = request.call_args.kwargs["json"]
        self.assertEqual(sent["id"], appointment.uid.hex)
        self.assertIn("+53 5540 2920", sent["description"])

        appointment.status = "cancelled"
        appointment.save()
        with patch("booking.gcal.requests.request", return_value=response(503)):
            gcal.push_changes()
        appointment.refresh_from_db()
        self.assertTrue(appointment.calendar_dirty)
        with patch("booking.gcal.requests.request", return_value=response(410)) as request:
            gcal.push_changes()
        self.assertEqual(request.call_args.args[0], "DELETE")
        appointment.refresh_from_db()
        self.assertFalse(appointment.calendar_dirty)


class SiteTests(Base):
    def confirm_url(self, start=None):
        url = reverse("confirm", args=[self.service.pk])
        return f"{url}?start={(start or at(9)).isoformat().replace('+', '%2B')}"

    def test_booking_needs_an_account(self):
        page = self.client.get(
            reverse("choose_time", args=[self.service.pk]) + "?day=2027-03-15"
        )
        self.assertContains(page, self.confirm_url().replace(":", "%3A"))
        answer = self.client.post(self.confirm_url())
        self.assertIn(reverse("account_login"), answer.url)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_shows_who_is_signed_in(self):
        self.assertNotContains(self.client.get("/"), 'class="user"')
        self.ana.first_name = "<Ana>"
        self.ana.save()
        self.client.force_login(self.ana)
        page = self.client.get("/")
        self.assertContains(page, "&lt;Ana&gt;")
        self.assertContains(page, "ana@example.com")

    def test_cancelled_appointments_move_to_the_history(self):
        kept, cancelled = (book(self.ana, self.service, at(hour)) for hour in (9, 10))
        cancelled.status = "cancelled"
        cancelled.save()
        self.client.force_login(self.ana)
        page = self.client.get(reverse("appointments"))
        self.assertEqual(list(page.context["upcoming"]), [kept])
        self.assertEqual(list(page.context["history"]), [cancelled])

    def test_duration(self):
        for minutes, text in ((20, "20 min"), (60, "1 h"), (90, "1 h 30 min"), (240, "4 h")):
            self.assertEqual(Service(duration_minutes=minutes).duration, text)

    def test_calendar_reaches_every_month(self):
        self.business.booking_window_days = 365
        self.business.save()
        SpecialDay.objects.create(first_day=date(2027, 5, 1), last_day=date(2027, 5, 31))
        url = reverse("choose_time", args=[self.service.pk])
        page = self.client.get(url)
        # Opens on the first free day, although today is not bookable.
        self.assertEqual(page.context["chosen"], MONDAY)
        self.assertContains(page, 'href="?day=2027-12-01#dates"')
        self.assertNotContains(page, 'href="?day=2027-05')
        page = self.client.get(f"{url}?day=2027-12-01")
        self.assertContains(page, "December 2027")
        self.assertContains(page, "?start=2027-12-01T09")
        # A weekend day: nothing to choose, but the calendar is still there.
        page = self.client.get(f"{url}?day=2027-12-04")
        self.assertContains(page, "No free times on this day")
        self.assertContains(page, 'href="?day=2027-12-06#times"')

    def test_calendar_without_any_free_time(self):
        WorkingHours.objects.all().delete()
        page = self.client.get(reverse("choose_time", args=[self.service.pk]))
        self.assertContains(page, "There are no free times at the moment")

    def test_home_offers_the_next_free_times(self):
        page = self.client.get("/")
        self.assertContains(page, "Monday, March 15")
        self.assertContains(page, "?start=2027-03-15T")
        with patch("booking.views.free_slots", side_effect=gcal.CalendarError):
            self.assertContains(self.client.get("/"), "Massage")

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
    def test_first_sign_in_creates_a_customer_and_returns_to_the_booking(self):
        answer = self.google_login("new@example.com", self.confirm_url())
        self.assertRedirects(answer, self.confirm_url())
        user = User.objects.get(email="new@example.com")
        self.assertEqual((user.first_name, user.is_staff), ("New", False))
        self.assertFalse(user.has_usable_password())

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
    def test_sign_in_finds_the_customer_created_by_the_manager(self):
        self.google_login("ana@example.com", "/")
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.ana.pk)

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
    def test_google_does_not_remove_the_managers_password(self):
        self.google_login(self.boss.email, "/")
        self.boss.refresh_from_db()
        self.assertTrue(self.boss.has_usable_password())

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
    def test_staff_added_in_the_admin_can_use_password_and_google(self):
        self.client.force_login(self.boss)
        data = {
            "email": "New@example.com",
            "language": "en",
            "usable_password": "true",
            "password1": "correct-horse-7",
            "password2": "correct-horse-7",
        }
        self.client.post(reverse("admin:booking_staff_add"), data)
        user = User.objects.get(email="new@example.com")
        login = {"username": "new@example.com", "password": "correct-horse-7"}
        for _ in range(2):
            self.client.logout()
            self.assertContains(self.client.get(reverse("admin:login")), "Google")
            self.assertRedirects(
                self.google_login("new@example.com", "/admin/"), "/admin/"
            )
            self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
            self.client.logout()
            self.client.post(reverse("admin:login"), login)
            self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
    def test_blocked_customer_cannot_sign_in(self):
        self.ana.is_active = False
        self.ana.save()
        answer = self.google_login(self.ana.email, "/")
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(self.client.get(answer.url), "This account is blocked")

    def test_everybody_can_read_the_privacy_page(self):
        url = reverse("privacy")
        self.assertContains(self.client.get("/"), f'href="{url}"')
        self.assertContains(self.client.get(url), "boss@example.com")
        self.client.force_login(self.boss)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_customers_cannot_use_passwords(self):
        url = reverse("account_login")
        data = {"login": self.ana.email, "password": "pw"}
        self.client.post(url, data)
        self.client.post(reverse("admin:login"), {"username": self.ana.email, "password": "pw"})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.client.get("/accounts/signup/").status_code, 404)
        self.assertNotContains(self.client.get(url), 'type="password"')

    def test_phone_number_is_required(self):
        self.client.force_login(self.ana)
        for phone in ("", "12345", "call me", "+53 5540 2920 <b>"):
            with self.subTest(phone):
                page = self.client.post(self.confirm_url(), {"phone": phone})
                self.assertEqual(list(page.context["form"].errors), ["phone"])
        self.assertEqual(Appointment.objects.count(), 0)
        phone = "+53 (5) 540-2920"
        self.client.post(self.confirm_url(), {"phone": phone})
        self.assertEqual(Appointment.objects.get().customer.phone, phone)
        # Next time it is already there.
        self.assertContains(self.client.get(self.confirm_url(at(10))), f'value="{phone}"')
        self.client.force_login(self.boss)
        self.assertContains(
            self.client.get(reverse("admin:index"), {"day": MONDAY}), f"tel:{phone}"
        )
        customers = reverse("admin:booking_user_changelist")
        self.assertContains(self.client.get(customers, {"q": "540-2920"}), self.ana.email)

    def test_book_and_cancel(self):
        self.client.force_login(self.ana)
        self.assertContains(self.client.get(self.confirm_url()), "Massage")
        self.client.post(self.confirm_url(), {"phone": "123456", "notes": "<b>hi</b>"})
        appointment = Appointment.objects.get()
        self.assertContains(self.client.get(reverse("appointments")), "Confirmed")
        url = reverse("cancel", args=[appointment.uid])

        self.client.force_login(User.objects.create_user("eva@example.com"))
        self.assertEqual(self.client.post(url).status_code, 404)

        self.client.force_login(self.ana)
        self.client.get(url)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "confirmed")
        self.client.post(url)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "cancelled")
        self.assertTrue(
            Notification.objects.filter(subject="Booking cancelled by the customer")
        )

    def test_late_cancellation_is_refused(self):
        appointment = book(self.ana, self.service, at(9))
        self.business.cancel_notice_hours = 24 * 7
        self.business.save()
        self.client.force_login(self.ana)
        self.client.post(reverse("cancel", args=[appointment.uid]))
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "confirmed")

    def test_strange_input(self):
        self.client.force_login(self.ana)
        url = reverse("confirm", args=[self.service.pk])
        for start in ("", "x", "2027-03-15T09:00", "9999-12-31T23:59%2B00:00"):
            self.assertIn(self.client.get(f"{url}?start={start}").status_code, (302, 404))
        url = reverse("choose_time", args=[self.service.pk])
        for day in ("x", "0001-01-01", "9999-12-31"):
            self.assertEqual(self.client.get(f"{url}?day={day}").status_code, 200)

    def test_languages(self):
        for code, text in (("es", "Reservar una cita"), ("de", "Termin buchen")):
            page = self.client.get("/", headers={"accept-language": code})
            self.assertContains(page, text)

    @override_settings(METRICS_TOKEN="secret", DEBUG=False)
    def test_metrics(self):
        self.assertEqual(self.client.get("/metrics").status_code, 404)
        page = self.client.get("/metrics", headers={"authorization": "Bearer secret"})
        self.assertContains(page, "django_http_requests")


@override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
class FreshInstallTests(Base):
    def setUp(self):
        super().setUp()
        for model in (User, Service, Room, WorkingHours, Business):
            model.objects.all().delete()
        self.client.defaults["HTTP_ACCEPT_LANGUAGE"] = "es"

    def test_first_person_is_the_administrator(self):
        login = self.client.get("/", follow=True)
        self.assertContains(login, "instalación nueva")
        self.assertContains(self.client.get(reverse("admin:login")), "instalación nueva")
        answer = self.google_login("owner@example.com")
        self.assertRedirects(answer, reverse("admin:index"))
        owner = User.objects.get()
        self.assertTrue(owner.is_staff and owner.is_superuser)
        self.assertEqual(owner.language, "es")
        self.assertContains(self.client.get(answer.url), "Describe tu negocio")

        # Everybody after that is a customer.
        self.client.logout()
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertRedirects(self.google_login("ana@example.com"), "/")
        ana = User.objects.get(email="ana@example.com")
        self.assertFalse(ana.is_staff or ana.is_superuser)
        self.assertEqual(ana.language, "es")
        # Also when the administrator is gone.
        owner.delete()
        self.client.logout()
        self.google_login("eva@example.com")
        self.assertFalse(User.objects.filter(is_staff=True).exists())

    def test_staff_always_start_in_the_admin(self):
        appointments = reverse("admin:booking_appointment_changelist")
        for email, asked, expected in (
            ("owner@example.com", "", "/admin/"),
            ("owner@example.com", "/", "/admin/"),
            ("owner@example.com", reverse("appointments"), "/admin/"),
            ("owner@example.com", appointments, appointments),
            ("ana@example.com", reverse("appointments"), reverse("appointments")),
        ):
            with self.subTest(email=email, asked=asked):
                self.client.logout()
                self.assertEqual(self.google_login(email, asked).url, expected)

    def test_staff_can_look_but_not_book(self):
        self.google_login("owner@example.com")
        service = Service.objects.create(name_en="Massage", duration_minutes=60, price=5)
        owner = User.objects.get()
        appointment = Appointment.objects.create(
            customer=owner,
            service=service,
            room=Room.objects.create(name="Red"),
            start=at(9),
        )
        service.rooms.add(appointment.room)
        WorkingHours.objects.create(weekdays=ALL_DAYS, opens=time(9), closes=time(12))
        confirm_url = reverse("confirm", args=[service.pk])
        pages = reverse("home"), reverse("choose_time", args=[service.pk])
        for url in pages:
            page = self.client.get(url)
            self.assertContains(page, '<span class="time">')
            self.assertContains(page, 'class="button" href="/admin/"')
            self.assertNotContains(page, confirm_url)
        for url in (
            confirm_url,
            f"{confirm_url}?{urlencode({'start': at(11).isoformat()})}",
            reverse("appointments"),
            reverse("cancel", args=[appointment.uid]),
        ):
            with self.subTest(url=url):
                self.assertRedirects(self.client.get(url), reverse("admin:index"))
                self.client.post(url)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "confirmed")
        self.assertEqual(Appointment.objects.count(), 1)
        page = self.client.get(reverse("admin:index"))
        self.assertContains(page, "Ver el sitio")
        menu = page.context["sidebar_navigation"][0]["items"]
        self.assertEqual([item["active"] for item in menu], [True, False, False, False])
        self.client.logout()
        for url in pages:
            page = self.client.get(url)
            self.assertContains(page, confirm_url)
            self.assertNotContains(page, "/admin/")

    def test_password_is_optional(self):
        url = reverse("admin:login")
        self.google_login("owner@example.com")
        self.client.logout()
        page = self.client.get(url)
        self.assertNotContains(page, 'type="password"')
        self.assertContains(page, "/accounts/google/login/")

        self.google_login("owner@example.com")
        change = reverse("admin:password_change")
        self.assertContains(self.client.get(reverse("admin:index")), change)
        page = self.client.get(change)
        self.assertNotContains(page, "old_password")
        password = {"new_password1": "correct-horse-7", "new_password2": "correct-horse-7"}
        self.client.post(change, {**password, "new_password2": "other"})
        self.assertFalse(User.objects.get().has_usable_password())
        self.assertRedirects(
            self.client.post(change, password), reverse("admin:password_change_done")
        )
        # From now on the old one is needed.
        self.assertContains(self.client.get(change), "old_password")
        self.client.post(change, {"new_password1": "x-horse-77", "new_password2": "x-horse-77"})
        self.client.logout()
        self.assertContains(self.client.get(url), 'type="password"')
        login = {"username": "owner@example.com", "password": "correct-horse-7"}
        self.client.post(url, login)
        self.assertIn("_auth_user_id", self.client.session)
        self.client.logout()
        self.assertRedirects(
            self.google_login("owner@example.com"), reverse("admin:index")
        )
        self.assertTrue(User.objects.get().has_usable_password())

    def test_login_form_without_google(self):
        with override_settings(SOCIALACCOUNT_PROVIDERS={}):
            page = self.client.get(reverse("admin:login"))
            self.assertContains(page, 'type="password"')
            self.assertContains(self.client.get("/", follow=True), "GOOGLE_CLIENT_ID")

    def test_customer_at_the_door_of_the_admin(self):
        self.google_login("owner@example.com")
        self.client.logout()
        self.google_login("ana@example.com")
        page = self.client.get(reverse("admin:index"), follow=True)
        self.assertContains(page, reverse("account_logout"))


class LanguageTests(Base):
    def enable(self, *languages):
        Business.objects.update(languages=languages)

    def language_of(self, accepted, **extra):
        page = self.client.get("/", headers={"accept-language": accepted}, **extra)
        return re.search(r'<html lang="(\w+)"', page.content.decode())[1]

    def test_site_only_uses_the_enabled_ones(self):
        self.assertEqual(self.language_of("de"), "de")
        self.assertContains(self.client.get("/"), 'class="languages"')
        self.enable("es", "de")
        self.assertEqual(self.language_of("en-US,en;q=0.9,de-AT;q=0.8"), "de")
        self.assertEqual(self.language_of("fr"), "es")
        self.enable("es")
        # Also for those who chose another one before.
        self.client.post(reverse("set_language"), {"language": "de", "next": "/"})
        self.assertEqual(self.language_of("de"), "es")
        self.assertNotContains(self.client.get("/"), 'class="languages"')
        self.client.force_login(self.boss)
        index = self.client.get(reverse("admin:index"))
        self.assertContains(index, "Resumen")
        self.assertNotContains(index, reverse("set_language"))

    def test_emails_only_use_the_enabled_ones(self):
        self.enable("es")
        self.ana.language = self.boss.language = "de"
        self.ana.save()
        self.boss.save()
        book(self.ana, self.service, at(9))
        mails = Notification.objects.values_list("subject", flat=True)
        self.assertEqual(set(mails), {"Tu cita está confirmada", "Nueva reserva"})

    def test_admin_only_asks_for_the_enabled_ones(self):
        self.client.force_login(self.boss)
        self.service.name_de = "Massage (de)"
        self.service.save()
        url = reverse("admin:booking_business_change", args=[1])
        form = self.client.get(url).context["adminform"].form
        self.assertEqual(form["languages"].value(), ["en", "es", "de"])
        data = {
            name: form[name].value()
            for name in form.fields
            if name != "logo" and form[name].value() is not None
        }
        page = self.client.post(url, {**data, "languages": []})
        self.assertEqual(list(page.context["adminform"].form.errors), ["languages"])
        self.assertEqual(self.client.post(url, {**data, "languages": ["es"]}).status_code, 302)
        self.assertEqual(Business.get().languages, ["es"])

        add = reverse("admin:booking_service_add")
        fields = self.client.get(add).context["adminform"].form.fields
        self.assertIn("name_es", fields)
        self.assertFalse({"name_en", "name_de", "description_de"} & set(fields))
        service = {"duration_minutes": 30, "price": 10, "rooms": [self.red.pk]}
        page = self.client.post(add, {**service, "name_es": ""})
        self.assertEqual(list(page.context["adminform"].form.errors), ["name_es"])
        self.assertEqual(self.client.post(add, {**service, "name_es": "Fotos"}).status_code, 302)
        self.assertContains(self.client.get(reverse("admin:booking_service_changelist")), "Fotos")

        # The texts in the other languages stay.
        change = reverse("admin:booking_service_change", args=[self.service.pk])
        self.client.post(change, {**service, "name_es": "Masaje nuevo"})
        self.service.refresh_from_db()
        names = self.service.name_en, self.service.name_es, self.service.name_de
        self.assertEqual(names, ("Massage", "Masaje nuevo", "Massage (de)"))

        for name, person in (("user", self.ana), ("staff", self.boss)):
            page = self.client.get(reverse(f"admin:booking_{name}_change", args=[person.pk]))
            choices = page.context["adminform"].form.fields["language"].choices
            self.assertEqual([code for code, _name in choices], ["es"])


class CurrencyTests(Base):
    def setUp(self):
        super().setUp()
        self.photos = Service.objects.create(
            name_en="Photos", duration_minutes=60, price=20, currency="USD"
        )
        self.photos.rooms.add(self.blue)

    def test_customers_see_the_currency_of_the_service(self):
        home = self.client.get("/")
        self.assertContains(home, "50.00 EUR")
        self.assertContains(home, "20.00 USD")
        page = self.client.get(reverse("choose_time", args=[self.photos.pk]))
        self.assertContains(page, "20.00 USD")
        Business.objects.update(currency="CUP")
        home = self.client.get("/")
        self.assertContains(home, "50.00 CUP")
        self.assertContains(home, "20.00 USD")

        self.client.force_login(self.ana)
        url = reverse("confirm", args=[self.photos.pk])
        page = self.client.get(f"{url}?start={quote(at(9).isoformat())}")
        self.assertContains(page, "20.00 USD")
        appointment = book(self.ana, self.photos, at(9))
        self.assertEqual((appointment.price, appointment.currency), (20, "USD"))
        message = Notification.objects.get(to=self.ana.email)
        self.assertIn("20,00 USD", message.body)
        # What was agreed stays when the service changes.
        self.photos.currency = ""
        self.photos.save()
        appointment.save()
        self.assertEqual(appointment.currency, "USD")

    def test_manager(self):
        self.client.force_login(self.boss)
        services = self.client.get(reverse("admin:booking_service_changelist"))
        self.assertContains(services, "20.00 USD")
        self.assertContains(services, "50.00 EUR")
        add = reverse("admin:booking_appointment_add")
        data = {
            "customer": self.ana.pk,
            "service": self.photos.pk,
            "room": self.blue.pk,
            "start_0": "2027-03-15",
            "start_1": "09:00",
            "status": "confirmed",
        }
        page = self.client.post(add, {**data, "currency": "dollars"})
        self.assertEqual(list(page.context["adminform"].form.errors), ["currency"])
        self.client.post(add, data)
        appointment = Appointment.objects.get()
        self.assertEqual((appointment.price, appointment.currency), (20, "USD"))

        change = reverse("admin:booking_appointment_change", args=[appointment.pk])
        for price, currency, expected in (
            ("15", "", (15, "USD")),
            ("15", "EUR", (15, "EUR")),
            # Both come from the service, never its price in another currency.
            ("", "EUR", (20, "USD")),
        ):
            with self.subTest(price=price, currency=currency):
                self.client.post(
                    f"{change}?edit=1", {**data, "price": price, "currency": currency}
                )
                appointment.refresh_from_db()
                self.assertEqual((appointment.price, appointment.currency), expected)


class BookingLimitTests(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.business.max_upcoming, 3)
        Business.objects.update(max_upcoming=2)
        self.client.force_login(self.ana)
        self.client.defaults["HTTP_ACCEPT_LANGUAGE"] = "es"

    def confirm(self, start):
        """Open the last page of a booking and send it."""
        url = reverse("confirm", args=[self.service.pk])
        url += f"?start={quote(start.isoformat())}"
        opened = self.client.get(url, follow=True)
        return opened, self.client.post(url, {"phone": "123456"}, follow=True)

    def test_limit(self):
        # One made by the manager does not count, and neither do old ones.
        for start in (at(9), NOW - timedelta(days=1)):
            Appointment.objects.create(
                customer=self.ana, service=self.service, room=self.red, start=start
            )
        Appointment.objects.filter(start__lt=NOW).update(booked_online=True)
        first = book(self.ana, self.service, at(10))
        self.service.requires_approval = True
        self.service.save()
        opened, sent = self.confirm(at(11))
        self.assertContains(opened, "Enviar solicitud")
        self.assertContains(sent, "Solicitud enviada")

        tuesday = at(9, day=MONDAY + timedelta(days=1))
        with self.assertRaises(LimitReached):
            book(self.ana, self.service, tuesday)
        for page in self.confirm(tuesday):
            self.assertRedirects(page, reverse("appointments"))
            self.assertContains(page, "Tu límite de citas próximas es 2.")
        self.assertEqual(self.ana.appointments.filter(booked_online=True).count(), 3)

        # Other customers can book, and so can she after cancelling one.
        eva = User.objects.create_user("eva@example.com")
        book(eva, self.service, tuesday)
        first.status = Appointment.Status.CANCELLED
        first.save()
        book(self.ana, self.service, at(10))

    def test_more_for_a_trusted_customer(self):
        self.ana.max_upcoming = 3
        self.ana.save()
        for hour in (9, 10, 11):
            book(self.ana, self.service, at(hour))
        tuesday = MONDAY + timedelta(days=1)
        with self.assertRaises(LimitReached):
            book(self.ana, self.service, at(9, day=tuesday))
        self.ana.max_upcoming = 0
        self.ana.save()
        for hour in (9, 10, 11):
            book(self.ana, self.service, at(hour, day=tuesday))


class AdminTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)

    def form(self, **changes):
        return {
            "customer": self.ana.pk,
            "service": self.service.pk,
            "room": self.red.pk,
            "start_0": "2027-03-15",
            "start_1": "09:00",
            "duration_minutes": "",
            "price": "",
            "status": "confirmed",
            "notes": "",
            **changes,
        }

    def test_menu_shows_where_something_has_to_be_done(self):
        def badges():
            page = self.client.get(reverse("admin:booking_room_changelist"))
            found = re.findall(
                r'class="sidebar-badge.*?>\s*(\S+)\s*</span>', page.content.decode(), re.S
            )
            return found

        self.assertEqual(badges(), [])
        appointment = book(self.ana, self.service, at(9))
        self.assertEqual(badges(), [])
        self.service.requires_approval = True
        self.service.save()
        request = book(self.ana, self.service, at(10))
        self.assertEqual(badges(), ["1", "1"])  # overview and appointments
        self.connect_calendar()
        CalendarConnection.objects.update(last_error="invalid_grant")
        Notification.objects.filter(appointment=appointment).update(
            attempts=Notification.MAX_ATTEMPTS
        )
        failed = str(Notification.objects.filter(appointment=appointment).count())
        self.assertEqual(badges(), ["1", "1", "!", failed])
        # A request whose time is over cannot be approved any more.
        Appointment.objects.filter(pk=request.pk).update(
            start=NOW - timedelta(hours=2), end=NOW - timedelta(hours=1)
        )
        self.assertEqual(badges(), ["!", failed])

    def test_limit_of_a_customer_goes_before_the_one_of_the_business(self):
        for own, business, expected in (
            (None, 3, 3), (None, 0, 0), (5, 3, 5), (1, 3, 1), (0, 3, 0), (2, 0, 2)
        ):
            with self.subTest(own=own, business=business):
                Business.objects.update(max_upcoming=business)
                self.ana.max_upcoming = own
                self.assertEqual(self.ana.booking_limit, expected)

        url = reverse("admin:booking_user_change", args=[self.ana.pk])
        data = {"email": self.ana.email, "language": "es", "is_active": "on"}
        for value, stored in (("7", 7), ("0", 0), ("", None)):
            self.client.post(url, {**data, "max_upcoming": value})
            self.ana.refresh_from_db()
            self.assertEqual(self.ana.max_upcoming, stored)

    def test_who_gets_the_new_bookings(self):
        eva = User.objects.create_user("eva@example.com", is_staff=True, language="es")
        url = reverse("admin:booking_business_change", args=[1])
        form = self.client.get(url).context["adminform"].form
        self.assertEqual(form["notify"].value(), self.boss.pk)
        self.assertEqual(set(form.fields["notify"].queryset), {self.boss, eva})
        data = {
            "name": "Salon",
            "currency": "EUR",
            "slot_minutes": 30,
            "booking_notice_hours": 2,
            "booking_window_days": 60,
            "cancel_notice_hours": 24,
            "max_upcoming": 3,
            "languages": ["en", "es", "de"],
        }
        for wrong in ("", self.ana.pk):
            page = self.client.post(url, {**data, "notify": wrong})
            self.assertEqual(list(page.context["adminform"].form.errors), ["notify"])
        self.client.post(url, {**data, "notify": eva.pk})

        def recipient(hour):
            appointment = book(self.ana, self.service, at(hour))
            mails = Notification.objects.filter(appointment=appointment)
            return mails.exclude(to=self.ana.email).get()

        mail_to_eva = recipient(9)
        self.assertEqual(mail_to_eva.to, eva.email)
        self.assertEqual(mail_to_eva.subject, "Nueva reserva")
        # She leaves: an administrator gets them, so that none goes unnoticed.
        eva.is_active = False
        eva.save()
        self.assertEqual(recipient(10).to, self.boss.email)
        form = self.client.get(url).context["adminform"].form
        self.assertEqual(form["notify"].value(), self.boss.pk)

    def test_requests_that_do_not_take_the_time(self):
        self.service.requires_approval = True
        self.service.requests_hold_time = False
        self.service.save()
        eva = User.objects.create_user("eva@example.com")
        first, second = (book(c, self.service, at(9)) for c in (self.ana, eva))
        mail_text = Notification.objects.filter(to=eva.email).get().body
        self.assertIn("not reserved", mail_text)

        def page(appointment):
            return reverse("admin:booking_appointment_change", args=[appointment.pk])

        stale = self.client.get(page(second))
        self.assertContains(stale, 'name="_confirm"')
        self.client.post(page(first), {"_confirm": "1"})
        self.assertNotContains(self.client.get(page(second)), 'name="_confirm"')
        self.assertContains(self.client.get(reverse("admin:index")), "already taken")
        answer = self.client.post(page(second), {"_confirm": "1"}, follow=True)
        self.assertContains(answer, "no longer free")
        second.refresh_from_db()
        self.assertEqual(second.status, "pending")

        self.service.rooms.add(self.blue)
        answer = self.client.post(page(second), {"_confirm": "1"}, follow=True)
        self.assertContains(answer, "in another room: Blue")

        # Two at once from the list: the first who asked gets the time.
        self.service.rooms.remove(self.blue)
        third, fourth = (book(c, self.service, at(11)) for c in (eva, self.ana))
        self.client.post(
            reverse("admin:booking_appointment_changelist"),
            {"action": "confirm_selected", "_selected_action": [fourth.pk, third.pk]},
        )
        third.refresh_from_db()
        fourth.refresh_from_db()
        self.assertEqual((third.status, fourth.status), ("confirmed", "pending"))

    def test_all_pages_open(self):
        appointment = book(self.ana, self.service, at(9))
        self.connect_calendar()
        special = SpecialDay.objects.create(first_day=MONDAY)
        objects = [
            appointment,
            special,
            self.ana,
            self.red,
            self.service,
            self.business,
            WorkingHours.objects.first(),
            Notification.objects.first(),
        ]
        urls = [reverse("admin:index")]
        for obj in objects:
            name = f"admin:booking_{obj._meta.model_name}"
            urls.append(reverse(f"{name}_change", args=[obj.pk]))
            urls.append(reverse(f"{name}_changelist"))
        for name in ("appointment", "service", "workinghours", "specialday", "user", "staff"):
            urls.append(reverse(f"admin:booking_{name}_add"))
        offline = patch("booking.gcal.busy_times", return_value=[])
        calendars = patch("booking.gcal.list_calendars", return_value=[("a", "Work")])
        with offline, calendars:
            urls.append(reverse("admin:booking_calendarconnection_changelist"))
            urls.append(reverse("admin:booking_calendarconnection_change", args=[1]))
            for url in urls:
                with self.subTest(url):
                    page = self.client.get(url, follow=True)
                    self.assertEqual(page.status_code, 200)

    def test_theme_and_dialogs_are_translated(self):
        url = reverse("admin:booking_specialday_changelist")
        for code, text in (("es", "No hay resultados"), ("de", "Keine Ergebnisse")):
            page = self.client.get(url, headers={"accept-language": code})
            self.assertContains(page, text)
            self.assertNotContains(page, "No results found")
        # Our "Cancel" is about appointments and must not replace the button text.
        button = "Cancel"
        with translation.override("de"):
            self.assertEqual(translation.gettext(button), "Abbrechen")

    def test_only_staff(self):
        self.client.force_login(self.ana)
        for url in ("/admin/", reverse("admin:booking_appointment_changelist")):
            self.assertIn(reverse("admin:login"), self.client.get(url).url)

    def test_manager_login_is_limited(self):
        self.client.logout()
        url = reverse("admin:login") + "?next=/admin/"
        good = {"username": self.boss.email, "password": "pw"}
        self.assertRedirects(self.client.post(url, good), "/admin/")
        self.client.logout()
        for _ in range(5):
            self.client.post(url, {**good, "password": "wrong"})
        self.assertContains(self.client.post(url, good), "Too many failed login")

    def decide(self, **data):
        """Open a pending booking and press one of the two buttons."""
        self.service.requires_approval = True
        self.service.save()
        appointment = book(self.ana, self.service, at(9))
        Notification.objects.all().delete()
        url = reverse("admin:booking_appointment_change", args=[appointment.pk])
        page = self.client.get(url)
        self.assertContains(page, "_decline")
        self.assertNotContains(page, 'name="start_0"')
        self.assertRedirects(self.client.post(url, data), "/admin/")
        appointment.refresh_from_db()
        return appointment, url

    def test_overview_of_a_day(self):
        self.service.requires_approval = True
        self.service.save()
        pending = book(self.ana, self.service, at(9))
        blocker = patch("booking.gcal.busy_times", return_value=[(at(11), at(11, 30))])
        with blocker:
            page = self.client.get("/admin/?day=2027-03-15")
        self.assertEqual(list(page.context["pending"]), [pending])
        self.assertEqual(page.context["week"][MONDAY], 1)
        agendas = {a["room"]: a["entries"] for a in page.context["agendas"]}
        self.assertEqual(
            [
                (e["start"], e["end"], *(e.keys() & {"appointment", "blocked"}))
                for e in agendas[self.red]
            ],
            [
                (at(9), at(10), "appointment"),
                (at(10), at(11)),
                (at(11), at(11, 30), "blocked"),
                (at(11, 30), at(12)),
            ],
        )
        self.assertEqual(page.context["appointments"], [pending])
        # Open from 9 to 12: the blocker starts after two of the three hours.
        self.assertEqual(agendas[self.red][2]["style"], "left: 66.667%; width: 16.667%")
        # The form for any time keeps the room and the time.
        link = f"/admin/booking/appointment/add/?manual=1&room={self.red.pk}&start=2027-03-15T10:00"
        form = self.client.get(link).context["adminform"].form
        self.assertEqual(form["start"].value(), datetime(2027, 3, 15, 10))
        self.assertEqual(form["room"].value(), str(self.red.pk))
        self.assertContains(
            self.client.get("/admin/booking/appointment/add/?manual=1&start=2027-99-99T10:00"),
            "start_0",
        )
        data = self.form(start_1="10:00")
        answer = self.client.post(link, data)
        self.assertRedirects(answer, "/admin/?day=2027-03-15")

    def test_revenue_of_the_month(self):
        def add(start, price, status="confirmed", currency="EUR", **more):
            return Appointment.objects.create(
                customer=self.ana,
                service=self.service,
                room=self.red,
                start=start,
                price=price,
                status=status,
                currency=currency,
                **more,
            )

        def shown(day="2027-03-15"):
            return self.client.get(reverse("admin:index"), {"day": day}).context["revenue"]

        self.assertEqual(shown(), [("0.00", "EUR")])
        add(at(9), 50)
        add(at(9, day=date(2027, 3, 1)), 1030)  # over already
        add(at(23, day=date(2027, 3, 31)), 20, currency="USD")
        add(at(0, day=date(2027, 4, 1)), 7)
        add(at(10), 100, status="pending")
        add(at(11), 100, status="cancelled")
        add(at(9, day=date(2027, 3, 2)), 100, no_show=True)
        self.assertEqual(shown(), [("1,080.00", "EUR"), ("20.00", "USD")])
        self.assertEqual(shown("2027-04-20"), [("7.00", "EUR")])

        eva = User.objects.create_user("eva@example.com", "pw", is_staff=True)
        eva.user_permissions.add(Permission.objects.get(codename="view_appointment"))
        self.client.force_login(eva)
        self.assertNotContains(self.client.get(reverse("admin:index")), "Potential revenue")

    def test_overview_offers_only_the_rest_of_today(self):
        # It is Friday 10:00 in Berlin.
        for day, free in (
            ("", [(date(2027, 3, 12), 10)]),
            ("2027-03-11", []),
            ("2027-03-13", []),
            ("nonsense", [(date(2027, 3, 12), 10)]),
            ("9999-12-31", [(date(2027, 3, 12), 10)]),
        ):
            with self.subTest(day):
                page = self.client.get("/admin/", {"day": day})
                entries = page.context["agendas"][0]["entries"]
                self.assertEqual(
                    [e["start"] for e in entries], [at(h, day=d) for d, h in free]
                )

    def test_cancel_from_the_overview(self):
        appointment = book(self.ana, self.service, at(9))
        Notification.objects.all().delete()
        url = reverse("admin:booking_appointment_change", args=[appointment.pk])
        self.assertContains(self.client.get(url), 'name="start_0"')
        page = self.client.get(url + "?cancel=1")
        self.assertContains(page, 'name="_cancel"')
        self.assertNotContains(page, 'name="_decline"')
        name = page.context["form"]["reason"].html_name
        for _ in range(2):  # the second click must not send another email
            self.client.post(url + "?cancel=1", {"_cancel": "", name: "I am ill"})
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "cancelled")
        self.assertIn("I am ill", Notification.objects.get().body)

    def test_confirm_booking(self):
        appointment, url = self.decide(_confirm="", reason="typed by mistake")
        self.assertEqual(
            (appointment.status, appointment.decline_reason), ("confirmed", "")
        )
        self.assertNotIn("mistake", Notification.objects.get().body)
        # A second click, or a second manager, must not change it again.
        self.client.post(url, {"_decline": ""})
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "confirmed")
        self.assertContains(self.client.get(url), 'name="start_0"')

    def test_decline_booking_with_reason(self):
        appointment, _ = self.decide(_decline="", reason="Studio closed & <dark>")
        self.assertEqual(appointment.status, "declined")
        self.assertIn("Studio closed & <dark>", Notification.objects.get().body)
        self.client.force_login(self.ana)
        page = self.client.get(reverse("appointments"))
        self.assertContains(page, "Studio closed &amp; &lt;dark&gt;")

    def test_decline_booking_without_reason(self):
        appointment, _ = self.decide(_decline="", reason="")
        self.assertEqual(appointment.status, "declined")
        self.assertNotIn("Reason", Notification.objects.get().body)

    def test_color(self):
        self.assertContains(self.client.get(reverse("privacy")), "--brand: #35163a;")
        for color, valid in (
            ("#141414", True),
            ("#0f5c56", True),
            ("#e3f06b", False),
            ("#35163a;}", False),
        ):
            self.business.color = color
            with self.subTest(color):
                if valid:
                    self.business.full_clean(exclude=["notify"])
                else:
                    with self.assertRaises(ValidationError) as error:
                        self.business.full_clean(exclude=["notify"])
                    self.assertIn("color", error.exception.message_dict)
        self.business.color = "#141414"
        self.business.save()
        self.assertContains(self.client.get(reverse("privacy")), "--brand: #141414;")
        book(self.ana, self.service, at(9))
        html = Notification.objects.first().html
        self.assertIn('bgcolor="#141414"', html)
        self.assertNotIn("#35163a", html)

        self.client.force_login(self.boss)
        url = reverse("admin:booking_business_change", args=[1])
        form = self.client.get(url).context["adminform"].form
        data = {
            name: form[name].value()
            for name in form.fields
            if name != "logo" and form[name].value() is not None
        }
        for given, saved, button in (
            ("#0F5C56", "#0f5c56", "rgb(15, 92, 86)"),
            ("#000000", "#000000", "rgb(67, 67, 67)"),
            ("", "#35163a", "rgb(95, 47, 103)"),
        ):
            self.client.post(url, {**data, "color": given})
            self.assertEqual(Business.get().color, saved)
            self.assertContains(self.client.get(url), f"--color-primary-600: {button};")
        page = self.client.post(url, {**data, "color": "#ffffff"})
        self.assertEqual(list(page.context["adminform"].form.errors), ["color"])

    def test_logo(self):
        url = reverse("admin:booking_business_change", args=[1])
        page = self.client.get(url)
        data = {
            key: value
            for key, value in page.context["adminform"].form.initial.items()
            if value is not None and key != "logo"
        }
        with TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            for name, size, accepted in (
                ("a.svg", 9, False),
                ("big.png", 3 * 1024 * 1024, False),
                ("a.png", 9, True),
            ):
                logo = SimpleUploadedFile(name, b"x" * size)
                self.client.post(url, {**data, "logo": logo})
                self.business.refresh_from_db()
                self.assertEqual(bool(self.business.logo), accepted, name)
        self.client.logout()
        self.assertContains(self.client.get("/"), f'src="{self.business.logo.url}"')

    def test_missing_mail_server_is_shown(self):
        url = reverse("admin:booking_notification_changelist")
        for host, shown in (("", 1), ("smtp.example.com", 0)):
            with override_settings(EMAIL_HOST=host):
                self.assertContains(self.client.get(url), "No mail server", shown)

    def test_add_customer(self):
        url = reverse("admin:booking_user_add")
        data = {"email": "Phone@example.com", "language": "es"}
        self.client.post(url, data)
        user = User.objects.get(email="phone@example.com")
        self.assertFalse(user.has_usable_password())
        self.assertEqual((user.is_active, user.is_staff), (True, False))
        self.assertContains(self.client.post(url, data), "already exists")

    def test_customers_and_staff_are_separate(self):
        customers = self.client.get(reverse("admin:booking_user_changelist"))
        staff = self.client.get(reverse("admin:booking_staff_changelist"))
        self.assertContains(customers, self.ana.email)
        self.assertEqual(list(customers.context["cl"].queryset), [self.ana])
        self.assertEqual([u.pk for u in staff.context["cl"].queryset], [self.boss.pk])
        for name, pk in (("user", self.boss.pk), ("staff", self.ana.pk)):
            page = self.client.get(reverse(f"admin:booking_{name}_change", args=[pk]))
            self.assertRedirects(page, "/admin/")

    def add_staff(self, **changes):
        data = {
            "email": "New@example.com",
            "language": "en",
            "usable_password": "true",
            "password1": "correct-horse-7",
            "password2": "correct-horse-7",
            **changes,
        }
        self.client.post(reverse("admin:booking_staff_add"), data)
        return User.objects.get(email=data["email"].lower())

    def test_save_contact(self):
        self.ana.first_name, self.ana.last_name = "Ána\nTEL:1", "Pérez; Gil"
        self.ana.phone = "+53 5540 2920"
        self.ana.save()
        url = reverse("admin:customer_contact", args=[self.ana.pk])
        self.client.force_login(self.boss)
        page = self.client.get(reverse("admin:booking_user_change", args=[self.ana.pk]))
        self.assertContains(page, url)
        answer = self.client.get(url)
        self.assertEqual(answer["Content-Type"], "text/vcard; charset=utf-8")
        self.assertEqual(
            answer.content.decode().split("\r\n"),
            [
                "BEGIN:VCARD",
                "VERSION:3.0",
                "N:Pérez\\; Gil;Ána TEL:1;;;",
                "FN:Ána TEL:1 Pérez\\; Gil",
                f"EMAIL:{self.ana.email}",
                "TEL;TYPE=CELL:+53 5540 2920",
                "END:VCARD",
                "",
            ],
        )
        staff = reverse("admin:customer_contact", args=[self.boss.pk])
        self.assertEqual(self.client.get(staff).status_code, 404)
        User.objects.filter(pk=self.ana.pk).update(phone="", first_name="", last_name="")
        answer = self.client.get(url)
        self.assertNotContains(answer, "TEL")
        self.assertContains(answer, f"FN:{self.ana.email}")
        for user in (self.ana, User.objects.create_user("eva@example.com", is_staff=True)):
            self.client.force_login(user)
            self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_staff_cannot_manage_staff(self):
        user = self.add_staff()
        self.assertEqual((user.is_staff, user.is_superuser), (True, False))
        self.client.force_login(user)
        for name, status in (
            ("user_changelist", 200),
            ("user_add", 200),
            ("appointment_changelist", 200),
            ("staff_changelist", 403),
            ("staff_add", 403),
            ("room_changelist", 403),
        ):
            with self.subTest(name):
                page = self.client.get(reverse(f"admin:booking_{name}"))
                self.assertEqual(page.status_code, status)
        menu = self.client.get("/admin/")
        self.assertNotContains(menu, reverse("admin:booking_staff_changelist"))
        self.assertNotContains(menu, reverse("admin:booking_room_changelist"))
        for target in (user, self.boss):
            url = reverse("admin:booking_staff_change", args=[target.pk])
            self.assertEqual(self.client.get(url).status_code, 403)
            url = reverse("admin:auth_user_password_change", args=[target.pk])
            self.assertEqual(self.client.get(url).status_code, 403)
        # Nor turn a customer, for example their own second account, into staff.
        url = reverse("admin:booking_user_change", args=[self.ana.pk])
        data = {"email": self.ana.email, "language": "es", "is_staff": "on"}
        self.client.post(url, {**data, "is_superuser": "on", "first_name": "Ana M"})
        self.ana.refresh_from_db()
        self.assertEqual(self.ana.first_name, "Ana M")
        self.assertEqual((self.ana.is_staff, self.ana.is_superuser), (False, False))

    def test_administrator_cannot_lock_themselves_out(self):
        url = reverse("admin:booking_staff_change", args=[self.boss.pk])
        self.client.post(url, {"email": self.boss.email, "language": "de"})
        self.boss.refresh_from_db()
        self.assertEqual(self.boss.language, "de")
        self.assertTrue(self.boss.is_superuser and self.boss.is_active)
        url = reverse("admin:booking_staff_delete", args=[self.boss.pk])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)

    def test_customer_becomes_staff(self):
        url = reverse("admin:booking_user_change", args=[self.ana.pk])
        data = {"email": self.ana.email, "language": "es", "is_staff": "on"}
        staff_url = reverse("admin:booking_staff_change", args=[self.ana.pk])
        self.assertRedirects(self.client.post(url, data), staff_url)
        self.assertTrue(
            User.objects.get(pk=self.ana.pk).has_perm("booking.change_appointment")
        )

    def test_no_show_and_history(self):
        past = book(self.ana, self.service, at(9))
        attended = book(self.ana, self.service, at(10))
        Notification.objects.all().delete()
        url = reverse("admin:booking_appointment_change", args=[past.pk])
        customer = reverse("admin:booking_user_change", args=[self.ana.pk])
        # Impossible before it starts.
        self.client.post(url, {"_no_show": ""})
        past.refresh_from_db()
        self.assertFalse(past.no_show)
        with patch("django.utils.timezone.now", return_value=at(12)):
            self.client.force_login(self.boss)
            self.assertContains(self.client.get("/admin/?day=2027-03-15"), "_no_show")
            answer = self.client.post(url, {"_no_show": "", "next": customer})
            self.assertRedirects(answer, customer)
            page = self.client.get(customer)
            self.assertEqual(list(page.context["past"]), [attended, past])
            stats = {str(k): v for k, v in page.context["stats"]}
            self.assertEqual((stats["Visits"], stats["No-shows"]), (1, 1))
            self.assertEqual(stats["Spent"], "50.00 EUR")
            listed = self.client.get(reverse("admin:booking_user_changelist"))
            row = listed.context["cl"].queryset.get()
            self.assertEqual((row.visit_count, row.no_show_count), (1, 1))
            evil = {"_showed_up": "", "next": "https://evil.example/"}
            answer = self.client.post(url, evil)
            self.assertRedirects(answer, "/admin/?day=2027-03-15")
        past.refresh_from_db()
        self.assertFalse(past.no_show)
        self.assertFalse(Notification.objects.exists())

    def test_customer_who_always_needs_approval(self):
        self.ana.requires_approval = True
        self.ana.save()
        self.assertEqual(book(self.ana, self.service, at(9)).status, "pending")
        self.assertEqual(book(self.boss, self.service, at(10)).status, "confirmed")

    def test_working_hours_form(self):
        self.client.post(
            reverse("admin:booking_workinghours_add"),
            {"weekdays": [5, 6], "opens": "10:00", "closes": "14:00", "room": ""},
        )
        self.assertTrue(WorkingHours.objects.filter(weekdays=[5, 6]).exists())

    def test_appointment_form(self):
        url = reverse("admin:booking_appointment_add")
        with patch("booking.gcal.busy_times", return_value=[(at(9), at(10))]):
            self.assertContains(self.client.post(url, self.form()), "calendar is blocked")
        with patch("booking.gcal.busy_times", side_effect=gcal.CalendarError):
            self.assertContains(self.client.post(url, self.form()), "cannot be checked")
        self.assertEqual(Appointment.objects.count(), 0)
        self.assertEqual(self.client.post(url, self.form()).status_code, 302)
        self.assertEqual(Appointment.objects.get().price, 50)
        self.assertContains(
            self.client.post(url, self.form(start_1="09:30")), "already booked"
        )

    def test_appointments_closest_to_today_first(self):
        # Today is Friday, 12 March.
        for day, hour, status in (
            (date(2027, 3, 31), 9, "confirmed"),
            (date(2027, 3, 10), 9, "confirmed"),
            (date(2027, 3, 14), 9, "pending"),
            (date(2027, 3, 12), 11, "confirmed"),
            (date(2027, 3, 11), 23, "confirmed"),
            (date(2027, 3, 12), 0, "cancelled"),
            (date(2027, 3, 13), 0, "confirmed"),
        ):
            Appointment.objects.create(
                customer=self.ana,
                service=self.service,
                room=self.red,
                start=at(hour, day=day),
                status=status,
            )
        url = reverse("admin:booking_appointment_changelist")
        page = self.client.get(url)
        self.assertEqual(
            [f"{timezone.localtime(a.start):%d %H}" for a in page.context["cl"].result_list],
            ["12 00", "12 11", "13 00", "11 23", "14 09", "10 09", "31 09"],
        )
        self.assertEqual(page.context["cl"].get_ordering_field_columns(), {})
        for text in ("Today", "Tomorrow", "Yesterday", "In 2 days", "2 days ago"):
            self.assertContains(page, f">{text}</small>")
        self.assertContains(page, "12 Mar 2027, 10:00")  # booked on
        # Sorting by a column still works.
        page = self.client.get(url, {"o": "1"})
        self.assertEqual(page.context["cl"].result_list[0].start, at(9, day=date(2027, 3, 10)))

        calendar = reverse("admin:appointment_calendar")
        page = self.client.get(calendar)
        days = {d: len(a) for week in page.context["weeks"] for d, a in week if a}
        self.assertEqual(days, {date(2027, 3, d): 1 for d in (10, 11, 12, 13, 14, 31)})
        page = self.client.get(calendar, {"month": "2027-02-10"})
        self.assertEqual(page.context["first"], date(2027, 2, 1))
        for month in ("x", "0001-01-01", "9999-12-31"):
            page = self.client.get(calendar, {"month": month})
            self.assertEqual(page.context["first"], date(2027, 3, 1))
        self.client.force_login(User.objects.create_user("eva@example.com", is_staff=True))
        self.assertEqual(self.client.get(calendar).status_code, 403)

    def test_book_for_a_customer(self):
        book_url = reverse("admin:appointment_book")
        self.assertRedirects(
            self.client.get(reverse("admin:booking_appointment_add")), book_url
        )
        overview = self.client.get(reverse("admin:index"), {"day": MONDAY})
        self.assertContains(overview, f"{book_url}?day={MONDAY}")
        self.assertContains(overview, f"{book_url}?room={self.red.pk}&amp;day={MONDAY}")

        def times(**query):
            page = self.client.get(book_url, {"day": MONDAY, **query})
            starts = [s for part in page.context["times"].values() for s in part]
            return [f"{timezone.localtime(s):%H:%M}" for s in starts]

        everything = ["09:00", "09:30", "10:00", "10:30", "11:00"]
        self.assertEqual(times(), everything)
        # The notice and the window are only for customers.
        Business.objects.update(booking_window_days=1, booking_notice_hours=700)
        self.assertEqual(times(), everything)
        self.assertEqual(self.times(), [])
        # A chosen room takes any service.
        self.assertEqual(times(room=self.blue.pk), everything)

        url = f"{book_url}?day={MONDAY}&start={quote(at(9).isoformat())}"
        self.assertContains(self.client.get(url), "Existing customer")
        data = {"who": "existing", "room": self.red.pk, "notes": "By phone"}
        self.assertContains(self.client.post(url, data), "Choose a customer.")
        data["customer"] = self.ana.pk
        self.ana.is_active = False
        self.ana.save()
        self.assertContains(self.client.post(url, data), "This customer is blocked.")
        self.ana.is_active = True
        self.ana.save()
        # Only free rooms.
        page = self.client.post(url, {**data, "room": self.blue.pk})
        self.assertEqual(list(page.context["form"].errors), ["room"])
        self.assertFalse(Appointment.objects.exists())

        answer = self.client.post(url, data)
        self.assertRedirects(answer, f"{reverse('admin:index')}?day={MONDAY}")
        appointment = Appointment.objects.get()
        self.assertEqual(
            (appointment.customer, appointment.room, appointment.start),
            (self.ana, self.red, at(9)),
        )
        self.assertEqual((appointment.status, appointment.notes), ("confirmed", "By phone"))
        self.assertFalse(appointment.booked_online)
        self.assertEqual(Notification.objects.get().to, self.ana.email)
        self.assertEqual(times(), ["10:00", "10:30", "11:00"])
        # Sent twice, or taken by someone else meanwhile.
        page = self.client.post(url, data, follow=True)
        self.assertContains(page, "no longer available")
        self.assertEqual(Appointment.objects.count(), 1)

        with patch("booking.gcal.busy_times", side_effect=gcal.CalendarError):
            self.assertContains(self.client.get(book_url), "cannot be checked")
        for query in ("day=x&start=x", "day=9999-12-31", "month=2027-13-01", "room=x&service=²"):
            with self.subTest(query=query):
                page = self.client.get(f"{book_url}?{query}", follow=True)
                self.assertEqual(page.status_code, 200)

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE)
    def test_book_for_a_new_customer(self):
        book_url = reverse("admin:appointment_book")
        url = f"{book_url}?day={MONDAY}&start={quote(at(9).isoformat())}"
        data = {
            "who": "new",
            "room": self.red.pk,
            "first_name": "Eva",
            "last_name": "Sol",
            "email": self.ana.email.upper(),
            "language": "de",
        }
        self.assertContains(self.client.post(url, data), "already exists")
        self.assertContains(self.client.post(url, {**data, "email": ""}), "required")
        self.assertFalse(Appointment.objects.exists())
        self.client.post(url, {**data, "email": "Eva@Example.com"})
        eva = User.objects.get(email="eva@example.com")
        self.assertEqual((eva.get_full_name(), eva.language), ("Eva Sol", "de"))
        self.assertFalse(eva.is_staff or eva.has_usable_password())
        self.assertEqual(eva.appointments.get().start, at(9))
        # Nobody is added when the time is gone.
        self.client.post(url, {**data, "email": "late@example.com"})
        self.assertFalse(User.objects.filter(email="late@example.com").exists())
        # They find it when they sign in for the first time.
        self.client.logout()
        self.google_login("eva@example.com")
        self.assertEqual(int(self.client.session["_auth_user_id"]), eva.pk)
        self.assertContains(self.client.get(reverse("appointments")), "09:00")

    def test_who_can_book_for_customers(self):
        url = f"{reverse('admin:appointment_book')}?day={MONDAY}"
        url += f"&start={quote(at(9).isoformat())}"
        helper = User.objects.create_user("helper@example.com", "pw", is_staff=True)
        self.client.force_login(helper)
        self.assertEqual(self.client.get(url).status_code, 403)
        helper.user_permissions.add(Permission.objects.get(codename="add_appointment"))
        self.assertNotContains(self.client.get(url), "New customer")
        data = {"who": "new", "room": self.red.pk, "email": "eva@example.com"}
        self.client.post(url, data)
        self.assertFalse(User.objects.filter(email="eva@example.com").exists())
        self.assertFalse(Appointment.objects.exists())

    def test_manager_books_any_service_in_any_room(self):
        self.assertNotIn(self.blue, self.service.rooms.all())
        url = reverse("admin:booking_appointment_add")
        self.client.post(url, self.form(room=self.blue.pk))
        appointment = Appointment.objects.get()
        self.assertEqual(appointment.room, self.blue)
        # A later change of the room or service must not cancel it.
        url = reverse("admin:booking_room_change", args=[self.blue.pk])
        self.client.post(url, {**NO_HOURS, "name": "Navy", "active": "on"})
        self.blue.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual((self.blue.name, appointment.status), ("Navy", "confirmed"))
        # Customers still only get the rooms of the service.
        self.assertEqual(book(self.ana, self.service, at(9)).room, self.red)

    def test_bulk_decline_and_delete_protection(self):
        self.service.requires_approval = True
        self.service.save()
        appointment = book(self.ana, self.service, at(9))
        delete = reverse("admin:booking_appointment_delete", args=[appointment.pk])
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 403)
        self.client.post(
            reverse("admin:booking_appointment_changelist"),
            {"action": "decline_selected", "_selected_action": [appointment.pk]},
        )
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, "declined")
        self.client.post(delete, {"post": "yes"})
        self.assertFalse(Appointment.objects.exists())

    @override_settings(GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret")
    def test_connect_calendar(self):
        connect = reverse("admin:booking_calendarconnection_connect")
        callback = reverse("admin:calendar_callback")
        granted = {"refresh_token": "r", "scope": gcal.SCOPES}
        granted |= {"access_token": "t", "expires_in": 3600}
        with (
            patch("booking.gcal._token_request", return_value=granted),
            patch(
                "booking.gcal.requests.request",
                return_value=response(items=[], id="own"),
            ),
        ):
            self.client.get(connect)
            self.client.get(callback, {"state": "forged", "code": "c"})
            self.assertFalse(CalendarConnection.objects.exists())
            self.assertIn("accounts.google.com", self.client.get(connect).url)
            state = self.client.session["calendar_state"]
            self.client.get(callback, {"state": state, "code": "c"})
        connection = CalendarConnection.objects.get()
        self.assertEqual(
            (connection.refresh_token, connection.calendar_id), ("r", "own")
        )

        # The button is only offered when it is needed.
        page = reverse("admin:booking_calendarconnection_changelist")
        self.assertEqual(self.client.get(page).status_code, 302)
        CalendarConnection.objects.update(last_error="invalid_grant")
        self.assertContains(self.client.get(page), connect)


class CancellationTests(Base):
    """Changes that make existing appointments impossible."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)
        self.service.rooms.add(self.blue)
        self.first = book(self.ana, self.service, at(9))
        self.second = book(self.ana, self.service, at(9))
        self.assertEqual((self.first.room, self.second.room), (self.blue, self.red))
        Notification.objects.all().delete()

    def statuses(self):
        for appointment in (self.first, self.second):
            appointment.refresh_from_db()
        return self.first.status, self.second.status

    def change(self, url, data, cancelled, reason="Holiday"):
        """Send a change, check that nothing happens before the approval, approve."""
        page = self.client.post(url, data)
        self.assertEqual(page.context["appointments"], cancelled)
        self.assertNotContains(page, "successfully")
        self.assertEqual(self.statuses(), ("confirmed", "confirmed"))
        approval = {"_cancel_appointments": "1", "cancel-reason": reason}
        for name, value in page.context["posted"]:
            approval.setdefault(name, []).append(value)
        page = self.client.post(url, approval, follow=True)
        self.assertContains(page, f"Appointments cancelled: {len(cancelled)}")
        for appointment in (self.first, self.second):
            appointment.refresh_from_db()
            expected = "cancelled" if appointment in cancelled else "confirmed"
            self.assertEqual(appointment.status, expected)
        mails = Notification.objects.filter(to=self.ana.email)
        self.assertEqual(mails.count(), len(cancelled))
        self.assertIn(reason, mails.first().body)

    def url(self, name, *args):
        return reverse(f"admin:booking_{name}", args=args)

    def service_form(self, **changes):
        return {
            "name_en": "Massage",
            "name_es": "Masaje",
            "name_de": "Massage",
            "duration_minutes": 60,
            "price": 50,
            "rooms": [self.red.pk, self.blue.pk],
            "active": "on",
            **changes,
        }

    def test_block_customer(self):
        visitor = self.client_class()
        visitor.force_login(self.ana)
        self.assertEqual(visitor.get(reverse("appointments")).status_code, 200)
        data = {"email": self.ana.email, "language": "en", "blocked": "on"}
        url = self.url("user_change", self.ana.pk)
        self.change(url, data, [self.first, self.second])
        self.assertEqual(visitor.get(reverse("appointments")).status_code, 302)
        form = {
            "customer": self.ana.pk,
            "service": self.service.pk,
            "room": self.red.pk,
            "start_0": "2027-03-15",
            "start_1": "09:00",
            "status": "confirmed",
        }
        page = self.client.post(self.url("appointment_add"), form)
        self.assertContains(page, "This customer is blocked.")
        del data["blocked"]
        self.client.post(url, data)
        self.assertEqual(visitor.get(reverse("appointments")).status_code, 200)

    def test_disable_service(self):
        data = self.service_form()
        del data["active"]
        url = self.url("service_change", self.service.pk)
        self.change(url, data, [self.first, self.second])

    def test_take_room_from_service(self):
        url = self.url("service_change", self.service.pk)
        self.change(url, self.service_form(rooms=[self.red.pk]), [self.first])

    def test_harmless_change(self):
        url = self.url("service_change", self.service.pk)
        answer = self.client.post(url, self.service_form(price=60, duration_minutes=90))
        self.assertEqual(answer.status_code, 302)
        self.assertEqual(self.statuses(), ("confirmed", "confirmed"))

    def test_disable_room(self):
        data = {**NO_HOURS, "name": "Blue", "services": [self.service.pk]}
        self.change(self.url("room_change", self.blue.pk), data, [self.first])

    def test_hours_of_a_room(self):
        url = self.url("room_change", self.blue.pk)
        self.assertContains(self.client.get(url), "General hours:")
        data = {
            "name": "Blue",
            "active": "on",
            "services": [self.service.pk],
            "workinghours_set-TOTAL_FORMS": 1,
            "workinghours_set-INITIAL_FORMS": 0,
            "workinghours_set-0-room": self.blue.pk,
            "workinghours_set-0-weekdays": [0, 1, 2, 4],
            "workinghours_set-0-opens": "10:00",
            "workinghours_set-0-closes": "14:00",
        }
        # The blue room now opens after its appointment at 9.
        self.change(url, data, [self.first])
        own = self.blue.workinghours_set.get()
        self.assertEqual(str(own), "Mon–Wed, Fri 10:00–14:00")
        self.assertContains(self.client.get(url), str(own))
        # The other page has only the general hours and leads to the room.
        general = self.client.get(self.url("workinghours_changelist"))
        self.assertNotIn(own, general.context["cl"].queryset)
        self.assertEqual(general.context["own_hours"], [self.blue])
        self.assertEqual(general.context["general_hours"], [self.red])

    def test_room_without_any_hours(self):
        WorkingHours.objects.all().delete()
        url = self.url("room_change", self.blue.pk)
        text = "No hours: closed every day"
        self.assertContains(self.client.get(url), text)
        self.assertContains(self.client.get(self.url("room_changelist")), text)
        page = self.client.get("/admin/?day=2027-03-15")
        self.assertTrue(all(a["never_open"] for a in page.context["agendas"]))

    def test_services_of_a_room(self):
        facial = Service.objects.create(name_en="Facial", duration_minutes=30, price=1)
        data = {
            **NO_HOURS,
            "name": "Green",
            "active": "on",
            "services": [facial.pk],
        }
        self.client.post(self.url("room_add"), data)
        self.assertEqual(list(Room.objects.get(name="Green").services.all()), [facial])
        # Taking a service away cancels its appointments in this room only.
        url = self.url("room_change", self.blue.pk)
        page = self.client.get(url)
        self.assertEqual(self.ticked(page, "services"), [False, True])
        self.change(url, {**data, "name": "Blue"}, [self.first])
        self.assertEqual(list(self.blue.services.all()), [facial])
        self.assertEqual(list(self.service.rooms.all()), [self.red])
        viewer = User.objects.create_user("viewer@example.com", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_room"))
        self.client.force_login(viewer)
        self.assertContains(self.client.get(url), "Facial")

    def test_remove_room(self):
        WorkingHours.objects.create(
            weekdays=[0], opens=time(9), closes=time(12), room=self.blue
        )
        url = self.url("room_delete", self.blue.pk)
        self.change(url, {"post": "yes"}, [self.first])
        self.assertEqual(self.first.room.name, "Blue")
        self.assertEqual(list(Room.objects.all()), [self.red])
        self.assertFalse(WorkingHours.objects.filter(room__isnull=False).exists())
        self.assertContains(self.client.get(self.url("appointment_changelist")), "Blue")
        page = self.client.get(self.url("appointment_change", self.first.pk))
        self.assertContains(page, "Blue")
        # The name is free again, but still cannot be used twice.
        for count in (2, 2):
            data = {**NO_HOURS, "name": "Blue", "active": "on"}
            self.client.post(self.url("room_add"), data)
            self.assertEqual(Room.objects.count(), count)

    def test_remove_services_from_the_list(self):
        data = {
            "action": "delete_selected",
            "_selected_action": [self.service.pk],
            "post": "yes",
        }
        url = self.url("service_changelist")
        self.change(url, data, [self.first, self.second])
        self.assertFalse(Service.objects.exists())
        self.assertEqual(self.first.service.name, "Massage")
        self.client.force_login(self.ana)
        self.assertContains(self.client.get(reverse("appointments")), "Massage")

    def test_remove_unused_service(self):
        unused = Service.objects.create(name_en="Unused", duration_minutes=5, price=1)
        self.client.post(self.url("service_delete", unused.pk), {"post": "yes"})
        self.assertFalse(Service._base_manager.filter(pk=unused.pk).exists())

    def test_special_day(self):
        data = {"first_day": "2027-03-15", "rooms": [self.red.pk]}
        self.change(self.url("specialday_add"), data, [self.second])
        self.assertEqual(SpecialDay.objects.count(), 1)

    def test_yearly_special_day_cancels(self):
        data = {
            "repeats": "on",
            "yearly_first_0": "15",
            "yearly_first_1": "3",
            "rooms": [self.red.pk],
        }
        self.change(self.url("specialday_add"), data, [self.second])

    def test_dates_of_yearly_special_days(self):
        url = self.url("specialday_add")
        rooms = {"rooms": [self.red.pk, self.blue.pk]}

        def yearly(*values):
            names = ("first_0", "first_1", "last_0", "last_1")
            fields = {f"yearly_{n}": v for n, v in zip(names, values)}
            return {**rooms, **fields, "repeats": "on", "first_day": "nonsense"}

        for values in ((), ("31", "2"), ("1", ""), ("1", "5", "x", "5")):
            with self.subTest(values):
                page = self.client.post(url, yearly(*values))
                self.assertEqual(page.status_code, 200)
                errors = page.context["adminform"].form.errors
                self.assertEqual(len(errors), 1, errors)
        self.assertEqual(self.client.post(url, rooms).status_code, 200)
        self.assertFalse(SpecialDay.objects.exists())

        self.client.post(url, yearly("24", "12", "2", "1"))
        special = SpecialDay.objects.get()
        self.assertEqual(str(special), "December 24 – January 2")
        self.assertTrue(special.covers(date(2031, 1, 1)))
        self.client.post(url, yearly("29", "2"))
        self.assertTrue(SpecialDay.objects.filter(first_day=date(2000, 2, 29)).exists())

        url = self.url("specialday_change", special.pk)
        form = self.client.get(url).context["adminform"].form
        self.assertIsNone(form["first_day"].value())
        self.assertEqual(form["yearly_first"].value(), date(2000, 12, 24))
        # Back to a normal day: now the other dates are ignored.
        self.client.post(
            url, {**rooms, "first_day": "2027-05-01", "yearly_first_0": "99"}
        )
        special.refresh_from_db()
        self.assertEqual(
            (special.repeats, special.first_day, special.last_day),
            (False, date(2027, 5, 1), date(2027, 5, 1)),
        )

    def test_past_special_days_are_hidden(self):
        past, yearly, now, later = (
            SpecialDay.objects.create(first_day=first, last_day=last, repeats=repeats)
            for first, last, repeats in (
                (date(2027, 3, 1), date(2027, 3, 11), False),
                (date(2026, 1, 1), date(2026, 1, 1), True),
                (date(2027, 3, 10), date(2027, 3, 12), False),
                (date(2027, 4, 1), date(2027, 4, 1), False),
            )
        )
        for when, expected in (
            ("", [yearly, now, later]),
            ("?when=past", [past]),
            ("?when=all", [yearly, past, now, later]),
        ):
            page = self.client.get(self.url("specialday_changelist") + when)
            self.assertEqual(list(page.context["cl"].queryset), expected)
            self.assertContains(page, "Current and upcoming")

    def test_rooms_of_a_special_day(self):
        green = Room.objects.create(name="Green")
        url = self.url("specialday_add")
        page = self.client.get(url)
        self.assertEqual(self.ticked(page, "rooms"), [True] * 3)
        self.assertContains(page, "Select all")
        day = {"first_day": "2027-03-22"}
        self.assertContains(self.client.post(url, day), "This field is required")
        # Two of three rooms, one of which is removed later, then the other one.
        self.client.post(url, {**day, "rooms": [green.pk, self.red.pk]})
        special = SpecialDay.objects.get()
        self.assertEqual(special.room_ids, {green.pk, self.red.pk})
        green.remove()
        self.assertEqual(list(special.rooms.all()), [self.red])
        self.red.remove()
        self.assertFalse(SpecialDay.objects.exists())
        # All rooms selected also covers rooms that are added later.
        self.client.post(url, {**day, "rooms": [self.blue.pk]})
        self.assertEqual(SpecialDay.objects.get().room_ids, set())

    def test_special_day_that_still_fits(self):
        data = {
            "first_day": "2027-03-15",
            "opens": "08:00",
            "closes": "10:00",
            "rooms": [self.red.pk, self.blue.pk],
        }
        answer = self.client.post(self.url("specialday_add"), data)
        self.assertEqual(answer.status_code, 302)
        self.assertEqual(self.statuses(), ("confirmed", "confirmed"))

    def test_working_hours(self):
        hours = WorkingHours.objects.get()
        data = {"weekdays": [0, 1], "opens": "10:00", "closes": "12:00"}
        url = self.url("workinghours_change", hours.pk)
        self.change(url, data, [self.first, self.second])

    def test_move_to_a_free_room(self):
        green = Room.objects.create(name="Green")
        self.service.rooms.add(green)
        url = self.url("specialday_add")
        data = {"first_day": "2027-03-15", "rooms": [self.red.pk, self.blue.pk]}
        first, second = (f"cancel-move_{a.pk}" for a in (self.first, self.second))
        move = {**data, "_move_appointments": "1", "cancel-reason": "Repairs"}

        def refused(answers, text):
            page = self.client.post(url, {**move, **answers})
            self.assertContains(page, text)
            self.assertEqual(self.statuses(), ("confirmed", "confirmed"))
            self.assertFalse(SpecialDay.objects.exists())
            self.assertFalse(Notification.objects.exists())

        # Only one of the two can have the room.
        page = self.client.post(url, data)
        self.assertContains(page, "Move to Green", count=2)
        self.assertContains(page, "_cancel_appointments")
        fields = [field for _a, field, _movable in page.context["form"].rows()]
        self.assertEqual([f.value() for f in fields], [green.pk, "cancel"])
        refused({first: green.pk, second: green.pk}, "already moved another")
        # One that was not on the page yet, and a room that is not possible.
        refused({first: green.pk}, "required")
        refused({first: self.red.pk, second: "cancel"}, "Select a valid choice")
        # Somebody books the room at the same moment.
        other = Appointment.objects.create(
            customer=self.boss, service=self.service, room=green, start=at(9)
        )
        Notification.objects.all().delete()
        with patch("booking.admin.free_rooms", return_value=[green]):
            refused({first: green.pk, second: "cancel"}, "booked meanwhile")
        page = self.client.post(url, data)
        self.assertNotContains(page, "Move to")
        other.delete()
        Notification.objects.all().delete()

        page = self.client.post(
            url, {**move, first: green.pk, second: "cancel"}, follow=True
        )
        self.assertContains(page, "Appointments moved: 1")
        self.assertContains(page, "Appointments cancelled: 1")
        self.assertEqual(self.statuses(), ("confirmed", "cancelled"))
        self.assertEqual(self.first.room, green)
        mails = {n.appointment_id: n.body for n in Notification.objects.all()}
        self.assertIn("Green", mails[self.first.pk])
        self.assertNotIn("Repairs", mails[self.first.pk])
        self.assertIn("Repairs", mails[self.second.pk])

    def test_moving_does_not_help(self):
        Room.objects.create(name="Other")  # the service is not possible there
        self.second.delete()
        url = self.url("service_change", self.service.pk)
        page = self.client.post(url, self.service_form(active=""))
        self.assertEqual(page.context["appointments"], [self.first])
        self.assertNotContains(page, "Move to")

    def test_appointment_outside_working_hours(self):
        Appointment.objects.exclude(pk=self.first.pk).delete()
        self.first.start = at(20, day=MONDAY + timedelta(days=5))
        self.first.save()
        hours = WorkingHours.objects.get()
        data = {"weekdays": [0, 1], "opens": "10:00", "closes": "12:00"}
        self.client.post(self.url("workinghours_change", hours.pk), data)
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, "confirmed")
        # Closing that very day does concern it.
        data = {"first_day": "2027-03-20", "rooms": [self.red.pk, self.blue.pk]}
        page = self.client.post(self.url("specialday_add"), data)
        self.assertEqual(page.context["appointments"], [self.first])
