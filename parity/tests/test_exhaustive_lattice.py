"""Every combination of the ways a permission can be held, exhaustively.

Random search is good at the unexpected and bad at guarantees. This module
gives the guarantee for the heart of the matter: one user, one group, one
object, two permissions. A permission can reach the user

* as a direct grant on the object,
* as a grant to a group - if the user is a member,
* as a model-level permission of the user,
* as a model-level permission of the group,

and the user may be a superuser, or inactive. That is a handful of bits. The
tests walk *all* their combinations in Gray-code order (one library call per
step, so every transition is exercised too) and after each step ask every
question under every combination of the switches the read APIs take.

A second object carries fixed grants and must never be affected by what
happens to the first.
"""

from __future__ import annotations

import itertools

import pytest

from parity.conftest import SCALE
from parity.harness import engine
from parity.harness.probes import ALL_FLAGS, Probe
from parity.harness.sides import auto_prefetch
from parity.harness.world import APP, MODEL_KEYS, MODELS, WorldSpec

pytestmark = pytest.mark.django_db

USER, GROUP, OBJECT, BYSTANDER = 1, 0, 0, 1


def _switches(key: str) -> list:
    """One entry per bit: a function from on/off to the operation that sets it."""
    info = MODELS[key]
    view, change = info.codenames[3], info.codenames[1]
    target = ("o", key, OBJECT)

    def grant(perm: str, ident: tuple, where: tuple):
        return lambda on: ("assign" if on else "remove", ("s", perm), ident, where)

    return [
        ("user holds view", grant(view, ("u", USER), target)),
        ("group holds view", grant(view, ("g", GROUP), target)),
        ("user is a member", lambda on: ("member", USER, GROUP, on)),
        ("user holds change", grant(change, ("u", USER), target)),
        ("group holds change", grant(change, ("g", GROUP), target)),
        ("user holds view model-wide", grant(f"{APP}.{view}", ("u", USER), ("none",))),
        (
            "group holds change model-wide",
            grant(f"{APP}.{change}", ("g", GROUP), ("none",)),
        ),
        ("user is a superuser", lambda on: ("flag", USER, "is_superuser", on)),
        ("user is inactive", lambda on: ("flag", USER, "is_active", not on)),
    ]


def _gray_walk(switches: list) -> list:
    """Operations that visit every combination, flipping one bit per step."""
    state = [False] * len(switches)
    walk = []
    for step in range(1, 2 ** len(switches)):
        bit = (step & -step).bit_length() - 1
        state[bit] = not state[bit]
        walk.append(switches[bit][1](state[bit]))
    return walk


def _questions(
    key: str, *, flag_sets=ALL_FLAGS, parts=("lists", "objects")
) -> list[Probe]:
    """Everything the read APIs can be asked about the two permissions.

    ``lists`` are ``get_objects_for_user`` / ``get_objects_for_group`` under
    every given combination of their switches; ``objects`` is everything
    that is asked about one object.
    """
    info = MODELS[key]
    view, change = info.codenames[3], info.codenames[1]
    klass = ("model", key)
    perm_sets = [("many", ()), ("one", view), ("one", change), ("many", (view, change))]
    onlys = (None, (), (view,), (view, change))
    probes: list[Probe] = []
    if "lists" in parts:
        for perms in perm_sets:
            for flags in flag_sets:
                probes.append(("gofu", ("u", USER), perms, klass, flags, "keys"))
            for any_perm, accept_global in itertools.product((False, True), repeat=2):
                probes.append(
                    ("gofg", GROUP, perms, klass, any_perm, accept_global, "keys")
                )
    if "objects" in parts:
        for index in (OBJECT, BYSTANDER):
            target = ("o", key, index)
            probes += [("perms", ("u", USER), target), ("perms", ("g", GROUP), target)]
            probes += [
                ("backend", ("u", USER), target),
                ("django", ("u", USER), target),
            ]
        for ident in (("u", USER), ("g", GROUP)):
            probes.append(("checker", ident, key, (), "none"))
            probes.append(("checker", ident, key, (), "all"))
        target = ("o", key, OBJECT)
        for attach, superusers, group_users in itertools.product(
            (False, True), repeat=3
        ):
            for only in onlys:
                probes.append(("guwp", target, attach, superusers, group_users, only))
        for attach in (False, True):
            for only in onlys:
                probes.append(("ggwp", target, attach, only))
    return probes


def _bystander_grants(key: str) -> list:
    info = MODELS[key]
    view, change = info.codenames[3], info.codenames[1]
    other = ("o", key, BYSTANDER)
    return [
        ("assign", ("s", change), ("u", USER), other),
        ("assign", ("s", view), ("g", GROUP), other),
    ]


def _walk(key: str, switches: list, **questions):
    spec = WorldSpec(models=(key,), users=1, groups=1, objects=2)
    opening = _bystander_grants(key)
    walk = opening + _gray_walk(switches)
    asked = _questions(key, **questions)
    failure = engine.run(spec, walk, probes_after_each=lambda index, op: asked)
    if failure is not None:
        pytest.fail(engine.shrink(failure, budget=150).report(), pytrace=False)
    return len(walk) - len(opening) + 1


#: One model for each way grants are stored and keyed.
REPRESENTATIVES = ("case", "folder", "doc", "hybrid")
FEW_FLAGS = [
    ALL_FLAGS[0],
    ALL_FLAGS[-1],
    (True, False, True, True),
    (True, True, False, True),
]


def models(quick: tuple, full: tuple = MODEL_KEYS) -> tuple:
    """Which models a test covers at the current ``PARITY_SCALE``.

    Below 1 (the per-push CI run) the ``quick`` ones; at 1 the ``full`` ones;
    from 2 (the nightly soak) nothing is sampled and every model gets every
    test.
    """
    if SCALE >= 2:
        return MODEL_KEYS
    return quick if SCALE < 1 else full


@pytest.mark.parametrize("key", models(REPRESENTATIVES))
def test_every_grant_combination_object_by_object(key):
    """What can be asked about one object - checks, checkers, backends, who
    holds what - depends on five things: the two direct grants, the two group
    grants and the membership. All 32 combinations."""
    switches = _switches(key)[:5]
    assert _walk(key, switches, parts=("objects",)) == 32


@pytest.mark.parametrize("key", models(("folder",), ("case", "folder")))
def test_every_grant_combination_under_every_switch(key):
    """The lists also depend on model-level permissions: seven bits, 128
    states, and in each one ``get_objects_for_user`` under all 16
    combinations of use_groups, any_perm, with_superuser and
    accept_global_perms, for no, one and both permissions."""
    switches = _switches(key)[:7]
    assert _walk(key, switches, flag_sets=ALL_FLAGS, parts=("lists",)) == 128


@pytest.mark.parametrize(
    "key",
    models(
        ("case", "doc"), tuple(k for k in MODEL_KEYS if k not in ("case", "folder"))
    ),
)
def test_every_grant_combination_under_some_switches(key):
    """The same 128 states on models whose SQL differs (keys, tables) but
    whose rule does not: four combinations of the switches."""
    if SCALE >= 2:
        pytest.skip("covered by test_every_grant_combination_under_every_switch")
    switches = _switches(key)[:7]
    assert _walk(key, switches, flag_sets=FEW_FLAGS, parts=("lists",)) == 128


@pytest.mark.parametrize("key", models(("folder",), ("case", "folder")))
def test_every_grant_combination_for_superusers_and_inactive_users(key):
    """Superuser and inactive change which code answers. Five grant bits
    under all four combinations of the two flags: 128 states."""
    switches = _switches(key)
    chosen = [switches[0], switches[1], switches[2], switches[5], switches[4]]
    flag_sets = FEW_FLAGS if SCALE >= 1 else FEW_FLAGS[:2]
    assert _walk(key, [*chosen, *switches[7:]], flag_sets=flag_sets) == 128


def test_all_nine_bits_at_once():
    """Nothing held back: 512 states on generic storage, the lists asked
    under the defaults and their opposites."""
    if SCALE < 1:
        pytest.skip("needs PARITY_SCALE >= 1")
    flags = [(True, False, True, True), (False, True, True, False)]
    assert _walk("doc", _switches("doc"), flag_sets=flags, parts=("lists",)) == 512


@pytest.mark.parametrize("key", models(("case",), ("case", "folder")))
def test_every_grant_combination_with_auto_prefetch(key):
    """AUTO_PREFETCH changes how a checker learns what it knows, so it is
    the per-object questions that are asked again."""
    switches = _switches(key)[:5]
    with auto_prefetch():
        assert _walk(key, switches, parts=("objects",)) == 32
