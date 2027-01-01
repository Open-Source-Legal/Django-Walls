"""A limited wall stays limited when its permissions are deleted.

An empty list of permissions has two meanings: nobody ever limited the wall (it
blocks everything), or what it was limited to is gone (it blocks nothing).
"""

import importlib
import threading
from unittest import mock

from django import forms
from django.apps import apps
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.management import call_command
from django.core.management.sql import emit_post_migrate_signal
from django.db import connection, connections, transaction
from django.db.models.signals import pre_delete
from django.test import (
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.urls import reverse

from walls import audit, barriers
from walls.admin import WallAdmin
from walls.models import AuditEvent, Wall, WallObject, WallParty
from walls.shortcuts import (
    assign_perm,
    get_objects_for_user,
    get_perms,
    get_users_with_perms,
)
from walls.signals import walls_changed
from walls.testapp.models import Artifact, Matter, Note
from walls.tests.base import WallsTestCase, make_user, package_defaults, permission
from walls.tests.test_signals import OnlyOurReceivers, received

APP = "walls_testapp"
VIEW, REVIEW, CHANGE, DELETE = (
    f"{verb}_matter" for verb in ("view", "review", "change", "delete")
)

migration = importlib.import_module("walls.migrations.0004_wall_is_limited")


def new_permission(codename, model=Matter):
    return Permission.objects.create(
        codename=codename,
        name=codename,
        content_type=ContentType.objects.get_for_model(model),
    )


def deletions():
    """What the audit trail says about deleted permissions."""
    return [
        (event.wall_name, event.detail["codenames"], event.detail["remaining"])
        for event in AuditEvent.objects.filter(action="wall_updated").order_by("id")
        if event.detail.get("permissions") == "deleted"
    ]


class LimitedWallCase(OnlyOurReceivers, WallsTestCase):
    def setUp(self):
        super().setUp()
        for codename in (VIEW, CHANGE, DELETE, REVIEW):
            assign_perm(codename, self.associate, self.acme)

    def assert_blocked(self, obj, user, expected, asked=(VIEW, CHANGE, DELETE, REVIEW)):
        """``expected`` of ``asked`` are blocked, whichever way one asks.
        Everything must be granted to ``user`` directly."""
        ring = barriers.WallRing(obj)
        model = type(obj)
        existing = set(
            Permission.objects.filter(
                content_type=ContentType.objects.get_for_model(model)
            ).values_list("codename", flat=True)
        )
        flags = barriers.walled_flags(user, model, [obj.pk], list(asked)).get()
        for codename, flag in zip(asked, flags[1:]):
            blocked = codename in expected
            with self.subTest(codename=codename, blocked=blocked):
                self.assertIs(barriers.is_walled(user, obj, codename), blocked)
                self.assertIs(
                    bool(barriers.walls_between(user, obj, codename)), blocked
                )
                self.assertIs(ring.blocks(user, [], codename), blocked)
                self.assertIs(bool(flag), blocked)
                self.assertIs(
                    obj in barriers.exclude_walled(model.objects.all(), user, codename),
                    not blocked,
                )
                if codename not in existing:
                    continue
                label = f"{model._meta.app_label}.{codename}"
                fresh = type(user).objects.get(pk=user.pk)
                self.assertIs(fresh.has_perm(label, obj), not blocked)
                explained = barriers.explain(user, obj, label)
                self.assertIs(explained["walled"], blocked)
                self.assertIs(explained["allowed"], not blocked)
                self.assertIs(obj in get_objects_for_user(user, label), not blocked)
        held = [code for code in asked if code in existing]
        self.assertEqual(
            sorted(get_perms(user, obj)), sorted(set(held) - set(expected))
        )
        # Judged by each grant, in one filter.
        listed = obj in get_objects_for_user(user, held, model, any_perm=True)
        self.assertIs(listed, bool(set(held) - set(expected)))
        self.assertIs(
            user in get_users_with_perms(obj, only_with_perms_in=[asked[0]]),
            asked[0] not in expected,
        )


class DeletedPermissionTests(LimitedWallCase):
    def test_a_screen_keeps_its_meaning(self):
        barriers.screen(
            "Scoped",
            [self.associate],
            [self.acme],
            permissions=[f"{APP}.{REVIEW}", f"{APP}.{DELETE}"],
        )
        self.assert_blocked(self.acme, self.associate, {REVIEW, DELETE})
        permission(REVIEW).delete()
        self.assert_blocked(self.acme, self.associate, {DELETE})
        permission(DELETE).delete()
        self.assert_blocked(self.acme, self.associate, set())
        self.assertFalse(barriers.is_walled(self.associate, self.acme))

    def test_a_legal_hold_never_hides_the_files(self):
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}", f"{APP}.{DELETE}"])
        self.assert_blocked(self.acme, self.associate, {CHANGE, DELETE})
        permission(CHANGE).delete()
        self.assert_blocked(self.acme, self.associate, {DELETE})
        permission(DELETE).delete()
        self.assert_blocked(self.acme, self.associate, set())

    def test_generic_tables_and_cascades(self):
        barriers.register_cascade(Artifact, Matter, via="matter")
        barriers.register_cascade(Note, Artifact, via="artifact")
        self.addCleanup(barriers.unregister_cascade, Artifact)
        self.addCleanup(barriers.unregister_cascade, Note)
        codenames = ("view_note", "change_note")
        for codename in codenames:
            assign_perm(codename, self.associate, self.acme_note)
        barriers.hold("Hold", [self.acme], [f"{APP}.change_note"])
        self.assert_blocked(
            self.acme_note, self.associate, {"change_note"}, asked=codenames
        )
        permission("change_note").delete()
        self.assert_blocked(self.acme_note, self.associate, set(), asked=codenames)

        barriers.unregister_cascade(Note)
        barriers.hold("Direct", [self.acme_note], [f"{APP}.delete_note"])
        permission("delete_note").delete()
        self.assert_blocked(self.acme_note, self.associate, set(), asked=codenames)

    def test_every_way_to_delete_a_permission(self):
        def one_by_one(rows, ctype):
            for row in rows:
                row.delete()

        ways = {
            "direct": one_by_one,
            "bulk": lambda rows, ctype: Permission.objects.filter(
                content_type=ctype
            ).delete(),
            "content type": lambda rows, ctype: ctype.delete(),
            "content types": lambda rows, ctype: ContentType.objects.filter(
                pk=ctype.pk
            ).delete(),
            "command": lambda rows, ctype: call_command(
                "remove_stale_contenttypes",
                interactive=False,
                include_stale_apps=True,
                verbosity=0,
            ),
        }
        for way, delete in ways.items():
            with self.subTest(way):
                Wall.objects.all().delete()
                AuditEvent.objects.all().delete()
                ctype = ContentType.objects.create(app_label="wallsretired", model=way)
                rows = [
                    Permission.objects.create(
                        codename=codename, name=codename, content_type=ctype
                    )
                    for codename in ("seal", "unseal")
                ]
                barriers.screen("Both", [self.associate], [self.acme], rows)
                barriers.hold("Hold", [self.acme], rows[:1])
                mixed = barriers.hold(
                    "Mixed", [self.acme], [rows[1], permission(DELETE)]
                )
                barriers.hold("Other", [self.merger], [permission(DELETE)])
                with received(walls_changed) as calls:
                    delete(rows, ctype)
                self.assert_blocked(self.acme, self.associate, {DELETE})
                self.assertEqual(list(mixed.permissions.all()), [permission(DELETE)])
                if way == "direct":  # two calls
                    expected = [
                        ("Both", ["seal"], 1),
                        ("Hold", ["seal"], 0),
                        ("Both", ["unseal"], 0),
                        ("Mixed", ["unseal"], 1),
                    ]
                else:
                    expected = [
                        ("Both", ["seal", "unseal"], 0),
                        ("Hold", ["seal"], 0),
                        ("Mixed", ["unseal"], 1),
                    ]
                self.assertEqual(deletions(), expected)
                self.assertEqual(
                    [(call["wall"].name, call["action"]) for call in calls],
                    [(name, "wall_updated") for name, _, _ in expected],
                )
                self.assertEqual({call["using"] for call in calls}, {"default"})

    def test_the_wall_stands_as_it_will_when_the_signal_arrives(self):
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        seen = []

        def look(wall, **arguments):
            seen.append(
                [
                    barriers.is_walled(self.associate, self.acme, code)
                    for code in (VIEW, CHANGE)
                ]
            )

        with received(walls_changed, receiver=look):
            permission(CHANGE).delete()
        self.assertEqual(seen, [[False, False]])

    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_announced_without_the_audit_trail(self):
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        with received(walls_changed) as calls:
            permission(CHANGE).delete()
        self.assertEqual([call["wall"].name for call in calls], ["Hold"])
        self.assertFalse(AuditEvent.objects.exists())

    def test_a_proxy_of_permission_is_heard(self):
        with isolate_apps("walls.testapp"):

            class RenamedPermission(Permission):
                class Meta:
                    app_label = "walls_testapp"
                    proxy = True

        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        RenamedPermission.objects.filter(pk=permission(CHANGE).pk).delete()
        self.assertEqual(deletions(), [("Hold", [CHANGE], 0)])

    def test_a_failed_attempt_is_not_reported_by_the_next(self):
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}", f"{APP}.{DELETE}"])
        doomed = Permission.objects.filter(codename__in=[CHANGE, DELETE])

        def refuse(**kwargs):
            raise RuntimeError("not today")

        pre_delete.connect(refuse, sender=Permission)
        try:
            with self.assertRaises(RuntimeError), transaction.atomic():
                doomed.delete()
        finally:
            pre_delete.disconnect(refuse, sender=Permission)
        self.assertEqual(deletions(), [])
        Permission.objects.filter(pk=permission(CHANGE).pk).update(codename="amend")
        doomed.delete()
        self.assertEqual(deletions(), [("Hold", [DELETE], 1)])

    def test_a_wall_changed_after_a_failed_attempt_is_not_reported(self):
        wall = barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        doomed = permission(CHANGE)
        with mock.patch.object(audit, "_write", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError), transaction.atomic():
                doomed.delete()
        doomed = permission(CHANGE)
        doomed._walls_losses = {doomed.pk: (CHANGE, [wall.pk])}  # as if refused
        wall.permissions.set([permission(DELETE)])
        doomed.delete()
        self.assertEqual(deletions(), [])

    def test_the_price_of_deleting_a_permission_no_wall_lists(self):
        def queries(rows):
            with CaptureQueriesContext(connection) as captured:
                Permission.objects.filter(pk__in=[row.pk for row in rows]).delete()
            return len(captured)

        def rows(prefix):
            return [new_permission(f"{prefix}-{number}") for number in range(5)]

        with override_settings(WALLS_AUDIT_WALLS=False):
            unheard = queries(rows("a"))
        # One lookup by its index for each, and nothing afterwards.
        self.assertEqual(queries(rows("b")), unheard + 5)


class ChangedListTests(LimitedWallCase):
    """``is_limited`` follows what is done to the list on purpose."""

    def setUp(self):
        super().setUp()
        self.wall = barriers.screen(
            "Scoped", [self.associate], [self.acme], [permission(REVIEW)]
        )

    def assert_limited(self, limited):
        self.assertIs(self.wall.is_limited, limited)
        self.assertIs(Wall.objects.get(pk=self.wall.pk).is_limited, limited)

    def test_emptying_the_list_on_purpose_blocks_everything(self):
        review = permission(REVIEW)
        listed = self.wall.permissions
        for empty in (
            listed.clear,
            lambda: listed.remove(review),
            lambda: listed.set([]),
            lambda: listed.set([], clear=True),
        ):
            listed.set([review])
            self.assert_limited(True)
            self.assert_blocked(self.acme, self.associate, {REVIEW})
            empty()
            self.assert_limited(False)
            self.assert_blocked(
                self.acme, self.associate, {VIEW, CHANGE, DELETE, REVIEW}
            )
            self.assertTrue(barriers.is_walled(self.associate, self.acme))

    def test_replacing_the_list_keeps_the_wall_limited(self):
        for clear in (False, True):
            self.wall.permissions.set([permission(DELETE)], clear=clear)
            self.assert_limited(True)
            self.assert_blocked(self.acme, self.associate, {DELETE})
            self.wall.permissions.set([permission(REVIEW)], clear=clear)
        self.wall.permissions.add(permission(DELETE))
        self.wall.permissions.remove(permission(REVIEW))
        self.assert_limited(True)
        self.assert_blocked(self.acme, self.associate, {DELETE})

    def test_what_a_wall_with_nothing_left_can_become(self):
        permission(REVIEW).delete()
        blocked = self.wall.permissions
        # None of these takes anything off the list.
        for nothing in (
            lambda: blocked.set([]),
            lambda: blocked.remove(permission(DELETE)),
            lambda: blocked.remove(),
            lambda: self.wall.save(),
        ):
            nothing()
            self.assert_limited(True)
            self.assert_blocked(self.acme, self.associate, set())
        blocked.add(permission(DELETE))
        self.assert_blocked(self.acme, self.associate, {DELETE})
        permission(DELETE).delete()
        self.assert_blocked(self.acme, self.associate, set())
        blocked.clear()
        self.assert_limited(False)
        self.assert_blocked(self.acme, self.associate, {VIEW, CHANGE, DELETE, REVIEW})

    def test_a_wall_that_was_never_limited_stays_that_way(self):
        wall = barriers.screen("Full", [self.associate], [self.merger])
        wall.permissions.remove(permission(DELETE))
        wall.permissions.set([])
        permission(DELETE).delete()
        self.assertFalse(Wall.objects.get(pk=wall.pk).is_limited)
        self.assertTrue(barriers.is_walled(self.associate, self.merger, VIEW))

    def test_saving_an_instance_from_before_the_change(self):
        """It says what the list was; only the list counts."""
        wall = barriers.screen("Edited", [self.associate], [self.merger])
        before = Wall.objects.get(pk=wall.pk)
        wall.permissions.add(permission(DELETE))
        self.assertFalse(before.is_limited)
        before.reference = "CONF-2"
        before.save()
        permission(DELETE).delete()
        self.assertFalse(barriers.is_walled(self.associate, self.merger, VIEW))

        before = Wall.objects.get(pk=wall.pk)
        wall.permissions.clear()
        self.assertTrue(before.is_limited)
        before.save()
        before.save(update_fields=["is_limited"])
        self.assertTrue(barriers.is_walled(self.associate, self.merger, VIEW))

    def test_a_copy_starts_with_an_empty_list(self):
        wall = Wall.objects.get(pk=self.wall.pk)
        wall.pk, wall.name, wall._state.adding = None, "Copy", True
        wall.save()
        wall.protect(self.merger)
        wall.add_parties(self.associate)
        self.assertTrue(barriers.is_walled(self.associate, self.merger, VIEW))
        created = Wall.objects.create(name="New", is_limited=True)
        (bulk,) = Wall.objects.bulk_create([Wall(name="Bulk", is_limited=True)])
        for new in (wall, created, bulk):
            self.assertFalse(Wall.objects.get(name=new.name).is_limited)
            self.assertFalse(new.is_limited)

    def test_a_refused_change_leaves_the_mark_as_it_was(self):
        def refuse(**arguments):
            raise PermissionError("not today")

        with received(walls_changed, receiver=refuse):
            for call in (
                self.wall.permissions.clear,
                lambda: permission(REVIEW).delete(),
            ):
                with self.assertRaises(PermissionError), transaction.atomic():
                    call()
        self.assertTrue(Wall.objects.get(pk=self.wall.pk).is_limited)
        self.assert_blocked(self.acme, self.associate, {REVIEW})

    def test_fixtures(self):
        gone = new_permission("walls-gone")
        empty = barriers.hold("Empty", [self.merger], [gone])
        gone.delete()
        everything = barriers.screen("Everything", [self.associate], [self.merger])
        saved = serializers.serialize("python", Wall.objects.order_by("pk"))
        walls = [self.wall, empty, everything]

        def load(rows):
            for row in serializers.deserialize("python", rows):
                row.save()
            return [Wall.objects.get(pk=wall.pk).is_limited for wall in walls]

        self.assertEqual(load(saved), [True, True, False])  # over what is there
        self.assertEqual(list(self.wall.permissions.all()), [permission(REVIEW)])
        Wall.objects.all().delete()
        self.assertEqual(load(saved), [True, True, False])  # into nothing

        # From before the field: an empty list meant everything.
        for row in saved:
            del row["fields"]["is_limited"]
        self.assertEqual(load(saved), [True, False, False])
        Wall.objects.all().delete()
        self.assertEqual(load(saved), [True, False, False])

    def test_a_fixture_of_a_wall_that_blocks_nothing(self):
        """Restored over the same wall, which lists something again."""
        permission(REVIEW).delete()
        (saved,) = serializers.serialize("python", [Wall.objects.get()])
        self.wall.permissions.add(permission(DELETE))
        for row in serializers.deserialize("python", [saved]):
            row.save()
        self.assertFalse(self.wall.permissions.exists())
        self.assertTrue(Wall.objects.get().is_limited)
        self.assert_blocked(self.acme, self.associate, set())
        Wall.objects.get().permissions.add(permission(DELETE))
        Wall.objects.get().permissions.remove(permission(DELETE))
        self.assertFalse(Wall.objects.get().is_limited)

    def write_past_the_field(self):
        Wall.objects.all().delete()
        wall = barriers.screen("Seeded", [self.associate], [self.acme])
        Wall.permissions.through.objects.bulk_create(
            [
                Wall.permissions.through(
                    wall_id=wall.pk, permission_id=permission(DELETE).pk
                )
            ]
        )
        self.assertFalse(Wall.objects.get().is_limited)
        return wall

    def test_rows_written_past_the_field_limit_the_wall_too(self):
        self.write_past_the_field()
        self.assert_blocked(self.acme, self.associate, {DELETE})
        permission(DELETE).delete()
        self.assert_blocked(self.acme, self.associate, set())
        self.assertEqual(deletions(), [("Seeded", [DELETE], 0)])

    def test_walls_made_by_a_migration_are_marked_afterwards(self):
        wall = self.write_past_the_field()
        full = barriers.screen("Full", [self.associate], [self.merger])
        emit_post_migrate_signal(verbosity=0, interactive=False, db="default")
        self.assertTrue(Wall.objects.get(pk=wall.pk).is_limited)
        self.assertFalse(Wall.objects.get(pk=full.pk).is_limited)

    def test_marking_is_limited_to_the_walls_in_question(self):
        seeded = self.write_past_the_field()
        other = barriers.screen("Other")
        Wall.permissions.through.objects.create(
            wall_id=other.pk, permission_id=permission(CHANGE).pk
        )
        permission(DELETE).delete()
        self.assertTrue(Wall.objects.get(pk=seeded.pk).is_limited)
        self.assertFalse(Wall.objects.get(pk=other.pk).is_limited)

    def test_taking_one_of_several_off_a_list_that_was_not_marked(self):
        wall = self.write_past_the_field()
        Wall.permissions.through.objects.create(
            wall_id=wall.pk, permission_id=permission(CHANGE).pk
        )
        wall.permissions.remove(permission(CHANGE))
        self.assertTrue(Wall.objects.get().is_limited)

    def test_the_codenames_are_only_looked_up_to_report_them(self):
        def queries(change):
            with CaptureQueriesContext(connection) as captured:
                change()
            return len(captured)

        review = permission(REVIEW)
        counts = []
        for audited in (True, False):
            with override_settings(WALLS_AUDIT_WALLS=audited):
                counts.append(queries(lambda: self.wall.permissions.remove(review)))
            self.wall.permissions.add(review)
        # The names and the event.
        self.assertEqual(counts[0] - counts[1], 2)

    def test_a_ring_reads_the_list_and_the_mark_together(self):
        query = Wall.objects.in_force

        def and_then_clear(manager, at=None):
            walls = list(query(at).filter(pk=self.wall.pk))
            self.wall.permissions.clear()
            return walls

        with mock.patch.object(
            barriers.WallRing, "_reaching", staticmethod(and_then_clear)
        ):
            ring = barriers.WallRing(self.acme)
        self.assertTrue(ring.blocks(self.associate, [], VIEW))


class MigrationStepTests(LimitedWallCase):
    """The steps on their own; ``parity/tests/test_switch.py`` runs ``migrate``."""

    def run_step(self, step):
        step(apps, mock.Mock(connection=connection))

    def test_existing_walls(self):
        limited = barriers.screen(
            "Limited", [], [self.acme], [permission(DELETE), permission(CHANGE)]
        )
        full = barriers.screen("Full", [], [self.acme])
        Wall.objects.update(is_limited=False)  # as the column is added
        self.run_step(migration.mark_limited)
        self.assertTrue(Wall.objects.get(pk=limited.pk).is_limited)
        self.assertFalse(Wall.objects.get(pk=full.pk).is_limited)

        with self.assertNoLogs(migration.logger):
            self.run_step(migration.warn_about_widening)
        Permission.objects.filter(codename__in=[DELETE, CHANGE]).delete()
        with self.assertLogs(migration.logger, "WARNING") as logs:
            self.run_step(migration.warn_about_widening)
        self.assertIn(f"Primary keys: {limited.pk}", logs.output[0])


class AdminTests(LimitedWallCase):
    def setUp(self):
        super().setUp()
        self.boss = make_user("boss", is_staff=True, is_superuser=True)
        self.client.force_login(self.boss)
        self.changelist = reverse("admin:walls_wall_changelist")

    def save(self, wall, *listed, **fields):
        response = self.client.post(
            reverse("admin:walls_wall_change", args=[wall.pk]),
            {
                "name": wall.name,
                "kind": wall.kind,
                "is_active": "on",
                "permissions": [row.pk for row in listed],
                "parties-TOTAL_FORMS": 0,
                "parties-INITIAL_FORMS": 0,
                "protected_objects-TOTAL_FORMS": 0,
                "protected_objects-INITIAL_FORMS": 0,
                **fields,
            },
        )
        self.assertEqual(response.status_code, 302)
        return Wall.objects.get(pk=wall.pk).is_limited

    def test_the_form(self):
        wall = barriers.hold("Hold", [self.acme], [permission(REVIEW)])
        self.assertTrue(self.save(wall, permission(REVIEW), permission(DELETE)))
        self.assertTrue(self.save(wall, permission(DELETE)))
        self.assert_blocked(self.acme, self.associate, {DELETE})
        permission(DELETE).delete()
        # An edit of something else, with a list that is empty already.
        self.assertTrue(self.save(wall, reference="CONF-3"))
        self.assert_blocked(self.acme, self.associate, set())
        self.assertTrue(self.save(wall, permission(CHANGE)))
        self.assertFalse(self.save(wall))  # taken out by hand
        self.assert_blocked(self.acme, self.associate, {VIEW, CHANGE, DELETE, REVIEW})

    def test_it_says_what_a_wall_blocks(self):
        gone = new_permission("walls-gone")
        walls = {
            "The listed permissions": barriers.hold(
                "Hold", [self.acme], [permission(DELETE)]
            ),
            "Nothing: the permissions": barriers.hold("Spent", [self.acme], [gone]),
            "Every permission": barriers.screen("Full"),
        }
        gone.delete()
        response = self.client.get(self.changelist)
        for text, wall in walls.items():
            self.assertContains(response, f'<td class="field-blocks">{text}', count=1)
            change = self.client.get(reverse("admin:walls_wall_change", args=[wall.pk]))
            self.assertContains(change, f'<div class="readonly">{text}', count=1)
            (
                self.assertNotContains
                if text.startswith("Nothing")
                else self.assertContains
            )(change, "Leave empty to block every permission")
        self.assertEqual(
            self.client.get(reverse("admin:walls_wall_add")).status_code, 200
        )

    def test_a_declared_field_keeps_its_own_help_text(self):
        gone = new_permission("walls-gone")
        spent = barriers.hold("Spent", [self.acme], [gone])
        gone.delete()

        class Form(forms.ModelForm):
            permissions = forms.ModelMultipleChoiceField(
                Permission.objects.all(), required=False, help_text="Ours"
            )

        class Admin(WallAdmin):
            form = Form
            filter_horizontal = ()

        request = RequestFactory().get("/")
        request.user = self.boss
        screens = Admin(Wall, admin.site)
        texts = [
            str(screens.get_form(request, obj).base_fields["permissions"].help_text)
            for obj in (spent, None)
        ]
        self.assertIn("blocks nothing", texts[0])
        self.assertEqual(texts[1], "Ours")

    def test_the_list_does_not_ask_for_each_wall(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.client.get(self.changelist)
            return len(captured)

        barriers.screen("One")
        few = queries()
        for number in range(5):
            barriers.screen(f"More {number}")
        self.assertEqual(queries(), few)

    def test_the_action_only_touches_walls_that_block_nothing(self):
        gone = new_permission("walls-gone")
        spent = barriers.screen("Spent", [self.associate], [self.acme], [gone])
        hold = barriers.hold("Hold", [self.merger], [permission(DELETE)])
        gone.delete()
        AuditEvent.objects.all().delete()
        self.client.post(
            self.changelist,
            {"action": "block_everything", "_selected_action": [spent.pk, hold.pk]},
        )
        self.assertTrue(barriers.is_walled(self.associate, self.acme, VIEW))
        self.assertFalse(barriers.is_walled(self.associate, self.merger, VIEW))
        event = AuditEvent.objects.get()
        self.assertEqual((event.wall, event.actor), (spent, self.boss))
        self.assertEqual(event.detail, {"permissions": "clear", "codenames": []})
        self.assertEqual(LogEntry.objects.get().object_id, str(spent.pk))

    def test_the_action_leaves_walls_that_block_everything_alone(self):
        full = barriers.screen("Full", [self.associate], [self.acme])
        AuditEvent.objects.all().delete()
        data = {"action": "block_everything", "_selected_action": [full.pk]}
        response = self.client.post(self.changelist, data, follow=True)
        self.assertContains(response, "now block every permission: 0")
        self.assertFalse(AuditEvent.objects.exists())

    def test_the_action_needs_the_permission_to_change_walls(self):
        gone = new_permission("walls-gone")
        barriers.screen("Spent", [self.associate], [self.acme], [gone])
        gone.delete()
        clerk = make_user("clerk", is_staff=True)
        codenames = ("view_wall", "change_wall")
        rows = [
            Permission.objects.get(codename=code, content_type__app_label="walls")
            for code in codenames
        ]
        clerk.user_permissions.add(rows[0])
        self.client.force_login(clerk)
        data = {
            "action": "block_everything",
            "_selected_action": [Wall.objects.get().pk],
        }
        self.client.post(self.changelist, data)
        self.assertTrue(Wall.objects.get().is_limited)
        clerk.user_permissions.add(rows[1])
        self.client.post(self.changelist, data)
        self.assertFalse(Wall.objects.get().is_limited)


@package_defaults
class AutocommitTests(OnlyOurReceivers, TransactionTestCase):
    """No transaction around the call."""

    def setUp(self):
        super().setUp()
        self.matter = Matter.objects.create(name="Acme")
        self.rows = [new_permission(f"walls-{name}") for name in ("seal", "unseal")]
        self.addCleanup(
            lambda: Permission.objects.filter(
                pk__in=[row.pk for row in self.rows if row.pk]
            ).delete()
        )
        self.wall = barriers.hold("Hold", [self.matter], self.rows)

    def test_what_cannot_be_reported_does_not_happen(self):
        def refuse(**arguments):
            raise PermissionError("not today")

        def fail(events, *args):
            raise ConnectionError("the audit trail is full")

        everything = Permission.objects.filter(pk__in=[row.pk for row in self.rows])
        for delete in (lambda: self.rows[0].delete(), lambda: everything.delete()):
            with received(walls_changed, receiver=refuse):
                with self.assertRaises(PermissionError):
                    delete()
            with mock.patch.object(audit, "_write", fail):
                with self.assertRaises(ConnectionError):
                    delete()
            self.assertEqual(everything.count(), 2)
            self.assertEqual(self.wall.permissions.count(), 2)
        self.assertEqual(deletions(), [])

    def while_open(self, first, second):
        """``second``, on another connection, starts before ``first`` commits."""
        done, failures = threading.Event(), []

        def other():
            try:
                with transaction.atomic():
                    second(Wall.objects.get(pk=self.wall.pk).permissions)
            except Exception as error:  # pragma: no cover
                failures.append(error)
            finally:
                done.set()
                connections.close_all()

        thread = threading.Thread(target=other)
        with transaction.atomic():
            first()
            thread.start()
            self.assertFalse(done.wait(0.5), "did not wait for its turn")
        thread.join(10)
        self.assertEqual(failures, [])
        self.assertFalse(self.wall.permissions.exists())
        return Wall.objects.get(pk=self.wall.pk).is_limited

    @skipUnlessDBFeature("has_select_for_update", "test_db_allows_multiple_connections")
    def test_two_who_each_take_off_one_empty_the_list_together(self):
        """Neither sees the other's delete unless they take turns."""
        limited = self.while_open(
            lambda: self.wall.permissions.remove(self.rows[0]),
            lambda listed: listed.remove(self.rows[1]),
        )
        self.assertFalse(limited)

    @skipUnlessDBFeature("has_select_for_update", "test_db_allows_multiple_connections")
    def test_adding_what_is_being_taken_off_does_not_lift_the_wall(self):
        """Django finds it listed, and adds nothing."""
        limited = self.while_open(
            self.wall.permissions.clear, lambda listed: listed.add(self.rows[0])
        )
        self.assertFalse(limited)

    @skipUnlessDBFeature("has_select_for_update", "test_db_allows_multiple_connections")
    def test_a_wall_edited_while_its_permission_is_deleted(self):
        """The audit event refers to the wall the other one has locked."""
        self.wall.permissions.remove(self.rows[1])
        self.while_open(
            lambda: Permission.objects.get(pk=self.rows[0].pk).delete(),
            lambda listed: listed.remove(self.rows[0]),
        )
        self.assertEqual(deletions(), [("Hold", ["walls-seal"], 0)])


@package_defaults
class SecondDatabaseTests(OnlyOurReceivers, TestCase):
    databases = {"default"} | ({"other"} if "other" in connections else set())

    def setUp(self):
        super().setUp()
        if "other" not in connections:
            self.skipTest("needs a second database")

    # The audit trail of walls is on the default database here.
    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_the_mark_and_the_signal_stay_where_the_wall_is(self):
        matters = ContentType.objects.db_manager("other").get_for_model(Matter)
        row = Permission.objects.using("other").create(
            codename="walls-seal", name="Seal", content_type=matters
        )
        wall = Wall.objects.using("other").create(name="Far")
        namesake = Wall.objects.create(pk=wall.pk, name="Near")

        def marks():
            return [
                Wall.objects.using(alias).get(pk=wall.pk).is_limited
                for alias in ("other", "default")
            ]

        # Written past the field there, and marked after ``migrate`` there.
        through = Wall.permissions.through
        through.objects.using("other").create(wall_id=wall.pk, permission_id=row.pk)
        emit_post_migrate_signal(verbosity=0, interactive=False, db="default")
        self.assertEqual(marks(), [False, False])
        emit_post_migrate_signal(verbosity=0, interactive=False, db="other")
        self.assertEqual(marks(), [True, False])
        wall.permissions.clear()
        wall.permissions.add(row)
        self.assertEqual(marks(), [True, False])
        with received(walls_changed) as calls:
            row.delete()
        self.assertEqual(
            [(call["using"], call["wall"]._state.db) for call in calls],
            [("other", "other")],
        )
        self.assertEqual(marks(), [True, False])
        wall.permissions.clear()
        self.assertEqual(marks(), [False, False])
        self.assertFalse(namesake.permissions.exists())
        self.assertFalse(WallParty.objects.exists() or WallObject.objects.exists())
