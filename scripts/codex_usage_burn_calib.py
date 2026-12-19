"""Fit account/model-specific token costs to direct weekly readings, never Claude's weights.

Each feature is (model, token class). Input excludes cached input; output already
includes reasoning. Coefficients have units weekly percentage points / token.
Rank-deficient, negative, or insufficient fits are rejected, not guessed. RMS
is an in-sample residual, not a bound on future error or server quantization.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

KINDS = ("input", "cache_read", "output", "cache_write")
INTERVAL_SECONDS = 600
RESET_JITTER_SECONDS = 60  # observed CLI readings for one reset differ by a few seconds


def features(row: dict) -> dict[str, float]:
    """Model-specific token-class features, without double-counting subsets."""
    return {str(row["model"]) + "/" + key: float(row[key]) for key in KINDS if row[key]}


class UncoveredInterval(ValueError):
    """A server reading proves spend that the configured transcripts cannot explain."""


def interval_totals(rows: list[dict], previous: dict, point: dict) -> dict[str, float]:
    """Keep evidence of missing consumption rather than silently dropping its interval."""
    total: dict[str, float] = defaultdict(float)
    for row in rows:
        if previous["at"] < row["at"] <= point["at"]:
            for key, value in features(row).items():
                total[key] += value
    movement = point["used_percent"] - previous["used_percent"]
    if not total and movement > 0:
        start, end = (datetime.fromtimestamp(p["at"], ZoneInfo("Europe/Paris")).isoformat() for p in (previous, point))
        raise UncoveredInterval(
            f"uncovered weekly movement +{movement:g} percentage points in ({start}, {end}]; no token features"
        )
    return dict(total)


class ContradictoryReading(ValueError):
    """Two observations of the same weekly window cannot support one conversion."""


def reading_provenance(point: dict) -> str:
    """Name the direct observation, time, source and original record."""
    at = datetime.fromtimestamp(point["at"], ZoneInfo("Europe/Paris")).isoformat()
    return (
        f"{point['used_percent']:g}% at {at} "
        f"[{point.get('source', 'unknown source')}: {point.get('where', 'unknown provenance')}]"
    )


def validate_coverage(rows: list[dict], readings: list[dict]) -> None:
    """Validate each weekly window even when another window's observations intervene."""
    previous_by_reset = {}
    for point in sorted(readings, key=lambda r: r["at"]):
        reset = next(
            (key for key in previous_by_reset if abs(key - point["resets_at"]) <= RESET_JITTER_SECONDS),
            point["resets_at"],
        )
        previous = previous_by_reset.get(reset)
        if previous is not None:
            if point["used_percent"] < previous["used_percent"]:
                raise ContradictoryReading(
                    "decreasing weekly reading within the same reset window: "
                    f"{reading_provenance(previous)} -> {reading_provenance(point)}"
                )
            if point["used_percent"] > previous["used_percent"]:
                interval_totals(rows, previous, point)
        previous_by_reset[reset] = point


def intervals(rows: list[dict], readings: list[dict]) -> list[tuple[dict[str, float], float]]:
    """Nonoverlapping >=10 minute intervals, bounded by monotonic readings of one weekly window."""
    validate_coverage(rows, readings)
    pairs, previous = [], None
    for point in sorted(readings, key=lambda r: r["at"]):
        if previous is None or abs(point["resets_at"] - previous["resets_at"]) > RESET_JITTER_SECONDS:
            previous = point
            continue
        if point["at"] - previous["at"] < INTERVAL_SECONDS:
            continue
        total = interval_totals(rows, previous, point)
        if total:
            pairs.append((dict(total), point["used_percent"] - previous["used_percent"]))
        previous = point
    return pairs


def solve(matrix: list[list[float]], target: list[float]) -> list[float] | None:
    """Pivoted normal-equation solve; reject unidentifiable model/cache columns."""
    n = len(matrix[0])
    gram = [
        [sum(r[i] * r[j] for r in matrix) for j in range(n)]
        + [sum(r[i] * y for r, y in zip(matrix, target, strict=True))]
        for i in range(n)
    ]
    for col in range(n):
        pivot = max(range(col, n), key=lambda k: abs(gram[k][col]))
        if abs(gram[pivot][col]) < 1e-9:
            return None
        gram[col], gram[pivot] = gram[pivot], gram[col]
        divisor = gram[col][col]
        gram[col] = [v / divisor for v in gram[col]]
        for row in range(n):
            if row != col:
                factor = gram[row][col]
                gram[row] = [v - factor * p for v, p in zip(gram[row], gram[col], strict=True)]
    return [gram[i][-1] for i in range(n)]


def fit(rows: list[dict], readings: list[dict]) -> dict:
    """A measured fit with provenance/residuals, or explicit UNCALIBRATED reasons."""
    try:
        pairs = intervals(rows, readings)
    except (UncoveredInterval, ContradictoryReading) as exc:
        return dict(status="UNCALIBRATED", reason=str(exc), coefficients={})
    names = sorted({name for x, _ in pairs for name in x})
    base = dict(status="UNCALIBRATED", intervals=len(pairs), features=names, coefficients={})
    if not names or len(pairs) < len(names) + 2 or not any(y > 0 for _, y in pairs):
        return {**base, "reason": "insufficient independent intervals with weekly percentage movement"}
    scales = [max(x.get(k, 0) for x, _ in pairs) for k in names]
    matrix = [[x.get(k, 0) / scale for k, scale in zip(names, scales, strict=True)] for x, _ in pairs]
    target = [y for _, y in pairs]
    weights = solve(matrix, target)
    if weights is None or any(not math.isfinite(w) or w < 0 for w in weights):
        return {**base, "reason": "rank-deficient or negative model/cache coefficients; no defensible conversion"}
    errors = [sum(a * b for a, b in zip(row, weights, strict=True)) - y for row, y in zip(matrix, target, strict=True)]
    return {
        **base,
        "status": "FITTED",
        "coefficients": dict(zip(names, [w / s for w, s in zip(weights, scales, strict=True)], strict=True)),
        "rms_percentage_points": math.sqrt(sum(e * e for e in errors) / len(errors)),
        "max_residual_percentage_points": max(abs(e) for e in errors),
        "provenance": "least squares against same-account server weekly snapshots; all configured sources",
        "limitations": "in-sample error; quantized server readings; unobserved consumers bias attribution",
    }


def percentage(row: dict, calibration: dict) -> float | None:
    """Fitted weekly percentage; unknown model/token class remains unknown."""
    if calibration["status"] != "FITTED":
        return None
    coeff = calibration["coefficients"]
    values = features(row)
    if any(key not in coeff for key in values):
        return None
    return sum(value * coeff[key] for key, value in values.items())
