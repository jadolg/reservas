from allauth.account.adapter import get_adapter
from django import forms
from django.utils.translation import gettext_lazy as _
from unfold.forms import AdminOwnPasswordChangeForm, AuthenticationForm

from .models import validate_phone


class StaffLoginForm(AuthenticationForm):
    def clean(self):
        # Django does not limit login attempts. This raises a validation error
        # after too many of them for one address or from one IP.
        get_adapter(self.request).pre_authenticate(
            self.request, email=self.cleaned_data.get("username")
        )
        return super().clean()


class SetPasswordForm(AdminOwnPasswordChangeForm):
    """For staff who have only signed in with Google so far."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["old_password"]


class BookingForm(forms.Form):
    phone = forms.CharField(
        label=_("Your phone number"),
        max_length=30,
        validators=[validate_phone],
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
    )
    notes = forms.CharField(
        label=_("Anything we should know?"),
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
