"""Seeded random sequences of operations, at volume."""

from __future__ import annotations

import pytest

from parity.conftest import SEED, scaled
from parity.harness import engine
from parity.harness.choosers import RandomChooser
from parity.harness.ops import OpGenerator
from parity.harness.probes import ProbeGenerator, full_battery
from parity.harness.world import MODEL_KEYS, WorldSpec

pytestmark = pytest.mark.django_db

EPISODES = scaled(40)
SHARDS = 8


def draw_spec(chooser: RandomChooser) -> WorldSpec:
    models = tuple(chooser.subset(list(MODEL_KEYS), 1, 3))
    return WorldSpec(
        models=models,
        users=chooser.integer(1, 3),
        groups=chooser.integer(0, 3),
        objects=chooser.integer(1, 4),
        key_offset=chooser.integer(0, 16),
    )


def episode(
    seed: str, *, length: int = 40, probes_per_step: int = 2, final_probes: int = 80
):
    chooser = RandomChooser(seed)
    spec = draw_spec(chooser)
    op_gen = OpGenerator(spec, chooser)
    probe_gen = ProbeGenerator(spec, chooser)
    ops = [op_gen.op() for _ in range(chooser.integer(5, length))]
    plan = [[probe_gen.probe() for _ in range(probes_per_step)] for _ in ops]
    # The complete battery is thousands of queries; an episode asks a fresh
    # sample of it. Over a run every question is asked many times over.
    battery = full_battery(spec)
    final = chooser.subset(battery, final_probes, final_probes)
    return engine.run(
        spec,
        ops,
        probes_after_each=lambda index, op: plan[index],
        final_probes=final,
        seed=seed,
    )


@pytest.mark.parametrize("shard", range(SHARDS))
def test_random_sequences_agree(shard):
    for number in range(shard, EPISODES * SHARDS, SHARDS):
        seed = f"{SEED}:{number}"
        failure = episode(seed)
        if failure is not None:
            pytest.fail(engine.shrink(failure).report(), pytrace=False)
