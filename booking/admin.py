import re
import secrets
from calendar import Calendar
from collections import defaultdict
from datetime import date, timedelta
from functools import partial

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Count, DateField, Q, Sum, Value
from django.db.models.functions import Greatest, TruncDate
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.dates import MONTHS
from django.utils.dateparse import parse_datetime
from django.utils.formats import date_format, localize, number_format
from django.utils.html import format_html, format_html_join
from django.utils.http import (
    content_disposition_header,
    url_has_allowed_host_and_scheme,
)
from django.utils.safestring import mark_safe
from django.utils.text import capfirst
from django.utils.translation import get_language, get_language_info, gettext
from django.utils.translation import gettext_lazy as _
from modeltranslation.admin import TabbedTranslationAdmin
from unfold.admin import ModelAdmin, StackedInline
from unfold.decorators import action, display
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm
from unfold.widgets import (
    UnfoldAdminCheckboxSelectMultipleWidget,
    UnfoldAdminColorInputWidget,
    UnfoldAdminRadioSelectWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldBooleanSwitchWidget,
)

from . import gcal
from .agenda import room_agendas, timeline, week
from .impact import check_upcoming, made_impossible
from .slots import (
    SlotTaken,
    by_part_of_day,
    confirm,
    free_rooms,
    free_slots,
    room_to_confirm,
)
from .models import (
    DEFAULT_COLORS,
    Appointment,
    Business,
    CalendarConnection,
    Notification,
    Room,
    Service,
    SpecialDay,
    Staff,
    User,
    WorkingHours,
    all_languages,
    luminance,
    mix,
)

for model in (Group, EmailAddress, SocialAccount, SocialApp, SocialToken):
    admin.site.unregister(model)

STATUS_COLORS = {
    Appointment.Status.PENDING: "warning",
    Appointment.Status.CONFIRMED: "success",
    Appointment.Status.DECLINED: "danger",
    Appointment.Status.CANCELLED: "danger",
    "no_show": "danger",
}


def languages(request):
    return [get_language_info(code) for code in Business.get().languages]


DEFAULT_SHADES = {
    "50": "#f9f5fa",
    "100": "#f0e6f2",
    "200": "#dfcbe4",
    "300": "#c5a3cd",
    "400": "#a476ae",
    "500": "#81508b",
    "600": "#5f2f67",
    "700": "#4c2453",
    "800": "#3f1d45",
    "900": "#35163a",
    "950": "#1f0b23",
}


def shades(_request):
    """The shades of the admin that fit the colour of the business."""
    color = Business.get().color
    if color == DEFAULT_COLORS[0]:
        # A copy, because unfold changes it.
        return dict(DEFAULT_SHADES)
    # The darkest colours would disappear in the dark mode.
    while luminance(color) < 0.045:
        color = mix(color, "#ffffff", 0.05)
    light = {"50": 0.95, "100": 0.88, "200": 0.74, "300": 0.56, "400": 0.45, "500": 0.3}
    dark = {"600": 0, "700": 0.2, "800": 0.34, "900": 0.45, "950": 0.67}
    return {
        **{name: mix(color, "#ffffff", share) for name, share in light.items()},
        **{name: mix(color, "#000000", share) for name, share in dark.items()},
    }


def show_languages(request):
    return len(Business.get().languages) > 1


# The badges of the menu, which are only shown when something has to be done.


def pending_requests(request):
    if not request.user.has_perm("booking.view_appointment"):
        return ""
    return (
        Appointment.objects.filter(status="pending", end__gte=timezone.now()).count()
        or ""
    )


def broken_calendar(request):
    return "!" if CalendarConnection.objects.exclude(last_error="").exists() else ""


def failed_messages(request):
    return (
        Notification.objects.filter(
            sent_at=None, attempts__gte=Notification.MAX_ATTEMPTS
        ).count()
        or ""
    )


def total_price(appointments):
    """One (amount, currency) for each currency. Nothing is converted."""
    totals = appointments.order_by("currency").values_list("currency")
    return [
        (number_format(amount, 2, force_grouping=True), currency)
        for currency, amount in totals.annotate(Sum("price"))
    ]


def day_from(request, name):
    today = timezone.localdate()
    try:
        day = date.fromisoformat(request.GET.get(name, ""))
    except ValueError:
        return today
    return today if abs(day.year - today.year) > 100 else day


def relative_day(moment):
    days = (timezone.localdate(moment) - timezone.localdate()).days
    near = {0: _("Today"), 1: _("Tomorrow"), -1: _("Yesterday")}
    if days in near:
        return near[days]
    text = gettext("In %(days)s days") if days > 0 else gettext("%(days)s days ago")
    return text % {"days": abs(days)}


def dashboard(request, context):
    if not request.user.has_perm("booking.view_appointment"):
        return context
    rows = Appointment.objects.select_related("service", "room", "customer")
    now = timezone.now()
    today = timezone.localdate()
    day = day_from(request, "day")
    calendar = CalendarConnection.objects.first()
    agendas = room_agendas(day)
    pending = list(rows.filter(status="pending", end__gte=now).order_by("start"))
    for appointment in pending:
        appointment.taken = room_to_confirm(appointment) is None

    def url(model, page="changelist", *args):
        return reverse(f"admin:booking_{model}_{page}", args=args)

    business = Business.get()
    steps = [
        (_("Describe your business"), url("business"), business.email or business.notify_id),
        (_("Add your rooms"), url("room"), Room.objects.exists()),
        (_("Add the services you offer"), url("service"), Service.objects.exists()),
        (
            _("Set your working hours"),
            url("workinghours"),
            WorkingHours.objects.exists() or SpecialDay.objects.exists(),
        ),
    ]
    context.update(
        title=_("Overview"),
        pending=pending,
        now=now,
        today=today,
        day=day,
        week=week(day),
        previous_week=day - timedelta(days=7),
        next_week=day + timedelta(days=7),
        agendas=agendas,
        timeline=timeline(agendas),
        appointments=sorted(
            (e["appointment"] for a in agendas for e in a["entries"] if "appointment" in e),
            key=lambda appointment: appointment.start,
        ),
        upcoming=rows.filter(
            status="confirmed", start__gt=now, start__date__gt=day
        ).order_by("start")[:5],
        # Only for administrators: what the business earns is not for all the staff.
        revenue=request.user.is_superuser
        and (
            total_price(
                rows.filter(
                    status="confirmed",
                    no_show=False,
                    start__year=day.year,
                    start__month=day.month,
                )
            )
            or [(number_format(0, 2), business.currency)]
        ),
        steps=steps,
        setup_done=all(done for _title, _url, done in steps),
        calendar=calendar,
        failed_messages=failed_messages(request),
    )
    return context


class SelectAllWidget(UnfoldAdminCheckboxSelectMultipleWidget):
    template_name = "booking/select_all.html"

    class Media:
        js = [forms.Script("booking/select-all.js", defer=True)]


class BusinessForm(forms.ModelForm):
    languages = forms.MultipleChoiceField(
        label=_("Languages"),
        help_text=Business._meta.get_field("languages").help_text,
        choices=settings.LANGUAGES,
        widget=SelectAllWidget,
    )
    color = forms.CharField(
        label=capfirst(Business._meta.get_field("color").verbose_name),
        help_text=Business._meta.get_field("color").help_text,
        required=False,
        widget=UnfoldAdminColorInputWidget,
    )

    def clean_color(self):
        return self.cleaned_data["color"].lower() or DEFAULT_COLORS[0]


class EnabledUserLanguages:
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "language":
            enabled = Business.get().languages
            kwargs["choices"] = [c for c in settings.LANGUAGES if c[0] in enabled]
        return super().formfield_for_dbfield(db_field, request, **kwargs)


class EnabledLanguages:
    """Hides the texts in the languages that are disabled."""

    def get_fieldsets(self, request, obj=None):
        enabled = Business.get().languages
        hidden = [
            f"{field}_{code}"
            for field in self.trans_opts.all_fields
            for code in all_languages()
            if code not in enabled
        ]
        return [
            (title, {**options, "fields": [f for f in options["fields"] if f not in hidden]})
            for title, options in super().get_fieldsets(request, obj)
        ]


@admin.register(Business)
class BusinessAdmin(EnabledLanguages, ModelAdmin, TabbedTranslationAdmin):
    form = BusinessForm
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "name",
                    "logo",
                    "color",
                    "description",
                    "address",
                    "phone",
                    "email",
                    "languages",
                ]
            },
        ),
        (
            _("Booking rules"),
            {
                "fields": [
                    "notify",
                    "currency",
                    "slot_minutes",
                    "booking_notice_hours",
                    "booking_window_days",
                    "cancel_notice_hours",
                    "max_upcoming",
                    "requests_hold_time",
                ]
            },
        ),
    ]

    def get_object(self, *args, **kwargs):
        business = super().get_object(*args, **kwargs)
        business.notify = business.recipient
        return business

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        return redirect("admin:booking_business_change", Business.get().pk)


class RoomCheckboxes:
    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "rooms":
            kwargs["widget"] = SelectAllWidget
        return super().formfield_for_manytomany(db_field, request, **kwargs)


class CancellationForm(forms.Form):
    reason = forms.CharField(
        label=_("Reason (optional)"),
        help_text=_("Included in the email when an appointment is cancelled."),
        max_length=500,
        required=False,
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
    )

    def __init__(self, *args, appointments=(), **kwargs):
        """One choice per appointment: a room where it can move to or "cancel"."""
        super().__init__(*args, **kwargs)
        self.moves = {}  # {appointment: {room id: room}}
        given = []
        for appointment in appointments:
            possible = appointment.service.active and appointment.customer.is_active
            rooms = free_rooms(appointment) if possible else []
            self.moves[appointment] = {str(room.pk): room for room in rooms}
            # Suggest different rooms to appointments at the same time.
            free = [r for r in rooms if not self._clashes(appointment, r, given)]
            given += [(appointment, room) for room in free[:1]]
            self.fields[f"move_{appointment.pk}"] = forms.ChoiceField(
                label=appointment,
                choices=[
                    *((r.pk, _("Move to %(room)s") % {"room": r}) for r in rooms),
                    ("cancel", _("Cancel appointment")),
                ],
                initial=free[0].pk if free else "cancel",
                widget=UnfoldAdminSelectWidget({"aria-label": str(appointment)}),
            )

    @staticmethod
    def _clashes(appointment, room, given):
        return any(
            room == taken and other.start < appointment.end and appointment.start < other.end
            for other, taken in given
        )

    def rows(self):
        return [
            (appointment, self[f"move_{appointment.pk}"], bool(rooms))
            for appointment, rooms in self.moves.items()
        ]

    def clean(self):
        data = super().clean()
        given = []
        self.rooms = {}  # {appointment id: room}, without the ones to cancel
        for appointment, rooms in self.moves.items():
            name = f"move_{appointment.pk}"
            if room := rooms.get(data.get(name)):
                if self._clashes(appointment, room, given):
                    self.add_error(
                        name, _("You already moved another appointment there at this time.")
                    )
                given.append((appointment, room))
                self.rooms[appointment.pk] = room
        return data


class CancelsAppointments:
    """Moves or cancels the appointments that a change makes impossible, as the
    manager decides."""

    def changeform_view(self, request, *args, **kwargs):
        return self._with_cancellations(
            request, super().changeform_view, *args, **kwargs
        )

    def delete_view(self, request, *args, **kwargs):
        return self._with_cancellations(request, super().delete_view, *args, **kwargs)

    def changelist_view(self, request, *args, **kwargs):
        return self._with_cancellations(
            request, super().changelist_view, *args, **kwargs
        )

    def _with_cancellations(self, request, view, *args, **kwargs):
        if request.method != "POST":
            return view(request, *args, **kwargs)
        cancel_all = "_cancel_appointments" in request.POST
        approved = cancel_all or "_move_appointments" in request.POST
        with transaction.atomic():
            before = check_upcoming()
            response = view(request, *args, **kwargs)
            appointments = made_impossible(before, check_upcoming())
            if not appointments:
                return response
            form = CancellationForm(
                request.POST if approved else None,
                prefix="cancel",
                appointments=() if cancel_all else appointments,
            )
            if form.is_valid():
                try:
                    with transaction.atomic():
                        self._move_or_cancel(request, appointments, form)
                    return response
                except IntegrityError:
                    form.add_error(
                        None, _("A room was booked meanwhile. Please choose again.")
                    )
            transaction.set_rollback(True)
        # Drop the message that says it was saved. There is no public way to do it.
        messages.get_messages(request)._queued_messages.clear()
        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": _("These appointments are affected")
            if any(form.moves.values())
            else _("These appointments will be cancelled"),
            "can_move": any(form.moves.values()),
            "appointments": appointments,
            "form": form,
            "posted": [
                (name, value)
                for name, values in request.POST.lists()
                if not name.startswith("cancel-")
                and name
                not in ("csrfmiddlewaretoken", "_cancel_appointments", "_move_appointments")
                for value in values
            ],
        }
        return TemplateResponse(request, "admin/booking/cancellations.html", context)

    def _move_or_cancel(self, request, appointments, form):
        # Locked and read again, because a customer may be cancelling right now.
        current = Appointment.objects.select_for_update().filter(
            pk__in=[appointment.pk for appointment in appointments],
            status__in=Appointment.ACTIVE,
        )
        moved = cancelled = 0
        for appointment in current:
            if room := form.rooms.get(appointment.pk):
                appointment.room = room
                moved += 1
            else:
                appointment.status = Appointment.Status.CANCELLED
                appointment.decline_reason = form.cleaned_data["reason"]
                cancelled += 1
            appointment.save()
        if moved:
            messages.success(request, _("Appointments moved: %(count)d") % {"count": moved})
        if cancelled:
            messages.success(
                request, _("Appointments cancelled: %(count)d") % {"count": cancelled}
            )


def short_date(moment):
    return date_format(timezone.localtime(moment), "j M Y")


class CustomerForm(forms.ModelForm):
    blocked = forms.BooleanField(
        label=_("Blocked"),
        help_text=_("Cannot sign in or book. Upcoming appointments are cancelled."),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["blocked"] = not self.instance.is_active

    def clean(self):
        data = super().clean()
        if "blocked" in self.fields:
            self.instance.is_active = not data.get("blocked")
        return data


@admin.register(User)
class CustomerAdmin(EnabledUserLanguages, CancelsAppointments, ModelAdmin):
    form = CustomerForm
    ordering = ["-date_joined"]
    list_display = ["name", "email", "phone", "visits", "no_shows", "approval", "blocked"]
    list_filter = ["requires_approval", "is_active"]
    search_fields = ["email", "first_name", "last_name", "phone"]
    change_form_outer_before_template = "admin/booking/customer_stats.html"
    change_form_outer_after_template = "admin/booking/customer_appointments.html"

    def get_queryset(self, request):
        visited = Q(appointments__status="confirmed", appointments__end__lt=timezone.now())
        return (
            super()
            .get_queryset(request)
            .filter(is_staff=False)
            .annotate(
                visit_count=Count(
                    "appointments", visited & Q(appointments__no_show=False)
                ),
                no_show_count=Count("appointments", Q(appointments__no_show=True)),
            )
        )

    def get_fields(self, request, obj=None):
        fields = [
            "email",
            ("first_name", "last_name"),
            "phone",
            "language",
            "requires_approval",
            "max_upcoming",
        ]
        if obj:
            fields.append("blocked")
            if request.user.is_superuser:
                fields.append("is_staff")
        return fields

    def get_readonly_fields(self, request, obj=None):
        # These come from the account that the customer signs in with.
        if obj and obj.socialaccount_set.exists():
            return ["email", "first_name", "last_name", "language"]
        return []

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "is_staff":
            kwargs["label"] = _("Staff member")
            kwargs["help_text"] = _("Moves this person to Staff.")
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(description=_("name"), ordering="first_name")
    def name(self, user):
        return user.get_full_name() or user.email

    @admin.display(description=_("visits"), ordering="visit_count")
    def visits(self, user):
        return user.visit_count

    @admin.display(description=_("no-shows"), ordering="no_show_count")
    def no_shows(self, user):
        return user.no_show_count

    @display(
        description=_("always requires approval"),
        ordering="requires_approval",
        label={"yes": "warning"},
    )
    def approval(self, user):
        return ("yes", _("Yes")) if user.requires_approval else None

    @display(
        description=_("blocked"), ordering="-is_active", label={"blocked": "danger"}
    )
    def blocked(self, user):
        return None if user.is_active else ("blocked", _("Blocked"))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        customer = self.get_object(request, unquote(object_id))
        if customer:
            extra_context = {**(extra_context or {}), **self._history(customer)}
        return super().change_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        return [
            path(
                "<int:pk>/contact/",
                self.admin_site.admin_view(self.contact),
                name="customer_contact",
            ),
            *super().get_urls(),
        ]

    def contact(self, request, pk):
        """A file that phones offer to add to the contacts."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        customer = self.get_object(request, pk)
        if customer is None:
            raise Http404

        def escape(text):
            return re.sub(r"([\\;,])", r"\\\1", " ".join(text.split()))

        name = " ".join((customer.get_full_name() or customer.email).split())
        lines = [
            "BEGIN:VCARD",
            "VERSION:3.0",
            f"N:{escape(customer.last_name)};{escape(customer.first_name)};;;",
            f"FN:{escape(name)}",
            f"EMAIL:{escape(customer.email)}",
            *([f"TEL;TYPE=CELL:{customer.phone}"] if customer.phone else []),
            "END:VCARD",
            "",
        ]
        # Not as an attachment: iPhones then show the contact right away.
        return HttpResponse(
            "\r\n".join(lines),
            content_type="text/vcard; charset=utf-8",
            headers={
                "Content-Disposition": content_disposition_header(False, f"{name}.vcf")
            },
        )

    def _history(self, customer):
        now = timezone.now()
        rows = customer.appointments.select_related("service", "room", "customer")
        confirmed = rows.filter(status=Appointment.Status.CONFIRMED)
        visits = confirmed.filter(end__lt=now, no_show=False)
        upcoming = rows.filter(status__in=Appointment.ACTIVE, end__gte=now)
        last = visits.order_by("-start").first()
        return {
            "now": now,
            "upcoming": upcoming.order_by("start"),
            "past": rows.exclude(status__in=Appointment.ACTIVE, end__gte=now),
            "stats": [
                (_("Visits"), visits.count()),
                (_("Upcoming"), upcoming.count()),
                (_("No-shows"), confirmed.filter(no_show=True).count()),
                (_("Cancellations"), rows.filter(status="cancelled").count()),
                (_("Rejections"), rows.filter(status="declined").count()),
                (
                    _("Spent"),
                    format_html_join(mark_safe("<br>"), "{} {}", total_price(visits))
                    or "–",
                ),
                (_("Last visit"), last and short_date(last.start)),
                (_("Customer since"), short_date(customer.date_joined)),
            ],
        }

    def save_model(self, request, obj, form, change):
        if not change:
            # Customers only sign in with Google and the like.
            obj.set_unusable_password()
        super().save_model(request, obj, form, change)
        if change and obj.is_staff:
            grant_staff_permissions(obj)

    def response_change(self, request, obj):
        if obj.is_staff:
            return redirect("admin:booking_staff_change", obj.pk)
        return super().response_change(request, obj)


def grant_staff_permissions(user):
    """What someone who is not an administrator can do, unless it is changed."""
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="booking",
            codename__in=[
                f"{verb}_{model}"
                for verb in ("view", "add", "change")
                for model in ("appointment", "user")
            ],
        )
    )


@admin.register(Staff)
class StaffAdmin(EnabledUserLanguages, BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm
    ordering = ["first_name", "email"]
    list_display = ["email", "first_name", "last_name", "administrator", "active"]
    list_filter = []
    search_fields = ["email", "first_name", "last_name"]
    filter_horizontal = ["user_permissions"]
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "email",
                    "password",
                    ("first_name", "last_name"),
                    "language",
                    "is_superuser",
                    "is_active",
                    "last_login",
                ]
            },
        ),
        (
            _("Permissions"),
            {"classes": ["collapse"], "fields": ["user_permissions"]},
        ),
    ]
    add_fieldsets = [
        (
            None,
            {
                "fields": [
                    "email",
                    ("first_name", "last_name"),
                    "language",
                    "is_superuser",
                    "usable_password",
                    "password1",
                    "password2",
                ]
            },
        )
    ]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(is_staff=True)

    def get_readonly_fields(self, request, obj=None):
        # Nobody can lock themselves out, so one administrator always remains.
        own = ["is_superuser", "is_active"] if obj and obj.pk == request.user.pk else []
        return ["last_login", *own]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        texts = {
            "is_superuser": (
                _("Administrator"),
                _(
                    "Can change everything, also the staff. Others manage appointments "
                    "and customers."
                ),
            ),
            "is_active": (_("Active"), _("Untick it when someone leaves.")),
        }
        if db_field.name in texts:
            kwargs["label"], kwargs["help_text"] = texts[db_field.name]
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(description=_("administrator"), boolean=True, ordering="is_superuser")
    def administrator(self, user):
        return user.is_superuser

    @admin.display(description=_("active"), boolean=True, ordering="is_active")
    def active(self, user):
        return user.is_active

    def save_model(self, request, obj, form, change):
        obj.is_staff = True
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if not change:
            grant_staff_permissions(form.instance)

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    has_module_permission = has_add_permission = has_view_permission
    has_change_permission = has_view_permission

    def has_delete_permission(self, request, obj=None):
        return self.has_view_permission(request) and obj != request.user


class RemovableAdmin(CancelsAppointments):
    def get_deleted_objects(self, objs, request):
        # Appointments neither prevent the deletion nor get deleted: see Removable.
        names = [str(obj) for obj in objs]
        return names, {self.opts.verbose_name_plural: len(names)}, set(), []

    def delete_model(self, request, obj):
        obj.remove()

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            obj.remove()


class WorkingHoursForm(forms.ModelForm):
    weekdays = forms.TypedMultipleChoiceField(
        label=_("Days"),
        coerce=int,
        choices=WorkingHours.Weekday.choices,
        widget=SelectAllWidget,
    )


class RoomHoursInline(StackedInline):
    model = WorkingHours
    form = WorkingHoursForm
    fields = ["weekdays", ("opens", "closes")]
    extra = 0
    verbose_name = _("own hours")
    verbose_name_plural = _("Own hours")


class RoomForm(forms.ModelForm):
    class Meta:
        help_texts = {
            "opening": _("Add own hours below to use them instead of the general ones.")
        }

    services = forms.ModelMultipleChoiceField(
        label=_("Services"),
        help_text=_("What can take place in this room."),
        queryset=Service.objects.all(),
        required=False,
        widget=SelectAllWidget,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["services"] = self.instance.services.all()

    def _save_m2m(self):
        super()._save_m2m()
        self.instance.services.set(self.cleaned_data["services"])


@admin.register(Room)
class RoomAdmin(RemovableAdmin, ModelAdmin):
    form = RoomForm
    list_display = ["name", "opening", "service_names", "active"]
    readonly_fields = ["opening"]
    inlines = [RoomHoursInline]

    def get_fields(self, request, obj=None):
        # Django cannot show the choice of services to those who may only look.
        editable = obj is None or self.has_change_permission(request, obj)
        return [
            "name",
            "services" if editable else "service_names",
            "active",
            "opening",
        ]

    @admin.display(description=_("working hours"))
    def opening(self, room):
        own = room.pk and room.workinghours_set.all()
        hours = own or WorkingHours.objects.filter(room=None)
        if not hours:
            return format_html(
                '<strong class="text-red-700 dark:text-red-400">{}</strong>',
                _("No hours: closed every day"),
            )
        text = format_html_join(mark_safe("<br>"), "{}", ((rule,) for rule in hours))
        return text if own else format_html("{}<br>{}", _("General hours:"), text)

    @admin.display(description=_("services"))
    def service_names(self, room):
        return ", ".join(str(service) for service in room.services.all()) or "–"

    def get_queryset(self, request):
        return (
            super().get_queryset(request).prefetch_related("services", "workinghours_set")
        )


@admin.register(Service)
class ServiceAdmin(EnabledLanguages, RoomCheckboxes, RemovableAdmin, ModelAdmin, TabbedTranslationAdmin):
    list_display = ["name", "duration", "cost", "requires_approval", "active"]
    list_filter = ["active", "rooms"]
    fields = [
        "name",
        "description",
        "duration_minutes",
        ("price", "currency"),
        "rooms",
        "requires_approval",
        "requests_hold_time",
        "active",
    ]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        # modeltranslation only asks for the name in LANGUAGE_CODE.
        if field := form.base_fields.get(f"name_{Business.get().default_language}"):
            field.required = True
        return form

    @admin.display(description=_("duration"), ordering="duration_minutes")
    def duration(self, service):
        return service.duration

    @admin.display(description=_("price"), ordering="price")
    def cost(self, service):
        return f"{localize(service.price)} {service.price_currency}"


@admin.register(WorkingHours)
class WorkingHoursAdmin(CancelsAppointments, ModelAdmin):
    """Only the general hours. Those of a room are on the page of the room."""

    form = WorkingHoursForm
    list_display = ["days", "opens", "closes"]
    fields = ["weekdays", ("opens", "closes")]
    list_before_template = "admin/booking/general_hours.html"

    @admin.display(description=_("days"), ordering="weekdays")
    def days(self, hours):
        return hours.days

    def get_queryset(self, request):
        return super().get_queryset(request).filter(room=None)

    def changelist_view(self, request, extra_context=None):
        rooms = Room.objects.prefetch_related("workinghours_set")
        context = {
            "own_hours": [room for room in rooms if room.workinghours_set.all()],
            "general_hours": [room for room in rooms if not room.workinghours_set.all()],
        }
        return super().changelist_view(request, {**(extra_context or {}), **context})


class DayAndMonthWidget(forms.MultiWidget):
    def __init__(self, attrs=None):
        days = [("", "–"), *((day, day) for day in range(1, 32))]
        months = [("", "–"), *MONTHS.items()]
        super().__init__(
            [
                UnfoldAdminSelectWidget({"aria-label": _("Day")}, days),
                UnfoldAdminSelectWidget({"aria-label": _("Month")}, months),
            ],
            attrs,
        )

    def decompress(self, value):
        return [value.day, value.month] if value else [None, None]


class DayAndMonthField(forms.MultiValueField):
    """A date whose year does not matter."""

    widget = DayAndMonthWidget
    YEAR = 2000  # a leap year, for February 29

    def __init__(self, **kwargs):
        super().__init__([forms.IntegerField(), forms.IntegerField()], **kwargs)

    def compress(self, values):
        if not any(values):
            return None
        try:
            day, month = values
            return date(self.YEAR, month, day)
        except (TypeError, ValueError):
            raise forms.ValidationError(_("Enter a valid date.")) from None


class SpecialDayForm(forms.ModelForm):
    """Shows "all rooms", which is stored as none, as all of them selected. What
    repeats every year has its own date fields, without the year."""

    yearly_first = DayAndMonthField(label=_("First day"))
    yearly_last = DayAndMonthField(
        label=_("Last day"),
        help_text=_("Leave empty for a single day."),
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            first, last = self.instance.first_day, self.instance.last_day
            self.initial["yearly_first"] = first
            self.initial["yearly_last"] = last if last != first else None
            if self.instance.repeats:
                self.initial["first_day"] = self.initial["last_day"] = None
        if self.is_bound:
            repeats = bool(self["repeats"].value())
            hidden = ["first_day", "last_day"] if repeats else ["yearly_first", "yearly_last"]
            for name in hidden:
                # Only the visible dates count, whatever was typed before.
                self.fields[name].required = False
                self.fields[name].clean = lambda value: None
        if "rooms" in self.fields:
            self.fields["rooms"].required = Room.objects.exists()
            self.initial["rooms"] = self.initial.get("rooms") or Room.objects.all()

    def clean(self):
        data = super().clean()
        if data.get("repeats") and (first := data.get("yearly_first")):
            last = data.get("yearly_last") or first
            if last < first:  # over New Year
                last = last.replace(year=last.year + 1)
            data["first_day"], data["last_day"] = first, last
        return data

    def clean_rooms(self):
        rooms = self.cleaned_data["rooms"]
        if len(rooms) == Room.objects.count():
            return Room.objects.none()
        return rooms


class PastFilter(admin.SimpleListFilter):
    title = _("date")
    parameter_name = "when"

    def lookups(self, request, model_admin):
        return [("past", _("Past")), ("all", _("All"))]

    def choices(self, changelist):
        default, *others = super().choices(changelist)
        return [{**default, "display": _("Current and upcoming")}, *others]

    def queryset(self, request, queryset):
        past = Q(last_day__lt=timezone.localdate(), repeats=False)
        if self.value() == "all":
            return queryset
        return queryset.filter(past if self.value() == "past" else ~past)


@admin.register(SpecialDay)
class SpecialDayAdmin(RoomCheckboxes, CancelsAppointments, ModelAdmin):
    form = SpecialDayForm
    list_display = ["days", "yearly", "hours", "where", "note"]
    list_filter = [PastFilter, "rooms"]
    def get_fields(self, request, obj=None):
        editable = obj is None or self.has_change_permission(request, obj)
        # admin.css only shows the pair that matches "repeats".
        dates = [("first_day", "last_day"), ("yearly_first", "yearly_last")]
        return [
            "repeats",
            *(dates if editable else ["days"]),
            ("opens", "closes"),
            "rooms",
            "note",
        ]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("rooms")

    @admin.display(description=_("days"), ordering="first_day")
    def days(self, day):
        return str(day)

    @display(
        description=_("repeats"), ordering="repeats", label={"yearly": "info"}
    )
    def yearly(self, day):
        return ("yearly", _("Every year")) if day.repeats else None

    @admin.display(description=_("hours"))
    def hours(self, day):
        if day.opens is None:
            return _("Closed")
        return f"{day.opens:%H:%M}–{day.closes:%H:%M}"

    @admin.display(description=_("rooms"))
    def where(self, day):
        return ", ".join(room.name for room in day.rooms.all()) or _("All rooms")


class AppointmentForm(forms.ModelForm):
    """The manager may book any service in any room, also outside working hours,
    but never twice into the same room or over a blocker in the calendar."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, model in (("service", Service), ("room", Room)):
            if name in self.fields:
                current = getattr(self.instance, f"{name}_id")
                self.fields[name].queryset = model._base_manager.filter(
                    Q(removed=False) | Q(pk=current)
                )

    def clean(self):
        data = super().clean()
        service, room, start = (data.get(key) for key in ("service", "room", "start"))
        if self.errors or not (service and room and start):
            return data
        if data["status"] not in Appointment.ACTIVE:
            return data
        before = (
            Appointment.objects.filter(pk=self.instance.pk).first()
            if self.instance.pk
            else None
        )
        customer = data["customer"]
        if not customer.is_active and (
            before is None or before.customer != customer or not before.is_active
        ):
            self.add_error("customer", _("This customer is blocked."))
        if not Appointment(status=data["status"], service=service).would_hold_time(before):
            return data
        minutes = data.get("duration_minutes") or service.duration_minutes
        end = start + timedelta(minutes=minutes)

        if (
            Appointment.objects.filter(
                room=room, holds_time=True, start__lt=end, end__gt=start
            )
            .exclude(pk=self.instance.pk)
            .exists()
        ):
            self.add_error("start", _("The room is already booked at this time."))

        moved = before is None or (before.start, before.end) != (start, end)
        if moved or not before.holds_time:
            try:
                if gcal.busy_times(start, end, fresh=True):
                    self.add_error("start", _("Your calendar is blocked at this time."))
            except gcal.CalendarError:
                self.add_error(
                    None,
                    _("The linked calendar cannot be checked. See Calendar in the menu."),
                )
        return data


class DecisionForm(forms.Form):
    reason = forms.CharField(
        label=_("Reason, if you decline (optional)"),
        help_text=_("The customer sees it in the email."),
        max_length=500,
        required=False,
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
    )


class BookingForm(forms.Form):
    who = forms.ChoiceField(
        label=_("Customer"),
        choices=[("existing", _("Existing customer")), ("new", _("New customer"))],
        widget=UnfoldAdminRadioSelectWidget(radio_style=admin.HORIZONTAL),
    )
    room = forms.ModelChoiceField(
        label=_("Room"), queryset=None, empty_label=None, widget=UnfoldAdminSelectWidget
    )
    notes = forms.CharField(
        label=_("Notes"),
        max_length=1000,
        required=False,
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
    )

    def __init__(self, *args, rooms, customer_field, can_add, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["room"].queryset = Room.objects.filter(pk__in=[r.pk for r in rooms])
        self.fields["customer"] = customer_field
        customer_field.required = False
        customer_field.label = _("Name or email")
        if not can_add:
            self.fields["who"].choices = self.fields["who"].choices[:1]

    def clean(self):
        data = super().clean()
        customer = data.get("customer")
        if data.get("who") == "existing" and "customer" not in self.errors:
            if customer is None:
                self.add_error("customer", _("Choose a customer."))
            elif not customer.is_active:
                self.add_error("customer", _("This customer is blocked."))
        return data


def chosen(queryset, pk):
    return queryset.filter(pk=pk).first() if pk and pk.isdecimal() else None


@admin.register(Appointment)
class AppointmentAdmin(ModelAdmin):
    form = AppointmentForm
    list_display = [
        "when",
        "service",
        "room",
        "customer",
        "status_label",
        "price_label",
        "booked_on",
    ]
    list_before_template = "admin/booking/appointment_views.html"
    # get_ordering decides. Without this, the column of the start looks sorted.
    ordering = ["pk"]
    list_filter = ["status", "no_show", "service", "room"]
    list_select_related = ["service", "room", "customer"]
    date_hierarchy = "start"
    search_fields = [
        "customer__email",
        "customer__first_name",
        "customer__last_name",
        "customer__phone",
    ]
    autocomplete_fields = ["customer"]
    readonly_fields = ["booked_on"]
    fields = [
        "customer",
        ("service", "room"),
        "start",
        "duration_minutes",
        ("price", "currency"),
        "status",
        "notes",
        "booked_on",
    ]
    actions = [
        "confirm_selected",
        "decline_selected",
        "cancel_selected",
        "no_show_selected",
    ]

    @admin.display(description=_("start"), ordering="start")
    def when(self, appointment):
        return format_html(
            '{}<small class="{}">{}</small>',
            date_format(timezone.localtime(appointment.start), "D j M Y, H:i"),
            "today" if timezone.localdate(appointment.start) == timezone.localdate() else "",
            relative_day(appointment.start),
        )

    @admin.display(description=_("booked on"), ordering="created_at")
    def booked_on(self, appointment):
        return date_format(timezone.localtime(appointment.created_at), "j M Y, H:i")

    def get_ordering(self, request):
        """The closest day first: today, tomorrow, yesterday, in two days…"""
        day, today = TruncDate("start"), Value(timezone.localdate(), DateField())
        return [Greatest(day - today, today - day), day.desc(), "start"]

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        return fields if obj else fields[:-1]

    @display(description=_("status"), ordering="status", label=STATUS_COLORS)
    def status_label(self, appointment):
        if appointment.no_show:
            return "no_show", _("Did not show up")
        return appointment.status, appointment.get_status_display()

    @admin.display(description=_("price"), ordering="price")
    def price_label(self, appointment):
        return f"{localize(appointment.price)} {appointment.currency}"

    def has_delete_permission(self, request, obj=None):
        # Deleting would leave the event in the calendar and the customer
        # uninformed; it has to be cancelled first.
        if obj and obj.is_active and obj.end >= timezone.now():
            return False
        return super().has_delete_permission(request, obj)

    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path("book/", view(self.book_view), name="appointment_book"),
            path("calendar/", view(self.calendar_view), name="appointment_calendar"),
            *super().get_urls(),
        ]

    def calendar_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        first = day_from(request, "month").replace(day=1)
        weeks = Calendar().monthdatescalendar(first.year, first.month)
        appointments = defaultdict(list)
        for appointment in (
            Appointment.objects.filter(
                status__in=Appointment.ACTIVE,
                start__date__range=(weeks[0][0], weeks[-1][-1]),
            )
            .select_related("service", "room", "customer")
            .order_by("start")
        ):
            appointments[timezone.localdate(appointment.start)].append(appointment)
        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": _("Calendar"),
            "showing_calendar": True,
            "now": timezone.now(),
            "today": timezone.localdate(),
            "first": first,
            "previous": first - timedelta(days=1),
            "following": first + timedelta(days=32),
            "weeks": [[(day, appointments[day]) for day in week] for week in weeks],
        }
        return TemplateResponse(request, "admin/booking/calendar.html", context)

    def add_view(self, request, form_url="", extra_context=None):
        if request.method == "GET" and "manual" not in request.GET:
            return redirect("admin:appointment_book")
        return super().add_view(request, form_url, extra_context)

    def book_view(self, request):
        """Choose a service, a free time and the customer, like on the site."""
        if not self.has_add_permission(request):
            raise PermissionDenied
        given = request.GET
        today = timezone.localdate()
        room = chosen(Room.objects.filter(active=True), given.get("room"))
        services = Service.objects.filter(active=True)
        if room is None:
            services = services.filter(rooms__active=True).distinct()
        service = chosen(services, given.get("service"))
        if service is None and len(services) == 1:
            service = services[0]
        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": _("New appointment"),
            "services": services,
            "service": service,
            "room": room,
        }
        page = partial(TemplateResponse, request, "admin/booking/book.html", context)
        if service is None:
            return page()

        def parse_day(name):
            try:
                day = date.fromisoformat(given.get(name, ""))
            except ValueError:
                return None
            return day if today <= day < today + timedelta(days=3650) else None

        wanted = parse_day("day")
        first = (wanted or parse_day("month") or today).replace(day=1)
        following = (first + timedelta(days=32)).replace(day=1)
        first_open = max(first, today)
        try:
            days = free_slots(
                service,
                first_open,
                following - timedelta(days=1),
                fresh=request.method == "POST",
                staff=True,
                room=room,
            )
        except gcal.CalendarError:
            context["calendar_error"] = True
            return page()
        free_days = {day for day, slots in days.items() if slots}
        day = wanted
        if day is None or day == today and day not in free_days:
            day = min(free_days, default=first_open)
        context.update(
            day=day,
            weeks=Calendar().monthdatescalendar(first.year, first.month),
            first=first,
            previous=max(first - timedelta(days=1), today) if first > today else None,
            following=following,
            free_days=free_days,
            times=by_part_of_day(days[day]),
        )
        if "start" not in given:
            return page()

        try:
            start = parse_datetime(given["start"])
        except ValueError:
            start = None
        rooms = days[day].get(start)
        if not rooms:
            return self._choose_again(request)
        people = self.admin_site.get_model_admin(User)
        can_add = people.has_add_permission(request)
        form = BookingForm(
            request.POST or None,
            rooms=rooms,
            customer_field=self.formfield_for_foreignkey(
                Appointment._meta.get_field("customer"),
                request,
                queryset=User.objects.filter(is_staff=False),
            ),
            can_add=can_add,
            initial={
                "who": "existing"
                if User.objects.filter(is_staff=False).exists() or not can_add
                else "new",
                "room": rooms[0],
            },
        )
        is_new = can_add and request.POST.get("who") == "new"
        new_customer = forms.modelform_factory(
            User,
            fields=["first_name", "last_name", "email", "phone", "language"],
            formfield_callback=partial(people.formfield_for_dbfield, request=request),
        )(
            request.POST if is_new else None,
            initial={"language": get_language()},
            use_required_attribute=False,
        )
        if form.is_valid() and (not is_new or new_customer.is_valid()):
            try:
                with transaction.atomic():
                    customer = form.cleaned_data["customer"]
                    if is_new:
                        customer = new_customer.save(commit=False)
                        people.save_model(request, customer, new_customer, change=False)
                        people.log_addition(request, customer, [{"added": {}}])
                    appointment = Appointment.objects.create(
                        customer=customer,
                        service=service,
                        room=form.cleaned_data["room"],
                        start=start,
                        notes=form.cleaned_data["notes"],
                    )
                    self.log_addition(request, appointment, [{"added": {}}])
            except IntegrityError:
                return self._choose_again(request)
            messages.success(
                request,
                _("The appointment is booked. %(customer)s gets an email.")
                % {"customer": customer},
            )
            return self._to_day(appointment)
        context.update(
            start=start,
            end=start + timedelta(minutes=service.duration_minutes),
            form=form,
            new_customer=new_customer,
            can_add=can_add,
            media=self.media + form.media,
        )
        return page()

    def _choose_again(self, request):
        messages.error(
            request, _("This time is no longer available. Please choose another.")
        )
        query = request.GET.copy()
        del query["start"]
        return redirect(f"{request.path}?{query.urlencode()}#times")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.POST.keys() & {"_no_show", "_showed_up"}:
            return self._mark_no_show(request, object_id)
        if request.POST.keys() & {"_confirm", "_decline", "_cancel"}:
            return self._decide(request, object_id)
        appointment = self.get_object(request, unquote(object_id))
        if (
            request.method == "GET"
            and appointment
            and appointment.status == Appointment.Status.PENDING
            and self.has_change_permission(request, appointment)
        ):
            return self._decision_page(request, appointment, DecisionForm())
        if (
            request.method == "GET"
            and "cancel" in request.GET
            and appointment
            and self._can_cancel(appointment)
            and self.has_change_permission(request, appointment)
        ):
            return self._decision_page(request, appointment, CancellationForm())
        return super().change_view(request, object_id, form_url, extra_context)

    def _mark_no_show(self, request, object_id):
        appointment = get_object_or_404(Appointment, pk=unquote(object_id))
        if not self.has_change_permission(request, appointment):
            raise PermissionDenied
        self._set_no_show(
            Appointment.objects.filter(pk=appointment.pk), "_no_show" in request.POST
        )
        url = request.POST.get("next", "")
        if url_has_allowed_host_and_scheme(url, {request.get_host()}):
            return redirect(url)
        return self._to_day(appointment)

    def _set_no_show(self, appointments, no_show):
        # update() and not save(): nobody gets an email about it.
        return appointments.filter(
            status=Appointment.Status.CONFIRMED, start__lte=timezone.now()
        ).update(no_show=no_show)

    @admin.action(description=_("Mark as did not show up"), permissions=["change"])
    def no_show_selected(self, request, queryset):
        self._report(request, self._set_no_show(queryset, True))

    def _can_cancel(self, appointment):
        return (
            appointment.status == Appointment.Status.CONFIRMED
            and appointment.end > timezone.now()
        )

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        if "start" in initial:
            try:
                initial["start"] = parse_datetime(initial["start"])
            except ValueError:
                del initial["start"]
        return initial

    def response_post_save_add(self, request, obj):
        return self._to_day(obj)

    def _to_day(self, appointment):
        day = timezone.localdate(appointment.start)
        return redirect(f"{reverse('admin:index')}?day={day}")

    def _decision_page(self, request, appointment, form):
        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "original": appointment,
            "title": appointment.get_status_display(),
            "form": form,
            "taken": room_to_confirm(appointment) is None,
        }
        return TemplateResponse(request, "admin/booking/decide.html", context)

    @transaction.atomic
    def _decide(self, request, object_id):
        # Locked, because the customer may be cancelling at the same moment.
        appointment = get_object_or_404(
            Appointment.objects.select_for_update(), pk=unquote(object_id)
        )
        if not self.has_change_permission(request, appointment):
            raise PermissionDenied
        cancelling = "_cancel" in request.POST
        if not (
            self._can_cancel(appointment)
            if cancelling
            else appointment.status == Appointment.Status.PENDING
        ):
            messages.warning(
                request,
                _("Nothing was changed. The status of the booking is: %(status)s.")
                % {"status": appointment.get_status_display()},
            )
            return redirect("admin:booking_appointment_changelist")
        form = (CancellationForm if cancelling else DecisionForm)(request.POST)
        if not form.is_valid():
            return self._decision_page(request, appointment, form)
        if cancelling:
            appointment.status = Appointment.Status.CANCELLED
            appointment.decline_reason = form.cleaned_data["reason"]
            done = _("The appointment was cancelled.")
        elif "_confirm" in request.POST:
            room = appointment.room
            if not self._confirm(request, appointment):
                return redirect("admin:index")
            done = _("The booking is confirmed.")
            if appointment.room != room:
                done = _("The booking is confirmed, in another room: %(room)s.") % {
                    "room": appointment.room
                }
        else:
            appointment.status = Appointment.Status.DECLINED
            appointment.decline_reason = form.cleaned_data["reason"]
            done = _("The booking was declined.")
        if "_confirm" not in request.POST:
            appointment.save()
        self.log_change(request, appointment, str(done))
        messages.success(request, done)
        return self._to_day(appointment) if cancelling else redirect("admin:index")

    @admin.action(description=_("Confirm bookings"), permissions=["change"])
    def confirm_selected(self, request, queryset):
        pending = queryset.filter(status=Appointment.Status.PENDING).order_by("created_at")
        self._report(request, sum(self._confirm(request, a) for a in pending))

    def _confirm(self, request, appointment):
        try:
            confirm(appointment)
        except SlotTaken:
            text = _("%(appointment)s: the time is no longer free.")
        except gcal.CalendarError:
            text = _("%(appointment)s: the linked calendar cannot be checked.")
        else:
            return True
        messages.error(request, text % {"appointment": appointment})
        return False

    @admin.action(description=_("Decline bookings"), permissions=["change"])
    def decline_selected(self, request, queryset):
        pending = queryset.filter(status=Appointment.Status.PENDING)
        self._report(request, self._set_status(pending, Appointment.Status.DECLINED))

    @admin.action(description=_("Cancel appointments"), permissions=["change"])
    def cancel_selected(self, request, queryset):
        active = queryset.filter(status__in=Appointment.ACTIVE)
        self._report(request, self._set_status(active, Appointment.Status.CANCELLED))

    def _set_status(self, appointments, status):
        count = 0
        for appointment in appointments:
            appointment.status = status
            appointment.save()
            count += 1
        return count

    def _report(self, request, count):
        self.message_user(
            request, _("Appointments updated: %(count)d") % {"count": count}
        )


@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    list_display = ["created_at", "to", "subject", "state"]
    search_fields = ["to", "subject"]
    list_filter = [("sent_at", admin.EmptyFieldListFilter)]
    actions = ["retry"]

    @display(
        description=_("state"),
        label={"sent": "success", "waiting": "warning", "failed": "danger"},
    )
    def state(self, message):
        if message.sent_at:
            return "sent", _("Sent")
        if message.attempts >= Notification.MAX_ATTEMPTS:
            return "failed", _("Failed")
        return "waiting", _("Waiting")

    @admin.action(description=_("Send again if not sent"), permissions=["view"])
    def retry(self, request, queryset):
        queryset.filter(sent_at=None).update(attempts=0, next_attempt=timezone.now())

    def changelist_view(self, request, extra_context=None):
        if not settings.EMAIL_HOST:
            messages.warning(
                request,
                _("No mail server is set up, so nobody receives these emails."),
            )
        return super().changelist_view(request, extra_context)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class CalendarForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "busy_calendars" not in self.fields:
            return
        try:
            names = dict(gcal.list_calendars(self.instance))
        except gcal.CalendarError:
            names = {}
        # What is chosen stays visible, also when Google does not list it.
        names = {c: c for c in self.instance.busy_calendars} | names
        self.fields["busy_calendars"] = forms.MultipleChoiceField(
            label=self.fields["busy_calendars"].label,
            choices=list(names.items()),
            widget=SelectAllWidget,
            required=False,
            help_text=_(
                "Busy events in these calendars block bookings in all rooms. "
                "Appointments are added to a calendar of their own, “%(name)s”."
            )
            % {"name": gcal.CALENDAR_NAME},
        )


@admin.register(CalendarConnection)
class CalendarConnectionAdmin(ModelAdmin):
    form = CalendarForm
    list_display = ["__str__", "connected_at", "state"]
    fields = ["busy_calendars", "connected_at", "last_error"]
    readonly_fields = ["connected_at", "last_error"]
    actions_list = ["connect"]

    @display(
        description=_("state"),
        label={"ok": "success", "error": "danger"},
    )
    def state(self, connection):
        if connection.last_error:
            return "error", _("Not working")
        return "ok", _("Connected")

    def has_add_permission(self, request):
        return False

    def changelist_view(self, request, extra_context=None):
        # Connecting again is only useful when the connection does not work.
        if CalendarConnection.objects.filter(last_error="").exists():
            return redirect("admin:booking_calendarconnection_change", 1)
        return super().changelist_view(request, extra_context)

    def has_connect_permission(self, request):
        return request.user.has_perm("booking.add_calendarconnection")

    def get_urls(self):
        return [
            path(
                "callback/",
                self.admin_site.admin_view(self.callback),
                name="calendar_callback",
            ),
            *super().get_urls(),
        ]

    @action(
        description=_("Connect Google Calendar"),
        url_path="connect",
        permissions=["connect"],
        icon="link",
    )
    def connect(self, request):
        if not settings.GOOGLE_CLIENT_ID:
            messages.error(
                request,
                _("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET first. See README."),
            )
            return redirect("admin:booking_calendarconnection_changelist")
        state = secrets.token_urlsafe(32)
        request.session["calendar_state"] = state
        return redirect(gcal.authorization_url(state))

    def callback(self, request):
        expected = request.session.pop("calendar_state", "")
        given = request.GET.get("state", "")
        if (
            not expected
            or not secrets.compare_digest(expected.encode(), given.encode())
            or not self.has_connect_permission(request)
            or "code" not in request.GET
        ):
            messages.error(request, _("The calendar was not connected."))
            return redirect("admin:booking_calendarconnection_changelist")
        try:
            gcal.connect(request.GET["code"])
        except gcal.CalendarError as error:
            messages.error(
                request, _("The calendar was not connected.") + f" ({error})"
            )
            return redirect("admin:booking_calendarconnection_changelist")
        messages.success(request, _("Calendar connected. Choose which calendars block time."))
        return redirect("admin:booking_calendarconnection_change", 1)

    def delete_model(self, request, obj):
        gcal.disconnect(obj)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        for connection in queryset:
            self.delete_model(request, connection)
