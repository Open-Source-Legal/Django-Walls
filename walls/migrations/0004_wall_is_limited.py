"""Remember on each wall whether it is limited to certain permissions.

Until now a wall was limited if it listed a permission, and deleting the last
of them made it block everything. Walls that list permissions now are marked as
limited. One that lost them before cannot be told from one that never had any:
it goes on blocking everything. See "Ethical walls" in the README for how to
find candidates.

Reversing it returns to that rule, so a limited wall with no permissions left
blocks everything again. A warning says which walls those are.
"""

import logging

from django.db import migrations, models

logger = logging.getLogger(__name__)


def mark_limited(apps, schema_editor):
    """Mark the walls that list permissions as limited."""
    Wall = apps.get_model("walls", "Wall")
    using = schema_editor.connection.alias
    listed = Wall.permissions.through.objects.using(using).values("wall_id")
    Wall.objects.using(using).filter(pk__in=listed).update(is_limited=True)


def warn_about_widening(apps, schema_editor):
    """Name the walls that will block everything without the mark."""
    Wall = apps.get_model("walls", "Wall")
    widened = list(
        Wall.objects.using(schema_editor.connection.alias)
        .filter(is_limited=True, permissions__isnull=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if widened:
        logger.warning(
            "Walls that were limited to permissions deleted since block every "
            "permission again, including read. Primary keys: %s",
            ", ".join(map(str, widened)),
        )


class Migration(migrations.Migration):

    dependencies = [("walls", "0003_cascade_guardian_tables")]

    operations = [
        migrations.AddField(
            model_name="wall",
            name="is_limited",
            field=models.BooleanField(
                default=False, editable=False, verbose_name="limited"
            ),
        ),
        migrations.RunPython(mark_limited, warn_about_widening),
    ]
