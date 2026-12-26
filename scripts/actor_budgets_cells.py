"""One actor x resource cell of ``actor_budgets_report``, and the rule that a PARTIAL reading never replaces the last
complete one (2026-12-07).

Measured on the shared host that day: under load the disk measure read 12 of 260 trees within its deadline, and the
actor's held disk read 0.0 in the history, so the board graded a near-empty actor. A partial reading is a LOWER
BOUND: it is kept out of the window's samples, and the cell shows the newest COMPLETE reading of the window with its
age, the newer partial's coverage beside it. A lower bound above the budget still proves the actor OVER. With no
complete reading in the window, the cell is ``partial`` (the board cannot tell: UNKNOWN), never the bound as a whole.

A reading that is known but weaker than a fresh measured one (an AI rate converted with a stale weekly reading, a net
disk rate resting on a median tree) keeps its value and its grade, and carries why in ``reading_note``.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from actor_budgets_history import parse_time


@dataclass
class Track:
    """The newest complete reading of one resource in the window, and a newer partial one (a lower bound)."""

    complete: float | None = None
    complete_at: object = None
    bound: float | None = None
    bound_at: object = None
    coverage: object = None


def percentile90(values: Sequence[float]) -> float:
    """The nearest-rank 90th percentile: the ``ceil(0.9 n)``-th smallest of ``values`` (which must not be empty)."""
    ordered = sorted(values)
    return ordered[math.ceil(0.9 * len(ordered)) - 1]


def coverage_of(row: Mapping[str, object]) -> list[int] | None:
    """The ``[trees measured, trees]`` a history row records for its partial disk reading, if it is well formed."""
    found = row.get("disk_coverage")
    if isinstance(found, list) and len(found) == 2 and all(type(item) is int for item in found):
        return [int(found[0]), int(found[1])]
    return None


def _disk_rows(line: Mapping[str, object]) -> list[Mapping[str, object]]:
    rows = line.get("actors")
    return [row for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)
            and row.get("disk_gib") is not None]


def one_disk_source(lines: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    """``lines`` (oldest first) with every disk reading of another ``disk_source`` than its actor's newest one read as
    null: two sources are two measures, so an older one is no sample, no peak and no trend of the newer one."""
    newest = {row.get("actor"): row.get("disk_source") for line in lines for row in _disk_rows(line)}
    found = []
    for line in lines:
        other = [row for row in _disk_rows(line) if row.get("disk_source") != newest[row.get("actor")]]
        rows = line.get("actors")
        if other and isinstance(rows, list):
            line = {**line, "actors": [{**row, "disk_gib": None, "partial": []} if row in other else row
                                       for row in rows]}
        found.append(line)
    return found


def reading_notes(row: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """resource -> ``{"reading_note": why}`` for each reading the history row marks (``reading_notes`` there)."""
    found = row.get("reading_notes")
    return {str(name): {"reading_note": note} for name, note in found.items()} if isinstance(found, dict) else {}


def grouped(name: str, budgets: Sequence[tuple[str, Mapping[str, float]]]) -> list[tuple[str, list[float]]]:
    """(runtime, the limits of ``name`` to sum) from the (runtime, limits) of each actor: one group for a host
    resource (runtime ``""``), and one per runtime for AI, whose % is of that runtime's OWN weekly limit."""
    held = [(runtime, limits[name]) for runtime, limits in budgets if name in limits]
    if name != "ai_percent_per_hour":
        return [("", [limit for _runtime, limit in held])]
    return [(runtime, [limit for owner, limit in held if owner == runtime])
            for runtime in sorted({owner for owner, _limit in held}) or [""]]


def track(tracks: dict[str, Track], numbers: Mapping[str, float], marked: Collection[str], taken_at: object,
          coverage: object) -> None:
    """Fold one history row (lines oldest first) into ``tracks``: a complete reading clears any older bound."""
    for name, number in numbers.items():
        entry = tracks.setdefault(name, Track())
        if name in marked:
            entry.bound, entry.bound_at, entry.coverage = number, taken_at, coverage
        else:
            entry.complete, entry.complete_at = number, taken_at
            entry.bound = entry.bound_at = entry.coverage = None


def settle(budget: float | None, entry: Track | None) -> tuple[float | None, bool, dict[str, object]]:
    """(latest, is a lower bound, extra cell fields) for a resource the newest measure read only in part."""
    if entry is None:
        return None, False, {}
    extra: dict[str, object] = {"complete_at": entry.complete_at, "partial_coverage": entry.coverage,
                                "partial_at": entry.bound_at, "partial_bound": entry.bound}
    if entry.bound is not None and (entry.complete is None or (budget is not None and entry.bound > budget)):
        return entry.bound, True, extra
    return entry.complete, False, extra


def cell(budget: float | None, values: Sequence[float], latest: float | None, partial: bool,
         extra: Mapping[str, object] | None = None) -> dict[str, object]:
    """One actor x resource cell (see ``actor_budgets_report``'s docstring for each field)."""
    peak = max(values) if values else None
    over = budget is not None and latest is not None and latest > budget
    state = "OVER" if over else "partial" if partial and latest is not None else "ok"
    if budget is None or latest is None:
        state = "no budget" if budget is None else "unmeasured"
    return {"budget": budget, "latest": latest, "latest_partial": partial and latest is not None, "peak": peak,
            "p90": percentile90(values) if values else None, "samples": len(values),
            "over_samples": sum(1 for value in values if budget is not None and value > budget),
            "over": over, "peak_over": budget is not None and peak is not None and peak > budget, "state": state,
            **(extra or {})}


def stamp_ages(rows: Sequence[Mapping[str, object]], now: datetime.datetime) -> None:
    """Add ``complete_age_hours`` beside every cell that shows the last complete reading of a partial resource."""
    for row in rows:
        cells = row.get("resources")
        for found in cells.values() if isinstance(cells, dict) else ():
            if not isinstance(found, dict) or "complete_at" not in found:
                continue
            when = parse_time(found.get("complete_at"))
            if when is not None:
                found["complete_age_hours"] = round((now - when).total_seconds() / 3600, 2)


def note_text(found: Mapping[str, object]) -> str:
    """`` (complete Nh old, newer partial m/n trees)`` for a cell that kept its last complete reading, the
    ``reading_note`` of a marked one, else ``""``."""
    if found.get("reading_note"):
        return f" ({found['reading_note']})"
    coverage = found.get("partial_coverage")
    if found.get("latest_partial") or "complete_at" not in found or found.get("complete_at") is None:
        return ""
    trees = f" {coverage[0]}/{coverage[1]} trees" if isinstance(coverage, list) else ""
    return f" (complete {found.get('complete_age_hours', '?')} h old, newer partial{trees})"
