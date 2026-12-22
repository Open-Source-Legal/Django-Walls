"""A ``GET_CONTENT_TYPE`` function for the settings-variant tests."""

from django.contrib.contenttypes.models import ContentType


def content_type_of_the_model_itself(obj):
    """A proxy gets its own content type instead of its concrete model's
    (the customisation django-guardian's documentation describes)."""
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)
