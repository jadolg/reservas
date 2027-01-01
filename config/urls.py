from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.static import serve

from booking import views

urlpatterns = [
    path("", views.home, name="home"),
    path("book/<int:service_id>/", views.choose_time, name="choose_time"),
    path("book/<int:service_id>/confirm/", views.confirm, name="confirm"),
    path("appointments/", views.appointments, name="appointments"),
    path("appointments/<uuid:uid>/cancel/", views.cancel, name="cancel"),
    path("privacy/", views.privacy, name="privacy"),
    path("accounts/", include("allauth.urls")),
    path("i18n/", include("django.conf.urls.i18n")),
    path(
        "admin/password_change/", admin.site.admin_view(views.change_password)
    ),
    path("admin/", admin.site.urls),
    # Only holds the logo, so it needs no separate file server.
    path("media/<path:path>", serve, {"document_root": settings.MEDIA_ROOT}),
    path("metrics", views.metrics, name="metrics"),
]
