"""The severity word of a CVSS 3 vector, for an advisory that states no severity in words.

The base score formula of the CVSS 3.1 specification, section 7.1. A version 2 or 4 vector gives ``unknown``: version 4
is scored from a lookup table that this check does not carry.
"""

from __future__ import annotations

from .model import UNKNOWN

_WEIGHTS = {
    "AV": {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2},
    "AC": {"L": 0.77, "H": 0.44},
    "UI": {"N": 0.85, "R": 0.62},
    "C": {"H": 0.56, "L": 0.22, "N": 0.0},
    "I": {"H": 0.56, "L": 0.22, "N": 0.0},
    "A": {"H": 0.56, "L": 0.22, "N": 0.0},
}
_PRIVILEGES = {"U": {"N": 0.85, "L": 0.62, "H": 0.27}, "C": {"N": 0.85, "L": 0.68, "H": 0.5}}
_BANDS = ((9.0, "critical"), (7.0, "high"), (4.0, "medium"), (0.0, "low"))


def base_severity(vector: str) -> str:
    """``low`` to ``critical`` for a CVSS 3 vector, ``unknown`` for anything else."""
    if not vector.startswith("CVSS:3."):
        return UNKNOWN
    parts = dict(part.split(":", 1) for part in vector.split("/")[1:] if ":" in part)
    try:
        score = _base_score(parts)
    except KeyError:
        return UNKNOWN
    return next(word for floor, word in _BANDS if score >= floor)


def _base_score(parts: dict[str, str]) -> float:
    scope = parts["S"]
    weight = {name: table[parts[name]] for name, table in _WEIGHTS.items()}
    lost = 1 - (1 - weight["C"]) * (1 - weight["I"]) * (1 - weight["A"])
    impact = 6.42 * lost if scope == "U" else 7.52 * (lost - 0.029) - 3.25 * (lost - 0.02) ** 15
    if impact <= 0:
        return 0.0
    ease = 8.22 * weight["AV"] * weight["AC"] * _PRIVILEGES[scope][parts["PR"]] * weight["UI"]
    return _round_up(min((impact + ease) * (1.0 if scope == "U" else 1.08), 10.0))


def _round_up(score: float) -> float:
    """To one decimal, upwards, in whole numbers as the specification asks, so that 4.0 stays 4.0."""
    whole = round(score * 100_000)
    return whole / 100_000 if whole % 10_000 == 0 else (whole // 10_000 + 1) / 10
