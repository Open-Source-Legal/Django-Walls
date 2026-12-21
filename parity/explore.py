"""Explore for disagreements and group what turns up.

    python -m parity.explore --episodes 500 --seed anything

The test-suite stops at the first disagreement. This tool keeps going: it
runs seeded episodes, shrinks every failure and prints one example per
distinct kind, which is the quickest way to see everything a change broke.
It builds its own test database (SQLite in memory, or
``WALLS_TEST_DATABASE_URL``) and leaves nothing behind.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import defaultdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--episodes", type=int, default=200)
    parser.add_argument("--seed", default="explore")
    parser.add_argument("--length", type=int, default=40)
    parser.add_argument("--no-shrink", action="store_true")
    parser.add_argument("--shrink-budget", type=int, default=120)
    parser.add_argument("--auto-prefetch", action="store_true")
    options = parser.parse_args(argv)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "parity.settings")
    import django

    django.setup()
    from django.test.utils import setup_databases, teardown_databases

    from parity.harness import engine
    from parity.harness.sides import auto_prefetch
    from parity.tests.test_fuzz_sequences import episode

    databases = setup_databases(verbosity=0, interactive=False)
    groups: dict[tuple, list] = defaultdict(list)
    started = time.monotonic()
    try:
        with auto_prefetch(options.auto_prefetch):
            for number in range(options.episodes):
                seed = f"{options.seed}:{number}"
                failure = episode(seed, length=options.length)
                if failure is None:
                    continue
                if not options.no_shrink:
                    failure = engine.shrink(failure, budget=options.shrink_budget)
                groups[_signature(failure)].append(failure)
    finally:
        teardown_databases(databases, verbosity=0)

    elapsed = time.monotonic() - started
    failed = sum(len(found) for found in groups.values())
    print(
        f"{options.episodes} episodes in {elapsed:.1f}s: {failed} failed, {len(groups)} kind(s)"
    )
    for signature, found in sorted(groups.items(), key=lambda item: -len(item[1])):
        print("=" * 78)
        print(f"{len(found)} x {signature!r}")
        print(min(found, key=lambda f: len(f.ops)).report())
    return 1 if groups else 0


def _signature(failure) -> tuple:
    if failure.kind == "op":
        op = failure.ops[failure.step]
        shape = tuple(
            part[0] if isinstance(part, tuple) and part else part for part in op[:5]
        )
        return ("op", shape, repr(failure.outcomes))
    disagreement = failure.disagreements[0]
    return (
        "probe",
        disagreement.probe[0],
        failure.ops[failure.step][0] if failure.ops else None,
    )


if __name__ == "__main__":
    sys.exit(main())
