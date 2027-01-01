"""System checks."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.checks import Tags, Warning, register
from django.db import connections
from django.db.migrations.recorder import MigrationRecorder

from walls import guardian_tables

BACKEND = "walls.backends.ObjectPermissionBackend"


@register(Tags.compatibility)
def check_settings(app_configs: Any, **kwargs: Any) -> list:
    issues = []
    if BACKEND not in settings.AUTHENTICATION_BACKENDS:
        issues.append(
            Warning(
                "The Walls authentication backend is not installed, so "
                "user.has_perm(perm, obj) ignores object permissions and walls.",
                hint=f"Add '{BACKEND}' to AUTHENTICATION_BACKENDS.",
                id="walls.W001",
            )
        )
    if "guardian" in settings.INSTALLED_APPS:
        issues.append(
            Warning(
                "'guardian' and 'walls' are both installed. They keep separate "
                "tables, so grants made through one are invisible to the other.",
                hint="Remove 'guardian' from INSTALLED_APPS once 'walls' is migrated.",
                id="walls.W002",
            )
        )
    return issues


@register(Tags.database)
def check_guardian_tables(
    app_configs: Any, databases: Any = None, **kwargs: Any
) -> list:
    """Warn about guardian tables whose rows block deletes.

    Runs with ``migrate`` and ``check --database <alias>``; Django keeps checks
    that need a database out of every other command.
    """
    if apps.is_installed("guardian"):
        return []  # its models take their rows along
    issues = []
    for alias in databases or ():
        connection = connections[alias]
        tables = guardian_tables.blocking_deletes(connection)
        mendable = connection.vendor in guardian_tables.SUPPORTED_VENDORS
        # ``migrate`` asks its checks first. Before walls.0003 it would announce
        # what it is about to mend; before walls.0002, which copies the rows,
        # it is too early to speak of dropping the tables.
        needed = (
            "0003_cascade_guardian_tables"
            if mendable
            else "0002_import_guardian_permissions"
        )
        if not tables or not _has_run(connection, needed):
            continue
        hint = (
            "Once you no longer need them to roll back, drop django-guardian's "
            f"tables: 'manage.py walls_drop_guardian_tables --database {alias} "
            "--yes'."
        )
        if mendable:
            hint += (
                " To keep them, run 'manage.py migrate walls 0002' and then "
                "'manage.py migrate walls' (with the same --database), which "
                "makes their foreign keys cascade."
            )
        issues.append(
            Warning(
                f"{' and '.join(tables)} in the '{alias}' database can block "
                "deletes: a user, group, permission or content type that a row "
                "there refers to cannot be deleted (IntegrityError).",
                hint=hint,
                id="walls.W003",
            )
        )
    return issues


def _has_run(connection: Any, migration: str) -> bool:
    return ("walls", migration) in MigrationRecorder(connection).applied_migrations()
