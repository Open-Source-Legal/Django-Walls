"""A project that follows the README from django-guardian to Walls.

Everywhere else in this suite the two libraries are installed side by side.
Here they are not: each step runs in a process of its own, with one library in
``INSTALLED_APPS``, its real migrations and a database that outlives it. That
is the only way to see what becomes of tables whose models are gone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from django.conf import settings
from django.db import connection

ROOT = Path(__file__).resolve().parents[2]

#: Available to every step.
PRELUDE = """
import importlib, json, os
import django
django.setup()
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, connection

shortcuts = importlib.import_module(settings.LIBRARY + ".shortcuts")
assign_perm, remove_perm = shortcuts.assign_perm, shortcuts.remove_perm
User = get_user_model()

def user(name):
    return User.objects.get(**{User.USERNAME_FIELD: name})

def group(name):
    return Group.objects.get(name=name)

def refused(instance):
    try:
        instance.delete()
    except IntegrityError:
        return True
    return False

def report(value):
    print(json.dumps(value))
"""


class Project:
    def __init__(self, database: str) -> None:
        self.database = database

    def _python(self, library: str, *args: str) -> str:
        done = subprocess.run(
            [sys.executable, *args],
            cwd=ROOT,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "parity.settings_switch",
                "SWITCH_LIBRARY": library,
                "SWITCH_DATABASE": self.database,
                "SWITCH_USER_MODEL": settings.AUTH_USER_MODEL,
            },
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        self.stderr = done.stderr
        return done.stdout

    def manage(self, library: str, *args: str) -> str:
        return self._python(library, "-m", "django", *args)

    def run(self, library: str, code: str):
        out = self._python(library, "-c", PRELUDE + code)
        return json.loads(out) if out.strip() else None


@pytest.fixture
def project(tmp_path, django_db_blocker):
    if connection.vendor == "sqlite":
        yield Project(str(tmp_path / "switch.sqlite3"))
        return
    # A database of its own, made through the server's maintenance database.
    name = f"walls_switch_{uuid.uuid4().hex}"

    def administer(statement: str) -> None:
        with django_db_blocker.unblock():
            with connection._nodb_cursor() as cursor:
                cursor.execute(statement)

    administer(f"CREATE DATABASE {name}")
    yield Project(name)
    administer(f"DROP DATABASE {name}")


GRANTS = """
alice, bob = (User.objects.create_user(name) for name in ("alice", "bob"))
staff, target = (Group.objects.create(name=name) for name in ("staff", "target"))
assign_perm("auth.change_group", alice, target)
assign_perm("auth.change_group", staff, target)
assign_perm("auth.view_group", bob, target)
"""


def test_accounts_can_be_deleted_after_the_switch(project):
    project.manage("guardian", "migrate", "-v0")
    project.run("guardian", GRANTS)

    # The state projects are in that migrated before walls.0003 existed.
    project.manage("walls", "migrate", "-v0", "walls", "0002")
    assert project.run(
        "walls", "report([refused(user('alice')), refused(group('staff'))])"
    ) == [True, True]

    # Forward, back to the keys guardian made, and forward again.
    for target, refusal in (("0003", False), ("0002", True), ("0003", False)):
        project.manage("walls", "migrate", "-v0", "walls", target)
        assert (
            project.run(
                "walls",
                """
somebody = User.objects.create_user(f"temp-{User.objects.count()}")
with connection.cursor() as cursor:
    cursor.execute(
        "INSERT INTO guardian_userobjectpermission "
        "(object_pk, content_type_id, permission_id, user_id) "
        "SELECT '77', content_type_id, permission_id, %s "
        "FROM guardian_userobjectpermission WHERE object_pk <> '77' LIMIT 1",
        [somebody._meta.pk.get_db_prep_value(somebody.pk, connection)],
    )
report(refused(somebody))
""",
            )
            is refusal
        )
    project.manage("walls", "migrate", "-v0")
    assert "walls.W003" not in project.stderr
    assert "walls.W003" not in project.manage("walls", "check", "--database=default")
    assert (
        project.run(
            "walls",
            """
assert user("alice").has_perm("auth.change_group", group("target"))
gone = [refused(user("alice")), refused(group("staff"))]
# Any permission and content type may go too, bob's grant with them.
gone.append(refused(Permission.objects.get(codename="view_group")))
gone.append(refused(ContentType.objects.get(app_label="auth", model="group")))
with connection.cursor() as cursor:
    left = []
    for kind in ("user", "group"):
        cursor.execute(f"SELECT COUNT(*) FROM guardian_{kind}objectpermission")
        left.append(cursor.fetchone()[0])
report([gone, left, User.objects.filter(pk=user("bob").pk).exists()])
""",
        )
        == [[False] * 4, [0, 0], True]
    )


#: Under Walls: one grant revoked, one made, one left alone; and a wall, which
#: guardian ignores.
CHANGES = """
from walls import barriers
remove_perm("auth.change_group", user("alice"), group("target"))
assign_perm("auth.change_group", user("bob"), group("target"))
barriers.screen("Conflict", parties=[user("bob")], objects=[group("target")])
assert not user("bob").has_perm("auth.change_group", group("target"))
"""

#: Who holds what, then whether everybody can be deleted and what is left over.
OUTCOME = """
target = group("target")
answers = [
    user("alice").has_perm("auth.change_group", target),
    user("bob").has_perm("auth.change_group", target),
    user("bob").has_perm("auth.view_group", target),
    sorted(shortcuts.get_perms(group("staff"), target)),
]
# Rows made after the rollback get keys that are free.
assign_perm("auth.delete_group", user("alice"), target)
assign_perm("auth.delete_group", group("staff"), target)
assert not any([refused(user("alice")), refused(user("bob")), refused(group("staff"))])
with connection.cursor() as cursor:
    names = connection.introspection.table_names(cursor)
assert not [name for name in names if name.startswith("walls_")]
report(answers)
"""


def switched(project):
    project.manage("guardian", "migrate", "-v0")
    project.run("guardian", GRANTS)
    project.manage("walls", "migrate", "-v0")
    project.run("walls", CHANGES)


def roll_back(project):
    """The README's "Rolling back", to the letter."""
    plan = project.manage("walls", "migrate", "walls", "zero", "--plan")
    steps = [line for line in plan.splitlines() if line and not line.startswith(" ")]
    assert steps[0] == "Planned operations:"
    assert len(steps) == 4 and all(line.startswith("walls.") for line in steps[1:])
    assert "Make django-guardian's tables hold" in plan
    project.manage("walls", "migrate", "-v0", "walls", "zero")
    project.manage("guardian", "migrate", "-v0")


def test_rolling_back(project):
    switched(project)
    roll_back(project)
    assert project.run("guardian", OUTCOME) == [False, True, True, ["change_group"]]


def test_rolling_back_after_the_guardian_tables_were_dropped(project):
    switched(project)
    assert "extra step" in project.manage("walls", "walls_drop_guardian_tables")
    project.manage("walls", "walls_drop_guardian_tables", "--yes")
    project.manage("guardian", "migrate", "-v0", "guardian")
    roll_back(project)
    assert project.run("guardian", OUTCOME) == [False, True, True, ["change_group"]]


def test_finishing_a_rollback_that_only_changed_the_settings(project):
    """Guardian has been in use since; its grants are the ones to keep."""
    switched(project)
    project.run(
        "guardian",
        """
remove_perm("auth.view_group", user("bob"), group("target"))
assert user("alice").has_perm("auth.change_group", group("target"))  # stale
remove_perm("auth.change_group", user("alice"), group("target"))
""",
    )
    project.manage("walls", "migrate", "-v0", "walls", "0001", "--fake")
    project.manage("walls", "migrate", "-v0", "walls", "zero")
    project.manage("guardian", "migrate", "-v0")
    assert project.run("guardian", OUTCOME) == [False, False, False, ["change_group"]]
