from django.middleware.locale import LocaleMiddleware
from django.utils import translation
from django.utils.translation.trans_real import parse_accept_lang_header

from .models import Business


class EnabledLocaleMiddleware(LocaleMiddleware):
    """Django's, limited to the languages that are enabled in the business."""

    def process_request(self, request):
        super().process_request(request)
        business = Business.get()
        if request.LANGUAGE_CODE not in business.languages:
            header = request.headers.get("Accept-Language", "")
            accepted = [
                code.split("-")[0] for code, _quality in parse_accept_lang_header(header)
            ]
            request.LANGUAGE_CODE = next(
                (code for code in accepted if code in business.languages),
                business.default_language,
            )
            translation.activate(request.LANGUAGE_CODE)
