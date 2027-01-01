from modeltranslation.translator import TranslationOptions, register

from .models import Business, Service


@register(Business)
class BusinessTranslation(TranslationOptions):
    fields = ("description",)


@register(Service)
class ServiceTranslation(TranslationOptions):
    fields = ("name", "description")
    required_languages = {"default": ("name",)}
