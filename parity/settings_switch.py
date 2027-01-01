"""One project, with django-guardian or with Walls: never both.

Driven by ``parity/tests/test_switch.py``, which starts a process per side of
the switch. What the README tells a project to change in its settings is what
``SWITCH_LIBRARY`` changes here.
"""

import os

from parity.settings import (  # noqa: F401
    DATABASES,
    DEFAULT_AUTO_FIELD,
    PASSWORD_HASHERS,
    SECRET_KEY,
    USE_TZ,
)

LIBRARY = os.environ["SWITCH_LIBRARY"]  # "guardian" or "walls"
DATABASES["default"]["NAME"] = os.environ["SWITCH_DATABASE"]
AUTH_USER_MODEL = os.environ["SWITCH_USER_MODEL"]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    LIBRARY,
]
if AUTH_USER_MODEL == "members.Member":
    INSTALLED_APPS.append("parity.members")
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    f"{LIBRARY}.backends.ObjectPermissionBackend",
]
