"""The harness itself: is the comparison real, and can it fail?

A differential test that cannot tell the two libraries apart proves nothing.
These tests check that each library writes to and reads from its own tables,
and that a deliberately broken Walls is caught by the same fuzzers that
report "no disagreement" for the real one.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.auth.models import Group, Permission

import walls.shortcuts
from parity.harness import engine
from parity.harness.choosers import RandomChooser
from parity.harness.ops import OpGenerator, opening_moves
from parity.harness.probes import full_battery, permission_census, stored_rows
from parity.harness.sides import GUARDIAN, SIDES, WALLS
from parity.harness.world import MODELS, World, WorldSpec, create_user
from parity.parityapp import models as app

pytestmark = pytest.mark.django_db


def test_each_library_resolves_its_own_storage():
    expected = {
        "case": ("CaseUser", "CaseGroup"),
        "evidence": ("EvidenceUser", "EvidenceGroup"),
        "brief": ("BriefUser", "BriefGroup"),
        "hybrid": ("HybridUser", None),
    }
    generic = {
        GUARDIAN: (app.GuardianGenericUser, app.GuardianGenericGroup),
        WALLS: (walls.models.UserObjectPermission, walls.models.GroupObjectPermission),
    }
    for side in SIDES:
        prefix = side.name.capitalize()
        for key, info in MODELS.items():
            user_suffix, group_suffix = expected.get(key, (None, None))
            user_model = side.perm_model("user", info.model)
            group_model = side.perm_model("group", info.model)
            assert user_model is (
                getattr(app, prefix + user_suffix) if user_suffix else generic[side][0]
            ), (side, key)
            assert group_model is (
                getattr(app, prefix + group_suffix)
                if group_suffix
                else generic[side][1]
            ), (side, key)
            # ...which is also what the world's storage table claims.
            assert user_model.objects.is_generic() == (info.user_storage == "generic")
            assert group_model.objects.is_generic() == (info.group_storage == "generic")


def test_a_grant_is_stored_by_one_library_and_invisible_to_the_other():
    user = create_user("solo")
    group = Group.objects.create(name="solo")
    user.groups.add(group)
    for key, info in MODELS.items():
        world = World.build(WorldSpec(models=(key,), users=0, groups=0, objects=1))
        obj = world.obj(key, 0)
        code = info.codenames[3]
        for writer, reader in ((GUARDIAN, WALLS), (WALLS, GUARDIAN)):
            for holder in (user, group):
                writer.shortcuts.assign_perm(code, holder, obj)
                assert code in writer.shortcuts.get_perms(holder, obj), (key, writer)
                assert code not in reader.shortcuts.get_perms(holder, obj), (
                    key,
                    writer,
                )
                assert stored_rows(writer, world) and not stored_rows(reader, world)
                assert writer.shortcuts.remove_perm(code, holder, obj)[0] == 1
                assert not stored_rows(writer, world)


def test_guardian_queries_through_reverse_names_reach_guardian_tables():
    # django-guardian builds several queries through reverse relation names.
    # With two libraries installed those names must still lead to its own
    # tables (see GUARDIAN_USER_OBJ_PERMS_MODEL in parity/settings.py).
    world = World.build(WorldSpec(models=("folder",), users=1, groups=1, objects=1))
    folder, user, group = world.obj("folder", 0), world.user(1), world.group(0)
    WALLS.shortcuts.assign_perm("view_folder", user, folder)
    WALLS.shortcuts.assign_perm("view_folder", group, folder)
    assert list(GUARDIAN.shortcuts.get_users_with_perms(folder)) == []
    assert list(GUARDIAN.shortcuts.get_groups_with_perms(folder)) == []
    assert list(GUARDIAN.shortcuts.get_user_perms(user, folder)) == []
    GUARDIAN.shortcuts.assign_perm("change_folder", user, folder)
    assert list(GUARDIAN.shortcuts.get_user_perms(user, folder)) == ["change_folder"]
    assert [u.pk for u in GUARDIAN.shortcuts.get_users_with_perms(folder)] == [user.pk]


def test_every_model_has_the_permissions_the_generators_use():
    census = permission_census()
    for key, info in MODELS.items():
        assert census[key] == sorted(info.codenames), key
    # The shared custom codename really is shared.
    assert Permission.objects.filter(codename="share").count() == 2


def test_fresh_instances_do_not_share_caches():
    world = World.build(WorldSpec(models=("case",), users=1, groups=0, objects=1))
    first, second = world.user(1), world.user(1)
    assert first == second and first is not second
    first._perm_cache = {"stale"}
    assert not hasattr(world.user(1), "_perm_cache")


# ------------------------------------------------------- can the suite fail?
def _fuzz_finds_a_disagreement(episodes: int = 40) -> engine.Failure | None:
    """A small version of the sequence fuzzer; returns its first failure."""
    spec = WorldSpec(models=("case", "folder"), users=1, groups=1, objects=2)
    flags = [(True, False, True, True), (True, True, False, False)]
    for number in range(episodes):
        chooser = RandomChooser(f"mutant:{number}")
        ops = opening_moves(spec, chooser, 8)
        ops += [OpGenerator(spec, chooser).op() for _ in range(8)]
        failure = engine.run(spec, ops, final_probes=full_battery(spec, flags=flags))
        if failure is not None:
            return failure
    return None


def _ignoring_groups(real):
    def get_objects_for_user(user, perms, klass=None, use_groups=True, **kwargs):
        return real(user, perms, klass, use_groups=False, **kwargs)

    return get_objects_for_user


def _granting_too_much(real):
    def get_objects_for_user(user, perms, klass=None, any_perm=False, **kwargs):
        return real(user, perms, klass, any_perm=True, **kwargs)

    return get_objects_for_user


def _forgetting_to_delete(real):
    def remove_perm(perm, user_or_group=None, obj=None):
        result = real(perm, user_or_group, obj)
        if isinstance(result, tuple) and result[0]:
            walls.shortcuts.assign_perm(perm, user_or_group, obj)
        return result

    return remove_perm


@pytest.mark.parametrize(
    "name, mutate",
    [
        ("get_objects_for_user", _ignoring_groups),
        ("get_objects_for_user", _granting_too_much),
        ("remove_perm", _forgetting_to_delete),
    ],
    ids=["reads-ignore-groups", "any-perm-instead-of-all", "revocation-does-not-stick"],
)
def test_a_broken_walls_is_caught(name, mutate):
    real = getattr(walls.shortcuts, name)
    with mock.patch.object(walls.shortcuts, name, mutate(real)):
        failure = _fuzz_finds_a_disagreement()
    assert failure is not None, f"the fuzzer missed a broken {name}"
    # The report is a replayable script.
    spec, ops, probes = engine.load_case(failure.to_json())
    assert spec == failure.spec and ops == failure.ops[: failure.step + 1]


def test_a_checker_that_grants_everything_is_caught():
    with mock.patch(
        "walls.core.ObjectPermissionChecker.has_perm", lambda self, perm, obj: True
    ):
        failure = _fuzz_finds_a_disagreement()
    assert failure is not None


def test_shrinking_keeps_the_failure_and_drops_the_noise():
    real = walls.shortcuts.get_objects_for_user
    with mock.patch.object(
        walls.shortcuts, "get_objects_for_user", _ignoring_groups(real)
    ):
        failure = _fuzz_finds_a_disagreement()
        assert failure is not None
        small = engine.shrink(failure)
        # A group grant and a membership are all it takes.
        assert len(small.ops) <= 3, small.report()
        assert engine.reproduces(small.spec, small.ops, small) is not None
    # With the real function the same sequence passes.
    assert engine.run(small.spec, small.ops, final_probes=small.probes) is None
