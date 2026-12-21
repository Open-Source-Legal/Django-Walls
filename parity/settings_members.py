"""The parity suite with a custom user model.

    python -m pytest parity --ds=parity.settings_members

Everything is as in ``parity.settings`` except who the users are: see
``parity/members/models.py``.
"""

from parity.settings import *  # noqa: F403
from parity.settings import INSTALLED_APPS

INSTALLED_APPS = [*INSTALLED_APPS, "parity.members"]
AUTH_USER_MODEL = "members.Member"
