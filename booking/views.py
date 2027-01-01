import secrets
from calendar import Calendar
from datetime import date, datetime, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordChangeView
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_safe
from django_prometheus.exports import ExportToDjangoView

from .forms import BookingForm, SetPasswordForm
from .gcal import CalendarError
from .models import Appointment, Business, Service, User
from .notifications import notify_manager
from .slots import LimitReached, SlotTaken, book, free_slots

# On the home page: how far to look for free times and how many to show.
DAYS_PREVIEWED = 14
TIMES_PREVIEWED = 5


def fresh_install():
    return not User.objects.exists()


def password_login():
    """Whether anybody can use the login form of the admin."""
    staff = User.objects.filter(is_staff=True, is_active=True)
    return any(user.has_usable_password() for user in staff)


def business(request):
    # Functions, so that only the pages that use them ask the database.
    return {
        "business": Business.get(),
        "fresh_install": fresh_install,
        "password_login": password_login,
    }


def change_password(request):
    if request.user.has_usable_password():
        return admin.site.password_change(request)
    return PasswordChangeView.as_view(
        form_class=SetPasswordForm,
        template_name="admin/set_password.html",
        success_url=reverse("admin:password_change_done"),
        extra_context=admin.site.each_context(request),
    )(request)


def for_customers(view):
    """Staff book and change appointments in the admin."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.user.is_staff:
            return redirect("admin:index")
        return view(request, *args, **kwargs)

    return wrapper


def _bookable():
    return Service.objects.filter(active=True, rooms__active=True).distinct()


def _calendar_error(request):
    messages.error(
        request,
        _("We cannot check free times at the moment. Please try again in a few minutes."),
    )


def _limit_reached(request):
    messages.error(
        request,
        _(
            "Your limit of upcoming appointments is %(limit)s. Cancel one or contact "
            "us to book another."
        )
        % {"limit": request.user.booking_limit},
    )
    return redirect("appointments")


@require_safe
@for_customers
def home(request):
    if not request.user.is_authenticated and fresh_install():
        return redirect("account_login")
    services = list(_bookable())
    today = timezone.localdate()
    try:
        for service in services:
            days = free_slots(service, today, today + timedelta(days=DAYS_PREVIEWED))
            service.next_day = next((day for day in days if days[day]), None)
            service.next_times = list(days.get(service.next_day, {}))[:TIMES_PREVIEWED]
    except CalendarError:
        # The services are still worth showing; choosing a time explains it.
        pass
    return render(request, "booking/home.html", {"services": services})


@require_safe
@for_customers
def choose_time(request, service_id):
    service = get_object_or_404(_bookable(), pk=service_id)
    today = timezone.localdate()
    last = today + timedelta(days=Business.get().booking_window_days)
    try:
        days = free_slots(service, today, last)
    except CalendarError:
        _calendar_error(request)
        return render(request, "booking/choose_time.html", {"service": service})

    # Each month with its first free day, which is where its link leads.
    months = {}
    for day, slots in days.items():
        month = day.replace(day=1)
        months[month] = months.get(month) or (day if slots else None)
    try:
        chosen = date.fromisoformat(request.GET.get("day", ""))
    except ValueError:
        chosen = None
    if chosen not in days:
        chosen = next(filter(None, months.values()), today)

    times = {_("Morning"): [], _("Afternoon"): []}
    morning, afternoon = times.values()
    for start in days[chosen]:
        (morning if timezone.localtime(start).hour < 12 else afternoon).append(start)
    return render(
        request,
        "booking/choose_time.html",
        {
            "service": service,
            "chosen": chosen,
            "months": months,
            "weeks": Calendar().monthdatescalendar(chosen.year, chosen.month),
            "free_days": {day for day, slots in days.items() if slots},
            "times": times,
        },
    )


@login_required
@for_customers
def confirm(request, service_id):
    service = get_object_or_404(_bookable(), pk=service_id)
    try:
        start = datetime.fromisoformat(request.GET.get("start", ""))
    except ValueError:
        raise Http404 from None
    if timezone.is_naive(start):
        raise Http404
    window = timedelta(days=Business.get().booking_window_days + 1)
    if not timezone.now() < start < timezone.now() + window:
        return redirect("choose_time", service.pk)
    if request.method != "POST" and request.user.at_booking_limit:
        return _limit_reached(request)
    form = BookingForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if request.user.language != get_language():
            request.user.language = get_language()
            request.user.save(update_fields=["language"])
        try:
            appointment = book(
                request.user, service, start, form.cleaned_data["notes"]
            )
        except SlotTaken:
            messages.error(
                request, _("This time is no longer available. Please choose another.")
            )
            url = reverse("choose_time", args=[service.pk])
            return redirect(f"{url}?day={timezone.localdate(start)}")
        except LimitReached:
            return _limit_reached(request)
        except CalendarError:
            _calendar_error(request)
        else:
            if appointment.status == Appointment.Status.PENDING:
                text = _("Request sent. We will email you when it is confirmed.")
            else:
                text = _("Your appointment is confirmed. We sent you an email.")
            messages.success(request, text)
            return redirect("appointments")
    return render(
        request,
        "booking/confirm.html",
        {
            "service": service,
            "start": start,
            "form": form,
            "requires_approval": service.requires_approval
            or request.user.requires_approval,
            "holds_requests": service.holds_requests,
        },
    )


@login_required
@require_safe
@for_customers
def appointments(request):
    mine = request.user.appointments.select_related("service", "room")
    now = timezone.now()
    return render(
        request,
        "booking/appointments.html",
        {
            "upcoming": mine.filter(
                end__gte=now, status__in=Appointment.ACTIVE
            ).order_by("start"),
            "history": mine.exclude(end__gte=now, status__in=Appointment.ACTIVE)[:50],
        },
    )


@login_required
@for_customers
@transaction.atomic
def cancel(request, uid):
    # Locked, so that a change made by the manager meanwhile is not overwritten.
    appointment = get_object_or_404(
        request.user.appointments.select_for_update(), uid=uid
    )
    if not appointment.can_cancel:
        messages.error(request, _("This appointment can no longer be cancelled online."))
        return redirect("appointments")
    if request.method == "POST":
        appointment.status = Appointment.Status.CANCELLED
        appointment.save()
        notify_manager(appointment)
        messages.success(request, _("Your appointment was cancelled."))
        return redirect("appointments")
    return render(request, "booking/cancel.html", {"appointment": appointment})


@require_safe
def metrics(request):
    expected = f"Bearer {settings.METRICS_TOKEN}".encode()
    given = request.headers.get("Authorization", "").encode()
    allowed = settings.METRICS_TOKEN and secrets.compare_digest(given, expected)
    if not (settings.DEBUG or allowed):
        raise Http404
    return ExportToDjangoView(request)
