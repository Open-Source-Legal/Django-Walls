"""Walls that stand in nobody's way must change nothing.

Ethical walls are the one thing Walls adds to permission checks. The README
promises that with no walls *in the way* every answer is django-guardian's.
The other fuzzers show that for a database without walls; here the database
is full of them, none of which applies to the users, objects and moment
being asked about:

* switched off, expired, or not yet started - whoever and whatever they name;
* screens (``EXCLUDE``) around the very objects under test whose parties are
  other people, or nobody;
* walls scoped to single permissions, in all of the above.

The same sequences of operations then run through both libraries, and every
answer must still match - with enforcement on, with superusers exempt, and
with enforcement off.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import Group
from django.test import override_settings
from django.utils import timezone

from parity.conftest import SEED, scaled
from parity.harness import engine
from parity.harness.choosers import RandomChooser
from parity.harness.ops import OpGenerator
from parity.harness.probes import ProbeGenerator, lean_battery
from parity.harness.world import MODEL_KEYS, MODELS, World, WorldSpec, create_user
from walls import barriers
from walls.models import Wall
from walls.shortcuts import resolve_permissions

pytestmark = pytest.mark.django_db


def build_decoys(world: World, chooser: RandomChooser) -> int:
    """Surround the world with walls, none of which is in anybody's way."""
    stranger = create_user("parity-stranger")
    strangers = Group.objects.create(name="parity-strangers")
    stranger.groups.add(strangers)
    insiders = [world.user(i) for i in range(len(world.users))]
    insiders += [world.group(j) for j in range(len(world.groups))]
    objects = [
        world.obj(key, index)
        for key, rows in world.objects.items()
        for index in range(len(rows))
    ]
    now = timezone.now()
    built = 0
    for number in range(chooser.integer(3, 8)):
        some_objects = chooser.subset(objects, 1, 4) if objects else []
        scope = []
        if chooser.boolean(0.4) and world.objects:
            info = MODELS[chooser.choice(list(world.objects))]
            scope = resolve_permissions(
                f"parityapp.{code}"
                for code in chooser.subset(list(info.codenames), 1, 3)
                if code != "share"
            )
        reason = chooser.choice(
            ["inactive", "expired", "future", "strangers", "empty screen"]
        )
        fields: dict = {}
        kind = chooser.choice([Wall.Kind.EXCLUDE, Wall.Kind.INCLUDE])
        parties = chooser.subset(insiders, 0, 3)
        if reason == "inactive":
            fields["is_active"] = False
        elif reason == "expired":
            fields["expires_at"] = now - timedelta(days=1)
        elif reason == "future":
            fields["starts_at"] = now + timedelta(days=1)
        elif reason == "strangers":
            kind, parties = Wall.Kind.EXCLUDE, [chooser.choice([stranger, strangers])]
        else:
            kind, parties = Wall.Kind.EXCLUDE, []
        build = barriers.screen if kind == Wall.Kind.EXCLUDE else barriers.restrict
        build(f"decoy-{number}-{reason}", parties, some_objects, scope, **fields)
        built += 1
    return built


SETTINGS = [
    {},
    {"WALLS_SUPERUSER_BYPASSES_WALLS": True},
    {"WALLS_ENFORCE_WALLS": False},
]


@pytest.mark.parametrize(
    "settings_", SETTINGS, ids=["enforced", "superusers-exempt", "not-enforced"]
)
@pytest.mark.parametrize("shard", range(4))
def test_decoy_walls_change_no_answer(settings_, shard):
    with override_settings(**settings_):
        for number in range(shard, scaled(10) * 4, 4):
            seed = f"{SEED}:decoys:{number}"
            chooser = RandomChooser(seed)
            spec = WorldSpec(
                models=tuple(chooser.subset(list(MODEL_KEYS), 1, 2)),
                users=chooser.integer(1, 3),
                groups=chooser.integer(0, 2),
                objects=chooser.integer(1, 3),
                key_offset=chooser.integer(0, 16),
            )
            operations = OpGenerator(spec, chooser)
            questions = ProbeGenerator(spec, chooser)
            ops = [operations.op() for _ in range(chooser.integer(4, 25))]
            plan = [[questions.probe()] for _ in ops]
            walls_built = []
            failure = engine.run(
                spec,
                ops,
                probes_after_each=lambda index, op: plan[index],
                final_probes=lean_battery(spec),
                seed=seed,
                setup=lambda world: walls_built.append(build_decoys(world, chooser)),
            )
            assert walls_built and walls_built[0] >= 3
            if failure is not None:
                pytest.fail(failure.report(), pytrace=False)


def test_a_wall_that_is_in_the_way_is_noticed():
    """The control: one real wall, and the same harness reports it at once."""
    spec = WorldSpec(models=("folder",), users=1, groups=0, objects=1)
    ops = [("assign", ("s", "view_folder"), ("u", 1), ("o", "folder", 0))]

    def wall_off(world: World) -> None:
        barriers.screen("real", [world.user(1)], [world.obj("folder", 0)])

    assert engine.run(spec, ops, final_probes=lean_battery(spec)) is None
    failure = engine.run(spec, ops, final_probes=lean_battery(spec), setup=wall_off)
    assert failure is not None
    kinds = {disagreement.probe[0] for disagreement in failure.disagreements}
    # Checks, lists and reports all see the wall.
    assert {"checker", "gofu", "guwp"} <= kinds, kinds
    with override_settings(WALLS_ENFORCE_WALLS=False):
        assert (
            engine.run(spec, ops, final_probes=lean_battery(spec), setup=wall_off)
            is None
        )
