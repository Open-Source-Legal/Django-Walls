"""Deletes in a project that still has django-guardian's generic tables.

Not wrapped in a transaction: foreign keys are checked at the end of one, and
SQLite can only be migrated outside of one.
"""

import importlib
from io import StringIO
from unittest import mock, skipIf, skipUnless

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core import checks as django_checks
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase, override_settings

from walls import checks, guardian_tables
from walls.models import GroupObjectPermission, UserObjectPermission
from walls.testapp.models import Note
from walls.tests.base import make_group, make_user, package_defaults
from walls.tests.guardian_schema import guardian_models

import_guardian_permissions = importlib.import_module(
    "walls.migrations.0002_import_guardian_permissions"
)
cascade_guardian_tables = importlib.import_module(
    "walls.migrations.0003_cascade_guardian_tables"
)


def run(step):
    """Run one direction of a data migration, as ``migrate`` would.

    Not through ``migrate`` itself: taking Walls back a step would take a host
    project's own migrations along. ``parity/tests/test_switch.py`` does that.
    """
    with connection.schema_editor() as editor:
        step(apps, editor)


def import_grants():
    run(import_guardian_permissions.import_guardian_permissions)


def return_grants():
    run(import_guardian_permissions.return_guardian_permissions)


def cascade():
    run(cascade_guardian_tables.cascade)


def restore():
    run(cascade_guardian_tables.restore)


def definition():
    """The tables, their keys, indexes and triggers in the database's words."""
    if connection.vendor == "sqlite":
        query = "SELECT sql FROM sqlite_master WHERE tbl_name = %s AND sql IS NOT NULL"
    else:
        query = (
            "SELECT conname || ' ' || pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = %s::regclass"
        )
    found = []
    with connection.cursor() as cursor:
        for table in guardian_tables.TABLES:
            cursor.execute(query, [table])
            found += [row[0] for row in cursor.fetchall()]
            found += connection.introspection.get_table_description(cursor, table)
            if connection.vendor == "postgresql":
                cursor.execute(
                    "SELECT indexdef FROM pg_indexes WHERE tablename = %s", [table]
                )
                found += [row[0] for row in cursor.fetchall()]
    return sorted(map(str, found))


@skipIf(apps.is_installed("guardian"), "guardian keeps its own tables here")
@package_defaults
class LeftoverTablesTests(TransactionTestCase):
    def setUp(self):
        self.user_rows, self.group_rows = guardian_models()
        self.addCleanup(self.drop_tables)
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
        import_grants()

    def drop_tables(self):
        with connection.cursor() as cursor:
            for table in guardian_tables.TABLES:
                cursor.execute(f"DROP TABLE IF EXISTS {table}")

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

        cascade()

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
        original = definition()
        rows = [list(m.objects.values()) for m in (self.user_rows, self.group_rows)]
        for step in (cascade, restore, cascade, restore):
            step()
            now = definition()
            if step is cascade:
                self.assertNotEqual(now, original)
                now = sorted(line.replace(" ON DELETE CASCADE", "") for line in now)
            self.assertEqual(now, original)
            self.assertEqual(
                [list(m.objects.values()) for m in (self.user_rows, self.group_rows)],
                rows,
            )
            # The tables still hand out keys of their own.
            added = self.row(self.group, self.permissions[0], self.ctype)
            self.assertGreater(added.pk, 1)
            added.delete()

    def test_reversing_restores_the_keys_guardian_made(self):
        cascade()
        self.assertEqual(guardian_tables.blocking_deletes(connection), [])
        restore()
        self.assertEqual(
            guardian_tables.blocking_deletes(connection), list(guardian_tables.TABLES)
        )
        self.assert_deletes_are_refused()

    def test_keys_that_already_cascade_are_left_alone(self):
        """A project may have mended its tables by itself."""
        cascade()
        with connection.schema_editor() as editor:
            with mock.patch.object(editor, "execute") as execute:
                guardian_tables.set_cascade(editor, True)
        execute.assert_not_called()

    def test_one_table_may_be_missing(self):
        with connection.schema_editor() as editor:
            editor.delete_model(self.group_rows)
        cascade()
        self.user.delete()
        self.group.delete()

    def test_the_drop_command_still_works_afterwards(self):
        cascade()
        call_command("walls_drop_guardian_tables", yes=True, stdout=StringIO())
        self.assertEqual(guardian_tables.present(connection), [])
        self.user.delete()

    @skipUnless(connection.vendor == "sqlite", "SQLite rebuilds the table")
    def test_any_spelling_of_a_key_is_understood(self):
        """Django writes one of these; other tools have been known to differ."""
        table = guardian_tables.TABLES[0]
        users = get_user_model()._meta.db_table
        plain = f'REFERENCES "{users}" ("id") DEFERRABLE INITIALLY DEFERRED'
        with connection.cursor() as cursor:
            cursor.execute("SELECT sql FROM sqlite_master WHERE name = %s", [table])
            create = cursor.fetchone()[0]
        self.assertIn(plain, create)
        for spelling in (
            f"REFERENCES `{users}` (`id`)",
            f"REFERENCES [{users}] ([id])",
            f"REFERENCES '{users}' ('id')",
            f'references "{users}"("id")',
            f"REFERENCES {users}",
            f'REFERENCES"{users}"("id")ON DELETE RESTRICT',
            f'CONSTRAINT references_fk REFERENCES "{users}" ("id")',
            f'REFERENCES "{users}" ("id") ON UPDATE CASCADE ON DELETE NO ACTION',
            f'REFERENCES "{users}" ("id") ON DELETE SET NULL ON UPDATE SET NULL',
            f'REFERENCES "{users}" ("id") MATCH SIMPLE ON DELETE RESTRICT',
        ):
            with self.subTest(spelling), connection.cursor() as cursor:
                cursor.execute(f"DROP TABLE {table}")
                cursor.execute(create.replace(plain, spelling))
                cursor.execute(
                    f"CREATE TRIGGER watch AFTER DELETE ON {table} "
                    f"BEGIN SELECT 1; END"
                )
                cascade()
                self.assertEqual(guardian_tables.blocking_deletes(connection), [])
                self.assertIn(
                    f"CREATE TRIGGER watch AFTER DELETE ON {table}",
                    "".join(definition()),
                )
                restore()
                self.assertEqual(
                    guardian_tables.blocking_deletes(connection),
                    list(guardian_tables.TABLES),
                )

    @skipUnless(connection.vendor == "sqlite", "SQLite rebuilds the table")
    def test_a_key_that_is_not_understood_is_left_alone_and_reported(self):
        table = guardian_tables.TABLES[0]
        users = get_user_model()._meta.db_table
        with connection.cursor() as cursor:
            cursor.execute("SELECT sql FROM sqlite_master WHERE name = %s", [table])
            create = cursor.fetchone()[0]
            cursor.execute(f"DROP TABLE {table}")
            cursor.execute(
                create.replace(
                    f'REFERENCES "{users}" ("id")',
                    f'REFERENCES "{users}" /* who */ ("id")',
                )
            )
        with self.assertLogs("walls.guardian_tables", "WARNING") as logs:
            cascade()
        self.assertIn(table, logs.output[0])
        self.assertEqual(guardian_tables.blocking_deletes(connection), [table])

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL has schemas")
    def test_tables_in_a_schema_of_their_own(self):
        """One found through the search path, with a decoy outside of it."""
        with connection.cursor() as cursor:
            cursor.execute('CREATE SCHEMA "Firm A"')
            self.addCleanup(self.drop_schema)
            for table in guardian_tables.TABLES:
                cursor.execute(f'ALTER TABLE {table} SET SCHEMA "Firm A"')
                cursor.execute(f"CREATE TABLE {table} (id integer)")
            cursor.execute('SET search_path TO "Firm A", public')
            cascade()
            self.assertEqual(guardian_tables.blocking_deletes(connection), [])
            self.user.delete()
            restore()
            self.assertEqual(
                guardian_tables.blocking_deletes(connection),
                list(guardian_tables.TABLES),
            )
            # A target that the search path does not reach.
            cursor.execute('SET search_path TO "Firm A"')
            cascade()
            self.assertEqual(guardian_tables.blocking_deletes(connection), [])

    def drop_schema(self):
        with connection.cursor() as cursor:
            cursor.execute("RESET search_path")
            cursor.execute('DROP SCHEMA "Firm A" CASCADE')

    # -------------------------------------------------------------- the check
    def warnings(self, *, applied):
        """W003, with Walls' migrations run up to number ``applied``."""
        with mock.patch.object(
            checks, "_has_run", lambda connection, name: int(name[:4]) <= applied
        ):
            return [
                issue
                for issue in django_checks.run_checks(
                    tags=[django_checks.Tags.database], databases=["default"]
                )
                if issue.id == "walls.W003"
            ]

    def test_check_is_silent_when_nothing_can_go_wrong(self):
        # ``migrate`` runs the checks first and is about to mend the tables.
        self.assertEqual(self.warnings(applied=2), [])
        cascade()
        self.assertEqual(self.warnings(applied=3), [])
        # Without --database there is nothing it may look at.
        self.assertEqual(checks.check_guardian_tables(None), [])
        restore()
        self.assertNotIn(
            "walls.W003", [i.id for i in django_checks.run_checks(app_configs=[])]
        )

    def test_check_warns_about_tables_that_block_deletes(self):
        # As if guardian's tables had come later than walls.0003.
        (issue,) = self.warnings(applied=3)
        self.assertIn("guardian_userobjectpermission", issue.msg)
        self.assertIn("guardian_groupobjectpermission", issue.msg)
        self.assertIn("--database default --yes", issue.hint)
        # Nothing that unapplies migrations: a project's own may depend on them.
        self.assertNotIn("migrate", issue.hint)
        # With guardian installed its own models take care of their rows.
        with mock.patch.object(apps, "is_installed", return_value=True):
            self.assertEqual(self.warnings(applied=3), [])

    def test_other_databases_are_reported_not_altered(self):
        original = definition()
        with mock.patch.object(guardian_tables, "SUPPORTED_VENDORS", ()):
            # The project hears of it from ``migrate``...
            with self.assertLogs("walls.guardian_tables", "WARNING") as logs:
                cascade()
            self.assertIn("--database default --yes", logs.output[0])
            self.assertEqual(definition(), original)
            # ...and from the check, once the rows are safe with Walls.
            self.assertEqual(self.warnings(applied=1), [])
            (issue,) = self.warnings(applied=2)
            self.assertIn("--database default --yes", issue.hint)
            # With guardian installed there is nothing wrong, nor to drop.
            with mock.patch.object(apps, "is_installed", return_value=True):
                with self.assertNoLogs("walls.guardian_tables", "WARNING"):
                    cascade()
            with self.assertNoLogs("walls.guardian_tables", "WARNING"):
                restore()

    def test_the_check_goes_by_the_migrations_that_ran(self):
        recorder = MigrationRecorder(connection)
        recorder.ensure_schema()
        self.addCleanup(recorder.record_unapplied, "walls", "9999_test")
        self.assertFalse(checks._has_run(connection, "9999_test"))
        recorder.record_applied("walls", "9999_test")
        self.assertTrue(checks._has_run(connection, "9999_test"))

    # ------------------------------------------------------------ rolling back
    def grants(self, *models):
        return sorted(
            str(row)
            for model in models
            for row in model.objects.values_list(
                (
                    "user_id"
                    if model in (self.user_rows, UserObjectPermission)
                    else "group_id"
                ),
                "permission_id",
                "content_type_id",
                "object_pk",
            )
        )

    def switch_then_change_grants(self):
        """After the import: revoke one grant and make two."""
        cascade()
        self.assertEqual(
            self.grants(UserObjectPermission, GroupObjectPermission),
            self.grants(self.user_rows, self.group_rows),
        )
        self.untouched = self.user_rows.objects.get(
            user_id=self.other.pk, object_pk="1"
        ).pk
        seal, _ = self.permissions
        UserObjectPermission.objects.filter(user=self.user).delete()
        made = {"permission": seal, "content_type": self.ctype, "object_pk": "9"}
        UserObjectPermission.objects.bulk_create(
            [UserObjectPermission(user=self.other, **made)]
        )
        GroupObjectPermission.objects.bulk_create(
            [GroupObjectPermission(group=self.group, **made)]
        )

    def test_reversing_the_import_carries_current_grants_back(self):
        self.switch_then_change_grants()
        current = self.grants(UserObjectPermission, GroupObjectPermission)
        self.assertNotEqual(self.grants(self.user_rows, self.group_rows), current)

        with self.assertLogs("walls", "WARNING") as logs:
            return_grants()

        self.assertIn("guardian_userobjectpermission", logs.output[0])
        self.assertIn("1 removed, 1 added", logs.output[0])
        self.assertIn("0 removed, 1 added", logs.output[1])
        self.assertEqual(self.grants(self.user_rows, self.group_rows), current)
        self.assertFalse(self.user_rows.objects.filter(user_id=self.user.pk).exists())
        # Grants nobody changed keep their row.
        self.assertTrue(self.user_rows.objects.filter(pk=self.untouched).exists())
        # Going forward again finds nothing left to import.
        import_grants()
        self.assertEqual(
            self.grants(UserObjectPermission, GroupObjectPermission), current
        )

    def test_importing_goes_by_what_the_tables_hold_to_be_one_grant(self):
        """The content type is no part of their unique constraint."""
        rows = UserObjectPermission.objects.filter(user=self.other, object_pk="2")
        rows.update(content_type=ContentType.objects.get_for_model(Note))
        before = self.grants(UserObjectPermission)
        import_grants()
        self.assertEqual(self.grants(UserObjectPermission), before)

    def assert_stops(self, step, message):
        tables = (
            self.user_rows,
            self.group_rows,
            UserObjectPermission,
            GroupObjectPermission,
        )
        before = [self.grants(model) for model in tables], definition()
        with mock.patch.object(apps, "is_installed", return_value=True):
            with self.assertRaisesMessage(CommandError, message):
                step()
        self.assertEqual(
            ([self.grants(model) for model in tables], definition()), before
        )

    def test_any_disagreement_stops_a_rollback_while_guardian_is_installed(self):
        """Before the first step is taken: that one would block deletes again."""
        cascade()
        seal, unseal = self.permissions
        walls_row = UserObjectPermission.objects.get(user=self.other, object_pk="2")
        new = {"permission_id": seal.pk, "object_pk": "9"}
        disagreements = {
            "only guardian, a user": lambda: self.row(self.user, seal, self.ctype, "9"),
            "only guardian, a group": lambda: self.row(
                self.group, seal, self.ctype, "9"
            ),
            "only Walls, a user": lambda: UserObjectPermission.objects.bulk_create(
                [UserObjectPermission(user=self.user, content_type=self.ctype, **new)]
            )[0],
            "only Walls, a group": lambda: GroupObjectPermission.objects.bulk_create(
                [
                    GroupObjectPermission(
                        group=self.group, content_type=self.ctype, **new
                    )
                ]
            )[0],
        }
        for name, disagree in disagreements.items():
            with self.subTest(name):
                row = disagree()
                for step in (restore, return_grants):
                    self.assert_stops(step, "hold different grants")
                row.delete()
        with self.subTest("another content type"):
            note = ContentType.objects.get_for_model(Note)
            rows = UserObjectPermission.objects.filter(pk=walls_row.pk)
            rows.update(content_type=note)
            self.assert_stops(restore, "hold different grants")
            # Where it does not stop, the row is replaced, not doubled.
            restore()
            return_grants()
            self.assertEqual(
                self.grants(self.user_rows), self.grants(UserObjectPermission)
            )

    def test_reversing_goes_on_when_guardian_is_installed_and_agrees(self):
        before = self.grants(self.user_rows, self.group_rows)
        with mock.patch.object(apps, "is_installed", return_value=True):
            with self.assertNoLogs("walls", "WARNING"):
                restore()
                return_grants()
        self.assertEqual(self.grants(self.user_rows, self.group_rows), before)

    def test_grants_without_a_table_to_go_back_to_are_not_lost_in_silence(self):
        with connection.schema_editor() as editor:
            editor.delete_model(self.user_rows)
            editor.delete_model(self.group_rows)
        grants = self.grants(UserObjectPermission, GroupObjectPermission)
        for model in (UserObjectPermission, GroupObjectPermission):
            with self.assertLogs("walls", "WARNING") as logs:
                return_grants()
            self.assertIn(model._meta.db_table, logs.output[0])
            self.assertEqual(
                self.grants(UserObjectPermission, GroupObjectPermission), grants
            )
            # The same for a database where only the other kind is left.
            with mock.patch.object(apps, "is_installed", return_value=True):
                with self.assertRaisesMessage(CommandError, model._meta.db_table):
                    restore()
            model.objects.all().delete()
            grants = self.grants(UserObjectPermission, GroupObjectPermission)
        with self.assertNoLogs("walls", "WARNING"):
            return_grants()

    def test_reversing_stops_when_guardian_has_no_table_yet(self):
        GroupObjectPermission.objects.all().delete()
        with connection.schema_editor() as editor:
            editor.delete_model(self.user_rows)
            editor.delete_model(self.group_rows)
        with mock.patch.object(apps, "is_installed", return_value=True):
            with self.assertRaisesMessage(CommandError, "Run 'migrate guardian' first"):
                restore()
            with override_settings(DATABASE_ROUTERS=[NoGrantsHere()]):
                restore()  # no business of this database
            UserObjectPermission.objects.all().delete()
            restore()  # nothing to lose
            return_grants()

    def test_a_database_without_these_models_is_left_alone(self):
        self.switch_then_change_grants()
        before = self.grants(self.user_rows, self.group_rows)
        with override_settings(DATABASE_ROUTERS=[NoGrantsHere()]):
            return_grants()
            with mock.patch.object(apps, "is_installed", return_value=True):
                restore()
        self.assertEqual(self.grants(self.user_rows, self.group_rows), before)


class NoGrantsHere:
    def allow_migrate(self, db, app_label, model_name=None, **hints):
        return None if model_name is None else "objectpermission" not in model_name


@skipIf(apps.is_installed("guardian"), "guardian keeps its own tables here")
@package_defaults
class WithoutLeftoverTablesTests(TransactionTestCase):
    def test_migration_and_check_have_nothing_to_do(self):
        with self.assertNoLogs("walls.guardian_tables", "WARNING"):
            import_grants()
            cascade()
            restore()
            return_grants()
        self.assertEqual(checks.check_guardian_tables(None, databases=["default"]), [])
