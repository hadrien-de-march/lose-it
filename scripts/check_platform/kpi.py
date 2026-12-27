"""``scripts/check-platform --kpi``: the "kpi" answer as ONE deterministic read of the archive, never a live board.

Ported from a consumer's reference implementation (the reference-port programme, row a30), whose operator asked
that "kpi" "just call a deterministic API" after a live board had run past 10 minutes. This module makes no GitHub,
SSH or subprocess call: it reads ``history.jsonl`` and the newest completed snapshot that ``--archive`` wrote
(``check_platform.archive``).

* The per-status totals come from each reading's archived ``row_statuses`` (the index refuses totals that disagree
  with them), and the per-row evolution between consecutive readings is cleared / gone / new / still open, with PASS
  and NA passing, as the "kpi" trigger and ``scripts/kpi_evolution.py`` define them.
* The goal's own counts are the newest snapshot's own board rows (``check_platform.kpi.goal_rows``), quoted with
  their status; a row the reading does not hold reads ABSENT, naming the sections it held.
* Every reading prints its age. A newest reading older than two archive intervals plus one run's allowance
  (``check_platform.kpi``) is REFUSED with :data:`EXIT_STALE`, naming its age: one missed run is tolerated, two are a
  stale answer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from check_platform import archive
from check_platform.context import parse_instant
from check_platform.kpi_config import KpiSettings
from check_platform.rows import BASE_GRADES, Status, displayed_grades

EXIT_OK = 0
EXIT_STALE = 3
STATUSES = BASE_GRADES  # DANGER leads the columns only when a shown reading holds one (see reading_table)
PASSING = frozenset({Status.PASS.value, Status.NA.value})
VALUE_CHARS = 110
ARCHIVE_COMMAND = "scripts/check-platform --archive"


def stamp(instant: datetime, timezone: str) -> str:
    """``18:18 Paris 2026-10-13``: the board's zone, never bare UTC."""
    local = instant.astimezone(ZoneInfo(timezone))
    return f"{local:%H:%M} {timezone.rsplit('/', 1)[-1].replace('_', ' ')} {local:%Y-%m-%d}"


def age(instant: datetime, now: datetime) -> str:
    minutes = int((now - instant).total_seconds() // 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d}"


def max_age(settings: KpiSettings) -> timedelta:
    """Two archive intervals plus one run's allowance: one missed run is tolerated, two are not."""
    return timedelta(minutes=2 * settings.interval_minutes + settings.run_allowance_minutes)


def staleness(newest: datetime, now: datetime, settings: KpiSettings, timezone: str) -> str | None:
    """The refusal reason when the newest reading is too old (or in the future), else ``None``."""
    if newest > now:
        return (f"the newest reading {stamp(newest, timezone)} is in the future of {stamp(now, timezone)}: the clock "
                "or the archive is wrong")
    if now - newest <= max_age(settings):
        return None
    return (f"the newest archived reading is {stamp(newest, timezone)} ({age(newest, now)} old), older than two "
            f"{settings.interval_minutes}-min archive intervals plus a {settings.run_allowance_minutes}-min run: "
            f"two archive runs are missing. Run `{ARCHIVE_COMMAND}` and read why the scheduled run did not")


def evolution(before: Mapping[str, str], after: Mapping[str, str]) -> tuple[int, int, int, int]:
    """``(cleared, gone, new, still open)`` of the rows open in ``before`` against ``after``."""
    was = {key for key, status in before.items() if status not in PASSING}
    now = {key for key, status in after.items() if status not in PASSING}
    cleared = {key for key in was if key in after and key not in now}
    gone = {key for key in was if key not in after}
    return len(cleared), len(gone), len(now - was), len(now & was)


def _reading_line(summary: dict[str, Any], previous: dict[str, Any] | None, now: datetime, timezone: str,
                  grades: Sequence[str] = STATUSES) -> str:
    instant = parse_instant(summary["timestamp"])
    counts = " | ".join(str(summary["totals"].get(key, 0)) for key in (*grades, "total"))
    change = "—" if previous is None else " / ".join(
        str(n) for n in evolution(previous["row_statuses"], summary["row_statuses"]))
    flags = summary["flags"]
    scope = f"{'live' if flags['live'] else 'no-ssh'}{', offline' if flags['offline'] else ''}, " \
            f"{len(flags['sections'])} sect."
    return f"| {stamp(instant, timezone)} | {age(instant, now)} | {scope} | {counts} | {change} |"


def _goal_lines(snapshot: dict[str, Any], goal_rows: Sequence[tuple[str, str]]) -> list[str]:
    rows = {row["id"]: row for row in snapshot["rows"]}
    lines = ["| Goal count | Status | Value |", "|---|---|---|"]
    for label, row_id in goal_rows:
        row = rows.get(row_id)
        if row is None:
            held = ", ".join(snapshot["sections"])
            lines.append(f"| {label} | ABSENT | row `{row_id}` is not in this reading (sections: {held}) |")
            continue
        value = str(row["value"]).replace("|", "/").replace("\n", " ")
        clipped = value if len(value) <= VALUE_CHARS else value[:VALUE_CHARS - 1] + "…"
        lines.append(f"| {label} | {row['status']} | {clipped} |")
    return lines


def reading_table(history: Sequence[dict[str, Any]], count: int, now: datetime, timezone: str) -> list[str]:
    """The table of the last ``count`` readings of ``history``, oldest first: status counts, total and changes."""
    selected = history[-(count + 1):]
    shown = selected[-count:]
    # Each shown reading's predecessor: the one reading before the window when the history holds it, then the window.
    previous: list[dict[str, Any] | None] = [selected[0] if len(selected) > len(shown) else None, *shown[:-1]]
    grades = displayed_grades(status for summary in shown for status in summary["row_statuses"].values())
    header = "| Reading | Age | Scope | " + " | ".join(grades) + " | Total | cleared / gone / new / still open |"
    return [header, "|---" * (len(grades) + 5) + "|",
            *(_reading_line(summary, before, now, timezone, grades)
              for summary, before in zip(shown, previous, strict=True))]


def render_kpi(history: list[dict[str, Any]], newest_snapshot: dict[str, Any], now: datetime,
               settings: KpiSettings, timezone: str) -> str:
    """The KPI answer from archived readings only; ``history`` is oldest first, as ``archive.read_history`` returns."""
    lines = reading_table(history, settings.readings, now, timezone)
    newest = parse_instant(history[-1]["timestamp"])
    lines += ["", f"Goal counts at {stamp(newest, timezone)} ({age(newest, now)} old, board "
                  f"{history[-1]['collector_sha'][:9]}):", ""]
    lines += _goal_lines(newest_snapshot, settings.goal_rows)
    calls = newest_snapshot.get("github_calls", {})
    lines += ["", f"Archive: written by `{ARCHIVE_COMMAND}` every {settings.interval_minutes} min; the newest reading "
                  f"counted {calls.get('counted', '?')} GitHub calls. This answer made none. Passing: PASS, NA."]
    return "\n".join(lines)


def answer(archive_dir: Path, now: datetime, settings: KpiSettings, *, repo: str, timezone: str) -> tuple[int, str]:
    """``(exit code, text)``: the table, or the named refusal when the archive is empty or stale. Only ``repo``'s
    readings count, for the freshness check and the evolution alike."""
    history = archive.readings_of(archive_dir, repo)
    if not history:
        return EXIT_STALE, (f"check-platform --kpi: REFUSED, no archived reading of {repo} in {archive_dir}; "
                            f"run `{ARCHIVE_COMMAND}` once")
    reason = staleness(parse_instant(history[-1]["timestamp"]), now, settings, timezone)
    if reason:
        return EXIT_STALE, f"check-platform --kpi: REFUSED, {reason}"
    return EXIT_OK, render_kpi(history, archive.read_snapshot(archive_dir, history[-1]), now, settings, timezone)
