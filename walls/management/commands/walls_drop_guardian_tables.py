from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections

from walls import guardian_tables


class Command(BaseCommand):
    help = (
        "Drops the tables django-guardian left behind after their rows were "
        "imported by the Walls migrations, along with guardian's migration "
        "history, content types and permissions. Rolling back to "
        "django-guardian takes an extra step afterwards: see the README."
    )

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Really drop the tables. Without it the command only reports.",
        )

    def handle(self, **options):
        from django.apps import apps
        from django.contrib.contenttypes.models import ContentType
        from django.db.migrations.recorder import MigrationRecorder

        if apps.is_installed("guardian"):
            raise CommandError(
                "'guardian' is still in INSTALLED_APPS. Remove it first."
            )
        connection = connections[options["database"]]
        present = guardian_tables.present(connection)
        with connection.cursor() as cursor:
            for table in present:
                cursor.execute(
                    f"SELECT COUNT(*) FROM {connection.ops.quote_name(table)}"
                )
                self.stdout.write(f"{table}: {cursor.fetchone()[0]} rows")
            if not present:
                self.stdout.write("No django-guardian tables found.")
            if not options["yes"]:
                self.stdout.write("Nothing was changed. Re-run with --yes to drop.")
                if present:
                    self.stdout.write(
                        "Without these tables, rolling back to django-guardian "
                        'takes an extra step: see "Rolling back" in the README.'
                    )
                return
            for table in present:
                cursor.execute(f"DROP TABLE {connection.ops.quote_name(table)}")
        MigrationRecorder(connection).migration_qs.filter(app="guardian").delete()
        # Deleting the content types also deletes guardian's own permissions.
        ContentType.objects.using(options["database"]).filter(
            app_label="guardian"
        ).delete()
        self.stdout.write(self.style.SUCCESS("django-guardian leftovers removed."))
