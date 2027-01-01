import mimetypes
from datetime import timedelta
from email.message import MIMEPart

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _

from .models import Business, Notification

CUSTOMER_MESSAGES = {
    "pending": (
        _("We received your booking request"),
        _("We will let you know as soon as it is confirmed. Your time is reserved."),
    ),
    "requested": (
        _("We received your booking request"),
        _("We will let you know if we can confirm it. Until then the time is not reserved."),
    ),
    "confirmed": (
        _("Your appointment is confirmed"),
        _("We look forward to seeing you."),
    ),
    "declined": (
        _("We could not accept your booking request"),
        _("We are sorry. You are welcome to choose another time."),
    ),
    "cancelled": (
        _("Your appointment was cancelled"),
        _("This appointment will not take place."),
    ),
    "changed": (
        _("Your appointment was changed"),
        _("Please check the new details below."),
    ),
}
MANAGER_MESSAGES = {
    "pending": (_("New booking to approve"), _("Please confirm or decline it.")),
    "confirmed": (_("New booking"), _("It was confirmed automatically.")),
    "cancelled": (
        _("Booking cancelled by the customer"),
        _("The time is available again."),
    ),
}


def _queue(appointment, to, language, message, button, path):
    business = Business.get()
    with translation.override(business.enabled_language(language)):
        subject, intro = message
        context = {
            "appointment": appointment,
            "business": business,
            "subject": subject,
            "intro": intro,
            "button": button,
            "site_url": settings.SITE_URL,
            "url": settings.SITE_URL + path,
        }
        Notification.objects.create(
            appointment=appointment,
            to=to,
            subject=str(subject),
            body=render_to_string("booking/email.txt", context),
            html=render_to_string("booking/email.html", context),
        )


def notify_customer(appointment, event):
    customer = appointment.customer
    if event == "pending" and not appointment.holds_time:
        event = "requested"
    _queue(
        appointment,
        customer.email,
        customer.language,
        CUSTOMER_MESSAGES[event],
        _("My appointments"),
        reverse("appointments"),
    )


def notify_manager(appointment):
    if manager := Business.get().recipient:
        _queue(
            appointment,
            manager.email,
            manager.language,
            MANAGER_MESSAGES[appointment.status],
            _("Open booking"),
            reverse("admin:booking_appointment_change", args=[appointment.pk]),
        )


def notify_calendar_disconnected():
    if manager := Business.get().recipient:
        text = _(
            "Google no longer accepts the calendar connection. Customers cannot "
            "book until you connect it again or remove it."
        )
        _queue(
            None,
            manager.email,
            manager.language,
            (_("Your calendar needs to be reconnected"), text),
            _("Open calendar settings"),
            reverse("admin:booking_calendarconnection_changelist"),
        )


def _send(message):
    email = EmailMultiAlternatives(message.subject, message.body, to=[message.to])
    if message.html:
        email.attach_alternative(message.html, "text/html")
    if "cid:logo" in message.html and (logo := Business.get().logo):
        # Sent along, because email programs cannot load it from a local site and
        # often block images from the internet.
        try:
            content = logo.read()
        except OSError:
            pass  # an email without the logo is better than none
        else:
            part = MIMEPart()
            maintype, subtype = mimetypes.guess_type(logo.name)[0].split("/")
            part.set_content(
                content, maintype, subtype, disposition="inline", cid="<logo>"
            )
            email.attach(part)
    email.send()


def send_due():
    due = Notification.objects.filter(
        sent_at=None,
        attempts__lt=Notification.MAX_ATTEMPTS,
        next_attempt__lte=timezone.now(),
    )
    for pk in list(due.order_by("pk").values_list("pk", flat=True)):
        with transaction.atomic():
            message = due.select_for_update(skip_locked=True).filter(pk=pk).first()
            if message is None:
                continue
            message.attempts += 1
            try:
                _send(message)
            except Exception as error:  # any failure must be retried and visible
                message.error = str(error) or repr(error)
                message.next_attempt = timezone.now() + timedelta(
                    minutes=2**message.attempts
                )
            else:
                message.sent_at = timezone.now()
                message.error = ""
            message.save()
