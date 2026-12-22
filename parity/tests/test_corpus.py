"""Replays every sequence in ``parity/corpus/``: disagreements found before
must stay fixed."""

from __future__ import annotations

from pathlib import Path

import pytest

from parity.harness import engine
from parity.harness.probes import lean_battery

pytestmark = pytest.mark.django_db

CORPUS = sorted((Path(__file__).resolve().parents[1] / "corpus").glob("*.json"))


def test_the_corpus_is_there():
    assert len(CORPUS) >= 8


@pytest.mark.parametrize("path", CORPUS, ids=lambda path: path.stem)
def test_recorded_sequence_agrees(path):
    spec, ops, probes = engine.load_case(path.read_text())
    failure = engine.run(spec, ops, final_probes=[*probes, *lean_battery(spec)])
    if failure is not None:
        pytest.fail(failure.report(), pytrace=False)


@pytest.mark.parametrize("path", CORPUS, ids=lambda path: path.stem)
def test_recorded_sequence_does_something(path):
    """A replay that is skipped or steered around entirely proves nothing."""
    from django.db import transaction

    from parity.harness import ops as ops_module
    from parity.harness.world import World

    spec, ops, _ = engine.load_case(path.read_text())
    with transaction.atomic():
        world = World.build(spec)
        applied = [ops_module.apply(world, op) for op in ops]
        transaction.set_rollback(True)
    compared = [outcome for outcome in applied if outcome is not None]
    shared = [op for op in ops if op[0] in ops_module.SHARED_OPS]
    assert len(compared) + len(shared) == len(ops), "an operation was skipped"
    assert compared, "nothing went through the libraries"
