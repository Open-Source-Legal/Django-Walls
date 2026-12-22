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

from parity.harness import divergences, engine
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


# ------------------------------------------------ bulk-grant-by-stored-rows
class TestBulkGrantGoesByStoredRows:
    def test_a_group_grant_is_no_reason_to_skip_the_user(self, user, group):
        folder = app.Folder.objects.create()
        for lib in (g, w):
            lib.assign_perm("view_folder", group, folder)
            created = lib.assign_perm(
                "view_folder", fresh(user), app.Folder.objects.all()
            )
            assert len(created) == (0 if lib is g else 1)

        user.groups.remove(group)
        # guardian stored nothing for the user: leaving the group ends the access.
        assert g.get_perms(fresh(user), folder) == []
        assert w.get_perms(fresh(user), folder) == ["view_folder"]

    def test_a_superuser_gets_real_grants(self, user):
        User.objects.filter(pk=user.pk).update(is_superuser=True)
        case = app.Case.objects.create()
        assert g.assign_perm("view_case", fresh(user), [case]) == []
        assert len(w.assign_perm("view_case", fresh(user), [case])) == 1

        User.objects.filter(pk=user.pk).update(is_superuser=False)
        assert g.get_perms(fresh(user), case) == []
        assert w.get_perms(fresh(user), case) == ["view_case"]

    def test_an_inactive_user_with_a_grant_does_not_break_the_call(self, user):
        folders = [app.Folder.objects.create(), app.Folder.objects.create()]
        for lib in (g, w):
            lib.assign_perm("view_folder", user, folders[0])
        User.objects.filter(pk=user.pk).update(is_active=False)

        with pytest.raises(IntegrityError), transaction.atomic():
            g.assign_perm("view_folder", fresh(user), folders)
        created = w.assign_perm("view_folder", fresh(user), folders)
        assert [row.object_pk for row in created] == [str(folders[1].pk)]

    def test_the_harness_recognises_exactly_these_cases(self, user, group):
        spec = WorldSpec(models=("folder",), users=1, groups=1, objects=2)
        world = World.build(spec)
        bulk = ("assign", ("s", "view_folder"), ("u", 1), ("oall", "folder"))
        assert not divergences.bulk_assign_by_effective_perm(world, bulk)
        # A group grant alone changes nothing until the user is a member.
        g.assign_perm("view_folder", world.group(0), world.obj("folder", 0))
        assert not divergences.bulk_assign_by_effective_perm(world, bulk)
        world.user(1).groups.add(world.group(0))
        assert divergences.bulk_assign_by_effective_perm(world, bulk)
        # For a group, effective and stored are the same thing.
        to_group = ("assign", ("s", "view_folder"), ("g", 0), ("oall", "folder"))
        assert not divergences.bulk_assign_by_effective_perm(world, to_group)

    def test_with_the_guardian_side_spelled_out_the_two_agree_afterwards(self):
        spec = WorldSpec(models=("folder",), users=1, groups=1, objects=2)
        history = [
            ("member", 1, 0, True),
            ("assign", ("s", "view_folder"), ("g", 0), ("o", "folder", 0)),
            ("assign", ("s", "view_folder"), ("u", 1), ("oall", "folder")),
            ("member", 1, 0, False),
            ("flag", 1, "is_superuser", True),
            ("assign", ("s", "change_folder"), ("u", 1), ("ol", "folder", (0, 1))),
            ("flag", 1, "is_superuser", False),
        ]
        from parity.harness.probes import full_battery

        assert engine.run(spec, history, final_probes=full_battery(spec)) is None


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


# ----------------------------------------- anonymous-row-missing-no-object
def test_a_check_without_an_object_does_not_need_the_anonymous_row(
    django_assert_num_queries,
):
    users_named("AnonymousUser").delete()
    guardian_backend = GUARDIAN.backends.ObjectPermissionBackend()
    walls_backend = WALLS.backends.ObjectPermissionBackend()
    with pytest.raises(User.DoesNotExist):
        guardian_backend.has_perm(AnonymousUser(), "parityapp.view_case")
    with django_assert_num_queries(0):
        assert walls_backend.has_perm(AnonymousUser(), "parityapp.view_case") is False
        assert walls_backend.get_all_permissions(AnonymousUser()) == set()
    # With an object the row is needed, and both say so.
    case = app.Case.objects.create()
    for backend in (guardian_backend, walls_backend):
        with pytest.raises(User.DoesNotExist):
            backend.has_perm(AnonymousUser(), "parityapp.view_case", case)


# --------------------------------------------- mixed-storage-several-perms
def test_mixed_storage_can_be_queried_for_several_permissions(user, group):
    hybrid = app.Hybrid.objects.create()
    for lib in (g, w):
        lib.assign_perm("view_hybrid", user, hybrid)  # direct table, integer key
        lib.assign_perm("change_hybrid", group, hybrid)  # generic table, text key
    perms = ["view_hybrid", "change_hybrid"]
    with pytest.raises(TypeError):
        g.get_objects_for_user(fresh(user), perms, app.Hybrid)
    assert list(w.get_objects_for_user(fresh(user), perms, app.Hybrid)) == [hybrid]
    # One permission at a time guardian can answer, and the two agree.
    for perm in perms:
        assert list(g.get_objects_for_user(fresh(user), perm, app.Hybrid)) == [hybrid]
        assert list(w.get_objects_for_user(fresh(user), perm, app.Hybrid)) == [hybrid]


def test_where_guardian_cannot_answer_the_reference_still_catches_a_wrong_answer():
    spec = WorldSpec(models=("hybrid",), users=1, groups=1, objects=2)
    ops = [
        ("member", 1, 0, True),
        ("assign", ("s", "view_hybrid"), ("u", 1), ("o", "hybrid", 0)),
        ("assign", ("s", "change_hybrid"), ("g", 0), ("o", "hybrid", 0)),
        ("assign", ("s", "view_hybrid"), ("u", 1), ("o", "hybrid", 1)),
    ]
    probe = (
        "gofu",
        ("u", 1),
        ("many", ("view_hybrid", "change_hybrid")),
        ("model", "hybrid"),
        (True, False, True, True),
        "keys",
    )
    assert engine.run(spec, ops, final_probes=[probe]) is None
    from unittest import mock

    import walls.shortcuts

    real = walls.shortcuts.get_objects_for_user
    with mock.patch.object(
        walls.shortcuts,
        "get_objects_for_user",
        lambda user, perms, klass=None, **kw: real(
            user, perms, klass, **{**kw, "any_perm": True}
        ),
    ):
        failure = engine.run(spec, ops, final_probes=[probe])
    assert failure is not None and "the reference says" in failure.report()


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
    assert not steer(world, ("assign", foreign, ("u", 1), case))  # both validate
    assert not steer(world, ("remove", foreign, ("u", 1), ("ol", "case", (0,))))
    assert steer(world, ("assign", ("s", "view_case"), ("ul", (1,)), ("new", "case")))
    assert not steer(world, ("assign", ("s", "view_case"), ("u", 1), ("new", "case")))
    slugs = {d.slug for d in divergences.CATALOGUE}
    assert steer(world, ("assign", foreign, ("ul", (1,)), case)) in slugs


def test_excused_probe_answers_are_narrow():
    world = World.build(WorldSpec(models=("case",), users=1, groups=0, objects=1))
    probe = ("backend", ("anon",), ("none",))
    assert compare(world, probe) is None
    world.delete_user(0)
    assert compare(world, probe) is None  # excused: guardian raises, Walls says no
    excused = divergences.anonymous_row_missing_no_object
    raises = {"has_perm": ("raises", "DoesNotExist")}
    assert excused(world, probe, raises, {"has_perm": False})
    assert not excused(world, probe, raises, {"has_perm": True})
    assert not excused(
        world, ("backend", ("u", 1), ("none",)), raises, {"has_perm": False}
    )
    assert not excused(
        world, ("backend", ("anon",), ("o", "case", 0)), raises, {"has_perm": False}
    )
