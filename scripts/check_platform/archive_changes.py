"""Row ``archive_changes`` (section ``archive``): the rows new, fixed or still open since the last archived reading.

``--kpi`` COUNTS those changes between two archived readings; this row NAMES them, this run against the newest. A
row is open unless it is PASS or NA (``kpi.PASSING``). Fixed is PASS now; NA now is told apart, since nobody proved a
repair, and so is a row this run did not produce (a closed item's own row, or a section that failed whole). Only
sections both runs have are compared, so a run of one section calls no other section's rows gone. The row grades the
comparison, never the changes: each changed row has its own grade.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from check_platform import archive, kpi_config
from check_platform.context import Context, parse_instant, state_dir
from check_platform.declared_sections import without_repeated_ids
from check_platform.kpi import ARCHIVE_COMMAND, PASSING
from check_platform.rows import VALUE_CHARS, Row, Status

SECTION: Final = "archive"
ROW: Final = "archive_changes"
TARGET: Final = "the last archived reading can be read, so every row that changed since is named"


class UnreadableReading(ValueError):
    """Its text starts with the file."""


@dataclass(frozen=True)
class Changes:
    new: tuple[str, ...]
    fixed: tuple[str, ...]
    no_longer_apply: tuple[str, ...]
    gone: tuple[str, ...]
    still_open: tuple[str, ...]

    def lines(self) -> tuple[str, ...]:
        named = (("new", self.new), ("fixed (PASS now)", self.fixed),
                 ("no longer apply (NA now)", self.no_longer_apply),
                 ("gone (no such row in this run, not known to be fixed)", self.gone), ("still open", self.still_open))
        return tuple(f"{label}: {', '.join(ids)}" for label, ids in named if ids)


def compare(before: Mapping[str, str], after: Mapping[str, str]) -> Changes:
    """The changes from ``before`` to ``after``, each row id to grade."""
    was = {key for key, grade in before.items() if grade not in PASSING}
    now = {key for key, grade in after.items() if grade not in PASSING}

    def closed(grade: Status) -> tuple[str, ...]:
        return tuple(sorted(key for key in was if after.get(key) == grade.value))

    still = (key if before[key] == after[key] else f"{key} ({after[key]}, was {before[key]})"
             for key in sorted(was & now))
    return Changes(new=tuple(f"{key} ({after[key]})" for key in sorted(now - was)), fixed=closed(Status.PASS),
                   no_longer_apply=closed(Status.NA), gone=tuple(sorted(was - after.keys())), still_open=tuple(still))


def _newest(ctx: Context, folder: Path) -> tuple[Path, dict[str, Any] | None]:
    """The file read last and the newest reading of this repository, ``None`` without one. A failure names its file."""
    path = folder / archive.HISTORY
    try:
        mine = [row for row in archive.read_history(folder) if str(row["repo"]).lower() == ctx.repo.lower()]
        if not mine:
            return path, None
        path = folder / "runs" / mine[-1]["archive"]
        return path, archive.read_snapshot(folder, mine[-1])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise UnreadableReading(f"{path}: {type(exc).__name__}: {exc}") from exc


def _scope(ctx: Context, reading: Mapping[str, Any], names: set[str]) -> list[str]:
    """What makes the two runs unlike, so that a difference may be no change."""
    unlike = [f"only {'that reading' if reading[flag] else 'this run'} had --{flag}"
              for flag, here in (("live", ctx.live), ("offline", ctx.offline)) if reading[flag] != here]
    apart = sorted(names ^ set(reading["sections"]))
    return unlike + ([f"not compared, a section of only one of the two: {', '.join(apart)}"] if apart else [])


def _graded(ctx: Context, reading: dict[str, Any], sections: Mapping[str, Sequence[Row]]) -> Row:
    when = parse_instant(reading["completed_at"])
    if when > datetime.now(UTC):
        raise ValueError(f"{reading['archive_name']} is dated in the future ({ctx.when(when)})")
    both = set(sections) & set(reading["sections"])
    before = {row["id"]: row["status"] for row in reading["rows"] if row["section"] in both and row["id"] != ROW}
    after = {row.id: row.status.value for name in both for row in sections[name] if row.id != ROW}
    found = compare(before, after)
    # The board reads its clock once, then runs for minutes: another board can complete a reading in between.
    age, days = max(ctx.now - when, timedelta(0)), kpi_config.load().weekly_max_age_days
    value = (f"{len(found.new)} new, {len(found.fixed)} fixed, {len(found.no_longer_apply)} no longer apply, "
             f"{len(found.gone)} gone, {len(found.still_open)} still open since the reading of {ctx.when(when)} "
             f"({age.total_seconds() / 3600:.1f} h ago)")
    lines = (*_scope(ctx, reading, set(sections)), *found.lines())
    if age <= timedelta(days=days):
        return Row(ROW, SECTION, Status.PASS, value, TARGET, lines)
    return Row(ROW, SECTION, Status.WARN, f"{value}: older than {days} days, so a change may be days old", TARGET,
               lines, f"archive a reading: `{ARCHIVE_COMMAND}`")


def _named(path: Path, exc: Exception) -> str:
    return str(exc) if isinstance(exc, UnreadableReading) else f"{path}: {type(exc).__name__}: {exc}"


def build(ctx: Context, sections: Mapping[str, Sequence[Row]]) -> Row:
    """The row for the rows of ``sections``; an unreadable reading is UNKNOWN and names its file, never "no change"."""
    path = archive.directory(state_dir(ctx.board, ctx.home))
    try:
        path, reading = _newest(ctx, path)
        if reading is None:
            return Row(ROW, SECTION, Status.NA, f"no archived reading of {ctx.repo} in {path} to compare with", TARGET)
        return _graded(ctx, reading, sections)
    except Exception as exc:  # reported loudly as an UNKNOWN row, never swallowed
        value = f"what changed is not known: {_named(path, exc)}"[:VALUE_CHARS]
        return Row(ROW, SECTION, Status.UNKNOWN, value, TARGET, (), "repair the file the value names, or move it away, "
                   f"then archive a new reading: `{ARCHIVE_COMMAND}`")


def added(ctx: Context, sections: dict[str, list[Row]]) -> dict[str, list[Row]]:
    """The board of ``sections``: repeated row ids replaced (``without_repeated_ids``) and, when the run has the
    ``archive`` section, this row at its end. The row's place is held while the ids are checked, so a declared section
    that uses its id is replaced BEFORE the comparison, which then sees the rows the board shows and archives. It is
    held as PASS: an NA row would give way to the declared one."""
    if SECTION not in sections:
        return without_repeated_ids(sections, ctx.board.sections)
    held = Row(ROW, SECTION, Status.PASS, "not compared yet", TARGET)
    board = without_repeated_ids({**sections, SECTION: [*sections[SECTION], held]}, ctx.board.sections)
    others = {**board, SECTION: [row for row in board[SECTION] if row is not held]}
    return {**others, SECTION: [*others[SECTION], build(ctx, others)]}
