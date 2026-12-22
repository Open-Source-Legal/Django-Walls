"""Configuration shared by the guardian-parity suite.

Volume is set from the environment so the same tests serve as a quick check
and as a long soak:

``PARITY_SCALE``   multiplies the number of fuzz episodes and Hypothesis
                   examples (default ``1``; CI's nightly soak uses more).
``PARITY_SEED``    base seed of the seeded fuzzers (default ``0``; set it to
                   anything to explore different sequences).
"""

from __future__ import annotations

import os

import pytest
from hypothesis import HealthCheck, settings

SCALE = float(os.environ.get("PARITY_SCALE", "1"))
SEED = os.environ.get("PARITY_SEED", "0")


def scaled(count: int, minimum: int = 1) -> int:
    return max(int(count * SCALE), minimum)


settings.register_profile(
    "parity",
    deadline=None,
    # A fixed derivation keeps CI reproducible; PARITY_SEED moves the search.
    derandomize=SEED == "0",
    database=None,
    print_blob=True,
    suppress_health_check=list(HealthCheck),
)
settings.load_profile("parity")


@pytest.fixture(autouse=True)
def _clean_caches():
    """Process-level lookup caches must not carry over between tests."""
    from guardian.shortcuts import clear_ct_cache as clear_guardian

    from walls import registry
    from walls.shortcuts import clear_ct_cache as clear_walls

    registry.clear()
    clear_guardian()
    clear_walls()
    yield


# ------------------------------------------------------------------ summary
def pytest_sessionfinish(session):
    """Workers hand their tallies to the controller (pytest-xdist)."""
    from parity.harness.engine import TALLY

    output = getattr(session.config, "workeroutput", None)
    if output is not None:
        output["parity_tally"] = dict(TALLY)


def pytest_testnodedown(node, error):
    from parity.harness.engine import TALLY

    for name, count in (
        getattr(node, "workeroutput", {}).get("parity_tally", {}).items()
    ):
        TALLY[name] += count


def pytest_terminal_summary(terminalreporter):
    from django.db import connection

    from parity.harness.engine import TALLY

    if not TALLY["episodes"]:
        return
    terminalreporter.write_sep("-", "guardian parity")
    terminalreporter.write_line(
        f"{TALLY['episodes']:,} histories, {TALLY['operations']:,} operations and "
        f"{TALLY['questions']:,} questions put to both libraries on {connection.vendor} "
        f"(PARITY_SCALE={SCALE:g}, PARITY_SEED={SEED})."
    )
