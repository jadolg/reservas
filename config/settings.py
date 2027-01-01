import os
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

BASE_DIR = Path(__file__).resolve().parent.parent
env = os.environ.get

DEBUG = env("DEBUG", "false").lower() == "true"
SECRET_KEY = env("SECRET_KEY") or ("insecure-development-key" if DEBUG else "")
if not SECRET_KEY:
    raise ImproperlyConfigured("Set SECRET_KEY in .env")

SITE_URL = env("SITE_URL", "http://localhost:8000").rstrip("/")
HTTPS = SITE_URL.startswith("https://")
ALLOWED_HOSTS = [urlsplit(SITE_URL).hostname, "localhost", "127.0.0.1"]
CSRF_TRUSTED_ORIGINS = [SITE_URL]
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = HTTPS
if DEBUG:
    NGROK = ["ngrok-free.app", "ngrok-free.dev", "ngrok.app", "ngrok.dev", "ngrok.io"]
    ALLOWED_HOSTS += [f".{domain}" for domain in NGROK]
    CSRF_TRUSTED_ORIGINS += [f"https://*.{domain}" for domain in NGROK]
if HTTPS or DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
if HTTPS:
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 30
    ALLAUTH_TRUSTED_PROXY_COUNT = 1

INSTALLED_APPS = [
    "modeltranslation",
    "unfold",
    "unfold.contrib.forms",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "django_prometheus",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "booking",
]

MIDDLEWARE = [
    "django_prometheus.middleware.PrometheusBeforeMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "booking.middleware.EnabledLocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django_prometheus.middleware.PrometheusAfterMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "booking.views.business",
            ],
        },
    }
]

DATABASES = {
    "default": {
        "ENGINE": "django_prometheus.db.backends.postgresql",
        "HOST": env("DB_HOST", "localhost"),
        "PORT": env("DB_PORT", "5432"),
        "NAME": env("DB_NAME", "reservas"),
        "USER": env("DB_USER", "reservas"),
        "PASSWORD": env("DB_PASSWORD", "reservas"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LANGUAGES = [("en", "English"), ("es", "Español"), ("de", "Deutsch")]
LANGUAGE_CODE = env("LANGUAGE_CODE", "en")
MODELTRANSLATION_DEFAULT_LANGUAGE = LANGUAGE_CODE
MODELTRANSLATION_FALLBACK_LANGUAGES = [
    LANGUAGE_CODE,
    *(code for code, _name in LANGUAGES if code != LANGUAGE_CODE),
]
LOCALE_PATHS = [BASE_DIR / "locale", BASE_DIR / "locale_unfold"]
USE_TZ = True
TIME_ZONE = env("TIME_ZONE", "Europe/Berlin")

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if DEBUG
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}

EMAIL_HOST = env("EMAIL_HOST", "")
EMAIL_BACKEND = (
    "django.core.mail.backends.smtp.EmailBackend"
    if EMAIL_HOST
    else "django.core.mail.backends.console.EmailBackend"
)
EMAIL_PORT = int(env("EMAIL_PORT") or 587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_SSL = EMAIL_PORT == 465
EMAIL_USE_TLS = EMAIL_PORT == 587
EMAIL_TIMEOUT = 15
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "bookings@example.com")

GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET", "")
METRICS_TOKEN = env("METRICS_TOKEN", "")

AUTH_USER_MODEL = "booking.User"
AUTHENTICATION_BACKENDS = ["allauth.account.auth_backends.AuthenticationBackend"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{name}"}
    for name in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]
LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "home"
ACCOUNT_ADAPTER = "booking.adapters.AccountAdapter"
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*"]
# Customers have no passwords. Managers use the login form of the admin.
SOCIALACCOUNT_ONLY = True
# Required by SOCIALACCOUNT_ONLY: the provider has to verify the address.
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_SESSION_REMEMBER = True
ACCOUNT_EMAIL_SUBJECT_PREFIX = ""
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https" if HTTPS else "http"
SOCIALACCOUNT_PROVIDERS = {}
if GOOGLE_CLIENT_ID:
    SOCIALACCOUNT_PROVIDERS["google"] = {
        "APPS": [{"client_id": GOOGLE_CLIENT_ID, "secret": GOOGLE_CLIENT_SECRET}],
        "SCOPE": ["profile", "email"],
        # Otherwise Google silently picks the last account.
        "AUTH_PARAMS": {"prompt": "select_account"},
        # Google has verified the address, so an existing account can be reused.
        "EMAIL_AUTHENTICATION": True,
        "EMAIL_AUTHENTICATION_AUTO_CONNECT": True,
    }


def _nav(title, icon, model, **badge):
    return {
        **badge,
        "title": title,
        "icon": icon,
        "link": reverse_lazy(f"admin:booking_{model}_changelist"),
        "permission": lambda request: request.user.has_perm(f"booking.view_{model}"),
    }


PENDING = {"badge": "booking.admin.pending_requests", "badge_variant": "warning"}

UNFOLD = {
    "SITE_TITLE": _("Bookings"),
    "SITE_HEADER": _("Bookings"),
    "SITE_SYMBOL": "calendar_month",
    "SITE_FAVICONS": [
        {
            "rel": "icon",
            "type": "image/svg+xml",
            "href": lambda request: static("booking/favicon.svg"),
        },
        {
            "rel": "apple-touch-icon",
            "href": lambda request: static("booking/touch-icon.png"),
        },
    ],
    # The site is for customers and sends staff back to the admin.
    "SITE_URL": lambda request: None if request.user.is_staff else "/",
    "SHOW_LANGUAGES": "booking.admin.show_languages",
    "LANGUAGES": {"navigation": "booking.admin.languages"},
    "LOGIN": {"form": "booking.forms.StaffLoginForm"},
    "ACCOUNT": {
        "navigation": [
            {
                "title": lambda request: _("Set a password")
                if request.user.is_authenticated
                and not request.user.has_usable_password()
                else _("Change password"),
                "link": reverse_lazy("admin:password_change"),
            }
        ]
    },
    "SHOW_BACK_BUTTON": True,
    "DASHBOARD_CALLBACK": "booking.admin.dashboard",
    "BORDER_RADIUS": "6px",
    "STYLES": [lambda request: static("booking/admin.css")],
    "SCRIPTS": [lambda request: static("booking/list-labels.js")],
    "COLORS": {
        "primary": {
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
    },
    "SIDEBAR": {
        "navigation": [
            {
                "items": [
                    {
                        "title": _("Overview"),
                        "icon": "home",
                        "link": reverse_lazy("admin:index"),
                        **PENDING,
                    },
                    _nav(_("Appointments"), "event", "appointment", **PENDING),
                    _nav(_("Customers"), "group", "user"),
                ]
            },
            {
                "title": _("Setup"),
                "separator": True,
                "items": [
                    _nav(_("Business"), "storefront", "business"),
                    _nav(_("Rooms"), "meeting_room", "room"),
                    _nav(_("Services"), "sell", "service"),
                    _nav(_("General hours"), "schedule", "workinghours"),
                    _nav(_("Special days"), "event_busy", "specialday"),
                    _nav(
                        _("Calendar"),
                        "sync",
                        "calendarconnection",
                        badge="booking.admin.broken_calendar",
                    ),
                    _nav(_("Staff"), "badge", "staff"),
                ],
            },
            {
                "title": _("System"),
                "separator": True,
                "items": [
                    _nav(
                        _("Sent messages"),
                        "mail",
                        "notification",
                        badge="booking.admin.failed_messages",
                    )
                ],
            },
        ],
    },
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
