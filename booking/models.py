import re
import uuid
from datetime import time, timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import (
    ArrayField,
    DateTimeRangeField,
    RangeBoundary,
    RangeOperators,
)
from django.core.exceptions import ValidationError
from django.core.validators import (
    FileExtensionValidator,
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
)
from django.db import models, transaction
from django.db.models import F, Func, Q
from django.utils import timezone
from django.utils.dates import WEEKDAYS_ABBR
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.text import capfirst
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _


def default_language():
    # A function, so that LANGUAGE_CODE does not end up in the migrations.
    return settings.LANGUAGE_CODE


def all_languages():
    return [code for code, _name in settings.LANGUAGES]


class UserManager(BaseUserManager):
    use_in_migrations = True

    def create_user(self, email, password=None, **extra):
        user = self.model(email=self.normalize_email(email), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra):
        return self.create_user(
            email, password, **{**extra, "is_staff": True, "is_superuser": True}
        )


# At least six digits, written in any of the usual ways.
validate_phone = RegexValidator(
    r"^\+?([ ()./-]*\d){6,}[ ()./-]*$", _("Enter a valid phone number.")
)


class User(AbstractUser):
    username = None
    email = models.EmailField(_("email address"), unique=True)
    # Customers who book online have to enter it.
    phone = models.CharField(
        _("phone"), max_length=30, blank=True, validators=[validate_phone]
    )
    language = models.CharField(
        _("language"),
        max_length=5,
        choices=settings.LANGUAGES,
        default=default_language,
        help_text=_("Emails are sent in this language."),
    )

    requires_approval = models.BooleanField(
        _("always requires approval"),
        default=False,
        help_text=_("Every booking of this customer waits until you confirm it."),
    )
    max_upcoming = models.PositiveSmallIntegerField(
        _("maximum upcoming appointments"),
        null=True,
        blank=True,
        help_text=_("Leave empty to use the limit of the business. 0 for no limit."),
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []
    objects = UserManager()

    class Meta:
        verbose_name = _("customer")
        verbose_name_plural = _("customers")

    def clean(self):
        super().clean()
        # Before the check for duplicates.
        self.email = self.email.lower()

    def save(self, *args, **kwargs):
        from allauth.account.models import EmailAddress

        # allauth stores addresses in lowercase; a different case would allow
        # two accounts for one address.
        self.email = self.email.lower()
        super().save(*args, **kwargs)
        if self.is_staff and not kwargs.get("update_fields"):
            # allauth removes the password of an account with an unverified
            # address when its owner signs in with Google.
            EmailAddress.objects.update_or_create(
                user_id=self.pk,
                primary=True,
                defaults={"email": self.email, "verified": True},
            )

    @property
    def booking_limit(self):
        """How many upcoming appointments they can book online. 0 is no limit."""
        if self.max_upcoming is None:
            return Business.get().max_upcoming
        return self.max_upcoming

    @property
    def at_booking_limit(self):
        limit = self.booking_limit
        upcoming = self.appointments.filter(
            booked_online=True,
            status__in=Appointment.ACTIVE,
            end__gte=timezone.now(),
        )
        return bool(limit) and upcoming.count() >= limit

    def __str__(self):
        name = self.get_full_name()
        return f"{name} ({self.email})" if name else self.email


class Staff(User):
    class Meta:
        proxy = True
        verbose_name = _("staff member")
        verbose_name_plural = _("staff")


def validate_logo_size(file):
    if file.size > 2 * 1024 * 1024:
        raise ValidationError(_("The file is too large. The limit is 2 MB."))


DEFAULT_COLORS = ("#35163a", "#55295c", "#dccbe2")


def mix(color, other, share):
    channels = zip(bytes.fromhex(color[1:]), bytes.fromhex(other[1:]))
    return "#" + bytes(round(a + (b - a) * share) for a, b in channels).hex()


def colors_from(color):
    """The colour, a lighter one to use beside it and a pale one for text on it."""
    if color == DEFAULT_COLORS[0]:
        return DEFAULT_COLORS
    return color, mix(color, "#ffffff", 0.12), mix(color, "#ffffff", 0.92)


def luminance(color):
    channels = [c / 255 for c in bytes.fromhex(color[1:])]
    red, green, blue = (
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def validate_color(color):
    if not re.fullmatch("#[0-9a-f]{6}", color):
        raise ValidationError(_("Use a code such as #35163a."))
    color, _light, pale = colors_from(color)
    # The contrast that WCAG asks for.
    if (luminance(pale) + 0.05) / (luminance(color) + 0.05) < 4.5:
        raise ValidationError(_("Choose a darker colour: the text on it is white."))


validate_currency = RegexValidator(r"^[A-Z]{3}$", _("Use a code such as EUR."))


class Business(models.Model):
    name = models.CharField(_("name"), max_length=100, default="Reservas")
    logo = models.FileField(
        _("logo"),
        upload_to="logo/",
        blank=True,
        # No SVG: it can contain scripts.
        validators=[
            FileExtensionValidator(["png", "jpg", "jpeg", "webp"]),
            validate_logo_size,
        ],
        help_text=_(
            "PNG, JPG or WebP, up to 2 MB. It is shown on a dark background, so "
            "light colours on a transparent background work best."
        ),
    )
    color = models.CharField(
        _("colour"),
        max_length=7,
        default=DEFAULT_COLORS[0],
        validators=[validate_color],
        help_text=_(
            "Of the site, the administration and the emails. It has to be dark, "
            "because the text on it is white. Leave it empty for the original colour."
        ),
    )
    description = models.TextField(
        _("description"), blank=True, help_text=_("Shown on the home page.")
    )
    address = models.CharField(_("address"), max_length=200, blank=True)
    phone = models.CharField(_("phone"), max_length=50, blank=True)
    email = models.EmailField(
        _("email"),
        blank=True,
        help_text=_("Shown to customers."),
    )
    languages = ArrayField(
        models.CharField(max_length=5),
        verbose_name=_("languages"),
        default=all_languages,
        help_text=_(
            "Of the site, the administration and the emails. Texts that you wrote in "
            "other languages are kept."
        ),
    )
    # Empty only until the page of the business is saved for the first time.
    notify = models.ForeignKey(
        "Staff",
        verbose_name=_("new bookings go to"),
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
        limit_choices_to={"is_staff": True, "is_active": True},
        help_text=_(
            "This member of the staff gets an email about new bookings and "
            "cancellations."
        ),
    )
    currency = models.CharField(
        _("currency"),
        max_length=3,
        default="EUR",
        validators=[validate_currency],
    )
    slot_minutes = models.PositiveSmallIntegerField(
        _("time between start times"),
        default=30,
        validators=[MinValueValidator(5)],
        help_text=_("In minutes. 30 offers 9:00, 9:30, 10:00…"),
    )
    booking_notice_hours = models.PositiveSmallIntegerField(
        _("booking notice"),
        default=2,
        help_text=_("How many hours ahead customers must book."),
    )
    booking_window_days = models.PositiveSmallIntegerField(
        _("booking window"),
        default=60,
        validators=[MaxValueValidator(730)],
        help_text=_("How many days ahead customers can book. At most 730."),
    )
    cancel_notice_hours = models.PositiveSmallIntegerField(
        _("cancellation notice"),
        default=24,
        help_text=_("Customers can cancel online until this many hours before."),
    )
    max_upcoming = models.PositiveSmallIntegerField(
        _("upcoming appointments per customer"),
        default=3,
        help_text=_(
            "How many a customer can have booked online at the same time, requests "
            "included. 0 for no limit. Each customer can differ. Appointments that "
            "you create do not count."
        ),
    )
    requests_hold_time = models.BooleanField(
        _("requests reserve the time"),
        default=True,
        help_text=_(
            "For bookings that wait for your approval. On: the time is taken and in "
            "your calendar right away. Off: only when you confirm, so several "
            "customers can request the same time. Applies to new requests; each "
            "service can differ."
        ),
    )

    class Meta:
        verbose_name = _("business")
        verbose_name_plural = _("business")

    @property
    def default_language(self):
        return self.enabled_language(settings.LANGUAGE_CODE)

    def enabled_language(self, code):
        """The given language or, when it is disabled, the one to use instead."""
        for language in (code, settings.LANGUAGE_CODE):
            if language in self.languages:
                return language
        return self.languages[0]

    @property
    def colors(self):
        return colors_from(self.color)

    @property
    def recipient(self):
        """Who gets the emails. An administrator when the chosen person left."""
        staff = User.objects.filter(is_staff=True, is_active=True)
        return (
            staff.filter(pk=self.notify_id).first()
            or staff.filter(is_superuser=True).order_by("pk").first()
        )

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls):
        return cls.objects.get_or_create(pk=1)[0]


class NotRemovedManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(removed=False)


class Removable(models.Model):
    """Something that past appointments still refer to after it was deleted."""

    removed = models.BooleanField(default=False, editable=False)

    objects = NotRemovedManager()

    class Meta:
        abstract = True

    def remove(self):
        if self.appointment_set.exists():
            self.active = False
            self.removed = True
            self.save()
        else:
            self.delete()


class Room(Removable):
    name = models.CharField(_("name"), max_length=100)
    active = models.BooleanField(_("active"), default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=Q(removed=False), name="room_name_once"
            )
        ]
        verbose_name = _("room")
        verbose_name_plural = _("rooms")

    def __str__(self):
        return self.name

    def clean(self):
        # Forms skip the constraint, because "removed" is not one of their fields.
        if Room.objects.filter(name=self.name).exclude(pk=self.pk).exists():
            raise ValidationError({"name": _("There is already a room with this name.")})

    def remove(self):
        self.workinghours_set.all().delete()
        for day in self.specialday_set.all():
            day.rooms.remove(self)
            # Without any room it would apply to all of them.
            if not day.rooms.exists():
                day.delete()
        super().remove()


class Service(Removable):
    name = models.CharField(_("name"), max_length=100)
    description = models.TextField(_("description"), blank=True)
    duration_minutes = models.PositiveSmallIntegerField(
        _("duration (minutes)"), validators=[MinValueValidator(5)]
    )
    price = models.DecimalField(
        _("price"), max_digits=9, decimal_places=2, validators=[MinValueValidator(0)]
    )
    currency = models.CharField(
        _("currency"),
        max_length=3,
        blank=True,
        validators=[validate_currency],
        help_text=_("Leave empty to use the currency of the business."),
    )
    rooms = models.ManyToManyField(
        Room,
        verbose_name=_("rooms"),
        related_name="services",
        help_text=_("Where this service can take place."),
    )
    requires_approval = models.BooleanField(
        _("requires approval"),
        default=False,
        help_text=_("Bookings wait until you confirm them."),
    )
    requests_hold_time = models.BooleanField(
        _("requests reserve the time"),
        null=True,
        blank=True,
        choices=[
            (None, _("As set for the business")),
            (True, _("Yes, right away")),
            (False, _("No, only when I confirm")),
        ],
        help_text=_("Only matters for bookings that wait for your approval."),
    )
    active = models.BooleanField(_("active"), default=True)

    @property
    def price_currency(self):
        return self.currency or Business.get().currency

    @property
    def holds_requests(self):
        own = self.requests_hold_time
        return Business.get().requests_hold_time if own is None else own

    class Meta:
        ordering = ["name"]
        verbose_name = _("service")
        verbose_name_plural = _("services")

    def __str__(self):
        return self.name

    @property
    def duration(self):
        hours, minutes = divmod(self.duration_minutes, 60)
        parts = [
            hours and gettext("%(hours)s h") % {"hours": hours},
            minutes and gettext("%(minutes)s min") % {"minutes": minutes},
        ]
        return " ".join(filter(None, parts))


def validate_opening(opens, closes):
    # Closing at 00:00 means the end of the day.
    if closes != time(0) and closes <= opens:
        raise ValidationError({"closes": _("Closing time must be after opening time.")})


class WorkingHours(models.Model):
    class Weekday(models.IntegerChoices):
        MONDAY = 0, _("Monday")
        TUESDAY = 1, _("Tuesday")
        WEDNESDAY = 2, _("Wednesday")
        THURSDAY = 3, _("Thursday")
        FRIDAY = 4, _("Friday")
        SATURDAY = 5, _("Saturday")
        SUNDAY = 6, _("Sunday")

    weekdays = ArrayField(
        models.PositiveSmallIntegerField(choices=Weekday.choices),
        verbose_name=_("days"),
    )
    opens = models.TimeField(_("from"))
    closes = models.TimeField(_("to"))
    room = models.ForeignKey(
        Room,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        verbose_name=_("room"),
        help_text=_(
            "Leave empty for all rooms. A room with its own hours ignores the "
            "general ones."
        ),
    )

    class Meta:
        ordering = [F("room").asc(nulls_first=True), "weekdays", "opens"]
        verbose_name = _("working hours")
        verbose_name_plural = _("working hours")

    def __str__(self):
        return f"{self.days} {self.opens:%H:%M}–{self.closes:%H:%M}"

    @property
    def days(self):
        """For example "Mon–Wed, Fri"."""
        runs = []
        for day in sorted(self.weekdays):
            if runs and day == runs[-1][-1] + 1:
                runs[-1].append(day)
            else:
                runs.append([day])
        names = {day: capfirst(str(name)) for day, name in WEEKDAYS_ABBR.items()}
        return ", ".join(
            f"{names[run[0]]}–{names[run[-1]]}"
            if len(run) > 2
            else ", ".join(names[day] for day in run)
            for run in runs
        )

    def clean(self):
        if self.opens is not None and self.closes is not None:
            validate_opening(self.opens, self.closes)


class SpecialDayQuerySet(models.QuerySet):
    def between(self, first_day, last_day=None):
        """Those that may cover a day of this period. See also covers()."""
        once = Q(last_day__gte=first_day)
        if last_day:
            once &= Q(first_day__lte=last_day)
        return self.filter(once | Q(repeats=True)).prefetch_related("rooms")


class SpecialDay(models.Model):
    first_day = models.DateField(_("first day"))
    last_day = models.DateField(
        _("last day"), blank=True, help_text=_("Leave empty for a single day.")
    )
    repeats = models.BooleanField(
        _("repeat every year"),
        default=False,
        help_text=_(
            "For holidays on a fixed date. A special day without this option takes "
            "precedence, for an exception in one year."
        ),
    )
    opens = models.TimeField(_("from"), null=True, blank=True)
    closes = models.TimeField(
        _("to"),
        null=True,
        blank=True,
        help_text=_("Leave both times empty if you are closed."),
    )
    # None means all rooms, including those added later.
    rooms = models.ManyToManyField(Room, blank=True, verbose_name=_("rooms"))
    note = models.CharField(_("note"), max_length=100, blank=True)

    objects = SpecialDayQuerySet.as_manager()

    class Meta:
        ordering = ["first_day", "opens"]
        verbose_name = _("special day")
        verbose_name_plural = _("special days")

    def __str__(self):
        style = "MONTH_DAY_FORMAT" if self.repeats else "DATE_FORMAT"
        days = sorted({self.first_day, self.last_day})
        return " – ".join(date_format(day, style) for day in days)

    def covers(self, day):
        if not self.repeats:
            return self.first_day <= day <= self.last_day
        first, last, day = (
            (d.month, d.day) for d in (self.first_day, self.last_day, day)
        )
        if first <= last:
            return first <= day <= last
        return day >= first or day <= last  # over New Year

    @cached_property
    def room_ids(self):
        return {room.pk for room in self.rooms.all()}

    def clean(self):
        if self.first_day and not self.last_day:
            self.last_day = self.first_day
        if self.first_day and self.last_day < self.first_day:
            raise ValidationError(
                {"last_day": _("The last day must not be before the first day.")}
            )
        if self.repeats and self.first_day and (self.last_day - self.first_day).days > 363:
            raise ValidationError(
                {"last_day": _("What repeats every year must be shorter than a year.")}
            )
        if (self.opens is None) != (self.closes is None):
            raise ValidationError(_("Fill in both times, or neither."))
        if self.opens is not None:
            validate_opening(self.opens, self.closes)

    def save(self, *args, **kwargs):
        self.last_day = self.last_day or self.first_day
        super().save(*args, **kwargs)


class Appointment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", _("Waiting for approval")
        CONFIRMED = "confirmed", _("Confirmed")
        DECLINED = "declined", _("Declined")
        CANCELLED = "cancelled", _("Cancelled")

    # Statuses of appointments that may still take place.
    ACTIVE = [Status.PENDING, Status.CONFIRMED]

    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="appointments",
        verbose_name=_("customer"),
    )
    service = models.ForeignKey(
        Service, on_delete=models.PROTECT, verbose_name=_("service")
    )
    room = models.ForeignKey(Room, on_delete=models.PROTECT, verbose_name=_("room"))
    start = models.DateTimeField(_("start"))
    end = models.DateTimeField(_("end"), editable=False)
    # Duration, price and currency are copied so that later changes to the
    # service do not rewrite what the customer agreed to.
    duration_minutes = models.PositiveSmallIntegerField(
        _("duration (minutes)"),
        blank=True,
        validators=[MinValueValidator(5)],
        help_text=_("Leave empty to use the service's duration."),
    )
    price = models.DecimalField(
        _("price"),
        max_digits=9,
        decimal_places=2,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text=_("Leave empty to use the price and currency of the service."),
    )
    currency = models.CharField(
        _("currency"),
        max_length=3,
        blank=True,
        validators=[validate_currency],
        help_text=_("Leave empty to use the currency of the service."),
    )
    status = models.CharField(
        _("status"), max_length=10, choices=Status, default=Status.CONFIRMED
    )
    notes = models.TextField(_("notes"), blank=True, max_length=1000)
    decline_reason = models.TextField(
        _("reason for declining"), blank=True, max_length=500, editable=False
    )
    created_at = models.DateTimeField(_("created"), auto_now_add=True)
    # Whether the room is taken and the calendar has an event. Kept here, so that
    # a change of the settings does not break what a customer was told.
    holds_time = models.BooleanField(default=True, editable=False)
    # Only these count for the limit of the customer.
    booked_online = models.BooleanField(default=False, editable=False)
    no_show = models.BooleanField(_("did not show up"), default=False, editable=False)
    # Where its event is, to remove it from there when the calendar changes.
    event_calendar = models.CharField(max_length=255, blank=True, editable=False)
    calendar_dirty = models.BooleanField(default=True, editable=False)

    class Meta:
        ordering = ["-start"]
        verbose_name = _("appointment")
        verbose_name_plural = _("appointments")
        constraints = [
            ExclusionConstraint(
                name="room_booked_once",
                expressions=[
                    (
                        Func(
                            "start",
                            "end",
                            RangeBoundary(),
                            function="TSTZRANGE",
                            output_field=DateTimeRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                    ("room", RangeOperators.EQUAL),
                ],
                condition=Q(holds_time=True),
            )
        ]

    def __str__(self):
        start = timezone.localtime(self.start)
        return f"{self.service}, {start:%Y-%m-%d %H:%M}"

    @property
    def is_active(self):
        return self.status in self.ACTIVE

    def would_hold_time(self, old=None):
        if self.status != self.Status.PENDING:
            return self.status == self.Status.CONFIRMED
        if old and old.status == self.Status.PENDING:
            return old.holds_time
        return self.service.holds_requests

    @property
    def has_started(self):
        return self.start <= timezone.now()

    @property
    def can_cancel(self):
        now = timezone.now()
        if self.status == self.Status.PENDING:
            return self.start > now
        notice = timedelta(hours=Business.get().cancel_notice_hours)
        return self.status == self.Status.CONFIRMED and self.start - notice > now

    def save(self, *args, **kwargs):
        """Every change goes through here, so that customers are always told and
        the calendar is always updated, whoever makes the change."""
        from .notifications import notify_customer

        if self.duration_minutes is None:
            self.duration_minutes = self.service.duration_minutes
        if self.price is None:
            self.price = self.service.price
            self.currency = ""
        self.currency = self.currency or self.service.price_currency
        self.end = self.start + timedelta(minutes=self.duration_minutes)
        self.calendar_dirty = True

        with transaction.atomic():
            old = Appointment.objects.select_for_update().filter(pk=self.pk).first()
            self.holds_time = self.would_hold_time(old)
            if old:  # the worker may have moved the event since this was loaded
                self.event_calendar = old.event_calendar
            super().save(*args, **kwargs)
            if self.end < timezone.now():
                return
            if old is None or old.status != self.status:
                notify_customer(self, self.status)
            elif self.is_active and (old.start, old.end, old.room_id) != (
                self.start,
                self.end,
                self.room_id,
            ):
                notify_customer(self, "changed")


class Notification(models.Model):
    """An outgoing email. The worker sends it and retries when that fails."""

    appointment = models.ForeignKey(
        Appointment,
        on_delete=models.CASCADE,
        null=True,
        related_name="notifications",
        verbose_name=_("appointment"),
    )
    to = models.EmailField(_("recipient"))
    subject = models.CharField(_("subject"), max_length=200)
    body = models.TextField(_("text"))
    html = models.TextField(blank=True, editable=False)
    created_at = models.DateTimeField(_("created"), auto_now_add=True)
    sent_at = models.DateTimeField(_("sent"), null=True)
    attempts = models.PositiveSmallIntegerField(_("attempts"), default=0)
    next_attempt = models.DateTimeField(_("next attempt"), default=timezone.now)
    error = models.TextField(_("error"), blank=True)

    MAX_ATTEMPTS = 10

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("message")
        verbose_name_plural = _("messages")

    def __str__(self):
        return self.subject


class CalendarConnection(models.Model):
    refresh_token = models.TextField(editable=False)
    calendar_id = models.CharField(max_length=255, editable=False)
    busy_calendars = models.JSONField(
        _("calendars that block time"), default=list, blank=True
    )
    connected_at = models.DateTimeField(_("connected"), auto_now_add=True)
    last_error = models.TextField(_("last error"), blank=True, editable=False)

    class Meta:
        verbose_name = _("calendar")
        verbose_name_plural = _("calendar")

    def __str__(self):
        return "Google Calendar"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        # A new or different calendar needs all upcoming appointments.
        Appointment.objects.filter(
            end__gte=timezone.now(), status__in=Appointment.ACTIVE
        ).update(calendar_dirty=True)
