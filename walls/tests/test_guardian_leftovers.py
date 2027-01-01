"""Deletes in a project that still has django-guardian's generic tables.

Not wrapped in a transaction: foreign keys are checked at the end of one, and
SQLite can only be migrated outside of one.
"""

from io import StringIO
from types import SimpleNamespace
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core import checks as django_checks
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from walls import checks, guardian_tables
from walls.testapp.models import Note
from walls.tests.base import make_group, make_user, package_defaults
from walls.tests.guardian_schema import guardian_models

BEFORE = [("walls", "0002_import_guardian_permissions")]
AFTER = [("walls", "0003_cascade_guardian_tables")]


def migrate(target):
    MigrationExecutor(connection).migrate(target)


def shape():
    """Everything about the tables that cascading should leave as it was."""
    with connection.cursor() as cursor:
        found = {}
        for table in guardian_tables.TABLES:
            constraints = connection.introspection.get_constraints(cursor, table)
            if connection.vendor == "sqlite":
                # Foreign keys have no name there, only a position.
                for name in [n for n in constraints if n.startswith("fk_")]:
                    key = constraints.pop(name)
                    constraints["fk_" + "_".join(key["columns"])] = key
            found[table] = (
                constraints,
                connection.introspection.get_table_description(cursor, table),
            )
        return found


@package_defaults
class LeftoverTablesTests(TransactionTestCase):
    def setUp(self):
        self.user_rows, self.group_rows = guardian_models()
        migrate(BEFORE)
        with connection.schema_editor() as editor:
            editor.create_model(self.user_rows)
            editor.create_model(self.group_rows)
        # The permissions are the test's own: it deletes them.
        ctype = ContentType.objects.get_for_model(Note)
        self.ctype = ContentType.objects.create(app_label="retired", model="brief")
        self.permissions = [
            Permission.objects.create(
                codename=f"walls-{name}", name=name, content_type=ctype
            )
            for name in ("seal", "unseal")
        ]
        self.user, self.other = make_user("leaver"), make_user("stayer")
        self.group = make_group("leavers")
        self.row(self.user, self.permissions[0], ctype)
        self.row(self.other, self.permissions[1], ctype)
        self.row(self.other, self.permissions[1], self.ctype, "2")
        self.row(self.group, self.permissions[1], ctype)

    def tearDown(self):
        with connection.cursor() as cursor:
            for table in guardian_tables.TABLES:
                cursor.execute(f"DROP TABLE IF EXISTS {table}")
        migrate(MigrationExecutor(connection).loader.graph.leaf_nodes("walls"))

    def row(self, holder, permission, ctype, object_pk="1"):
        model, field = (
            (self.group_rows, "group_id")
            if isinstance(holder, Group)
            else (self.user_rows, "user_id")
        )
        return model.objects.create(
            permission_id=permission.pk,
            content_type_id=ctype.pk,
            object_pk=object_pk,
            **{field: holder.pk},
        )

    def assert_deletes_are_refused(self):
        for doomed in (self.user, self.group, self.permissions[0], self.ctype):
            pk = doomed.pk
            with self.assertRaises(IntegrityError, msg=repr(doomed)):
                doomed.delete()
            doomed.pk = pk

    def test_deletes_take_the_leftover_rows_along(self):
        self.assert_deletes_are_refused()  # the problem, on this database

        migrate(AFTER)

        self.assertEqual(self.user_rows.objects.count(), 3)
        self.assertEqual(self.group_rows.objects.count(), 1)
        self.ctype.delete()
        self.assertEqual(self.user_rows.objects.count(), 2)
        self.user.delete()
        self.assertEqual(
            list(self.user_rows.objects.values_list("user_id", flat=True)),
            [self.other.pk],
        )
        self.group.delete()
        self.assertEqual(self.group_rows.objects.count(), 0)
        self.permissions[1].delete()
        self.assertEqual(self.user_rows.objects.count(), 0)
        self.assertTrue(get_user_model().objects.filter(pk=self.other.pk).exists())

    def test_nothing_else_about_the_tables_changes(self):
        original = shape()
        rows = [list(m.objects.values()) for m in (self.user_rows, self.group_rows)]
        ids = list(self.user_rows.objects.values_list("pk", flat=True))

        for target in (AFTER, BEFORE, AFTER):
            migrate(target)
            self.assertEqual(shape(), original)
            self.assertEqual(
                [list(m.objects.values()) for m in (self.user_rows, self.group_rows)],
                rows,
            )
            # The tables still hand out keys of their own.
            added = self.row(self.group, self.permissions[0], self.ctype)
            self.assertGreater(added.pk, 1)
            added.delete()
        self.assertNotIn(self.row(self.user, self.permissions[1], self.ctype).pk, ids)

    def test_reversing_restores_the_keys_guardian_made(self):
        migrate(AFTER)
        self.assertEqual(guardian_tables.blocking_deletes(connection), [])
        migrate(BEFORE)
        self.assertEqual(
            guardian_tables.blocking_deletes(connection), list(guardian_tables.TABLES)
        )
        self.assert_deletes_are_refused()

    def test_keys_that_already_cascade_are_left_alone(self):
        """A project may have mended its tables by itself."""
        migrate(AFTER)
        with connection.schema_editor() as editor:
            with mock.patch.object(editor, "execute") as execute:
                guardian_tables.set_cascade(editor, True)
        execute.assert_not_called()

    def test_one_table_may_be_missing(self):
        with connection.schema_editor() as editor:
            editor.delete_model(self.group_rows)
        migrate(AFTER)
        self.user.delete()
        self.group.delete()

    def test_the_drop_command_still_works_afterwards(self):
        migrate(AFTER)
        call_command("walls_drop_guardian_tables", yes=True, stdout=StringIO())
        self.assertEqual(guardian_tables.present(connection), [])
        self.user.delete()

    # -------------------------------------------------------------- the check
    def warnings(self):
        return [
            issue
            for issue in django_checks.run_checks(databases=["default"])
            if issue.id == "walls.W003"
        ]

    def test_check_is_silent_when_nothing_can_go_wrong(self):
        # Before the migration: ``migrate`` runs the checks first and is about
        # to mend the tables.
        self.assertEqual(self.warnings(), [])
        migrate(AFTER)
        self.assertEqual(self.warnings(), [])
        # Without --database there is nothing it may look at.
        self.assertEqual(checks.check_guardian_tables(None), [])

    def test_check_warns_about_tables_that_block_deletes(self):
        migrate(AFTER)
        with connection.schema_editor() as editor:
            # As if guardian's tables had come later, say from a backup.
            guardian_tables.set_cascade(editor, False)
        (issue,) = self.warnings()
        self.assertIn("guardian_userobjectpermission", issue.msg)
        self.assertIn("guardian_groupobjectpermission", issue.msg)
        self.assertIn("--database default --yes", issue.hint)
        # With guardian installed its own models take care of their rows.
        with mock.patch.object(apps, "is_installed", return_value=True):
            self.assertEqual(self.warnings(), [])

    def test_other_databases_are_reported_not_altered(self):
        migrate(AFTER)
        stranger = SimpleNamespace(
            vendor="mysql",
            cursor=connection.cursor,
            introspection=connection.introspection,
        )
        self.assertEqual(
            guardian_tables.blocking_deletes(stranger), list(guardian_tables.TABLES)
        )
        editor = mock.Mock(connection=stranger)
        guardian_tables.set_cascade(editor, True)
        editor.execute.assert_not_called()


@package_defaults
class WithoutLeftoverTablesTests(TransactionTestCase):
    def test_migration_and_check_have_nothing_to_do(self):
        migrate(BEFORE)
        migrate(AFTER)
        self.assertEqual(checks.check_guardian_tables(None, databases=["default"]), [])
