"""Running a sequence of operations against both libraries.

:func:`run` builds a world, applies operations and asks probes, and returns
the first :class:`Failure`: either an operation the two libraries answered
differently, or a probe. Everything happens inside a transaction that is
rolled back, so runs are independent and a failing sequence can be replayed
from scratch as often as shrinking needs.

:func:`shrink` reduces a failing sequence to a small one that still fails, and
:meth:`Failure.report` prints it as a script that can be pasted into
``parity/corpus/`` to keep it as a regression test.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from django.db import transaction

from parity.harness import ops as ops_module
from parity.harness.probes import Disagreement, Probe, compare, compare_all
from parity.harness.world import World, WorldSpec

Op = tuple

#: How much work a run did, for the summary pytest prints at the end.
TALLY = {"episodes": 0, "operations": 0, "questions": 0}


@dataclass
class Failure:
    """The first point at which the two libraries parted ways."""

    spec: WorldSpec
    ops: list[Op]
    #: Index of the operation after which the disagreement showed.
    step: int
    #: ``("op", guardian outcome, walls outcome)`` or the probe disagreements.
    kind: str
    outcomes: tuple[Any, Any] | None = None
    disagreements: list[Disagreement] = field(default_factory=list)
    seed: Any = None

    @property
    def probes(self) -> list[Probe]:
        return [d.probe for d in self.disagreements]

    def signature(self) -> tuple:
        """What kind of failure this is, for telling shrink candidates apart."""
        if self.kind == "op":
            return ("op", self.ops[self.step][0])
        return ("probe", tuple(sorted({d.probe[0] for d in self.disagreements})))

    def report(self) -> str:
        lines = ["django-guardian and Walls disagree."]
        if self.seed is not None:
            lines.append(f"seed: {self.seed!r}")
        lines.append(f"world: {self.spec!r}")
        lines.append(f"after {self.step + 1} operation(s):")
        for index, op in enumerate(self.ops[: self.step + 1]):
            lines.append(f"  {index:>3}  {op!r}")
        if self.kind == "op":
            assert self.outcomes is not None
            lines.append("the last operation answered differently:")
            lines.append(f"    guardian {self.outcomes[0]!r}")
            lines.append(f"    walls    {self.outcomes[1]!r}")
        else:
            lines.append(f"{len(self.disagreements)} probe(s) answered differently:")
            for disagreement in self.disagreements[:6]:
                lines.append(disagreement.detail())
            if len(self.disagreements) > 6:
                lines.append(f"  ... and {len(self.disagreements) - 6} more")
        lines.append("to keep as a regression test, save under parity/corpus/:")
        lines.append(self.to_json())
        return "\n".join(lines)

    def to_json(self) -> str:
        return json.dumps(
            {
                "spec": asdict(self.spec),
                "ops": self.ops[: self.step + 1],
                "probes": self.probes[:6],
            },
            ensure_ascii=False,
        )


def _tuplify(value: Any) -> Any:
    """JSON gives lists back; operations and probes are tuples."""
    if isinstance(value, list):
        return tuple(_tuplify(item) for item in value)
    return value


def load_case(text: str) -> tuple[WorldSpec, list[Op], list[Probe]]:
    """Read back what :meth:`Failure.to_json` wrote."""
    data = json.loads(text)
    spec = WorldSpec(**{**data["spec"], "models": tuple(data["spec"]["models"])})
    return (
        spec,
        [_tuplify(op) for op in data["ops"]],
        [_tuplify(probe) for probe in data.get("probes", [])],
    )


ProbePlan = Callable[[int, Op], Iterable[Probe]]


def run(
    spec: WorldSpec,
    ops: Sequence[Op],
    *,
    probes_after_each: ProbePlan | None = None,
    final_probes: Iterable[Probe] = (),
    seed: Any = None,
    setup: Callable[[World], None] | None = None,
) -> Failure | None:
    """Apply ``ops`` in a fresh world. Returns the first failure, or ``None``.

    Parameters:
        probes_after_each: called with ``(index, op)``; the probes it returns
            are asked right after that operation.
        final_probes: asked once every operation has been applied.
        setup: called with the new world before the first operation.
    """
    ops = list(ops)
    failure: Failure | None = None
    TALLY["episodes"] += 1
    with transaction.atomic():
        world = World.build(spec)
        if setup is not None:
            setup(world)
        for index, op in enumerate(ops):
            TALLY["operations"] += 1
            outcomes = ops_module.apply(world, op)
            if outcomes is not None and outcomes[0] != outcomes[1]:
                failure = Failure(spec, ops, index, "op", outcomes=outcomes, seed=seed)
                break
            # The stored grants are compared after every operation: a write
            # that went wrong is caught where it happened, not when a later
            # read trips over it.
            wanted = [("rows",)]
            if probes_after_each is not None:
                wanted.extend(probes_after_each(index, op))
            TALLY["questions"] += len(wanted)
            found = compare_all(world, wanted)
            if found:
                failure = Failure(
                    spec, ops, index, "probe", disagreements=found, seed=seed
                )
                break
        else:
            final_probes = list(final_probes)
            TALLY["questions"] += len(final_probes)
            found = compare_all(world, final_probes)
            if found:
                failure = Failure(
                    spec, ops, len(ops) - 1, "probe", disagreements=found, seed=seed
                )
        transaction.set_rollback(True)
    return failure


def reproduces(spec: WorldSpec, ops: Sequence[Op], failure: Failure) -> Failure | None:
    """Does ``ops`` still fail the way ``failure`` did?"""
    if failure.kind == "op":
        again = run(spec, ops)
        if again is None or again.kind != "op":
            return None
        same_call = again.ops[again.step][0] == failure.ops[failure.step][0]
        return again if same_call else None
    again = run(spec, ops, final_probes=failure.probes)
    if again is not None and again.kind == "probe":
        return again
    return None


def shrink(failure: Failure, *, budget: int = 400) -> Failure:
    """A shorter sequence that fails the same way (delta debugging).

    Removes ever smaller chunks of operations for as long as the failure
    keeps reproducing from a clean world, then keeps a single probe.
    """
    spec = failure.spec
    best = reproduces(spec, failure.ops[: failure.step + 1], failure)
    if best is None:  # not reproducible from a clean world: report as found
        return failure
    ops = best.ops[: best.step + 1]
    runs = 1
    chunk = max(len(ops) // 2, 1)
    while runs < budget:
        index = 0
        removed = False
        while index < len(ops) and runs < budget:
            candidate = ops[:index] + ops[index + chunk :]
            runs += 1
            again = reproduces(spec, candidate, best) if candidate else None
            if again is not None:
                best, removed = again, True
                ops = candidate[: again.step + 1]
            else:
                index += chunk
        if chunk == 1 and not removed:
            break
        if chunk > 1:
            chunk //= 2
    best.ops = ops
    best.step = len(ops) - 1
    best.seed = failure.seed
    if best.kind == "probe" and len(best.disagreements) > 1:
        best.disagreements = best.disagreements[:1]
    return best


def check(world: World, probes: Iterable[Probe]) -> list[Disagreement]:
    """Ask ``probes`` of a world built elsewhere (for hand-written tests)."""
    return compare_all(world, probes)


def agree(world: World, probe: Probe) -> bool:
    return compare(world, probe) is None
