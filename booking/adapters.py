from allauth.account.adapter import DefaultAccountAdapter
from django.urls import reverse
from django.utils.translation import get_language

from .models import User


class AccountAdapter(DefaultAccountAdapter):
    def pre_login(self, request, user, *, signup, **kwargs):
        if signup:
            user.language = get_language()
            # On a new installation the first account is the administrator. Comparing
            # the ids leaves exactly one when two people sign up at the same time.
            if not User.objects.filter(pk__lt=user.pk).exists():
                user.is_staff = user.is_superuser = True
            user.save(update_fields=["language", "is_staff", "is_superuser"])
        return super().pre_login(request, user, signup=signup, **kwargs)

    def post_login(self, request, user, *, redirect_url, **kwargs):
        # Only a page of the admin, such as one linked in an email, goes first.
        admin = reverse("admin:index")
        if user.is_staff and not (redirect_url or "").startswith(admin):
            redirect_url = admin
        return super().post_login(request, user, redirect_url=redirect_url, **kwargs)
