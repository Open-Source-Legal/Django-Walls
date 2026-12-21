"""``clean_orphan_obj_perms``: the same rows go, however the run is batched."""

from __future__ import annotations

import io
import itertools

import pytest
from django.core.management import call_command
from django.db import transaction

from parity.conftest import SEED, scaled
from parity.harness import ops as ops_module
from parity.harness.choosers import RandomChooser
from parity.harness.ops import opening_moves
from parity.harness.probes import stored_rows
from parity.harness.sides import GUARDIAN, SIDES, WALLS
from parity.harness.world import World, WorldSpec

pytestmark = pytest.mark.django_db

SPEC = WorldSpec(
    models=("folder", "doc", "label", "ledger", "case"), users=2, groups=2, objects=4
)


def a_world_with_orphans(seed: str) -> World:
    """Grants on generic and direct tables, then some of the objects deleted."""
    chooser = RandomChooser(seed)
    world = World.build(SPEC)
    history = opening_moves(SPEC, chooser, chooser.integer(10, 45))
    for key in SPEC.models:
        for index in chooser.subset(list(range(SPEC.objects)), 0, 3):
            history.append(("del_obj", key, index))
    if chooser.boolean(0.3):
        history.append(("rev_obj", "label", 0))  # a key that comes back is no orphan
    for op in history:
        outcomes = ops_module.apply(world, op)
        assert outcomes is None or outcomes[0] == outcomes[1], (op, outcomes)
    assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world)
    return world


ARGUMENTS = [
    {},
    {"batch_size": 1},
    {"batch_size": 2},
    {"batch_size": 3},
    {"batch_size": 7},
    {"batch_size": 1000},
    {"batch_size": 2, "max_batches": 1},
    {"batch_size": 3, "max_batches": 2},
    {"batch_size": 2, "skip_batches": 1},
    {"batch_size": 3, "skip_batches": 2},
    {"batch_size": 2, "skip_batches": 3, "max_batches": 2},
    {"batch_size": 5, "skip_batches": 1, "max_batches": 1},
    {"batch_size": 4, "skip_batches": 100},
    # Without a batch size there are no batches to count or skip.
    {"skip_batches": 1},
    {"max_batches": 1, "skip_batches": 2},
    {"max_duration_secs": 60},
    {"batch_size": 2, "max_duration_secs": 60},
]


@pytest.mark.parametrize(
    "arguments",
    ARGUMENTS,
    ids=lambda a: ",".join(f"{k}={v}" for k, v in a.items()) or "defaults",
)
def test_the_same_rows_are_removed(arguments):
    removed_something = False
    for number in range(scaled(12)):
        with transaction.atomic():
            world = a_world_with_orphans(f"{SEED}:orphans:{number}")
            before = len(stored_rows(GUARDIAN, world))
            counts = [side.utils.clean_orphan_obj_perms(**arguments) for side in SIDES]
            assert counts[0] == counts[1], (number, arguments, counts)
            assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world), (
                number,
                arguments,
            )
            assert before - len(stored_rows(WALLS, world)) == counts[1]
            removed_something |= counts[1] > 0
            transaction.set_rollback(True)
    if arguments.get("skip_batches", 0) < 100:
        assert removed_something, "no world had an orphan to remove"


def test_resuming_in_steps_removes_what_one_run_removes():
    """Run to the end one batch at a time, skipping what is already done."""
    for number in range(scaled(8)):
        totals = {}
        for side in SIDES:
            with transaction.atomic():
                world = a_world_with_orphans(f"{SEED}:resume:{number}")
                total, skip = 0, 0
                for _ in range(200):
                    removed = side.utils.clean_orphan_obj_perms(
                        batch_size=3, max_batches=1, skip_batches=skip
                    )
                    total += removed
                    if removed == 0:
                        skip += 1  # nothing shifted: move on to the next batch
                remaining = stored_rows(side, world)
                side.utils.clean_orphan_obj_perms()
                assert (
                    stored_rows(side, world) == remaining
                ), "a resumed run left orphans behind"
                totals[side] = total
                transaction.set_rollback(True)
        assert totals[GUARDIAN] == totals[WALLS], number


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"batch_size": 2},
        {"batch_size": 3, "max_batches": 1},
        {"batch_size": 2, "skip_batches": 1},
    ],
    ids=str,
)
def test_management_command(options):
    from guardian.management.commands import clean_orphan_obj_perms as guardian_command

    from walls.management.commands import clean_orphan_obj_perms as walls_command

    output = {}
    with transaction.atomic():
        world = a_world_with_orphans(f"{SEED}:command")
        for side, module in ((GUARDIAN, guardian_command), (WALLS, walls_command)):
            stream = io.StringIO()
            call_command(module.Command(), stdout=stream, **options)
            output[side] = stream.getvalue()
        assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world)
        transaction.set_rollback(True)
    assert output[GUARDIAN] == output[WALLS]
    assert output[WALLS].startswith("Removed ")


def test_direct_tables_never_hold_orphans():
    with transaction.atomic():
        world = a_world_with_orphans(f"{SEED}:direct")
        for side in SIDES:
            side.utils.clean_orphan_obj_perms()
            rows = stored_rows(side, world)
            alive = {
                str(record["pk"]) for record in world.objects["case"] if record["alive"]
            }
            direct = [row for row in rows if row[0] == "direct"]
            assert all(row[5] in alive for row in direct)
        transaction.set_rollback(True)
