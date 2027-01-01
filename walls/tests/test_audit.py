"""The audit trail of access-control changes."""

import threading
import uuid
from contextlib import contextmanager
from unittest import skipUnless

from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import connection, connections, models, transaction
from django.db.models.signals import post_save, pre_save
from django.http import HttpResponse
from django.test import (
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.test.utils import CaptureQueriesContext, isolate_apps

from walls import audit, barriers
from walls.middleware import AuditActorMiddleware
from walls.models import AuditEvent, Wall, WallObject, WallParty
from walls.shortcuts import (
    assign_perm,
    assign_perms,
    remove_perm,
    set_perms,
)
from walls.testapp.models import Artifact, Matter
from walls.tests.base import (
    WallsTestCase,
    make_group,
    make_user,
    package_defaults,
    permission,
)

A = AuditEvent.Action


def actions():
    return list(AuditEvent.objects.order_by("id").values_list("action", flat=True))


class WallAuditTests(WallsTestCase):
    def test_the_life_of_a_wall_is_recorded_with_its_actor(self):
        with audit.actor(self.partner):
            wall = barriers.screen(
                "Lateral hire",
                parties=[self.associate, self.team],
                objects=[self.acme],
                reference="CONF-1",
            )
        self.assertEqual(
            actions(),
            [A.WALL_CREATED, A.PARTY_ADDED, A.PARTY_ADDED, A.OBJECT_PROTECTED],
        )
        created = AuditEvent.objects.get(action=A.WALL_CREATED)
        self.assertEqual(created.actor, self.partner)
        self.assertEqual(created.actor_repr, str(self.partner))
        self.assertEqual(created.wall, wall)
        self.assertEqual(created.detail["reference"], "CONF-1")
        self.assertEqual(wall.created_by, self.partner)
        self.assertEqual(wall.parties.first().added_by, self.partner)

        user_event = AuditEvent.objects.get(action=A.PARTY_ADDED, user=self.associate)
        self.assertEqual(user_event.principal_repr, str(self.associate))
        group_event = AuditEvent.objects.get(action=A.PARTY_ADDED, group=self.team)
        self.assertEqual(group_event.principal_repr, self.team.name)
        protected = AuditEvent.objects.get(action=A.OBJECT_PROTECTED)
        self.assertEqual(protected.object_pk, str(self.acme.pk))
        self.assertEqual(protected.content_type.model_class(), Matter)

        AuditEvent.objects.all().delete()
        wall.remove_parties(self.associate)
        wall.unprotect(self.acme)
        wall.is_active = False
        wall.save()
        wall.permissions.add(permission("change_matter"))
        self.assertEqual(
            actions(),
            [A.PARTY_REMOVED, A.OBJECT_RELEASED, A.WALL_UPDATED, A.WALL_UPDATED],
        )
        self.assertIsNone(AuditEvent.objects.first().actor)
        self.assertEqual(
            AuditEvent.objects.order_by("id").last().detail,
            {"permissions": "add", "codenames": ["change_matter"]},
        )

    def test_deleting_a_wall_leaves_one_readable_event(self):
        wall = barriers.screen("Gone", parties=[self.associate], objects=[self.acme])
        AuditEvent.objects.all().delete()
        wall.delete()
        event = AuditEvent.objects.get()
        self.assertEqual(event.action, A.WALL_DELETED)
        self.assertEqual(event.wall_name, "Gone")
        self.assertIsNone(event.wall)
        self.assertIn("wall_deleted", str(event))

    def test_events_survive_the_deletion_of_what_they_describe(self):
        wall = barriers.screen("Keep", parties=[self.associate], objects=[self.acme])
        name = str(self.associate)
        self.associate.delete()
        added = AuditEvent.objects.get(action=A.PARTY_ADDED)
        self.assertIsNone(added.user)
        self.assertEqual(added.principal_repr, name)
        # The cascaded removal is recorded without a link to the dying user.
        removed = AuditEvent.objects.get(action=A.PARTY_REMOVED)
        self.assertIsNone(removed.user)
        self.assertTrue(removed.principal_repr)
        self.assertIn("user_id", removed.detail)
        self.assertEqual(removed.wall, wall)

    def test_rows_created_through_the_orm_are_recorded_too(self):
        wall = Wall.objects.create(name="ORM")
        party = WallParty.objects.create(wall=wall, group=self.team)
        party.delete()
        self.assertEqual(actions(), [A.WALL_CREATED, A.PARTY_ADDED, A.PARTY_REMOVED])

    def test_bulk_deleting_walls_is_recorded_per_wall(self):
        barriers.screen("One", parties=[self.associate], objects=[self.acme])
        barriers.screen("Two", parties=[self.partner], objects=[self.merger])
        AuditEvent.objects.all().delete()
        Wall.objects.all().delete()
        self.assertEqual(
            sorted(
                AuditEvent.objects.filter(action=A.WALL_DELETED).values_list(
                    "wall_name", flat=True
                )
            ),
            ["One", "Two"],
        )

    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_wall_auditing_can_be_switched_off(self):
        wall = barriers.screen("Quiet", parties=[self.associate], objects=[self.acme])
        wall.remove_parties(self.associate)
        wall.delete()
        self.assertEqual(AuditEvent.objects.count(), 0)

    def test_events_are_append_only(self):
        barriers.screen("Frozen", parties=[self.associate])
        event = AuditEvent.objects.first()
        event.wall_name = "tampered"
        with self.assertRaises(TypeError):
            event.save()


def trail(alias="default"):
    """Each event as ``(action, wall, who or what)``, oldest first."""
    return [
        (event.action, event.wall_name, event.principal_repr or event.object_pk)
        for event in AuditEvent.objects.using(alias).order_by("id")
    ]


class EditedRowTests(WallsTestCase):
    """An existing party or protected object is saved with something else in it."""

    def setUp(self):
        super().setUp()
        self.wall = barriers.screen("One", [self.associate], [self.acme])
        self.other = barriers.screen("Two")
        self.team_lead = make_user("lead")
        self.party = self.wall.parties.get()
        self.row = self.wall.protected_objects.get()
        AuditEvent.objects.all().delete()

    def test_one_user_for_another(self):
        self.party.user = self.outsider
        with audit.actor(self.partner):
            self.party.save()
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "One", str(self.associate)),
                (A.PARTY_ADDED, "One", str(self.outsider)),
            ],
        )
        left, joined = AuditEvent.objects.order_by("id")
        self.assertEqual((left.user, joined.user), (self.associate, self.outsider))
        for event in (left, joined):
            self.assertEqual(event.actor, self.partner)
            self.assertEqual(event.wall, self.wall)
            self.assertEqual(event.detail, {"kind": Wall.Kind.EXCLUDE})

    def test_a_user_for_a_group_and_back(self):
        self.party.user, self.party.group = None, self.team
        self.party.save()
        self.party.user, self.party.group = self.associate, None
        self.party.save()
        self.assertEqual(
            list(
                AuditEvent.objects.order_by("id").values_list("action", "user", "group")
            ),
            [
                (A.PARTY_REMOVED, self.associate.pk, None),
                (A.PARTY_ADDED, None, self.team.pk),
                (A.PARTY_REMOVED, None, self.team.pk),
                (A.PARTY_ADDED, self.associate.pk, None),
            ],
        )

    def test_one_object_for_another(self):
        self.row.object_pk = str(self.merger.pk)
        self.row.save()
        # Another kind of object, with the same key as far as anybody knows.
        self.row.content_type = ContentType.objects.get_for_model(Artifact)
        self.row.save()
        matters, artifacts = (
            ContentType.objects.get_for_model(model).pk for model in (Matter, Artifact)
        )
        acme, merger = str(self.acme.pk), str(self.merger.pk)
        self.assertEqual(
            list(
                AuditEvent.objects.order_by("id").values_list(
                    "action", "wall", "content_type", "object_pk"
                )
            ),
            [
                (A.OBJECT_RELEASED, self.wall.pk, matters, acme),
                (A.OBJECT_PROTECTED, self.wall.pk, matters, merger),
                (A.OBJECT_RELEASED, self.wall.pk, matters, merger),
                (A.OBJECT_PROTECTED, self.wall.pk, artifacts, merger),
            ],
        )

    def test_a_row_moved_to_another_wall(self):
        Wall.objects.filter(pk=self.other.pk).update(kind=Wall.Kind.INCLUDE)
        self.party.wall_id = self.row.wall_id = self.other.pk
        self.party.save()
        self.row.save()
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "One", str(self.associate)),
                (A.PARTY_ADDED, "Two", str(self.associate)),
                (A.OBJECT_RELEASED, "One", str(self.acme.pk)),
                (A.OBJECT_PROTECTED, "Two", str(self.acme.pk)),
            ],
        )
        self.assertEqual(
            [event.detail["kind"] for event in AuditEvent.objects.order_by("id")],
            ["exclude", "include"] * 2,
        )

    def test_edits_that_change_nobody_are_not_recorded(self):
        self.party.note = "Acted for Beta until 2024"
        self.party.save()
        self.row.save()
        # The same values, spelled as a form or a script may spell them.
        self.party.user_id = str(self.associate.pk)
        self.party.save()
        self.row.object_pk = self.acme.pk
        self.row.save()
        self.assertEqual(trail(), [])

    def test_only_what_is_stored_is_recorded(self):
        self.party.user = self.outsider
        self.party.note = "checked"
        self.party.save(update_fields=["note"])
        self.assertEqual(trail(), [])
        self.party.save(update_fields=["user"])
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "One", str(self.associate)),
                (A.PARTY_ADDED, "One", str(self.outsider)),
            ],
        )

    def test_a_row_rebuilt_from_its_key(self):
        WallParty(
            pk=self.party.pk,
            wall=self.wall,
            user=self.outsider,
            added_at=self.party.added_at,
        ).save()
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "One", str(self.associate)),
                (A.PARTY_ADDED, "One", str(self.outsider)),
            ],
        )

    def test_a_fixture_loaded_over_existing_rows(self):
        self.party.user, self.row.object_pk = self.outsider, str(self.merger.pk)
        fixture = serializers.serialize("json", [self.party, self.row])
        for _ in range(2):  # the second time it changes nothing
            for loaded in serializers.deserialize("json", fixture):
                loaded.save()
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "One", str(self.associate)),
                (A.PARTY_ADDED, "One", str(self.outsider)),
                (A.OBJECT_RELEASED, "One", str(self.acme.pk)),
                (A.OBJECT_PROTECTED, "One", str(self.merger.pk)),
            ],
        )

    def test_proxies(self):
        with isolate_apps("walls.testapp"):

            class Screened(WallParty):
                class Meta:
                    app_label = "walls_testapp"
                    proxy = True

        party = Screened.objects.get()
        party.user = self.outsider
        party.save()
        self.assertEqual(
            [action for action, *_ in trail()], [A.PARTY_REMOVED, A.PARTY_ADDED]
        )

    def test_one_group_for_another(self):
        second = make_group("second-team")
        party = self.wall.add_parties(self.team)[0]
        AuditEvent.objects.all().delete()
        party.group = second
        party.save()
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "One", self.team.name),
                (A.PARTY_ADDED, "One", second.name),
            ],
        )

    def test_a_fixture_that_brings_the_wall_after_the_party(self):
        self.party.wall_id = self.other.pk + 1000
        party = serializers.serialize("json", [self.party])
        self.other.pk, self.other.name = self.party.wall_id, "Late"
        wall = serializers.serialize("json", [self.other])
        for fixture in (party, wall):
            for loaded in serializers.deserialize("json", fixture):
                loaded.save()
        who = str(self.associate)
        self.assertEqual(
            trail()[:2], [(A.PARTY_REMOVED, "One", who), (A.PARTY_ADDED, "", who)]
        )
        joined = AuditEvent.objects.get(action=A.PARTY_ADDED)
        self.assertEqual(joined.wall.name, "Late")

    @contextmanager
    def receiver(self, signal, handler, first=False):
        """Connect ``handler`` after the receivers of Walls, or before them."""
        ours = signal.receivers
        if first:
            signal.receivers = []
        signal.connect(handler, sender=WallParty)
        if first:
            signal.receivers += ours
            signal.sender_receivers_cache.clear()
        try:
            yield
        finally:
            signal.disconnect(handler, sender=WallParty)

    def test_receivers_that_save_the_row_again(self):
        """However saves are nested, everybody comes and goes once."""

        def stamp(sender, instance, **kwargs):
            if instance.note != "stamped":
                instance.note = "stamped"
                instance.save()

        def replace(sender, instance, **kwargs):
            if instance.user_id == self.outsider.pk:
                instance.user = self.partner
                instance.save()

        alice, bob, carol = map(str, (self.associate, self.outsider, self.partner))
        left, joined = (A.PARTY_REMOVED, "One"), (A.PARTY_ADDED, "One")
        direct = [(*left, alice), (*joined, bob)]
        for signal, handler, first, expected in (
            (pre_save, stamp, True, direct),
            (pre_save, stamp, False, direct),
            (post_save, stamp, True, direct),
            (post_save, stamp, False, direct),
            (pre_save, replace, False, [(*left, alice), (*joined, carol)]),
            (post_save, replace, True, [(*left, alice), (*joined, carol)]),
            (
                post_save,
                replace,
                False,
                [*direct, (*left, bob), (*joined, carol)],
            ),
        ):
            with self.subTest(signal=signal, handler=handler.__name__, first=first):
                WallParty.objects.update(user=self.associate, note="")
                AuditEvent.objects.all().delete()
                party = WallParty.objects.get()
                party.user = self.outsider
                with self.receiver(signal, handler, first):
                    party.save()
                self.assertEqual(trail(), expected)
                self.assertNotIn("_walls_before", party.__dict__)
                # The next save starts afresh.
                WallParty.objects.update(user=self.team_lead)
                party.user = self.associate
                party.save()
                self.assertEqual(
                    trail()[len(expected) :],
                    [(*left, str(self.team_lead)), (*joined, alice)],
                )

    def test_a_receiver_that_saves_a_copy_of_the_row(self):
        """The same instance, but as a new row on the other wall."""

        def copy(sender, instance, **kwargs):
            if instance.wall_id == self.wall.pk:
                pk, wall = instance.pk, instance.wall
                instance.pk, instance.wall = None, self.other
                instance.save()
                instance.pk, instance.wall = pk, wall

        self.party.user = self.outsider
        with self.receiver(post_save, copy, first=True):
            self.party.save()
        bob = str(self.outsider)
        self.assertEqual(
            trail(),
            [
                (A.PARTY_ADDED, "Two", bob),
                (A.PARTY_REMOVED, "One", str(self.associate)),
                (A.PARTY_ADDED, "One", bob),
            ],
        )

    def test_a_receiver_that_deletes_the_row(self):
        def delete(sender, instance, **kwargs):
            WallParty.objects.filter(pk=instance.pk).delete()

        self.party.user = self.outsider
        with self.receiver(post_save, delete, first=True):
            self.party.save()
        # Nobody is said to be on the wall who is not.
        self.assertNotIn(A.PARTY_ADDED, [action for action, *_ in trail()])
        self.assertIn((A.PARTY_REMOVED, "One", str(self.associate)), trail())

    def test_an_error_before_the_write_can_be_survived(self):
        def refuse(**kwargs):
            raise ValidationError("not this one")

        self.party.user = self.outsider
        with self.receiver(pre_save, refuse), transaction.atomic():
            with self.assertRaises(ValidationError):
                self.party.save()
            self.assertEqual(WallParty.objects.get().user, self.associate)
        self.assertEqual(trail(), [])
        self.assertNotIn("_walls_before", self.party.__dict__)

    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_switched_off_it_costs_nothing(self):
        self.party.user = self.outsider
        self.row.object_pk = str(self.merger.pk)
        with self.assertNumQueries(2):
            self.party.save()
            self.row.save()
        self.assertEqual(trail(), [])


@package_defaults
class SimultaneousEditTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update", "test_db_allows_multiple_connections")
    def test_the_second_edit_replaces_what_the_first_one_stored(self):
        alice, bob, carol = (make_user(name) for name in ("alice", "bob", "carol"))
        wall = barriers.screen("Busy", [alice])
        AuditEvent.objects.all().delete()
        mine, theirs = wall.parties.get(), wall.parties.get()
        started = threading.Event()

        def edit():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET application_name = 'walls-second-edit'")
                started.set()
                theirs.user = carol
                theirs.save()
            finally:
                connection.close()

        second = threading.Thread(target=edit)
        with transaction.atomic():
            mine.user = bob
            mine.save()
            second.start()
            self.assertTrue(started.wait(10))
            self.assertTrue(self.is_blocked("walls-second-edit"))
        second.join(10)
        self.assertEqual(
            trail(),
            [
                (A.PARTY_REMOVED, "Busy", str(alice)),
                (A.PARTY_ADDED, "Busy", str(bob)),
                (A.PARTY_REMOVED, "Busy", str(bob)),
                (A.PARTY_ADDED, "Busy", str(carol)),
            ],
        )

    def is_blocked(self, name):
        if connection.vendor != "postgresql":
            self.skipTest("asks PostgreSQL who is waiting")
        pause = threading.Event()
        for _ in range(200):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s"
                    " AND cardinality(pg_blocking_pids(pid)) > 0",
                    [name],
                )
                if cursor.fetchone()[0]:
                    return True
            pause.wait(0.05)
        return False


@package_defaults
class EditedRowInAutocommitTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.alice, self.bob = make_user("alice"), make_user("bob")
        self.wall = barriers.screen("One", [self.alice])
        self.party = self.wall.parties.get()
        AuditEvent.objects.all().delete()
        self.swapped = [
            (A.PARTY_REMOVED, "One", str(self.alice)),
            (A.PARTY_ADDED, "One", str(self.bob)),
        ]

    def test_the_row_is_locked_before_it_is_read(self):
        """SQLite does not wait for a lock once a transaction has read, if
        somebody else wrote since: "database is locked"."""
        self.party.user = self.bob
        with CaptureQueriesContext(connection) as captured:
            self.party.save()
        begin, first, *_ = [query["sql"] for query in captured]
        self.assertTrue(begin.startswith("BEGIN"), begin)
        if connection.features.has_select_for_update:
            self.assertIn("FOR UPDATE", first)
        else:
            self.assertTrue(first.startswith("UPDATE"), first)
        self.assertEqual(trail(), self.swapped)

    def test_a_fixture_loaded_without_a_transaction(self):
        self.party.user = self.bob
        fixture = serializers.serialize("json", [self.party])
        for loaded in serializers.deserialize("json", fixture):
            loaded.save()
        self.assertEqual(trail(), self.swapped)

    def test_children_of_multi_table_inheritance(self):
        with isolate_apps("walls.testapp"):

            class TimedParty(WallParty):
                hours = models.IntegerField(default=0)

                class Meta:
                    app_label = "walls_testapp"

        with connection.schema_editor() as editor:
            editor.create_model(TimedParty)
        try:
            # A child row for a party that is there, with somebody else in it.
            child = TimedParty(
                wallparty_ptr_id=self.party.pk,
                wall=self.wall,
                user=self.bob,
                added_at=self.party.added_at,
            )
            child.save()
            self.assertEqual(trail(), self.swapped)
            child.hours = 3
            child.save()
            self.assertEqual(trail(), self.swapped)
            child.user = self.alice
            child.save()
            self.assertEqual(
                trail()[2:],
                [
                    (A.PARTY_REMOVED, "One", str(self.bob)),
                    (A.PARTY_ADDED, "One", str(self.alice)),
                ],
            )
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(TimedParty)


class AllOnOther:
    def db_for_read(self, model, **hints):
        return "other"

    db_for_write = db_for_read

    def allow_relation(self, *args, **hints):
        return True


class ReadsFromReplica(AllOnOther):
    """Reads go to "other", which has nothing yet."""

    def db_for_write(self, model, **hints):
        return "default"


@skipUnless("other" in connections, "needs a second database")
@package_defaults
class EditedRowOnASecondDatabaseTests(TestCase):
    databases = {"default", "other"}

    def check(self, alias):
        """Edit rows in the database ``alias`` and find the events there."""
        users = type(make_user()).objects.using(alias)
        alice, bob = (users.create(username=f"far-{name}") for name in ("a", "b"))
        wall = Wall.objects.using(alias).create(name="Far")
        party = WallParty.objects.using(alias).create(wall=wall, user=alice)
        row = WallObject.objects.using(alias).create(
            wall=wall,
            content_type=ContentType.objects.db_manager(alias).get_for_model(Matter),
            object_pk="1",
        )
        AuditEvent.objects.using(alias).all().delete()
        party.user_id, row.object_pk = bob.pk, "2"
        party.save(using=alias)
        row.save(using=alias)
        self.assertEqual(
            trail(alias),
            [
                (A.PARTY_REMOVED, "Far", str(alice)),
                (A.PARTY_ADDED, "Far", str(bob)),
                (A.OBJECT_RELEASED, "Far", "1"),
                (A.OBJECT_PROTECTED, "Far", "2"),
            ],
        )

    @override_settings(DATABASE_ROUTERS=["walls.tests.test_audit.AllOnOther"])
    def test_everything_is_on_another_database(self):
        self.check("other")
        self.assertFalse(AuditEvent.objects.using("default").exists())

    def test_using_alone_says_where(self):
        """The users of the default database have the same keys."""
        self.check("other")
        self.assertFalse(AuditEvent.objects.using("default").exists())
        near = Wall.objects.create(pk=Wall.objects.using("other").get().pk, name="Near")
        Wall.objects.using("other").get().delete()
        self.assertEqual(trail("other")[-1][:2], (A.WALL_DELETED, "Far"))
        # Its namesake by key is left alone.
        self.assertEqual(AuditEvent.objects.using("default").get().wall, near)

    @override_settings(DATABASE_ROUTERS=["walls.tests.test_audit.ReadsFromReplica"])
    def test_a_replica_that_lags_is_not_asked(self):
        self.check("default")


class GrantAuditTests(WallsTestCase):
    def test_grants_are_not_audited_by_default(self):
        assign_perm("view_matter", self.associate, self.acme)
        remove_perm("view_matter", self.associate, self.acme)
        self.assertEqual(AuditEvent.objects.count(), 0)

    @override_settings(WALLS_AUDIT_GRANTS=True)
    def test_every_write_path_is_recorded(self):
        with audit.actor(self.partner):
            assign_perm("view_matter", self.associate, self.acme)
            assign_perms(["change_matter", "delete_matter"], self.team, self.acme)
            assign_perm("view_matter", self.outsider, Matter.objects.all())
            assign_perm("review_matter", [self.associate, self.outsider], self.merger)
        grants = AuditEvent.objects.filter(action=A.GRANT)
        self.assertEqual(grants.count(), 1 + 2 + 2 + 2)
        self.assertEqual(set(grants.values_list("actor", flat=True)), {self.partner.pk})
        team_grants = grants.filter(group=self.team)
        self.assertEqual(
            sorted(team_grants.values_list("permission", flat=True)),
            ["change_matter", "delete_matter"],
        )

        AuditEvent.objects.all().delete()
        remove_perm("view_matter", self.associate, self.acme)
        remove_perm("view_matter", self.associate, self.acme)  # nothing left
        remove_perm("view_matter", self.outsider, Matter.objects.all())
        remove_perm("view_matter", self.outsider, [self.acme])
        remove_perm("review_matter", [self.associate, self.outsider], self.merger)
        set_perms(["delete_matter"], self.team, self.acme)
        revoked = AuditEvent.objects.filter(action=A.REVOKE)
        self.assertEqual(
            sorted(revoked.values_list("permission", "principal_repr")),
            sorted(
                [
                    ("view_matter", str(self.associate)),
                    ("view_matter", str(self.outsider)),
                    ("view_matter", str(self.outsider)),
                    ("view_matter", str(self.outsider)),
                    ("review_matter", str(self.associate)),
                    ("review_matter", str(self.outsider)),
                    ("change_matter", self.team.name),
                ]
            ),
        )
        self.assertEqual(
            AuditEvent.objects.filter(action=A.GRANT).get().permission, "delete_matter"
        )


class ActorTests(WallsTestCase):
    def test_actor_scopes_nest_and_ignore_anonymous_users(self):
        self.assertIsNone(audit.current_actor())
        with audit.actor(self.partner):
            self.assertEqual(audit.current_actor(), self.partner)
            with audit.actor(AnonymousUser()):
                self.assertIsNone(audit.current_actor())
            self.assertEqual(audit.current_actor(), self.partner)
        self.assertIsNone(audit.current_actor())

    def test_middleware_attributes_changes_to_the_request_user(self):
        seen = []

        def view(request):
            seen.append(audit.current_actor())
            barriers.screen("From a request", parties=[self.associate])
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        request.user = self.partner
        self.assertEqual(AuditActorMiddleware(view)(request).status_code, 200)
        self.assertEqual(seen, [self.partner])
        self.assertIsNone(audit.current_actor())
        self.assertEqual(
            AuditEvent.objects.get(action=A.WALL_CREATED).actor, self.partner
        )


class NonIntegerKeysTests(WallsTestCase):
    """A host project's user model may be keyed by a UUID; the ``detail``
    column is JSON, which has no type for one."""

    def party(self, key, *, deleted):
        owner = self.associate

        class Party:
            user_id, group_id = key, None

            @property
            def user(self):
                if deleted:
                    raise ObjectDoesNotExist
                return owner

        return Party()

    def test_a_party_that_left_is_recorded_by_key(self):
        key = uuid.uuid4()
        for deleted in (True, False):
            fields = audit._party_fields(
                self.party(key, deleted=deleted), "exclude", link=False
            )
            self.assertEqual(fields["detail"], {"kind": "exclude", "user_id": str(key)})
            # ...and the event can be stored.
            event = AuditEvent.objects.create(action=A.PARTY_REMOVED, **fields)
            event.refresh_from_db()
            self.assertEqual(event.detail["user_id"], str(key))

    def test_integer_keys_stay_integers(self):
        fields = audit._party_fields(
            self.party(41, deleted=True), "include", link=False
        )
        self.assertEqual(fields["detail"], {"kind": "include", "user_id": 41})
