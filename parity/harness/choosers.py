"""Sources of choices for the generators.

The same generator code is driven two ways: by a seeded ``random.Random`` for
volume, and by Hypothesis for coverage-guided search with shrinking.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from typing import Any


class RandomChooser:
    """Seeded pseudo-random choices: fast, reproducible from the seed."""

    def __init__(self, seed: Any) -> None:
        self.rng = random.Random(seed)

    def choice(self, options: Sequence[Any]) -> Any:
        return options[self.rng.randrange(len(options))]

    def weighted(self, options: Sequence[tuple[Any, int]]) -> Any:
        values = [value for value, _ in options]
        weights = [weight for _, weight in options]
        return self.rng.choices(values, weights)[0]

    def integer(self, low: int, high: int) -> int:
        return self.rng.randint(low, high)

    def boolean(self, chance: float = 0.5) -> bool:
        return self.rng.random() < chance

    def subset(
        self, options: Sequence[Any], low: int = 0, high: int | None = None
    ) -> list:
        high = len(options) if high is None else min(high, len(options))
        low = min(low, high)
        return self.rng.sample(list(options), self.rng.randint(low, high))


class HypothesisChooser:
    """Choices drawn from a Hypothesis ``data`` object, so they shrink.

    Hypothesis shrinks towards the first option, the lower integer and the
    shorter list; the generators list the plainest option first.
    """

    def __init__(self, data: Any) -> None:
        from hypothesis import strategies as st

        self.data = data
        self.st = st

    def choice(self, options: Sequence[Any]) -> Any:
        return options[self.data.draw(self.st.integers(0, len(options) - 1))]

    def weighted(self, options: Sequence[tuple[Any, int]]) -> Any:
        # Weights only matter for volume runs; here every option is equally
        # reachable and Hypothesis decides where to look.
        return self.choice([value for value, _ in options])

    def integer(self, low: int, high: int) -> int:
        return self.data.draw(self.st.integers(low, high))

    def boolean(self, chance: float = 0.5) -> bool:
        return self.data.draw(self.st.booleans())

    def subset(
        self, options: Sequence[Any], low: int = 0, high: int | None = None
    ) -> list:
        high = len(options) if high is None else min(high, len(options))
        low = min(low, high)
        indexes = self.data.draw(
            self.st.lists(
                self.st.integers(0, len(options) - 1),
                min_size=low,
                max_size=high,
                unique=True,
            )
        )
        return [options[index] for index in indexes]
