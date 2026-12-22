"""Behaviour pinned by the guardian-parity suite (``parity/``).

Each test here covers a place where Walls and django-guardian once gave
different answers. The parity suite found them by running the two side by
side; these tests keep the fixes in the package's own suite, which runs
without django-guardian installed and on every supported version.
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import QuerySet
from django.test import override_settings

from walls import barriers
from walls.core import ObjectPermissionChecker
from walls.exceptions import ObjectNotPersisted
from walls.models import GroupObjectPermission, UserObjectPermission
from walls.shortcuts import (
    assign_perm,
    assign_perms,
    get_objects_for_group,
    get_objects_for_user,
    get_perms,
    get_users_with_perms,
    remove_perm,
    remove_perms,
    set_perms,
)
from walls.testapp.models import Artifact, Matter, MatterUserGrant, Memo, Note, Tag
from walls.tests.base import WallsTestCase, make_user, permission
from walls.utils import clean_orphan_obj_perms

User = get_user_model()


def reloaded(user):
    """The user as the next request would see it: no cached permissions."""
    return User.objects.get(pk=user.pk)


class EmptyQuerysetOfIdentitiesTests(WallsTestCase):
    """Nobody to act on: ``None``, as for an empty list, and as guardian."""

    def test_grant_and_revocation_on_an_object(self):
        for nobody in (User.objects.none(), Group.objects.none()):
            self.assertIsNone(assign_perm("view_matter", nobody, self.acme))
            self.assertIsNone(remove_perm("view_matter", nobody, self.acme))
            # The permission is not even looked at.
            self.assertIsNone(assign_perm("no_such_permission", nobody, self.acme))
            self.assertIsNone(remove_perm("no_such_permission", nobody, self.tag))
        self.assertFalse(MatterUserGrant.objects.exists())

    def test_model_level_grant(self):
        nobody = User.objects.filter(pk__in=[])
        self.assertIsNone(assign_perm("walls_testapp.view_matter", nobody))
        # Without an object the permission is resolved first, in guardian too.
        with self.assertRaises(Permission.DoesNotExist):
            assign_perm("walls_testapp.no_such_permission", nobody)

    def test_a_queryset_with_somebody_in_it_still_works(self):
        everybody = User.objects.filter(pk__in=[self.associate.pk, self.partner.pk])
        self.assertEqual(len(assign_perm("view_matter", everybody, self.acme)), 2)
        self.assertEqual(remove_perm("view_matter", everybody, self.acme)[0], 2)

    def test_the_queryset_is_evaluated_once(self):
        everybody = User.objects.filter(pk=self.associate.pk)
        registry_warm = assign_perm("view_tag", self.partner, self.tag)
        self.assertIsNotNone(registry_warm)
        with self.assertNumQueries(2):  # the users, the insert
            assign_perm("view_tag", everybody, self.tag)


class BulkGrantTests(WallsTestCase):
    def test_unknown_permission_is_an_error_for_an_empty_queryset_too(self):
        for holder in (self.associate, self.team):
            with self.assertRaises(Permission.DoesNotExist):
                assign_perm("no_such_permission", holder, Matter.objects.none())
            with self.assertRaises(Permission.DoesNotExist):
                assign_perm("no_such_permission", holder, Note.objects.none())

    def test_an_empty_list_is_answered_before_anything_is_looked_up(self):
        self.assertIsNone(assign_perm("no_such_permission", self.associate, []))
        manager = UserObjectPermission.objects
        self.assertEqual(manager.bulk_assign_perm("no_such", self.associate, []), [])

    def test_a_foreign_permission_is_rejected_for_an_empty_queryset_too(self):
        with self.assertRaises(ValidationError):
            assign_perm(permission("view_tag"), self.associate, Matter.objects.none())

    def test_unsaved_objects_are_rejected_by_every_bulk_call(self):
        for unsaved in (Matter(name="draft"), Memo(title="draft")):
            code = f"view_{type(unsaved)._meta.model_name}"
            calls = [
                lambda: assign_perm(code, self.associate, [unsaved]),
                lambda: assign_perm(code, [self.associate], unsaved),
                lambda: assign_perm(code, [self.team], unsaved),
                lambda: remove_perm(code, [self.associate], unsaved),
                lambda: assign_perms([code], self.associate, unsaved),
                lambda: remove_perms([code], self.associate, unsaved),
                lambda: set_perms([code], self.associate, unsaved),
            ]
            for call in calls:
                with self.assertRaises(ObjectNotPersisted):
                    call()
        # In particular no row was stored under the key "None".
        self.assertFalse(UserObjectPermission.objects.exists())
        self.assertFalse(GroupObjectPermission.objects.exists())

    def test_a_saved_object_next_to_an_unsaved_one_stores_nothing(self):
        saved = Memo.objects.create(title="saved")
        with self.assertRaises(ObjectNotPersisted):
            assign_perm("view_memo", self.associate, [saved, Memo(title="draft")])
        with self.assertRaises(ObjectNotPersisted):
            assign_perm("view_memo", self.team, [Memo(title="draft"), saved])
        self.assertEqual(get_perms(self.associate, saved), [])
        self.assertEqual(get_perms(self.team, saved), [])


class SeveralPermissionsAtOnceTests(WallsTestCase):
    """One row per permission, however often or however it is named."""

    def test_assign_perms_with_a_permission_named_twice(self):
        for holder, obj in ((self.associate, self.acme), (self.team, self.tag)):
            name = type(obj)._meta.model_name
            rows = assign_perms(
                [
                    f"view_{name}",
                    f"walls_testapp.view_{name}",
                    permission(f"view_{name}"),
                    f"change_{name}",
                    f"view_{name}",
                ],
                holder,
                obj,
            )
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                sorted(get_perms(holder, obj)), [f"change_{name}", f"view_{name}"]
            )

    def test_set_perms_with_a_permission_named_twice(self):
        assign_perm("delete_note", self.associate, self.acme_note)
        set_perms(
            ["view_note", permission("view_note"), "walls_testapp.view_note"],
            self.associate,
            self.acme_note,
        )
        self.assertEqual(get_perms(self.associate, self.acme_note), ["view_note"])

    def test_granting_again_changes_nothing(self):
        for _ in range(2):
            assign_perms(
                ["view_tag", "view_tag", "change_tag"], self.associate, self.tag
            )
        self.assertEqual(UserObjectPermission.objects.count(), 2)


class SlicedQuerysetTests(WallsTestCase):
    """guardian hands ``klass`` back untouched where everything is allowed;
    Walls still has to take walled rows off it."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.matters = [
            cls.acme,
            cls.merger,
            *(Matter.objects.create(name=f"m{i}") for i in range(4)),
        ]
        cls.admin = make_user("admin", is_superuser=True)
        cls.reader = make_user("reader")
        cls.reader.user_permissions.add(permission("view_matter"))

    def first(self, user, count=3, **kwargs):
        sliced = Matter.objects.order_by("pk")[:count]
        return list(
            get_objects_for_user(reloaded(user), "view_matter", sliced, **kwargs)
        )

    def test_superuser_and_model_level_holder_get_the_slice(self):
        self.assertEqual(self.first(self.admin), self.matters[:3])
        self.assertEqual(self.first(self.reader), self.matters[:3])
        self.assertEqual(self.first(self.reader, any_perm=True), self.matters[:3])

    def test_an_offset_is_kept(self):
        sliced = Matter.objects.order_by("-pk")[1:3]
        found = list(get_objects_for_user(self.admin, "view_matter", sliced))
        self.assertEqual(found, self.matters[::-1][1:3])

    def test_walled_rows_come_off_before_the_slice_is_taken(self):
        barriers.screen("slice", [self.admin, self.reader], [self.matters[1]])
        expected = [self.matters[0], self.matters[2], self.matters[3]]
        self.assertEqual(self.first(self.admin), expected)
        self.assertEqual(self.first(self.reader), expected)
        sliced = Matter.objects.order_by("pk")[:3]
        self.assertEqual(list(barriers.exclude_walled(sliced, self.reader)), expected)

    def test_a_slice_that_would_need_filtering_by_grants_is_refused_as_before(self):
        # Django cannot filter a sliced queryset; guardian raises here as well.
        with self.assertRaises(TypeError):
            self.first(self.associate)

    def test_a_manager_is_accepted_and_a_queryset_comes_back(self):
        for user in (self.admin, self.reader, self.associate):
            found = get_objects_for_user(reloaded(user), "view_matter", Matter.objects)
            self.assertIsInstance(found, QuerySet)
        self.assertEqual(found.count(), 0)
        self.assertEqual(
            get_objects_for_group(self.team, "view_matter", Matter.objects).count(), 0
        )


class KeysAreComparedAsWrittenTests(WallsTestCase):
    """A stored key names an object only if it is ``str(obj.pk)``."""

    def plant(self, model, object_pk, codename, holder=None):
        """A generic row as an import could leave it, past every check."""
        holder = holder or self.associate
        table = (
            UserObjectPermission if isinstance(holder, User) else GroupObjectPermission
        )
        field = "user" if isinstance(holder, User) else "group"
        table.objects.bulk_create(
            [
                table(
                    **{field: holder},
                    permission=permission(codename),
                    content_type=ContentType.objects.get_for_model(model),
                    object_pk=object_pk,
                )
            ]
        )

    def listed(self, model, codename):
        user = reloaded(self.associate)
        name = model._meta.model_name
        return {
            "one": list(get_objects_for_user(user, codename, model)),
            "any grant": list(get_objects_for_user(user, [], model)),
            "any of": list(
                get_objects_for_user(
                    user, [codename, f"change_{name}"], model, any_perm=True
                )
            ),
            "group": list(get_objects_for_group(self.team, codename, model)),
        }

    def test_integer_keys_of_every_size_are_found(self):
        numbers = [
            1,
            999_999_999_999_999_999,
            10**18,
            2**63 - 1,
            1_541_815_603_606_036_480,
        ]
        if (
            connection.vendor != "sqlite"
        ):  # SQLite's rowid cannot be negative-or-zero chosen freely
            numbers += [-1, -(2**63)]
        memos = [
            Memo.objects.create(pk=number, title=str(number)) for number in numbers
        ]
        for memo in memos:
            assign_perm("view_memo", self.associate, memo)
            assign_perm("view_memo", self.team, memo)
        found = self.listed(Memo, "view_memo")
        for how, rows in found.items():
            self.assertEqual(sorted(m.pk for m in rows), sorted(numbers), how)

    def test_a_key_that_merely_converts_to_an_objects_key_is_not_its_key(self):
        memo = Memo.objects.create(title="one")
        spellings = [f"0{memo.pk}", f"+{memo.pk}", f" {memo.pk}", f"{memo.pk} ", f"{memo.pk}\n",
                     f"{memo.pk}.0", f"00{memo.pk}", "9" * 19, "9" * 40, str(2**63), "abc", ""]  # fmt: skip
        for spelling in spellings:
            self.plant(Memo, spelling, "view_memo")
            self.plant(Memo, spelling, "view_memo", self.team)
        for how, rows in self.listed(Memo, "view_memo").items():
            self.assertEqual(rows, [], how)
        self.assertEqual(get_perms(self.associate, memo), [])
        # The real key next to them still counts.
        assign_perm("view_memo", self.associate, memo)
        self.assertEqual(self.listed(Memo, "view_memo")["one"], [memo])

    def test_zero_has_one_spelling(self):
        if connection.vendor == "sqlite":
            self.skipTest("an AUTOINCREMENT key cannot be 0 on SQLite")
        zero = Memo.objects.create(pk=0, title="zero")
        for spelling in ("-0", "00", "+0"):
            self.plant(Memo, spelling, "view_memo")
        self.assertEqual(self.listed(Memo, "view_memo")["one"], [])
        assign_perm("view_memo", self.associate, zero)
        self.assertEqual(self.listed(Memo, "view_memo")["one"], [zero])

    def test_uuid_keys(self):
        note = self.acme_note
        canonical = str(note.pk)
        spellings = [canonical.upper(), canonical.replace("-", ""), "{" + canonical + "}",
                     "urn:uuid:" + canonical, " " + canonical, canonical + "\n", canonical[:-1], "abc"]  # fmt: skip
        for spelling in spellings:
            self.plant(Note, spelling, "view_note")
            self.plant(Note, spelling, "view_note", self.team)
        for how, rows in self.listed(Note, "view_note").items():
            self.assertEqual(rows, [], how)
        assign_perm("view_note", self.associate, note)
        self.assertEqual(self.listed(Note, "view_note")["one"], [note])

    def test_text_keys_are_exact(self):
        Tag.objects.create(slug="Privileged")
        self.plant(Tag, "privileged ", "view_tag")
        self.plant(Tag, "PRIVILEGED", "view_tag")
        self.assertEqual(self.listed(Tag, "view_tag")["one"], [])


class ForeignPermissionRowsTests(WallsTestCase):
    """A grant of another model's permission (a guardian database can hold
    one) is not a permission on the object, on any path."""

    def setUp(self):
        super().setUp()
        stray = [permission("view_tag"), permission("change_note")]
        # On a direct table...
        MatterUserGrant.objects.bulk_create(
            [
                MatterUserGrant(
                    user=self.associate, permission=p, content_object=self.acme
                )
                for p in stray
            ]
        )
        # ...and on the generic one.
        UserObjectPermission.objects.bulk_create(
            [
                UserObjectPermission(
                    user=self.associate,
                    permission=permission("view_matter"),
                    content_type=ContentType.objects.get_for_model(Note),
                    object_pk=str(self.acme_note.pk),
                )
            ]
        )

    def test_checks_ignore_it(self):
        for obj in (self.acme, self.acme_note):
            self.assertEqual(get_perms(self.associate, obj), [])
            checker = ObjectPermissionChecker(self.associate)
            self.assertFalse(checker.has_perm("view_tag", obj))
            self.assertFalse(checker.has_perm("view_matter", obj))

    def test_prefetched_checkers_ignore_it(self):
        for obj in (self.acme, self.acme_note):
            checker = ObjectPermissionChecker(self.associate)
            checker.prefetch_perms([obj])
            self.assertEqual(checker.get_perms(obj), [])
            self.assertFalse(checker.has_perm("view_tag", obj))
            self.assertFalse(checker.has_perm("view_matter", obj))

    @override_settings(WALLS_AUTO_PREFETCH=True)
    def test_auto_prefetch_ignores_it(self):
        user = reloaded(self.associate)
        for obj in (self.acme, self.acme_note):
            self.assertEqual(get_perms(user, obj), [])
            self.assertFalse(ObjectPermissionChecker(user).has_perm("view_matter", obj))

    def test_lists_ignore_it(self):
        user = reloaded(self.associate)
        self.assertEqual(list(get_objects_for_user(user, [], Matter)), [])
        self.assertEqual(list(get_objects_for_user(user, [], Note)), [])
        self.assertEqual(list(get_objects_for_user(user, "view_matter", Matter)), [])

    def test_the_holder_is_listed_with_no_permissions(self):
        # Who is listed goes by any stored row (as in guardian); what is
        # attached are permissions of the object's own model.
        for obj in (self.acme, self.acme_note):
            self.assertEqual(
                get_users_with_perms(obj, attach_perms=True), {self.associate: []}
            )
        assign_perm("view_matter", self.associate, self.acme)
        self.assertEqual(
            get_users_with_perms(self.acme, attach_perms=True),
            {self.associate: ["view_matter"]},
        )


class OrphanCleanupBatchingTests(WallsTestCase):
    """Batches are counted per table, the user table first, as guardian does."""

    def setUp(self):
        super().setUp()
        self.notes = [Note.objects.create(text=f"n{i}") for i in range(4)]
        for note in self.notes[:3]:
            assign_perm("view_note", self.associate, note)  # user table: 3 rows
        for note in self.notes:
            assign_perm("view_note", self.team, note)  # group table: 4 rows
        Note.objects.filter(pk__in=[note.pk for note in self.notes]).delete()

    def test_a_short_last_user_batch_counts_as_a_batch(self):
        # Two user batches (2 + 1 rows) are skipped: the group table is
        # scanned from its first row, not from its second.
        removed = clean_orphan_obj_perms(batch_size=2, skip_batches=2)
        self.assertEqual(removed, 4)
        self.assertEqual(UserObjectPermission.objects.count(), 3)
        self.assertFalse(GroupObjectPermission.objects.exists())

    def test_skipping_into_the_group_table(self):
        removed = clean_orphan_obj_perms(batch_size=2, skip_batches=3)
        self.assertEqual(removed, 2)
        self.assertEqual(GroupObjectPermission.objects.count(), 2)

    def test_max_batches_counts_the_short_batch_too(self):
        self.assertEqual(clean_orphan_obj_perms(batch_size=2, max_batches=2), 3)
        self.assertEqual(GroupObjectPermission.objects.count(), 4)

    def test_without_a_batch_size_there_is_nothing_to_skip_or_count(self):
        self.assertEqual(clean_orphan_obj_perms(skip_batches=5, max_batches=1), 7)

    def test_the_logged_resume_point_resumes(self):
        total, skip = 0, 0
        for _ in range(10):
            with self.assertLogs("walls.utils", "INFO") as logs:
                total += clean_orphan_obj_perms(
                    batch_size=2, max_batches=1, skip_batches=skip
                )
            skip = int(
                logs.output[-1].split("skip_batches=")[1].split(",")[0].rstrip(")")
            )
        self.assertEqual(total, 7)

    def test_keys_the_column_cannot_hold_are_orphans(self):
        memo = Memo.objects.create(title="kept")
        assign_perm("view_memo", self.associate, memo)
        ctype = ContentType.objects.get_for_model(Memo)
        UserObjectPermission.objects.bulk_create(
            [
                UserObjectPermission(
                    user=self.associate,
                    permission=permission("view_memo"),
                    content_type=ctype,
                    object_pk=key,
                )
                for key in ("9" * 30, str(2**63), "-" + "9" * 25, "abc", "1.5", "")
            ]
        )
        self.assertEqual(clean_orphan_obj_perms(), 7 + 6)
        self.assertEqual(
            list(UserObjectPermission.objects.values_list("object_pk", flat=True)),
            [str(memo.pk)],
        )


class InactiveUsersAreListedNothingTests(WallsTestCase):
    """``get_objects_for_user`` must not show what every check refuses
    (django-guardian 3.5.4)."""

    def setUp(self):
        super().setUp()
        assign_perm("view_matter", self.associate, self.acme)
        assign_perm("change_matter", self.team, self.acme)
        assign_perm("view_note", self.associate, self.acme_note)
        self.associate.groups.add(self.team)
        self.associate.user_permissions.add(permission("view_tag"))

    def listed(self, **flags):
        User.objects.filter(pk=self.associate.pk).update(**flags)
        user = reloaded(self.associate)
        return [
            list(get_objects_for_user(user, "view_matter", Matter)),
            list(get_objects_for_user(user, ["view_matter", "change_matter"], Matter)),
            list(
                get_objects_for_user(user, ["view_matter", "x"], Matter, any_perm=True)
            ),
            list(get_objects_for_user(user, [], Matter)),
            list(get_objects_for_user(user, "view_note", Note)),
            list(get_objects_for_user(user, "view_tag", Tag)),
            list(
                get_objects_for_user(user, "view_matter", Matter, with_superuser=False)
            ),
            list(get_objects_for_user(user, "view_matter", Matter.objects)),
        ]

    def test_an_active_user_is_listed_what_was_granted(self):
        found = self.listed(is_active=True)
        self.assertEqual(found[0], [self.acme])
        self.assertEqual(found[4], [self.acme_note])
        self.assertEqual(found[5], [self.tag])
        self.assertTrue(all(found))

    def test_an_inactive_user_is_listed_nothing(self):
        self.assertEqual(self.listed(is_active=False), [[]] * 8)

    def test_nor_is_an_inactive_superuser(self):
        self.assertEqual(self.listed(is_active=False, is_superuser=True), [[]] * 8)

    def test_it_costs_no_query(self):
        User.objects.filter(pk=self.associate.pk).update(is_active=False)
        user = reloaded(self.associate)
        ContentType.objects.get_for_model(Matter)
        with self.assertNumQueries(0):
            found = get_objects_for_user(user, "view_matter", Matter)
            self.assertEqual(list(found), [])
        self.assertIsInstance(found, QuerySet)


class MissingAnonymousUserTests(WallsTestCase):
    """Without a row to stand in for them, anonymous visitors are nobody:
    they hold nothing, and nothing fails (django-guardian 3.5.4)."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import AnonymousUser

        from walls import utils

        self.visitor = AnonymousUser()
        self.row = utils.get_anonymous_user()
        assign_perm("view_matter", self.row, self.acme)
        utils._warn_missing_anonymous_user.cache_clear()

    def answers(self):
        from walls.backends import ObjectPermissionBackend

        backend = ObjectPermissionBackend()
        checker = ObjectPermissionChecker(self.visitor)
        return {
            "has_perm": backend.has_perm(
                self.visitor, "walls_testapp.view_matter", self.acme
            ),
            "all": backend.get_all_permissions(self.visitor, self.acme),
            "group": backend.get_group_permissions(self.visitor, self.acme),
            "checker": checker.has_perm("view_matter", self.acme),
            "get_perms": get_perms(self.visitor, self.acme),
            "user_perms": list(checker.get_user_perms(self.acme)),
            "group_perms": list(checker.get_group_perms(self.acme)),
            "prefetch": bool(checker.prefetch_perms([self.acme])),
            "listed": list(get_objects_for_user(self.visitor, "view_matter", Matter)),
            "any": list(get_objects_for_user(self.visitor, [], Matter)),
        }

    NOTHING = {
        "has_perm": False,
        "all": set(),
        "group": set(),
        "checker": False,
        "get_perms": [],
        "user_perms": [],
        "group_perms": [],
        "prefetch": False,
        "listed": [],
        "any": [],
    }

    def test_with_the_row_a_visitor_holds_what_it_was_granted(self):
        answers = self.answers()
        self.assertTrue(answers["has_perm"] and answers["checker"])
        self.assertEqual(answers["listed"], [self.acme])

    def test_without_the_row_a_visitor_holds_nothing(self):
        self.row.delete()
        with self.assertLogs("walls.utils", "WARNING") as logs:
            self.assertEqual(self.answers(), self.NOTHING)
        # Said once, not on every request.
        self.assertEqual(len(logs.output), 1)
        self.assertIn("does not exist", logs.output[0])

    @override_settings(ANONYMOUS_USER_NAME=None)
    def test_with_support_switched_off_a_visitor_holds_nothing(self):
        ContentType.objects.get_for_model(Matter)
        with self.assertNumQueries(0):
            self.assertEqual(self.answers(), self.NOTHING)

    def test_a_grant_still_needs_somebody_to_grant_to(self):
        self.row.delete()
        with self.assertRaises(User.DoesNotExist):
            assign_perm("view_matter", self.visitor, self.acme)

    def test_the_row_decides_what_a_visitor_is(self):
        # Inactive: nothing, like any inactive user.
        User.objects.filter(pk=self.row.pk).update(is_active=False)
        self.assertEqual(self.answers(), self.NOTHING)
        # A superuser row: everything, as for any superuser.
        User.objects.filter(pk=self.row.pk).update(is_active=True, is_superuser=True)
        found = get_objects_for_user(self.visitor, "change_matter", Matter)
        self.assertEqual(set(found), {self.acme, self.merger})

    def test_walls_apply_to_the_row(self):
        barriers.screen("Not for visitors", [self.row], [self.acme])
        self.assertEqual(
            list(get_objects_for_user(self.visitor, "view_matter", Matter)), []
        )


class SharedCodenameTests(WallsTestCase):
    """A model-level permission counts for the model it belongs to, not for
    another model of the app with the same codename (django-guardian 3.5.4)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Artifacts get a permission that is called like one of Matter's.
        cls.namesake = Permission.objects.create(
            codename="review_matter",
            name="Can review the matter of an artifact",
            content_type=ContentType.objects.get_for_model(Artifact),
        )
        cls.own = permission("view_artifact")
        # ``permission("review_matter")`` would now find two.
        cls.review_matter = Permission.objects.get(
            codename="review_matter",
            content_type=ContentType.objects.get_for_model(Matter),
        )

    def listed(self, perms, model, **options):
        user = reloaded(self.associate)
        return set(get_objects_for_user(user, perms, model, **options))

    def test_held_for_the_other_model_it_does_not_count(self):
        self.associate.user_permissions.add(self.namesake)
        # Django itself cannot tell the two apart...
        self.assertTrue(
            reloaded(self.associate).has_perm("walls_testapp.review_matter")
        )
        # ...but the list of matters is not opened by an artifact permission.
        self.assertEqual(self.listed("review_matter", Matter), set())
        self.assertEqual(
            self.listed(["review_matter", "view_matter"], Matter, any_perm=True), set()
        )
        self.assertEqual(
            self.listed("review_matter", Artifact), set(Artifact.objects.all())
        )

    def test_held_for_this_model_it_counts(self):
        self.associate.user_permissions.add(self.review_matter)
        self.assertEqual(self.listed("review_matter", Matter), {self.acme, self.merger})
        self.assertEqual(self.listed("review_matter", Artifact), set())

    def test_through_a_group(self):
        self.partner.groups.add(self.team)
        self.team.permissions.add(self.namesake)
        user = reloaded(self.partner)
        self.assertEqual(
            set(get_objects_for_user(user, "review_matter", Matter)), set()
        )
        self.team.permissions.add(self.review_matter)
        user = reloaded(self.partner)
        self.assertEqual(
            set(get_objects_for_user(user, "review_matter", Matter)),
            {self.acme, self.merger},
        )

    def test_an_object_grant_still_counts(self):
        self.associate.user_permissions.add(self.namesake)
        assign_perm("review_matter", self.associate, self.acme)
        self.assertEqual(self.listed("review_matter", Matter), {self.acme})

    def test_a_codename_of_one_model_needs_no_second_look(self):
        self.associate.user_permissions.add(self.own)
        list(get_objects_for_user(self.partner, "view_artifact", Artifact))  # warm
        user = reloaded(self.associate)
        user.has_perm("walls_testapp.view_artifact")  # Django's own cache
        with self.assertNumQueries(2):  # is the codename shared? then the list
            found = list(get_objects_for_user(user, "view_artifact", Artifact))
        self.assertEqual(len(found), Artifact.objects.count())
