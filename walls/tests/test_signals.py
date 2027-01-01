"""``grants_changed`` and ``walls_changed``: once per call, like the audit trail."""

import gc
import weakref
from contextlib import contextmanager, nullcontext, suppress
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.urls import reverse

from walls import audit, barriers
from walls.forms import UserObjectPermissionsForm
from walls.models import (
    AuditEvent,
    GroupObjectPermission,
    UserObjectPermission,
    Wall,
    WallObject,
    WallParty,
)
from walls.shortcuts import (
    assign_perm,
    assign_perms,
    get_objects_for_user,
    get_perms,
    remove_perm,
    remove_perms,
    set_perms,
)
from walls.signals import grants_changed, walls_changed
from walls.testapp.models import (
    Artifact,
    Matter,
    MatterGroupGrant,
    MatterUserGrant,
    Note,
    Tag,
)
from walls.tests.base import WallsTestCase, make_user, package_defaults, permission

A = AuditEvent.Action


@contextmanager
def received(signal, sender=None, receiver=None):
    """Collect what ``signal`` sends, or hand it to ``receiver``."""
    calls = []

    def collect(sender, signal, **arguments):
        calls.append({"sender": sender, **arguments})
        if receiver is not None:
            receiver(sender=sender, **arguments)

    signal.connect(collect, sender=sender)
    try:
        yield calls
    finally:
        signal.disconnect(collect, sender=sender)


class OnlyOurReceivers:
    """A host project may listen to the signals as well; not while we count."""

    def setUp(self):
        super().setUp()
        for signal in (grants_changed, walls_changed):
            patcher = mock.patch.object(signal, "receivers", [])
            patcher.start()
            self.addCleanup(patcher.stop)


def edit(row, **values):
    for name, value in values.items():
        setattr(row, name, value)
    row.save()


def as_audit_rows(call):
    """What the audit trail would hold for one ``grants_changed``."""
    return sorted(
        (call["action"], str(who), call["content_type"].pk, str(pk), codename)
        for who in call["principals"]
        for pk in call["object_pks"]
        for codename in call["codenames"]
    )


def audit_rows():
    return sorted(
        AuditEvent.objects.values_list(
            "action", "principal_repr", "content_type_id", "object_pk", "permission"
        )
    )


class GrantSignalTests(OnlyOurReceivers, WallsTestCase):
    def every_call(self, model, objects):
        """``(label, action, call)`` for every public way to change a grant on
        ``model``, in an order in which each of them has something to do."""
        name = model._meta.model_name
        view, change, delete = (
            f"{verb}_{name}" for verb in ("view", "change", "delete")
        )
        first, second = objects
        everything = model.objects.filter(pk__in=[obj.pk for obj in objects])
        people = [self.associate, self.outsider]
        users = get_user_model().objects.filter(pk__in=[u.pk for u in people])
        for who in (self.associate, self.team):
            yield "one", "grant", lambda: assign_perm(view, who, first)
            yield "several", "grant", lambda: assign_perms(
                [change, permission(delete)], who, first
            )
            yield "one", "revoke", lambda: remove_perm(view, who, first)
            yield "several", "revoke", lambda: remove_perms(
                [change, delete], who, first
            )
            yield "queryset", "grant", lambda: assign_perm(view, who, everything)
            yield "queryset", "revoke", lambda: remove_perm(view, who, everything)
            yield "list", "grant", lambda: assign_perm(view, who, list(objects))
            yield "list", "revoke", lambda: remove_perm(view, who, list(objects))
        for holders in (people, users):
            yield "many", "grant", lambda: assign_perm(view, holders, second)
            yield "many", "revoke", lambda: remove_perm(view, holders, second)
        manager = assign_perm(view, self.partner, second)._meta.model.objects
        yield "by hand", "revoke", lambda: manager.remove_perm(
            view, self.partner, second
        )
        yield "by hand", "grant", lambda: manager.assign_perm(
            view, self.partner, second
        )

    def check_every_call(self, audited):
        targets = (
            (Matter, [self.acme, self.merger]),  # direct tables, integer key
            (Note, [self.acme_note, self.merger_note]),  # generic tables, UUID key
            (Tag, [self.tag, Tag.objects.create(slug="draft")]),  # text key
        )
        for model, objects in targets:
            for label, action, call in self.every_call(model, objects):
                with self.subTest(model=model.__name__, call=label, action=action):
                    AuditEvent.objects.all().delete()
                    with received(grants_changed) as calls:
                        call()
                    (sent,) = calls
                    self.assertEqual(sent["action"], action)
                    self.assertEqual(sent["using"], "default")
                    self.assertEqual(sent["content_type"].model_class(), model)
                    self.assertLessEqual(
                        set(sent["object_pks"]), {obj.pk for obj in objects}
                    )
                    self.assertTrue(as_audit_rows(sent))
                    self.assertEqual(
                        audit_rows(), as_audit_rows(sent) if audited else []
                    )

    @override_settings(WALLS_AUDIT_GRANTS=True)
    def test_every_call_is_announced_once_and_as_it_is_audited(self):
        self.check_every_call(audited=True)

    def test_the_audit_trail_need_not_be_on(self):
        self.check_every_call(audited=False)

    def test_the_sender_is_the_model_that_stores_the_grants(self):
        cases = (
            (self.associate, self.acme, "view_matter", MatterUserGrant),
            (self.team, self.acme, "view_matter", MatterGroupGrant),
            (self.associate, self.acme_note, "view_note", UserObjectPermission),
            (self.team, self.acme_note, "view_note", GroupObjectPermission),
        )
        for who, obj, codename, model in cases:
            with received(grants_changed, sender=model) as calls:
                for other_who, other_obj, other_codename, _ in cases:
                    assign_perm(other_codename, other_who, other_obj)
            (sent,) = calls
            self.assertIs(sent["sender"], model)
            self.assertEqual(sent["principals"], (who,))
            self.assertEqual(sent["object_pks"], (obj.pk,))
            self.assertEqual(sent["codenames"], (codename,))

    def test_set_perms_announces_what_goes_and_what_comes(self):
        assign_perms(["view_matter", "change_matter"], self.team, self.acme)
        with received(grants_changed) as calls:
            set_perms(["view_matter", "delete_matter"], self.team, self.acme)
        self.assertEqual(
            [(call["action"], call["codenames"]) for call in calls],
            [
                ("revoke", ("change_matter",)),
                ("grant", ("view_matter", "delete_matter")),
            ],
        )
        with received(grants_changed) as calls:
            set_perms([], self.team, self.acme)
            set_perms([], self.team, self.acme)  # nothing left
        (sent,) = calls
        self.assertEqual(sorted(sent["codenames"]), ["delete_matter", "view_matter"])

    def test_calls_that_have_nothing_to_do_are_silent(self):
        assign_perm("view_matter", self.associate, Matter.objects.all())
        with received(grants_changed) as calls:
            remove_perm("change_matter", self.associate, self.acme)
            assign_perm("view_matter", self.associate, Matter.objects.all())
            assign_perm("view_matter", self.associate, Matter.objects.none())
            remove_perm("view_matter", self.associate, Matter.objects.none())
            remove_perm("view_matter", get_user_model().objects.none(), self.acme)
            assign_perms([], self.associate, self.acme)
        self.assertEqual(calls, [])

    def test_the_change_is_in_the_database_when_the_signal_arrives(self):
        seen = []

        def look(action, **arguments):
            seen.append((action, sorted(get_perms(self.team, self.acme))))

        with received(grants_changed, receiver=look):
            assign_perm("view_matter", self.team, self.acme)
            set_perms(["change_matter"], self.team, self.acme)
            remove_perm("change_matter", self.team, Matter.objects.all())
            assign_perm("view_matter", [self.team], self.acme)
            remove_perm("view_matter", [self.team], self.acme)
        self.assertEqual(
            seen,
            [
                ("grant", ["view_matter"]),
                ("revoke", []),
                ("grant", ["change_matter"]),
                ("revoke", []),
                ("grant", ["view_matter"]),
                ("revoke", []),
            ],
        )

    def test_a_queryset_that_depends_on_the_grants_is_read_before_they_go(self):
        assign_perm("view_matter", self.associate, Matter.objects.all())
        reachable = get_objects_for_user(self.associate, "walls_testapp.view_matter")
        with received(grants_changed) as calls:
            remove_perm("view_matter", self.associate, reachable)
        self.assertEqual(
            sorted(calls[0]["object_pks"]), sorted([self.acme.pk, self.merger.pk])
        )

    def test_listening_costs_a_grant_nothing(self):
        assign_perm("view_matter", self.associate, self.acme)  # warms the lookups
        assign_perm("view_note", self.associate, self.acme_note)
        with received(grants_changed) as calls:
            with self.assertNumQueries(1):
                assign_perm("view_matter", self.associate, self.merger)
            with self.assertNumQueries(1):
                assign_perm("view_note", self.associate, self.merger_note)
        self.assertEqual(len(calls), 2)

    def test_finding_out_what_went_is_paid_for_by_listening(self):
        def queries(call):
            with CaptureQueriesContext(connection) as captured:
                call()
            return len(captured)

        just_the_team = type(self.team).objects.filter(pk=self.team.pk)
        for call, unheard, heard in (
            (lambda: set_perms([], self.team, self.acme), 1, 2),
            (
                lambda: remove_perm("view_matter", self.team, Matter.objects.all()),
                1,
                2,
            ),
            # Once to tell users from groups, once more where they are deleted.
            (
                lambda: remove_perm("view_matter", just_the_team.all(), self.acme),
                2,
                3,
            ),
        ):
            assign_perm("view_matter", self.team, self.acme)
            self.assertEqual(queries(call), unheard)
            assign_perm("view_matter", self.team, self.acme)
            with received(grants_changed):
                self.assertEqual(queries(call), heard)

    def test_the_slower_path_announces_once_as_well(self):
        """With a ``post_save`` receiver rows are saved one at a time."""
        saved = []

        def on_save(sender, instance, **kwargs):
            saved.append(instance.permission.codename)
            if len(saved) == 4:
                raise RuntimeError("the second call, half way")

        post_save.connect(on_save, sender=MatterUserGrant)
        try:
            with received(grants_changed) as calls:
                rows = assign_perms(
                    ["view_matter", "change_matter"], self.associate, self.acme
                )
                with self.assertRaises(RuntimeError):
                    assign_perms(
                        ["view_matter", "change_matter"], self.associate, self.merger
                    )
        finally:
            post_save.disconnect(on_save, sender=MatterUserGrant)
        self.assertEqual(len(rows), 2)
        (sent,) = calls
        self.assertEqual(sent["codenames"], ("view_matter", "change_matter"))
        # A call that fails leaves nothing behind, and announces nothing.
        self.assertEqual(
            list(MatterUserGrant.objects.values_list("content_object", flat=True)),
            [self.acme.pk] * 2,
        )

    def test_a_receiver_that_raises_undoes_the_change(self):
        assign_perm("view_matter", self.team, self.acme)

        def refuse(**arguments):
            raise PermissionError("not today")

        with received(grants_changed, receiver=refuse):
            for call in (
                lambda: assign_perm("change_matter", self.team, self.acme),
                lambda: remove_perm("view_matter", self.team, self.acme),
                lambda: remove_perm("view_matter", self.team, Matter.objects.all()),
                lambda: set_perms(["delete_matter"], self.team, self.acme),
            ):
                with self.assertRaises(PermissionError), transaction.atomic():
                    call()
        self.assertEqual(get_perms(self.team, self.acme), ["view_matter"])

    def test_a_receiver_can_wait_for_the_commit(self):
        committed = []

        def wait(object_pks, using, **arguments):
            transaction.on_commit(lambda: committed.extend(object_pks), using=using)

        with received(grants_changed, receiver=wait):
            with self.captureOnCommitCallbacks() as callbacks:
                assign_perm("view_matter", self.associate, self.acme)
            self.assertEqual(committed, [])
            callbacks[0]()
        self.assertEqual(committed, [self.acme.pk])

    def test_permissions_may_come_from_a_generator(self):
        assign_perm("view_matter", self.team, self.acme)
        MatterGroupGrant.objects.remove_perms(
            (codename for codename in ["view_matter"]), self.team, self.acme
        )
        self.assertEqual(get_perms(self.team, self.acme), [])

    def test_forms_announce_what_they_store(self):
        assign_perm("view_matter", self.associate, self.acme)
        form = UserObjectPermissionsForm(
            self.associate, self.acme, {"permissions": ["change_matter"]}
        )
        self.assertTrue(form.is_valid(), form.errors)
        with received(grants_changed) as calls:
            form.save_obj_perms()
        self.assertEqual(
            [(call["action"], call["codenames"]) for call in calls],
            [("revoke", ("view_matter",)), ("grant", ("change_matter",))],
        )

    def test_a_refusal_of_a_custom_save_can_be_survived_while_watched(self):
        def refuse(**kwargs):
            raise ValidationError("not this one")

        pre_save.connect(refuse, sender=MatterUserGrant)
        try:
            with received(grants_changed) as calls, transaction.atomic():
                for call in (assign_perm, lambda p, *args: assign_perms([p], *args)):
                    with self.assertRaises(ValidationError):
                        call("view_matter", self.associate, self.acme)
                assign_perm("view_matter", self.team, self.acme)  # carries on
        finally:
            pre_save.disconnect(refuse, sender=MatterUserGrant)
        self.assertEqual(len(calls), 1)

    def test_people_may_be_given_by_their_keys(self):
        keys = get_user_model().objects.filter(pk=self.associate.pk).values("pk")
        for listen in (False, True):
            assign_perm("view_matter", self.associate, self.acme)
            with received(grants_changed) if listen else nullcontext([]) as calls:
                MatterUserGrant.objects.remove_perm_from_many(
                    "view_matter", keys, self.acme
                )
            self.assertFalse(MatterUserGrant.objects.exists())
            self.assertEqual(
                [call["principals"] for call in calls],
                [(self.associate,)] if listen else [],
            )

    def test_people_may_come_from_a_generator(self):
        people = [self.associate, self.outsider]
        assign_perm("view_matter", people, self.acme)
        with received(grants_changed) as calls:
            MatterUserGrant.objects.remove_perm_from_many(
                "view_matter", (user for user in people), self.acme
            )
        self.assertFalse(MatterUserGrant.objects.exists())
        self.assertEqual(calls[0]["principals"], tuple(people))

    def test_people_who_joined_a_queryset_since_are_announced_too(self):
        members = self.team.user_set.all()
        self.assertEqual(list(members), [self.partner])  # now it is cached
        self.outsider.groups.add(self.team)
        assign_perm("view_matter", [self.partner, self.outsider], self.acme)
        with received(grants_changed) as calls:
            remove_perm("view_matter", members, self.acme)
        self.assertFalse(MatterUserGrant.objects.exists())
        self.assertEqual(set(calls[0]["principals"]), {self.partner, self.outsider})

    def test_what_is_deleted_is_what_was_announced(self):
        """Somebody else grants something between our reading and deleting."""
        delete = MatterUserGrant.objects._delete.__func__

        def squeeze_in(manager, queryset):
            late = Matter.objects.create(name="late")
            for codename, matter in (
                ("change_matter", self.acme),
                ("view_matter", late),
            ):
                MatterUserGrant.objects.bulk_create(
                    [
                        MatterUserGrant(
                            user=self.associate,
                            content_object=matter,
                            permission=permission(codename),
                        )
                    ]
                )
            return delete(manager, queryset)

        for call in (
            lambda: set_perms([], self.associate, self.acme),
            lambda: remove_perm("view_matter", self.associate, Matter.objects.all()),
        ):
            MatterUserGrant.objects.all().delete()
            assign_perm("view_matter", self.associate, self.acme)
            with received(grants_changed) as calls:
                with mock.patch.object(
                    type(MatterUserGrant.objects), "_delete", squeeze_in
                ):
                    call()
            (sent,) = calls
            self.assertIn(self.acme.pk, sent["object_pks"])
            self.assertEqual(sent["codenames"], ("view_matter",))
            # The latecomers stand: nobody was told they went.
            self.assertEqual(MatterUserGrant.objects.count(), 2)

    def test_grants_through_a_proxy_are_sent_by_the_model_that_stores_them(self):
        with isolate_apps("walls.testapp"):

            class Proxy(MatterUserGrant):
                class Meta:
                    app_label = "walls_testapp"
                    proxy = True

        with received(grants_changed, sender=MatterUserGrant) as calls:
            Proxy.objects.assign_perm("view_matter", self.associate, self.acme)
        self.assertEqual(len(calls), 1)


class WallSignalTests(OnlyOurReceivers, WallsTestCase):
    def actions(self, calls):
        for call in calls:
            self.assertIs(call["sender"], Wall)
            self.assertEqual(call["using"], "default")
        return [call["action"] for call in calls]

    def live_a_life(self):
        """Every way to change a wall. Returns the actions it should announce."""
        wall = barriers.screen(
            "Lateral hire",
            parties=[self.associate, self.team],
            objects=[self.acme, self.merger],
            permissions=["walls_testapp.view_matter"],
        )
        wall.add_parties(self.outsider, self.associate)
        wall.add_parties(self.associate)  # already there
        wall.protect(Artifact.objects.all())
        wall.protect(self.acme)  # already there
        wall.remove_parties(self.associate, self.team)
        wall.remove_parties(self.associate)  # already gone
        wall.unprotect(self.acme, self.merger)
        wall.unprotect(self.acme)  # already gone
        wall.is_active = False
        wall.save()
        wall.permissions.clear()
        WallParty.objects.create(wall=wall, user=self.partner).delete()
        WallObject.objects.filter(wall=wall, object_pk=self.acme_artifact.pk).delete()
        wall.delete()
        return [
            A.WALL_CREATED,
            A.WALL_UPDATED,
            A.PARTY_ADDED,
            A.OBJECT_PROTECTED,
            A.PARTY_ADDED,
            A.OBJECT_PROTECTED,
            A.PARTY_REMOVED,
            A.OBJECT_RELEASED,
            A.WALL_UPDATED,
            A.WALL_UPDATED,
            A.PARTY_ADDED,
            A.PARTY_REMOVED,
            A.OBJECT_RELEASED,
            A.WALL_DELETED,
        ]

    def test_every_change_is_announced_once(self):
        with received(walls_changed) as calls:
            expected = self.live_a_life()
        self.assertEqual(self.actions(calls), expected)
        self.assertEqual({call["wall"].name for call in calls}, {"Lateral hire"})
        # In the order of the audit trail, which has an entry per row.
        recorded = list(
            AuditEvent.objects.order_by("id").values_list("action", flat=True)
        )
        self.assertEqual(
            [a for i, a in enumerate(recorded) if i == 0 or recorded[i - 1] != a],
            [a for i, a in enumerate(expected) if i == 0 or expected[i - 1] != a],
        )

    def test_the_audit_trail_need_not_be_on(self):
        with override_settings(WALLS_AUDIT_WALLS=False):
            with received(walls_changed) as calls:
                expected = self.live_a_life()
        self.assertEqual(self.actions(calls), expected)
        self.assertFalse(AuditEvent.objects.exists())

    def test_a_deleted_wall_can_still_be_identified(self):
        walls = [barriers.screen(name, parties=[self.associate]) for name in "ab"]
        keys = {wall.pk for wall in walls}
        seen = []
        with received(
            # Django takes the key off the instance once the delete is over.
            walls_changed,
            receiver=lambda wall, **arguments: seen.append(wall.pk),
        ) as calls:
            Wall.objects.all().delete()
        self.assertEqual(self.actions(calls), [A.WALL_DELETED] * 2)
        self.assertEqual(set(seen), keys)

    def test_the_wall_stands_when_the_signal_arrives(self):
        seen = []

        def look(action, **arguments):
            seen.append((action, barriers.is_walled(self.associate, self.acme)))

        with received(walls_changed, receiver=look):
            wall = barriers.screen("Seen", [self.associate], [self.acme])
            wall.remove_parties(self.associate)
            wall.add_parties(self.associate)
            wall.delete()
        self.assertEqual(
            seen,
            [
                (A.WALL_CREATED, False),
                (A.PARTY_ADDED, False),
                (A.OBJECT_PROTECTED, True),
                (A.PARTY_REMOVED, False),
                (A.PARTY_ADDED, True),
                (A.WALL_DELETED, False),
            ],
        )

    def test_a_receiver_that_raises_takes_the_wall_down(self):
        def refuse(action, **arguments):
            if action == A.OBJECT_PROTECTED:
                raise PermissionError("not today")

        with received(walls_changed, receiver=refuse):
            with self.assertRaises(PermissionError):
                barriers.screen("Refused", [self.associate], [self.acme])
        self.assertFalse(Wall.objects.exists())

    def test_moving_an_entry_changes_both_walls(self):
        one = barriers.screen("One", [self.associate], [self.acme])
        two = barriers.screen("Two")
        for row in (one.parties.get(), one.protected_objects.get()):
            row.wall = two
            with received(walls_changed) as calls:
                row.save()
            self.assertEqual(self.actions(calls), [A.WALL_UPDATED] * 2)
            self.assertEqual([call["wall"] for call in calls], [one, two])
            with received(walls_changed) as calls:
                row.save()
            self.assertEqual([call["wall"] for call in calls], [two])

    def test_a_row_rebuilt_from_its_key_changes_both_walls_too(self):
        """As a fixture that is loaded over existing rows does."""
        one = barriers.screen("One", [self.associate])
        two = barriers.screen("Two")
        party = one.parties.get()
        again = WallParty(
            pk=party.pk, wall=two, user=self.associate, added_at=party.added_at
        )
        with received(walls_changed) as calls:
            again.save()
        self.assertEqual([call["wall"] for call in calls], [one, two])

    def test_errors_before_the_write_can_be_survived(self):
        def refuse(**kwargs):
            raise ValidationError("not this one")

        wall = barriers.screen("Standing")
        unsaved = Wall(name="unsaved")
        pre_save.connect(refuse, sender=Wall)
        try:
            with received(walls_changed), transaction.atomic():
                with self.assertRaises(ValidationError):
                    wall.save()
                with self.assertRaises(ValueError):
                    WallParty(wall=unsaved, user=self.associate).save()
                self.assertTrue(Wall.objects.exists())  # carries on
        finally:
            pre_save.disconnect(refuse, sender=Wall)

    def test_a_refused_change_cannot_be_kept_by_catching_the_error(self):
        def refuse(**arguments):
            raise PermissionError("not today")

        wall = barriers.screen("Standing", reference="before")
        wall.reference = "after"
        with received(walls_changed, receiver=refuse):
            with transaction.atomic():
                with suppress(PermissionError):
                    wall.save()
        wall.refresh_from_db()
        self.assertEqual(wall.reference, "before")

    def test_what_goes_on_another_wall_meanwhile_is_heard(self):
        """A project's own receiver takes somebody off a second wall."""
        one = barriers.screen("One", [self.associate])
        two = barriers.screen("Two", [self.outsider])

        def follow(instance, **kwargs):
            if instance.wall_id == one.pk:
                two.parties.all().delete()

        post_delete.connect(follow, sender=WallParty)
        try:
            with received(walls_changed) as calls:
                one.remove_parties(self.associate)
        finally:
            post_delete.disconnect(follow, sender=WallParty)
        self.assertEqual([call["wall"] for call in calls], [two, one])

    def test_receivers_do_not_pass_to_a_class_at_the_same_address(self):
        with isolate_apps("walls.testapp"):

            class Passing(Wall):
                class Meta:
                    app_label = "walls_testapp"
                    proxy = True

        kept = weakref.ref(Passing)
        del Passing
        gc.collect()
        self.assertIsNotNone(kept())

    def test_a_child_table_is_heard_through_its_parent_when_deleted(self):
        with isolate_apps("walls.testapp"):

            class DetailedWall(Wall):
                class Meta:
                    app_label = "walls_testapp"

        self.assertTrue(post_save.has_listeners(DetailedWall))
        # Django sends post_delete for the Wall row as well.
        ours = [
            entry
            for entry in post_delete.receivers
            if entry[0] == ("walls.wall_deleted", id(DetailedWall))
        ]
        self.assertEqual(ours, [])

    def test_an_edit_nobody_listens_to_is_one_statement(self):
        wall = barriers.screen("Quiet", [self.associate], [self.acme])
        for model in (WallParty, WallObject):
            row = model.objects.get(wall=wall)
            with override_settings(WALLS_AUDIT_WALLS=False):
                with self.assertNumQueries(1):
                    row.save()
            # The audit trail wants to know what was replaced, if anything.
            locks = connection.features.has_select_for_update
            with self.assertNumQueries(3 if locks else 4):
                row.save()

    def test_proxies_are_heard(self):
        with isolate_apps("walls.testapp"):

            class WallInAnotherMenu(Wall):
                class Meta:
                    app_label = "walls_testapp"
                    proxy = True

        with received(walls_changed) as calls:
            wall = WallInAnotherMenu.objects.create(name="Proxy")
            wall.is_active = False
            wall.save()
            wall.delete()
        expected = [A.WALL_CREATED, A.WALL_UPDATED, A.WALL_DELETED]
        self.assertEqual(self.actions(calls), expected)
        self.assertEqual(
            list(AuditEvent.objects.order_by("id").values_list("action", flat=True)),
            expected,
        )

    def test_edits_in_the_admin_are_announced(self):
        """An inline can put another person in an existing row."""
        wall = barriers.screen("Edited", [self.associate], [self.acme])
        party = wall.parties.get()
        boss = make_user("boss", is_staff=True, is_superuser=True)
        self.client.force_login(boss)
        form = {
            "name": wall.name,
            "kind": wall.kind,
            "is_active": "on",
            "parties-TOTAL_FORMS": 1,
            "parties-INITIAL_FORMS": 1,
            "parties-0-id": party.pk,
            "parties-0-wall": wall.pk,
            "parties-0-user": self.outsider.pk,
            "protected_objects-TOTAL_FORMS": 0,
            "protected_objects-INITIAL_FORMS": 0,
        }
        now_walled = []

        def look(**arguments):
            now_walled[:] = [
                barriers.is_walled(user, self.acme)
                for user in (self.associate, self.outsider)
            ]

        with received(walls_changed, receiver=look) as calls:
            response = self.client.post(
                reverse("admin:walls_wall_change", args=[wall.pk]), form
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(calls)
        self.assertEqual(now_walled, [False, True])


@package_defaults
class AutocommitTests(OnlyOurReceivers, TransactionTestCase):
    """No transaction around the call, as in a view without ATOMIC_REQUESTS."""

    def setUp(self):
        super().setUp()
        self.user, self.matter = make_user(), Matter.objects.create(name="Acme")

    def test_signals_are_sent(self):
        with received(grants_changed) as calls:
            assign_perm("view_matter", self.user, self.matter)
            set_perms(["change_matter"], self.user, self.matter)
            remove_perm("change_matter", self.user, self.matter)
        self.assertEqual(
            [call["action"] for call in calls], ["grant", "revoke", "grant", "revoke"]
        )

    def changes(self):
        """Calls that change something, and each time the same."""
        wall = Wall.objects.get(name="Standing")
        everything = Matter.objects.all()
        return (
            lambda: assign_perm("change_matter", self.user, self.matter),
            lambda: assign_perms(["change_matter"], self.user, self.matter),
            lambda: assign_perm("change_matter", self.user, everything),
            lambda: assign_perm("change_matter", [self.user], self.matter),
            lambda: remove_perm("view_matter", self.user, self.matter),
            lambda: remove_perm("view_matter", self.user, everything),
            lambda: remove_perm("view_matter", [self.user], self.matter),
            lambda: set_perms(["delete_matter"], self.user, self.matter),
            lambda: Wall.objects.create(name="New"),
            lambda: wall.add_parties(make_user()),
            lambda: wall.remove_parties(self.user),
            lambda: wall.protect(Matter.objects.create(name="Beta")),
            lambda: wall.unprotect(self.matter),
            lambda: WallParty.objects.create(wall=wall, user=make_user()),
            lambda: edit(wall.parties.get(), user=make_user()),
            lambda: edit(wall.protected_objects.get(), object_pk="0"),
            lambda: wall.permissions.add(permission("view_matter")),
            lambda: Wall.objects.filter(pk=wall.pk).delete(),
        )

    def state(self):
        return [
            sorted(model.objects.values_list(*fields))
            for model, fields in (
                (MatterUserGrant, ("user", "permission", "content_object")),
                (Wall, ("name", "permissions")),
                (WallParty, ("wall", "user")),
                (WallObject, ("wall", "object_pk")),
            )
        ]

    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_nobody_listening_costs_nothing(self):
        """Not even the statements that begin and end a transaction."""
        wall = Wall.objects.create(name="Quiet")
        party = WallParty.objects.create(wall=wall, user=self.user)
        WallObject.objects.create(
            wall=wall,
            content_type=ContentType.objects.get_for_model(Matter),
            object_pk=self.matter.pk,
        )
        for call, queries in (
            (lambda: Wall.objects.create(name="New"), 1),
            (wall.save, 1),
            (party.save, 1),
            (lambda: wall.add_parties(self.user), 1),  # already there
            (lambda: wall.protect(self.matter), 1),  # already there
        ):
            with self.assertNumQueries(queries):
                call()

    def assert_all_undone(self, error):
        assign_perm("view_matter", self.user, self.matter)
        barriers.screen("Standing", [self.user], [self.matter])
        before = [[str(row) for row in rows] for rows in self.state()]
        for number, call in enumerate(self.changes()):
            with self.subTest(number=number), self.assertRaises(error):
                call()
            after = [[str(row) for row in rows] for rows in self.state()]
            self.assertEqual(after, before, number)

    def test_a_receiver_that_raises_undoes_every_kind_of_change(self):
        def refuse(**arguments):
            raise PermissionError("not today")

        assign_perm("view_matter", self.user, self.matter)
        # Let the fixture through, then refuse.
        ready = []

        def after_setup(**arguments):
            if ready:
                refuse()

        with received(grants_changed, receiver=after_setup):
            with received(walls_changed, receiver=after_setup):
                changes = self.changes

                def armed():
                    calls = changes()
                    ready.append(True)
                    return calls

                self.changes = armed
                self.assert_all_undone(PermissionError)

    @override_settings(WALLS_AUDIT_GRANTS=True)
    def test_what_cannot_be_audited_does_not_happen(self):
        ready = []
        write = audit._write

        def fail(events, **kwargs):
            if ready and events:
                raise ConnectionError("the audit trail is full")
            write(events, **kwargs)

        changes = self.changes

        def armed():
            calls = changes()
            ready.append(True)
            return calls

        self.changes = armed
        with mock.patch.object(audit, "_write", fail):
            self.assert_all_undone(ConnectionError)


@skipUnless("other" in connections, "needs a second database")
@package_defaults
class SecondDatabaseTests(OnlyOurReceivers, TestCase):
    """``using`` says where, also when nobody spelled it out."""

    databases = {"default", "other"}

    def setUp(self):
        super().setUp()
        self.user = self.elsewhere(make_user("far"))
        self.matter = Matter.objects.using("other").create(name="Far away")

    def elsewhere(self, user):
        user.delete()
        user.pk = None
        user._state.adding = True
        user.save(using="other")
        return user

    def test_grants(self):
        managers = (
            MatterUserGrant.objects.db_manager("other"),
            self.user.matterusergrant_set,  # follows the user
        )
        for manager in managers:
            with received(grants_changed) as calls:
                manager.assign_perm("view_matter", self.user, self.matter)
                manager.remove_perm("view_matter", self.user, self.matter)
                manager.assign_perms(["view_matter"], self.user, self.matter)
                manager.set_perms([], self.user, self.matter)
            self.assertEqual([call["using"] for call in calls], ["other"] * 4)
            self.assertEqual(
                [call["action"] for call in calls], ["grant", "revoke"] * 2
            )
        self.assertFalse(MatterUserGrant.objects.using("other").exists())

    @override_settings(DATABASE_ROUTERS=["walls.tests.test_signals.AnyRelation"])
    def test_the_slower_path_is_undone_where_it_wrote(self):
        def on_save(sender, instance, **kwargs):
            if instance.permission.codename == "change_matter":
                raise RuntimeError("half way")

        post_save.connect(on_save, sender=MatterUserGrant)
        try:
            with self.assertRaises(RuntimeError):
                self.user.matterusergrant_set.assign_perms(
                    ["view_matter", "change_matter"], self.user, self.matter
                )
        finally:
            post_save.disconnect(on_save, sender=MatterUserGrant)
        self.assertFalse(MatterUserGrant.objects.using("other").exists())

    # The audit trail of walls is on the default database here.
    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_walls(self):
        with received(walls_changed) as calls:
            wall = Wall.objects.using("other").create(name="Far")
            party = WallParty.objects.using("other").create(wall=wall, user=self.user)
            party.note = "edited"
            party.save()
            party.delete()
            wall.delete()
        self.assertEqual([call["using"] for call in calls], ["other"] * 5)
        self.assertEqual(
            [call["action"] for call in calls],
            [
                A.WALL_CREATED,
                A.PARTY_ADDED,
                A.WALL_UPDATED,
                A.PARTY_REMOVED,
                A.WALL_DELETED,
            ],
        )

    @override_settings(
        WALLS_AUDIT_WALLS=False,
        DATABASE_ROUTERS=["walls.tests.test_signals.EverythingElsewhere"],
    )
    def test_a_router_decides(self):
        with received(walls_changed) as calls:
            wall = barriers.screen("Routed", [self.user], [self.matter])
            wall.remove_parties(self.user)
            wall.unprotect(self.matter)
        self.assertEqual({call["using"] for call in calls}, {"other"})
        self.assertEqual(len(calls), 5)
        with received(grants_changed) as calls:
            assign_perm("view_matter", self.user, self.matter)
        self.assertEqual(calls[0]["using"], "other")

    @override_settings(DATABASE_ROUTERS=["walls.tests.test_signals.StaleReplica"])
    def test_a_replica_that_lags_hides_no_revocation(self):
        """Reads go to "other", which knows nothing; writes go to "default"."""
        user = get_user_model().objects.using("default").create(username="near")
        matter = Matter.objects.using("default").create(
            # Not a key that "other" happens to have as well.
            pk=self.matter.pk + 1000,
            name="Near",
        )
        grants = MatterUserGrant.objects.using("default")
        for call in (
            lambda: set_perms([], user, matter),
            lambda: remove_perm("view_matter", user, Matter.objects.all()),
            # The shortcut would ask the replica first whether there is anybody.
            lambda: MatterUserGrant.objects.remove_perm_from_many(
                "view_matter",
                get_user_model().objects.filter(username="near"),
                matter,
            ),
        ):
            assign_perm("view_matter", user, matter)
            self.assertTrue(grants.exists())
            with received(grants_changed) as calls:
                call()
            self.assertFalse(grants.exists())
            (sent,) = calls
            self.assertEqual(sent["action"], "revoke")
            self.assertIn(matter.pk, sent["object_pks"])
            self.assertEqual(sent["principals"], (user,))


@skipUnless("other" in connections, "needs a second database")
@package_defaults
class SecondDatabaseAutocommitTests(OnlyOurReceivers, TransactionTestCase):
    databases = {"default", "other"}

    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_a_refused_change_is_undone_where_it_was_made(self):
        one, two = (Wall.objects.using("other").create(name=name) for name in "ab")
        matters = ContentType.objects.db_manager("other").get_for_model(Matter)
        row = WallObject.objects.using("other").create(
            wall=one, content_type=matters, object_pk="1"
        )
        with received(walls_changed) as calls:
            row.wall = two
            row.save(using="other")
        self.assertEqual([call["wall"] for call in calls], [one, two])

        def refuse(**arguments):
            raise PermissionError("not today")

        row.wall = one
        with received(walls_changed, receiver=refuse):
            with self.assertRaises(PermissionError):
                row.save(using="other")
            # Nothing but ``using`` says where this one goes.
            with self.assertRaises(PermissionError):
                Wall(name="new").save(using="other")
        self.assertFalse(Wall.objects.using("other").filter(name="new").exists())
        row.refresh_from_db(using="other")
        self.assertEqual(row.wall_id, two.pk)


class AnyRelation:
    def allow_relation(self, *args, **hints):
        return True


class EverythingElsewhere(AnyRelation):
    def db_for_read(self, model, **hints):
        return "other"

    db_for_write = db_for_read


class StaleReplica(AnyRelation):
    def db_for_read(self, model, **hints):
        if model in (Matter, MatterUserGrant, get_user_model()):
            return "other"
        return "default"

    def db_for_write(self, model, **hints):
        return "default"
