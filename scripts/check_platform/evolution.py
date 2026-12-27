"""``scripts/check-platform --evolution [--runs N]``: each status count and total of the last N archived readings, then
the rows that changed between the last two.

Read from the board's archive alone (no GitHub, SSH or subprocess call). ``--kpi`` answers for now, so it refuses an
old archive; this answers for the past, so it shows an old one and says that it is old.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from check_platform import archive, kpi
from check_platform.archive_changes import compare
from check_platform.context import parse_instant
from check_platform.kpi_config import KpiSettings

DEFAULT_RUNS = 8


def _closed_changes(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """Among the rows open in neither reading: a changed grade by name, a row in only one of the two by count."""
    named = [f"{key} ({after[key]}, was {before[key]})" for key in sorted(before.keys() & after.keys())
             if before[key] != after[key] and {before[key], after[key]} <= kpi.PASSING]
    came, went = (sum(one[key] in kpi.PASSING for key in one.keys() - other.keys())
                  for one, other in ((after, before), (before, after)))
    counted = [f"rows that are not open: {came} came, {went} went"] if came or went else []
    return [*([f"open in neither: {', '.join(named)}"] if named else []), *counted]


def answer(archive_dir: Path, now: datetime, settings: KpiSettings, runs: int, *, repo: str,
           timezone: str) -> tuple[int, str]:
    """``(exit code, text)``: the history, or the named refusal when ``repo`` has no archived reading."""
    history = archive.readings_of(archive_dir, repo)
    if not history:
        return kpi.EXIT_STALE, (f"check-platform --evolution: REFUSED, no archived reading of {repo} in "
                                f"{archive_dir}; run `{kpi.ARCHIVE_COMMAND}` once")
    lines = [f"The last {min(runs, len(history))} of {len(history)} archived readings, oldest first.", "",
             *kpi.reading_table(history, runs, now, timezone), ""]
    old = kpi.staleness(parse_instant(history[-1]["timestamp"]), now, settings, timezone)
    lines += [f"NOT CURRENT: {old}", ""] if old else []
    if len(history) == 1:
        return kpi.EXIT_OK, "\n".join([*lines, "No reading before this one: what changed is not known."])
    before, after = history[-2:]
    if before["flags"] != after["flags"]:
        lines.append("The last two readings differ in scope (sections, live or offline), so a row below may be new or "
                     "gone only because of that.")
    grades = before["row_statuses"], after["row_statuses"]
    changed = [*compare(*grades).lines(), *_closed_changes(*grades)]
    lines += ["Between the last two readings:", *(changed or ("no open row in either",))]
    return kpi.EXIT_OK, "\n".join(lines)
