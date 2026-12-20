"""Settings for benchmarks/compare.py: both libraries installed side by side."""

import os
from urllib.parse import urlparse

SECRET_KEY = "bench"
USE_TZ = True
_url = urlparse(os.environ["BENCH_DATABASE_URL"])
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _url.path.lstrip("/"),
        "USER": _url.username,
        "PASSWORD": _url.password,
        "HOST": _url.hostname,
        "PORT": _url.port or 5432,
    }
}
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "guardian",
    "walls",
    "benchapp",
]
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
# Like for like: guardian has no walls, so leave them out of the comparison.
WALLS_ENFORCE_WALLS = False
SILENCED_SYSTEM_CHECKS = ["walls.W001", "walls.W002", "guardian.W001"]
