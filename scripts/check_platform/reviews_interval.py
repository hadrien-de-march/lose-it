"""The exact (Garwood) interval of a per-review finding rate, so that a small sample alone is no alarm.

One review can carry several findings, so the count over ``n`` reviews is read as Poisson and its exact central
interval is divided by ``n``: the lower bound solves P(X >= count) = tail and the upper one P(X <= count) = tail, with
tail = (1 - confidence) / 2. At 95 %, 7 findings over 25 reviews give 0.113..0.577.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

_STEPS = 200


@dataclass(frozen=True)
class RateInterval:
    """``count`` findings over ``reviews`` reviews: the rate and the interval it is graded by."""

    count: int
    reviews: int
    low: float
    high: float
    confidence: float

    @property
    def rate(self) -> float:
        return self.count / self.reviews

    def below(self, bound: float) -> bool:
        """The whole interval lies under ``bound``."""
        return self.high < bound

    def above(self, bound: float) -> bool:
        """The whole interval lies over ``bound``."""
        return self.low > bound

    def text(self, *bounds: float) -> str:
        """The interval in words; ``bounds`` are the values it is graded against."""
        return f"{self.confidence * 100:g} % interval {_shown(self.low, bounds)}..{_shown(self.high, bounds)}"


def _shown(value: float, bounds: Sequence[float]) -> str:
    """``value`` with three decimals, or with as many as show on which side of a bound it lies."""
    digits = 3
    while digits < 12 and any(value != bound and round(value, digits) == bound for bound in bounds):
        digits += 1
    return f"{value:.{digits}f}"


def _poisson_cdf(count: int, mean: float) -> float:
    """P(X <= count) for a Poisson ``mean`` over 0, in log space so that a large mean never underflows a term to 0."""
    log_mean = math.log(mean)
    return math.fsum(math.exp(i * log_mean - mean - math.lgamma(i + 1)) for i in range(count + 1))


def _mean_at(count: int, target: float) -> float:
    """The mean at which P(X <= count) is ``target``, by bisection: that probability falls as the mean grows."""
    low, high = 0.0, count + 20.0 * math.sqrt(count + 1) + 20.0
    for _ in range(_STEPS):
        middle = (low + high) / 2.0
        if _poisson_cdf(count, middle) > target:
            low = middle
        else:
            high = middle
        if high - low <= 1e-12 * max(1.0, high):
            break
    return (low + high) / 2.0


def rate_interval(count: int, reviews: int, confidence: float) -> RateInterval:
    """The rate of ``count`` findings over ``reviews`` reviews with its exact interval at ``confidence``."""
    if count < 0 or reviews <= 0 or not 0.0 < confidence < 1.0:
        raise ValueError(f"rate_interval: need count >= 0, reviews > 0 and a confidence between 0 and 1, got {count}, "
                         f"{reviews} and {confidence}")
    tail = (1.0 - confidence) / 2.0
    low = 0.0 if count == 0 else _mean_at(count - 1, 1.0 - tail)
    return RateInterval(count, reviews, low / reviews, _mean_at(count, tail) / reviews, confidence)
