"""The catalogue's standard disk optimizations, each sized on a host's newest census and ranked by GiB per AI %.

An optimization is a row of the catalogue's ``optimizations``: what it does, the executor that applies it (an existing
script or procedure, or "to build"), its AI cost in % of the weekly limit (never 0: nothing is free) and an ``effect``
this module sizes on the census rows that match its ``classes`` and/or ``globs`` (display-path fnmatch):

| ``effect.kind`` | What it frees | Basis |
|---|---|---|
| ``share_of_sources`` | one-off GiB: ``share`` x the private GiB of the matching sources | [M] size; [J] share |
| ``rate_cut`` | GiB/h stopped: ``share`` x the measured rise of the matching sources | [M] rise; [J] share |

**Rank** = GiB freed over the horizon per AI %, where the GiB over the horizon is the one-off GiB plus the GiB/h
stopped times the horizon (``--horizon``, hours). An UNRATED source adds no rise: its row says how many it left out.
``lower_bounds`` counts the matching sizes that are lower bounds (a walk that could not read every entry): the one-off
GiB, the GiB over the horizon and the rank are then understated, and the table marks them.
Nothing here deletes anything: the executor a row names does, through its own gates.
"""

from __future__ import annotations

import fnmatch
from typing import Any

Row = dict[str, Any]


def _matching(rows: list[Row], effect: dict[str, Any]) -> list[Row]:
    globs, classes = effect.get("globs"), effect.get("classes")
    return [row for row in rows if row["gib"] is not None and (classes is None or row["class"] in classes)
            and (globs is None or any(fnmatch.fnmatchcase(row["source"], glob) for glob in globs))]


def size(item: dict[str, Any], rows: list[Row], horizon_h: float) -> Row:
    """One optimization sized on one host's census rows."""
    effect, matched = item["effect"], _matching(rows, item["effect"])
    share, one_off = float(effect["share"]), effect["kind"] == "share_of_sources"
    rated = [row for row in matched if row["rate"] is not None]
    if one_off:
        once, per_h = share * sum(float(row["gib"]) for row in matched), 0.0
    else:
        once, per_h = 0.0, share * sum(max(0.0, float(row["rate"])) for row in rated)
    horizon_gib = once + per_h * horizon_h
    return {"id": item["id"], "title": item["title"], "executor": item["executor"], "sources": len(matched),
            "unrated": 0 if one_off else len(matched) - len(rated),
            "lower_bounds": sum(1 for row in matched if row.get("lower_bound")) if one_off else 0,
            "once_gib": round(once, 3), "gib_per_h": round(per_h, 4), "horizon_gib": round(horizon_gib, 3),
            "ai_pct": float(item["ai_pct"]), "ai_basis": item["ai_basis"],
            "gib_per_ai_pct": round(horizon_gib / float(item["ai_pct"]), 2), "basis": effect.get("basis", "[J]")}


def ranked(optimizations: tuple[dict[str, Any], ...], rows: list[Row], horizon_h: float) -> list[Row]:
    """Every optimization sized, the most GiB per AI % first."""
    sized = [size(item, rows, horizon_h) for item in optimizations]
    return sorted(sized, key=lambda row: (-row["gib_per_ai_pct"], row["id"]))
