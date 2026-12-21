"""Settings for the guardian-parity suite: both libraries, side by side.

    python -m pytest parity

django-guardian and Django Walls are installed together and store their
grants for the *same* models, users, groups and permissions, each in its own
tables. The suite drives both through one sequence of operations and requires
identical answers.

SQLite in memory by default; set ``WALLS_TEST_DATABASE_URL`` to a
``postgres://user:password@host:port/name`` URL to run against PostgreSQL.
"""

import os
from urllib.parse import urlparse

SECRET_KEY = "walls-parity"
DEBUG = False
USE_TZ = True

_url = os.environ.get("WALLS_TEST_DATABASE_URL")
if _url:
    _parsed = urlparse(_url)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _parsed.path.lstrip("/"),
            "USER": _parsed.username,
            "PASSWORD": _parsed.password,
            "HOST": _parsed.hostname,
            "PORT": _parsed.port or 5432,
        }
    }
else:
    DATABASES = {
        "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    }

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.admin",
    "guardian",
    "walls",
    "parity.parityapp",
]
# Neither object backend is installed globally. Tests that go through
# ``user.has_perm`` install one library's backend at a time (see
# ``parity.harness.sides.Side.installed``); with both installed Django would
# OR their answers together and hide a disagreement.
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]

# django-guardian's stock generic models are called ``UserObjectPermission`` /
# ``GroupObjectPermission``, exactly like Walls'. Their reverse names on
# ``User``, ``Group``, ``Permission`` and ``ContentType`` would collide, and
# guardian builds queries through those names - it could end up reading
# Walls' tables. So guardian is pointed (through its documented setting) at
# uniquely named subclasses of its own abstract generic models, and Walls is
# pinned to its stock models because ``WALLS_*`` falls back to ``GUARDIAN_*``.
GUARDIAN_USER_OBJ_PERMS_MODEL = "parityapp.GuardianGenericUser"
GUARDIAN_GROUP_OBJ_PERMS_MODEL = "parityapp.GuardianGenericGroup"
WALLS_USER_OBJ_PERMS_MODEL = "walls.UserObjectPermission"
WALLS_GROUP_OBJ_PERMS_MODEL = "walls.GroupObjectPermission"
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
            # Both libraries ship a ``guardian_tags`` library; name each one.
            "libraries": {
                "parity_guardian": "guardian.templatetags.guardian_tags",
                "parity_walls": "walls.templatetags.walls_tags",
                "parity_walls_alias": "walls.templatetags.guardian_tags",
            },
        },
    }
]
ROOT_URLCONF = "parity.urls"
STATIC_URL = "/static/"
LOGIN_URL = "/login/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
SILENCED_SYSTEM_CHECKS = [
    "guardian.W001",  # guardian's backend is not installed globally (see above)
    "walls.W001",  # nor is Walls'
    "walls.W002",  # both libraries installed: the point of this project
    "templates.W003",  # both ship a ``guardian_tags`` template library
    "templates.E003",
    # The two libraries' unused stock generic models share reverse names (see
    # GUARDIAN_USER_OBJ_PERMS_MODEL above). Nothing resolves those names.
    "fields.E304",
]
