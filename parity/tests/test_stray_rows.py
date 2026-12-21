"""Grants of a permission that belongs to another model.

django-guardian's bulk calls do not check that a ``Permission`` belongs to
the model it is granted on, so a guardian database can hold such rows, and a
project that switches brings them along. They are data both libraries must
read the same way: mostly by ignoring them, since a model's permissions are
looked up by content type.

Each test plants the same stray rows in both libraries' tables (user and
group, generic and direct) next to ordinary grants and asks everything.
"""

from __future__ import annotations

import itertools

import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType

from parity.harness.probes import ALL_FLAGS, ask, full_battery, stored_rows
from parity.harness.sides import GUARDIAN, SIDES, WALLS, auto_prefetch
from parity.harness.world import MODELS, World, WorldSpec

pytestmark = pytest.mark.django_db

#: (model the row is on, model the permission belongs to)
PAIRS = [
    ("folder", "doc"),
    ("folder", "case"),  # both have a codename "share"
    ("case", "folder"),
    ("case", "closedcase"),  # the proxy's own permissions, on the concrete model
    ("doc", "label"),
    ("hybrid", "folder"),
    ("filing", "case"),  # parent model's permissions on the child
    ("label", "ledger"),
]


def stray_permissions(owner: str) -> list[Permission]:
    return list(
        Permission.objects.filter(
            content_type__app_label="parityapp", content_type__model=owner
        )
    )


def plant(
    world: World, key: str, owner: str, index: int, kinds=("user", "group")
) -> int:
    info = MODELS[key]
    ctype = ContentType.objects.get_for_model(info.model)
    obj = world.obj(key, index)
    planted = 0
    for side in SIDES:
        for kind in kinds:
            who = world.user(1) if kind == "user" else world.group(0)
            model = side.perm_model(kind, info.model)
            for permission in stray_permissions(owner):
                if model.objects.is_generic():
                    row = model(
                        **{kind: who},
                        permission=permission,
                        content_type=ctype,
                        object_pk=str(obj.pk),
                    )
                else:
                    row = model(
                        **{kind: who}, permission=permission, content_object=obj
                    )
                model.objects.bulk_create([row])
                planted += 1
    return planted


def everything(spec: WorldSpec) -> list[tuple]:
    flags = [
        ALL_FLAGS[0],
        (True, True, True, True),
        (False, False, False, False),
        (False, True, True, False),
    ]
    probes = full_battery(spec, flags=flags)
    key = spec.models[0]
    for ident, prefetch in itertools.product(
        (("u", 1), ("g", 0)), ("list", "queryset")
    ):
        probes.append(("checker", ident, key, (0, 1), prefetch))
    for ident in (("u", 1), ("g", 0)):
        probes.append(("tag", ident, ("o", key, 0), False))
    return probes


def reads_the_prefetch_cache(probe: tuple, *, auto: bool) -> bool:
    """Does django-guardian answer this from rows it loaded in bulk?

    Those are the paths on which it honours a foreign permission
    (``foreign-permission-never-counts``); everywhere else it ignores one.
    """
    if probe[0] == "checker" and probe[-1] != "none":
        return True
    if not auto:
        return False
    if probe[0] in ("checker", "perms", "backend", "django", "tag", "kept"):
        return True
    return probe[0] == "guwp" and probe[2]  # attached permissions: get_perms


def who_is_listed(probe: tuple) -> bool:
    """``get_users_with_perms`` / ``get_groups_with_perms`` go by any row."""
    return probe[0] in ("guwp", "ggwp", "rows")


def build(key: str, member: bool) -> World:
    spec = WorldSpec(models=(key,), users=1, groups=1, objects=3)
    world = World.build(spec)
    if member:
        world.user(1).groups.add(world.group(0))
    view = MODELS[key].codenames[3]
    for side in SIDES:
        # Object 1 and 2 carry real grants; object 0 will have stray rows only.
        side.shortcuts.assign_perm(view, world.user(1), world.obj(key, 1))
        side.shortcuts.assign_perm(view, world.group(0), world.obj(key, 2))
    world.touch()
    return world


def check(key: str, owner: str, member: bool, *, auto: bool) -> None:
    world = build(key, member)
    probes = everything(world.spec)
    clean = {probe: ask(WALLS, world, probe) for probe in probes}

    assert plant(world, key, owner, 0) and plant(world, key, owner, 1)
    world.touch()
    assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world)

    looser = 0
    for probe in probes:
        ours = ask(WALLS, world, probe)
        if not who_is_listed(probe):
            # Walls: the stray rows change no answer about permissions.
            assert ours == clean[probe], (probe, clean[probe], ours)
        theirs = ask(GUARDIAN, world, probe)
        if reads_the_prefetch_cache(probe, auto=auto):
            looser += theirs != ours
        else:
            # ...and wherever django-guardian ignores them too, it agrees.
            assert theirs == ours, (probe, theirs, ours)
    return looser


@pytest.mark.parametrize("key, owner", PAIRS, ids=[f"{k}<-{o}" for k, o in PAIRS])
@pytest.mark.parametrize("member", [True, False], ids=["member", "not-member"])
def test_stray_rows_change_nothing(key, owner, member):
    check(key, owner, member, auto=False)


@pytest.mark.parametrize("key, owner", PAIRS, ids=[f"{k}<-{o}" for k, o in PAIRS])
def test_stray_rows_change_nothing_with_auto_prefetch(key, owner):
    with auto_prefetch():
        check(key, owner, True, auto=True)


def test_guardian_honours_a_foreign_permission_once_it_is_prefetched():
    """The divergence, from both sides: a 'share' grant that belongs to
    Folder, stored on a Case (both models have that codename)."""
    world = build("case", member=False)
    share = Permission.objects.get(codename="share", content_type__model="folder")
    case, user = world.obj("case", 0), world.user(1)
    for side in SIDES:
        model = side.perm_model("user", case)
        model.objects.bulk_create(
            [model(user=user, permission=share, content_object=case)]
        )
        # Asked plainly, both say no...
        assert not side.core.ObjectPermissionChecker(user).has_perm("share", case)
    answers = {}
    for side in SIDES:
        checker = side.core.ObjectPermissionChecker(user)
        checker.prefetch_perms([case])
        answers[side] = checker.has_perm("share", case)
    # ...but a prefetched guardian checker says yes.
    assert answers == {GUARDIAN: True, WALLS: False}


def test_a_stray_row_alone_lets_nobody_in():
    """Whatever else, a foreign permission is not a permission on the object."""
    spec = WorldSpec(models=("folder",), users=1, groups=1, objects=1)
    world = World.build(spec)
    world.user(1).groups.add(world.group(0))
    plant(world, "folder", "doc", 0)
    user, folder = world.user(1), world.obj("folder", 0)
    for side in SIDES:
        lib = side.shortcuts
        assert lib.get_perms(user, folder) == []
        assert list(lib.get_objects_for_user(user, [], type(folder))) == []
        assert list(lib.get_objects_for_user(user, "view_folder", type(folder))) == []
        assert list(lib.get_objects_for_group(world.group(0), [], type(folder))) == []
        assert not side.core.ObjectPermissionChecker(user).has_perm("view_doc", folder)
    for prefetch in (False, True):
        checker = WALLS.core.ObjectPermissionChecker(user)
        if prefetch:
            checker.prefetch_perms([folder])
        assert checker.get_perms(folder) == []
        assert not checker.has_perm("view_doc", folder)
    with auto_prefetch():
        assert WALLS.shortcuts.get_perms(world.user(1), folder) == []
