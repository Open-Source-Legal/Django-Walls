"""Keep django-guardian's leftover tables from blocking deletes.

``walls.0002`` leaves guardian's two generic tables in place. With guardian
gone from ``INSTALLED_APPS`` nothing deletes their rows along with the user,
group, permission or content type they refer to, and the database refuses the
delete. This migration gives their foreign keys ``ON DELETE CASCADE``, so the
tables stay as guardian itself would have left them. Reversing it makes the
keys what guardian's migrations make them.

PostgreSQL and SQLite only. On other databases this migration logs a warning
about the tables, and the ``walls.W003`` system check repeats it. Where they
do not exist, it does nothing.
"""

from django.db import migrations

from walls.guardian_tables import require_undisputed, set_cascade


def cascade(apps, schema_editor):
    """Let rows of guardian's tables go with what they refer to."""
    set_cascade(schema_editor, True)


def restore(apps, schema_editor):
    """Make the foreign keys of guardian's tables its own again."""
    # The next step back, walls.0002, asks this too. By then this one would
    # have been taken, and deletes would be blocked again.
    require_undisputed(apps, schema_editor)
    set_cascade(schema_editor, False)


class Migration(migrations.Migration):

    dependencies = [("walls", "0002_import_guardian_permissions")]

    operations = [migrations.RunPython(cascade, restore)]
