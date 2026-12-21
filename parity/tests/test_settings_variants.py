"""Settings both libraries share, switched away from their defaults.

Walls reads every ``WALLS_<NAME>`` setting and falls back to
``GUARDIAN_<NAME>``; here each is set on both libraries and the answers are
compared again.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import override_settings

from parity.conftest import SEED, scaled
from parity.harness import engine
from parity.harness.choosers import RandomChooser
from parity.harness.ops import OpGenerator
from parity.harness.probes import ProbeGenerator, ask, lean_battery
from parity.harness.sides import GUARDIAN, SIDES, WALLS, library_settings
from parity.harness.world import APP, MODELS, World, WorldSpec
from parity.parityapp.models import Case, ClosedCase

pytestmark = pytest.mark.django_db

OWN_CONTENT_TYPE = "parity.parityapp.ctypes.content_type_of_the_model_itself"


# -------------------------------------------------------- GET_CONTENT_TYPE
def _towards_the_proxy(item, chooser: RandomChooser):
    """Rewrite references to ``case`` so that about half use the proxy: its
    instances, its model as ``klass``, and its own permissions."""
    if isinstance(item, tuple):
        if item[:2] == ("p", "case"):  # a Permission instance: keep it a real one
            action = item[2].removesuffix("_case")
            if action in ("add", "change", "delete", "view") and chooser.boolean():
                return ("p", "closedcase", f"{action}_closedcase")
            return item
        if item[:2] == ("o", "case") and chooser.boolean():
            return ("proxy", item[2])
        if item == ("model", "case") and chooser.boolean():
            return ("proxy",)
        return tuple(_towards_the_proxy(part, chooser) for part in item)
    if isinstance(item, str) and item.endswith("_case") and chooser.boolean():
        return item[: -len("case")] + "closedcase"
    return item


@pytest.mark.parametrize("shard", range(4))
def test_proxies_with_a_content_type_of_their_own(shard):
    """With this function a proxy has its own content type, so its own
    permissions can be granted on it, and those grants are stored generically
    next to the concrete model's direct tables."""
    with library_settings(GET_CONTENT_TYPE=OWN_CONTENT_TYPE):
        for number in range(shard, scaled(12) * 4, 4):
            seed = f"{SEED}:ctype:{number}"
            chooser = RandomChooser(seed)
            spec = WorldSpec(
                models=("case",) if chooser.boolean() else ("case", "folder"),
                users=chooser.integer(1, 2),
                groups=chooser.integer(0, 2),
                objects=chooser.integer(1, 3),
            )
            operations, questions = OpGenerator(spec, chooser), ProbeGenerator(
                spec, chooser
            )
            ops = [
                _towards_the_proxy(operations.op(), chooser)
                for _ in range(chooser.integer(5, 30))
            ]
            # Objects stay: see ``custom-content-type-deleted-object``.
            ops = [op for op in ops if op[0] != "del_obj"]
            asked = [_towards_the_proxy(questions.probe(), chooser) for _ in range(30)]
            failure = engine.run(
                spec, ops, final_probes=[*asked, *lean_battery(spec)], seed=seed
            )
            if failure is not None:
                pytest.fail(engine.shrink(failure).report(), pytrace=False)


def test_the_proxy_really_has_grants_of_its_own():
    """The control for the test above: under the custom function a grant on
    the proxy and one on the concrete model are different things, in both."""
    world = World.build(WorldSpec(models=("case",), users=1, groups=0, objects=1))
    user = world.user(1)
    case, closed = world.obj("case", 0), world.obj("case", 0, model=ClosedCase)
    with library_settings(GET_CONTENT_TYPE=OWN_CONTENT_TYPE):
        for side in SIDES:
            lib = side.shortcuts
            lib.assign_perm("view_closedcase", user, closed)
            lib.assign_perm("view_case", user, case)
            assert lib.get_perms(user, closed) == ["view_closedcase"], side
            assert lib.get_perms(user, case) == ["view_case"], side
            assert side.perm_model("user", closed).objects.is_generic()
            assert not side.perm_model("user", case).objects.is_generic()
            assert list(
                lib.get_objects_for_user(user, "view_closedcase", ClosedCase)
            ) == [closed]
            assert list(lib.get_objects_for_user(user, f"{APP}.view_case", Case)) == [
                case
            ]
    # With the default function the proxy shares the concrete model's type,
    # and the grant made under the other function is nobody's.
    for side in SIDES:
        assert side.shortcuts.get_perms(user, closed) == ["view_case"], side


def test_a_grant_on_a_deleted_object_under_a_custom_content_type_function():
    """``custom-content-type-deleted-object``, from both sides."""
    world = World.build(WorldSpec(models=("folder",), users=1, groups=0, objects=2))
    user = world.user(1)
    world.delete_obj("folder", 0)
    gone = world.obj("folder", 0)
    for side in SIDES:  # default function: both store the orphan grant
        side.shortcuts.assign_perm("view_folder", user, gone)
        assert side.shortcuts.get_perms(user, gone) == ["view_folder"]
    with library_settings(GET_CONTENT_TYPE=OWN_CONTENT_TYPE):
        with pytest.raises(AttributeError):
            GUARDIAN.shortcuts.assign_perm("change_folder", user, gone)
        WALLS.shortcuts.assign_perm("change_folder", user, gone)
        assert sorted(WALLS.shortcuts.get_perms(user, gone)) == [
            "change_folder",
            "view_folder",
        ]
        # An object that exists is no problem for either.
        for side in SIDES:
            side.shortcuts.assign_perm("change_folder", user, world.obj("folder", 1))


# ---------------------------------------------------------- anonymous user
def _anonymous_questions(spec: WorldSpec) -> list[tuple]:
    key = spec.models[0]
    code = MODELS[key].codenames[3]
    target = ("o", key, 0)
    return [
        ("backend", ("anon",), target),
        ("backend", ("anon",), ("none",)),
        ("django", ("anon",), target),
        ("perms", ("anon",), target),
        ("checker", ("anon",), key, (0,), "none"),
        ("tag", ("anon",), target, False),
        (
            "gofu",
            ("anon",),
            ("one", code),
            ("model", key),
            (True, False, True, True),
            "keys",
        ),
        (
            "gofu",
            ("anon",),
            ("many", ()),
            ("model", key),
            (True, True, True, False),
            "keys",
        ),
    ]


@pytest.mark.parametrize("key", ["case", "folder"])
def test_anonymous_user_support_switched_off(key):
    """``ANONYMOUS_USER_NAME = None``: no row stands in for anonymous visitors."""
    spec = WorldSpec(models=(key,), users=1, groups=0, objects=1)
    world = World.build(spec)
    code = MODELS[key].codenames[3]
    for side in SIDES:  # a grant to the row that used to stand in
        side.shortcuts.assign_perm(code, world.user(0), world.obj(key, 0))
    world.touch()
    answers = {}
    with (
        override_settings(ANONYMOUS_USER_NAME=None),
        library_settings(ANONYMOUS_USER_NAME=None),
    ):
        for probe in _anonymous_questions(spec):
            answers[probe] = theirs, ours = ask(GUARDIAN, world, probe), ask(
                WALLS, world, probe
            )
            assert theirs == ours, (probe, theirs, ours)
        for side in SIDES:
            backend = side.backends.ObjectPermissionBackend()
            assert (
                backend.has_perm(AnonymousUser(), f"{APP}.{code}", world.obj(key, 0))
                is False
            )
    # With support on, the same questions find the grant.
    backend_answer = ask(WALLS, world, ("backend", ("anon",), ("o", key, 0)))
    assert code in backend_answer["get_all_permissions"]
    assert (
        answers[("backend", ("anon",), ("o", key, 0))][1]["get_all_permissions"] == []
    )


@pytest.mark.parametrize("ttl", [0, -1, 300])
def test_anonymous_user_cache(ttl):
    """``ANONYMOUS_USER_CACHE_TTL``: when the row is looked up again."""
    from django.core.cache import cache

    world = World.build(WorldSpec(models=("folder",), users=0, groups=0, objects=1))
    cache.clear()
    outcomes = {}
    with library_settings(ANONYMOUS_USER_CACHE_TTL=ttl):
        for side in SIDES:
            first = side.utils.get_anonymous_user()
            assert first.pk == world.users[0]["pk"]
        world.delete_user(0)
        for side in SIDES:
            try:
                outcomes[side] = side.utils.get_anonymous_user().pk
            except Exception as exc:  # noqa: BLE001
                outcomes[side] = type(exc).__name__
    cache.clear()
    assert outcomes[GUARDIAN] == outcomes[WALLS]
    # Not cached: the missing row is noticed. Cached: the old row is served.
    assert outcomes[WALLS] == ("DoesNotExist" if ttl == 0 else world.users[0]["pk"])
