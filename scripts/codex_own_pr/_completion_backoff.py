"""Overflow-safe capped retry arithmetic shared by completion paths."""

from __future__ import annotations


def capped_backoff(count: int, interval: int, maximum_exponent: int, cap: float) -> float:
    exponent = min(max(0, count - 1), maximum_exponent)
    raw = float(interval) * float(2 ** exponent)
    return float(min(raw, cap))
