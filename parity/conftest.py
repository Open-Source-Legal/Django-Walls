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
