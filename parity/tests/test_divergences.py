"""The places where the two libraries are meant to differ, pinned.

Everywhere else the suite demands identical answers. Each test here shows
one documented difference from both sides, so that

* the catalogue in ``parity.harness.divergences`` describes real behaviour,
* a future django-guardian release that changes its side is noticed (the
  test fails and the exception can be retired), and
* Walls cannot drift on its side either.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from parity.harness import divergences, engine, reference
from parity.harness.probes import compare, stored_rows
from parity.harness.sides import GUARDIAN, WALLS, auto_prefetch
from parity.harness.world import World, WorldSpec, create_user, users_named
from parity.parityapp import models as app

pytestmark = pytest.mark.django_db

g, w = GUARDIAN.shortcuts, WALLS.shortcuts
User = get_user_model()


@pytest.fixture
def user():
    return create_user("associate")


@pytest.fixture
def group(user):
    group = Group.objects.create(name="deal-team")
    user.groups.add(group)
    return group


def fresh(user):
    return User.objects.get(pk=user.pk)


def test_the_catalogue_is_documented():
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    section = readme.split("## Differences from django-guardian", 1)[1].split(
        "\n## ", 1
    )[0]
    for divergence in divergences.CATALOGUE:
        assert (
            divergence.summary in section
        ), f"README does not mention: {divergence.summary}"
    assert len({d.slug for d in divergences.CATALOGUE}) == len(divergences.CATALOGUE)


# ------------------------------------------- settled by django-guardian 3.5.4
class TestSettledByGuardian354:
    """Differences that were on the list until django-guardian 3.5.4 changed
    its side. They are held to agreement now: if either library drifts back,
    these fail."""

    def test_a_bulk_grant_is_not_skipped_because_a_group_grants_it(self, user, group):
        folder = app.Folder.objects.create()
        for lib in (g, w):
            lib.assign_perm("view_folder", group, folder)
            created = lib.assign_perm(
                "view_folder", fresh(user), app.Folder.objects.all()
            )
            assert len(created) == 1, lib
        user.groups.remove(group)
        for lib in (g, w):
            assert lib.get_perms(fresh(user), folder) == ["view_folder"], lib

    def test_a_bulk_grant_to_a_superuser_is_stored(self, user):
        User.objects.filter(pk=user.pk).update(is_superuser=True)
        case = app.Case.objects.create()
        for lib in (g, w):
            assert len(lib.assign_perm("view_case", fresh(user), [case])) == 1, lib
        User.objects.filter(pk=user.pk).update(is_superuser=False)
        for lib in (g, w):
            assert lib.get_perms(fresh(user), case) == ["view_case"], lib

    def test_a_bulk_grant_to_an_inactive_user_skips_what_is_there(self, user):
        folders = [app.Folder.objects.create(), app.Folder.objects.create()]
        for lib in (g, w):
            lib.assign_perm("view_folder", user, folders[0])
        User.objects.filter(pk=user.pk).update(is_active=False)
        for lib in (g, w):
            created = lib.assign_perm("view_folder", fresh(user), folders)
            assert [str(row.object_pk) for row in created] == [str(folders[1].pk)]

    def test_mixed_storage_is_queried_for_several_permissions(self, user, group):
        hybrid = app.Hybrid.objects.create()
        for lib in (g, w):
            lib.assign_perm("view_hybrid", user, hybrid)  # direct table, integer key
            lib.assign_perm("change_hybrid", group, hybrid)  # generic table, text key
        perms = ["view_hybrid", "change_hybrid"]
        for lib in (g, w):
            assert list(lib.get_objects_for_user(fresh(user), perms, app.Hybrid)) == [
                hybrid
            ], lib

    def test_without_an_anonymous_user_row_visitors_hold_nothing(self):
        case = app.Case.objects.create()
        row = users_named("AnonymousUser").get()
        for lib in (g, w):
            lib.assign_perm("view_case", row, case)
        users_named("AnonymousUser").delete()
        visitor = AnonymousUser()
        for side in (GUARDIAN, WALLS):
            backend = side.backends.ObjectPermissionBackend()
            assert backend.has_perm(visitor, "parityapp.view_case") is False
            assert backend.has_perm(visitor, "parityapp.view_case", case) is False
            assert backend.get_all_permissions(visitor, case) == set()
            assert side.shortcuts.get_perms(visitor, case) == []
            found = side.shortcuts.get_objects_for_user(visitor, "view_case", app.Case)
            assert list(found) == []
            # Granting to a visitor still needs the row to grant to.
            with pytest.raises(User.DoesNotExist):
                side.shortcuts.assign_perm("view_case", visitor, case)

    def test_inactive_users_are_listed_nothing(self, user, group):
        case = app.Case.objects.create()
        for lib in (g, w):
            lib.assign_perm("view_case", user, case)
            lib.assign_perm("change_case", group, case)
        for flags in ({"is_active": False}, {"is_active": False, "is_superuser": True}):
            User.objects.filter(pk=user.pk).update(**flags)
            for lib in (g, w):
                for perms, options in (
                    ("view_case", {}),
                    (["view_case", "change_case"], {"any_perm": True}),
                    ([], {}),
                    ("view_case", {"with_superuser": False}),
                ):
                    found = lib.get_objects_for_user(
                        fresh(user), perms, app.Case, **options
                    )
                    assert list(found) == [], (lib, flags, perms, options)

    def test_a_shared_codename_counts_for_its_own_model_only(self, user):
        # Case and Folder both have a permission called "share".
        case, folder = app.Case.objects.create(), app.Folder.objects.create()
        user.user_permissions.add(
            Permission.objects.get(codename="share", content_type__model="folder")
        )
        for lib in (g, w):
            assert list(lib.get_objects_for_user(fresh(user), "share", app.Case)) == []
            assert list(lib.get_objects_for_user(fresh(user), "share", app.Folder)) == [
                folder
            ]
        assert case.pk  # exists, and stays unlisted


# ----------------------------------------- bulk-grant-validates-permission
class TestBulkGrantValidatesThePermission:
    def test_bulk_objects(self, user):
        case = app.Case.objects.create()
        foreign = Permission.objects.get(codename="view_folder")
        g.assign_perm(foreign, user, [case])
        assert app.GuardianCaseUser.objects.filter(permission=foreign).count() == 1
        # The stray row is counted by one API and ignored by the others.
        assert [u.pk for u in g.get_users_with_perms(case)] == [user.pk]
        assert g.get_perms(user, case) == []

        with pytest.raises(ValidationError):
            w.assign_perm(foreign, user, [case])
        assert not app.WallsCaseUser.objects.exists()

    def test_bulk_identities(self, user, group):
        folder = app.Folder.objects.create()
        foreign = Permission.objects.get(codename="view_case")
        g.assign_perm(foreign, [user], folder)
        g.assign_perm(foreign, [group], folder)
        assert app.GuardianGenericUser.objects.count() == 1
        assert app.GuardianGenericGroup.objects.count() == 1
        for holders in ([user], [group]):
            with pytest.raises(ValidationError):
                w.assign_perm(foreign, holders, folder)

    def test_single_grants_agree(self, user):
        # The single-object call validates in both: that is the behaviour
        # Walls extends to the bulk calls.
        case = app.Case.objects.create()
        foreign = Permission.objects.get(codename="view_folder")
        for lib in (g, w):
            with pytest.raises(ValidationError):
                lib.assign_perm(foreign, user, case)


# --------------------------------------------- unsaved-object-in-bulk-call
class TestUnsavedObjectsAreRejected:
    def test_single_calls_agree(self, user):
        for side in (GUARDIAN, WALLS):
            with pytest.raises(side.exceptions.ObjectNotPersisted):
                side.shortcuts.assign_perm("view_folder", user, app.Folder())
            with pytest.raises(side.exceptions.ObjectNotPersisted):
                side.shortcuts.remove_perm("view_folder", user, app.Folder())

    @pytest.mark.parametrize("model", [app.Folder, app.Case], ids=["generic", "direct"])
    def test_walls_raises_for_every_bulk_call(self, user, model):
        code = f"view_{model._meta.model_name}"
        unsaved = model()
        calls = [
            lambda: w.assign_perm(code, [user], unsaved),
            lambda: w.remove_perm(code, [user], unsaved),
            lambda: w.assign_perm(code, user, [unsaved]),
            lambda: w.assign_perms([code], user, unsaved),
            lambda: w.set_perms([code], user, unsaved),
        ]
        for call in calls:
            with pytest.raises(WALLS.exceptions.ObjectNotPersisted):
                call()
        assert not stored_rows(WALLS, World(WorldSpec(models=())))

    def test_guardian_depends_on_the_path(self, user):
        outcomes = set()
        for call in (
            lambda: g.assign_perm("view_folder", [user], app.Folder()),
            lambda: g.assign_perm("view_folder", user, [app.Folder()]),
            lambda: g.assign_perm("view_case", [user], app.Case()),
            lambda: g.remove_perm("view_case", [user], app.Case()),
        ):
            try:
                with transaction.atomic():
                    call()
                outcomes.add("nothing raised")
            except Exception as exc:  # noqa: BLE001
                outcomes.add(type(exc).__name__)
        assert "ObjectNotPersisted" not in outcomes
        assert len(outcomes) >= 2, outcomes


# ----------------------------------------------- mixin-uses-direct-tables
class TestObjPermMixinsUseTheDirectTable:
    def test_user(self, user):
        case = app.Case.objects.create()
        GUARDIAN.user_mixin.add_obj_perm(user, "view_case", case)
        assert app.GuardianGenericUser.objects.count() == 1  # where nothing looks
        assert not app.GuardianCaseUser.objects.exists()
        assert g.get_perms(user, case) == []

        WALLS.user_mixin.add_obj_perm(user, "view_case", case)
        assert app.WallsCaseUser.objects.count() == 1
        assert w.get_perms(user, case) == ["view_case"]
        WALLS.user_mixin.del_obj_perm(user, "view_case", case)
        assert w.get_perms(user, case) == []

    def test_group(self, group):
        case = app.Case.objects.create()
        GUARDIAN.group_mixin.add_obj_perm(group, "view_case", case)
        assert not app.GuardianCaseGroup.objects.exists()
        WALLS.group_mixin.add_obj_perm(group, "view_case", case)
        assert app.WallsCaseGroup.objects.count() == 1

    def test_generic_storage_agrees(self, user, group):
        folder = app.Folder.objects.create()
        for side in (GUARDIAN, WALLS):
            side.user_mixin.add_obj_perm(user, "view_folder", folder)
            side.group_mixin.add_obj_perm(group, "change_folder", folder)
            assert sorted(side.shortcuts.get_perms(user, folder)) == [
                "change_folder",
                "view_folder",
            ]


def test_a_check_without_an_object_costs_no_query(django_assert_num_queries):
    """Not a difference in the answer any more (both say no), only in the
    work: django-guardian looks the anonymous user up first."""
    visitor = AnonymousUser()
    walls_backend = WALLS.backends.ObjectPermissionBackend()
    with django_assert_num_queries(0):
        assert walls_backend.has_perm(visitor, "parityapp.view_case") is False
        assert walls_backend.get_all_permissions(visitor) == set()
    guardian_backend = GUARDIAN.backends.ObjectPermissionBackend()
    with django_assert_num_queries(1):
        assert guardian_backend.has_perm(visitor, "parityapp.view_case") is False


def test_a_mixed_list_with_a_foreign_permission_is_refused_either_way(user, group):
    """Two things are wrong, and each library names the one it meets first."""
    case = app.Case.objects.create()
    foreign = Permission.objects.get(codename="view_folder")
    with pytest.raises(ValueError), transaction.atomic():
        g.assign_perm(foreign, [user, group], case)
    with pytest.raises(ValidationError), transaction.atomic():
        w.assign_perm(foreign, [user, group], case)
    for side in (GUARDIAN, WALLS):
        for kind in ("user", "group"):
            assert not side.perm_model(kind, case).objects.exists(), side


# ------------------------------------------------- the reference stands in
def test_where_guardian_cannot_answer_the_reference_still_catches_a_wrong_answer():
    """django-guardian is made to fail here (as it does on PostgreSQL for
    UUID keys), so that this runs on every database."""
    from unittest import mock

    import guardian.shortcuts

    import walls.shortcuts

    spec = WorldSpec(models=("doc",), users=1, groups=1, objects=2)
    ops = [
        ("member", 1, 0, True),
        ("assign", ("s", "view_doc"), ("u", 1), ("o", "doc", 0)),
        ("assign", ("s", "change_doc"), ("g", 0), ("o", "doc", 0)),
        ("assign", ("s", "view_doc"), ("u", 1), ("o", "doc", 1)),
    ]
    probe = (
        "gofu",
        ("u", 1),
        ("many", ("view_doc", "change_doc")),
        ("model", "doc"),
        (True, False, True, True),
        "keys",
    )
    assert engine.run(spec, ops, final_probes=[probe]) is None

    def refuse(*args, **kwargs):
        raise TypeError("cannot answer")

    real = walls.shortcuts.get_objects_for_user
    guardian_fails = (
        mock.patch.object(guardian.shortcuts, "get_objects_for_user", refuse),
        mock.patch.object(divergences, "guardian_cannot_answer", lambda *a: "made up"),
    )
    with guardian_fails[0], guardian_fails[1]:
        # Walls is right: the reference agrees and nothing is reported.
        assert engine.run(spec, ops, final_probes=[probe]) is None
        with mock.patch.object(
            walls.shortcuts,
            "get_objects_for_user",
            lambda user, perms, klass=None, **kw: real(
                user, perms, klass, **{**kw, "any_perm": True}
            ),
        ):
            failure = engine.run(spec, ops, final_probes=[probe])
    assert failure is not None and "the reference says" in failure.report()


def test_the_reference_knows_that_a_slice_cannot_be_filtered():
    """On PostgreSQL django-guardian can fail with ``DataError`` before it gets
    to the ``TypeError`` both libraries raise otherwise."""
    from unittest import mock

    import guardian.shortcuts
    from django.db import DataError

    import walls.shortcuts

    spec = WorldSpec(models=("doc",), users=2, groups=1, objects=2)
    ops = [
        ("assign", ("s", "view_doc"), ("u", 1), ("o", "doc", 0)),
        ("flag", 2, "is_superuser", True),
    ]

    def probe(user, post="keys"):
        names = ("many", ("view_doc", "change_doc"))
        flags = (True, False, True, True)
        return ("gofu", ("u", user), names, ("qs", "doc", "sliced", ()), flags, post)

    # Both libraries, and the reference with them: an error for one who would
    # need filtering, whatever was asked of the result, and all for a superuser.
    for question in (probe(1), probe(1, "count"), probe(2)):
        assert engine.run(spec, ops, final_probes=[question]) is None

    def refuse(*args, **kwargs):
        raise DataError("invalid input syntax for type uuid")

    def nothing(user, perms, klass=None, **kwargs):
        return app.Doc.objects.none()

    with (
        mock.patch.object(guardian.shortcuts, "get_objects_for_user", refuse),
        mock.patch.object(divergences, "guardian_cannot_answer", lambda *a: "made up"),
    ):
        assert engine.run(spec, ops, final_probes=[probe(1)]) is None
        assert engine.run(spec, ops, final_probes=[probe(2)]) is None
        # A Walls that swallowed the error would be caught, for both users.
        with mock.patch.object(walls.shortcuts, "get_objects_for_user", nothing):
            for user in (1, 2):
                failure = engine.run(spec, ops, final_probes=[probe(user)])
                assert failure is not None and "reference says" in failure.report()


def test_the_reference_knows_codenames_of_another_model():
    """Without an app label a codename is not looked up: nobody holds it on
    this model. With one, both libraries refuse the question."""
    world = World.build(WorldSpec(models=("doc",), users=1, groups=0, objects=2))
    for side in (GUARDIAN, WALLS):
        side.shortcuts.assign_perm("view_doc", world.user(1), world.obj("doc", 0))
    world.touch()
    first = {world.pk("doc", 0)}
    for names, any_perm, wanted in (
        (("change_label",), False, set()),
        (("view_doc", "change_label"), False, set()),
        (("view_doc", "change_label"), True, {str(pk) for pk in first}),
        (("change_label", "parityapp.view_doc"), True, {str(pk) for pk in first}),
        (("parityapp.view_doc", "change_label"), True, None),
        (("parityapp.change_label",), True, None),
    ):
        flags = (True, any_perm, True, True)
        probe = ("gofu", ("u", 1), ("many", names), ("model", "doc"), flags, "keys")
        assert reference.expected(world, probe) == wanted, names
        assert compare(world, probe) is None, names


# ------------------------------------------- manager-klass-returns-queryset
def test_a_manager_comes_back_as_a_queryset(user):
    from django.db.models import Manager, QuerySet

    app.Case.objects.create()
    User.objects.filter(pk=user.pk).update(is_superuser=True)
    theirs = g.get_objects_for_user(fresh(user), "view_case", app.Case.objects)
    ours = w.get_objects_for_user(fresh(user), "view_case", app.Case.objects)
    assert isinstance(theirs, Manager)
    with pytest.raises(TypeError):
        list(theirs)
    assert isinstance(ours, QuerySet) and len(list(ours)) == 1
    # Without the early return both hand back a queryset.
    User.objects.filter(pk=user.pk).update(is_superuser=False)
    for lib in (g, w):
        assert isinstance(
            lib.get_objects_for_user(fresh(user), "view_case", app.Case.objects),
            QuerySet,
        )


# ---------------------------------------- uuid-keys-in-shared-generic-table
def test_uuid_keys_next_to_other_keys_in_the_generic_table(user):
    """django-guardian's failure depends on PostgreSQL's plan; what is pinned
    here is that Walls answers, on every database, and answers correctly."""
    from django.db import DataError, connection

    folder = app.Folder.objects.create()
    docs = [app.Doc.objects.create() for _ in range(3)]
    for lib in (g, w):
        lib.assign_perm("view_folder", user, folder)  # object_pk "1": not a UUID
        lib.assign_perm("view_doc", user, docs[0])
        lib.assign_perm("change_doc", user, docs[0])
        lib.assign_perm("view_doc", user, docs[1])
    asked = (["view_doc", "change_doc"], app.Doc.objects.distinct())
    assert list(w.get_objects_for_user(fresh(user), *asked, use_groups=False)) == [
        docs[0]
    ]
    try:
        with transaction.atomic():
            theirs = list(g.get_objects_for_user(fresh(user), *asked, use_groups=False))
    except DataError:
        assert connection.vendor == "postgresql"
    else:
        assert theirs == [docs[0]]


# ------------------------------------------------------- codenames-listed-once
def test_a_codename_is_listed_once_however_often_it_is_granted(user, group):
    second = Group.objects.create(name="second")
    user.groups.add(second)
    folder = app.Folder.objects.create()
    for lib in (g, w):
        lib.assign_perm("view_folder", group, folder)
        lib.assign_perm("view_folder", second, folder)
        lib.assign_perm("view_folder", user, folder)
    assert sorted(g.get_group_perms(fresh(user), folder)) == [
        "view_folder",
        "view_folder",
    ]
    assert list(w.get_group_perms(fresh(user), folder)) == ["view_folder"]

    for side in (GUARDIAN, WALLS):
        checker = side.core.ObjectPermissionChecker(fresh(user))
        checker.prefetch_perms([folder])
        listed = checker.get_perms(folder)
        assert set(listed) == {"view_folder"}
        assert len(listed) == (3 if side is GUARDIAN else 1)


# --------------------------------------------------- prefetch-replaces-cache
def test_prefetching_again_replaces_what_the_checker_knew(user):
    folder = app.Folder.objects.create()
    checkers = {}
    for side in (GUARDIAN, WALLS):
        side.shortcuts.assign_perm("view_folder", user, folder)
        checkers[side] = side.core.ObjectPermissionChecker(fresh(user))
        checkers[side].prefetch_perms([folder])
        assert checkers[side].get_perms(folder) == ["view_folder"]
        side.shortcuts.remove_perm("view_folder", user, folder)
        side.shortcuts.assign_perm("change_folder", user, folder)
        checkers[side].prefetch_perms([folder])
    # guardian appends to what it had; Walls starts over.
    assert sorted(checkers[GUARDIAN].get_perms(folder)) == [
        "change_folder",
        "view_folder",
    ]
    assert checkers[WALLS].get_perms(folder) == ["change_folder"]


# --------------------------------------------------- auto-prefetch-per-model
def test_auto_prefetch_loads_one_model_at_a_time(user):
    case, folder = app.Case.objects.create(), app.Folder.objects.create()
    with auto_prefetch():
        seen = {}
        for side in (GUARDIAN, WALLS):
            reader = fresh(user)
            assert side.shortcuts.get_perms(reader, case) == []
            # Granted after the first check, on another model.
            side.shortcuts.assign_perm("view_folder", user, folder)
            seen[side] = side.shortcuts.get_perms(reader, folder)
            # A new instance (the next request) sees it in both.
            assert side.shortcuts.get_perms(fresh(user), folder) == ["view_folder"]
    assert seen[GUARDIAN] == []  # every model was loaded at the first check
    assert seen[WALLS] == ["view_folder"]  # this model is loaded now


# ------------------------------------------------------------ steering
def test_steering_is_limited_to_the_documented_cases():
    world = World.build(
        WorldSpec(models=("case", "folder"), users=1, groups=1, objects=1)
    )
    steer = divergences.steer_around
    case, folder = ("o", "case", 0), ("o", "folder", 0)
    assert steer(world, ("mixin", "add", ("u", 1), ("s", "view_case"), case))
    assert not steer(world, ("mixin", "add", ("u", 1), ("s", "view_folder"), folder))
    foreign = ("p", "folder", "view_folder")
    assert steer(world, ("assign", foreign, ("u", 1), ("ol", "case", (0,))))
    assert steer(world, ("assign", foreign, ("ul", (1,)), case))
    # A list that mixes users and groups is a bulk grant too; revoking has no
    # such check in either library.
    assert steer(world, ("assign", foreign, ("bad", "mixed"), case))
    assert not steer(world, ("assign", ("s", "view_case"), ("bad", "mixed"), case))
    assert not steer(world, ("remove", foreign, ("bad", "mixed"), case))
    assert not steer(world, ("assign", foreign, ("u", 1), case))  # both validate
    assert not steer(world, ("remove", foreign, ("u", 1), ("ol", "case", (0,))))
    assert steer(world, ("assign", ("s", "view_case"), ("ul", (1,)), ("new", "case")))
    assert not steer(world, ("assign", ("s", "view_case"), ("u", 1), ("new", "case")))
    slugs = {d.slug for d in divergences.CATALOGUE}
    assert steer(world, ("assign", foreign, ("ul", (1,)), case)) in slugs
