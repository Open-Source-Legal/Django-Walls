"""Carry django-guardian's generic object permissions over to Walls.

Runs once, when a project that used django-guardian first migrates Walls.
Rows are *copied* from ``guardian_userobjectpermission`` and
``guardian_groupobjectpermission``; the guardian tables are left in place so
the switch can be undone (``walls.0003`` keeps them from blocking deletes).
Remove them afterwards with ``manage.py walls_drop_guardian_tables``.

Direct permission tables (``class XUserObjectPermission(UserObjectPermissionBase)``)
belong to the app that declares them and need no migration at all.

Reversing it, which ``migrate walls zero`` does on the way, carries the grants
back: the guardian tables then hold what the Walls tables hold, without what
was revoked and with what was granted since the switch.

On a database that never had django-guardian this migration does nothing.
"""

import logging

from django.db import migrations

from walls.guardian_tables import (
    not_in,
    require_undisputed,
    stranded,
    successions,
)

logger = logging.getLogger(__name__)


def _copy_missing(cursor, source, target, columns, identity):
    names = ", ".join(columns)
    cursor.execute(
        f"INSERT INTO {target} ({names}) SELECT {names} FROM {source} "
        f"WHERE {not_in(target, source, identity)}"
    )
    return cursor.rowcount


def import_guardian_permissions(apps, schema_editor):
    """Copy django-guardian's generic grants into the tables of Walls."""
    for guardian, walls, columns in successions(apps, schema_editor):
        principal, permission, _, object_pk = columns
        with schema_editor.connection.cursor() as cursor:
            # By the columns of the unique constraint.
            _copy_missing(
                cursor, guardian, walls, columns, (principal, permission, object_pk)
            )


def return_guardian_permissions(apps, schema_editor):
    """Make django-guardian's tables hold the grants Walls holds now."""
    require_undisputed(apps, schema_editor)
    for guardian, walls in stranded(apps, schema_editor):
        logger.warning(
            "There is no %s, so the grants in %s are not carried back to "
            "django-guardian. They are still there until walls.0001 is reversed.",
            guardian,
            walls,
        )
    for guardian, walls, columns in successions(apps, schema_editor):
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                f"DELETE FROM {guardian} WHERE {not_in(walls, guardian, columns)}"
            )
            removed = cursor.rowcount
            added = _copy_missing(cursor, walls, guardian, columns, columns)
        if removed or added:
            # A warning, so that it is seen without any logging configured.
            logger.warning(
                "%s now holds the grants of Walls: %d removed, %d added.",
                guardian,
                removed,
                added,
            )


class Migration(migrations.Migration):

    dependencies = [("walls", "0001_initial")]

    operations = [
        migrations.RunPython(import_guardian_permissions, return_guardian_permissions),
    ]
