"""Property-based search: Hypothesis writes the sequences and shrinks them.

The seeded fuzzer in ``test_fuzz_sequences`` buys volume; this one buys
search. Hypothesis steers towards inputs it has not tried, and when the two
libraries disagree it reduces the sequence to the shortest it can find before
reporting it.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from parity.conftest import scaled
from parity.harness import engine
from parity.harness.choosers import HypothesisChooser
from parity.harness.ops import OpGenerator
from parity.harness.probes import ProbeGenerator, lean_battery
from parity.harness.sides import auto_prefetch
from parity.harness.world import MODEL_KEYS, WorldSpec

pytestmark = pytest.mark.django_db


def _spec(
    chooser: HypothesisChooser, models: tuple[str, ...] | None = None
) -> WorldSpec:
    if models is None:
        models = tuple(chooser.subset(list(MODEL_KEYS), 1, 2))
    return WorldSpec(
        models=models,
        users=chooser.integer(1, 2),
        groups=chooser.integer(0, 2),
        objects=chooser.integer(1, 3),
        key_offset=chooser.integer(0, 16),
    )


def _sequence(chooser: HypothesisChooser, spec: WorldSpec, longest: int) -> list:
    generator = OpGenerator(spec, chooser)
    return [generator.op() for _ in range(chooser.integer(1, longest))]


@settings(max_examples=scaled(150))
@given(st.data())
def test_any_sequence_leaves_both_libraries_in_agreement(data):
    chooser = HypothesisChooser(data)
    spec = _spec(chooser)
    ops = _sequence(chooser, spec, 12)
    failure = engine.run(spec, ops, final_probes=lean_battery(spec))
    assert failure is None, failure.report()


@settings(max_examples=scaled(150))
@given(st.data())
def test_any_question_gets_the_same_answer(data):
    """Short histories, then questions Hypothesis chooses - including the
    odd ones (sliced querysets, foreign codenames, deleted objects)."""
    chooser = HypothesisChooser(data)
    spec = _spec(chooser)
    ops = _sequence(chooser, spec, 8)
    probes = ProbeGenerator(spec, chooser)
    questions = [probes.probe() for _ in range(chooser.integer(1, 6))]
    failure = engine.run(spec, ops, final_probes=questions)
    assert failure is None, failure.report()


@pytest.mark.parametrize("key", MODEL_KEYS)
@settings(max_examples=scaled(40))
@given(data=st.data())
def test_each_storage_variant_on_its_own(key, data):
    """One model per run, so every kind of key and table gets full attention."""
    chooser = HypothesisChooser(data)
    spec = _spec(chooser, models=(key,))
    ops = _sequence(chooser, spec, 10)
    failure = engine.run(spec, ops, final_probes=lean_battery(spec))
    assert failure is None, failure.report()


@settings(max_examples=scaled(60))
@given(st.data())
def test_any_sequence_with_auto_prefetch(data):
    chooser = HypothesisChooser(data)
    spec = _spec(chooser)
    ops = _sequence(chooser, spec, 10)
    with auto_prefetch():
        failure = engine.run(spec, ops, final_probes=lean_battery(spec))
    assert failure is None, failure.report()
