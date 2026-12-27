"""The ``archive`` section: row ``archive_full_board_ran``, is a completed full-board archive recent enough.

Ported from a consumer's reference implementation (the reference-port programme, row a30b), whose weekly row reads
a completed, full, online archive and never the current run. Here the scheduled archiver writes one every
``interval_minutes``, so the row proves the schedule itself still runs: the ``--kpi`` answer refuses a stale
archive, and this row says so on the board too, with the action that fixes it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from check_platform import archive, kpi_config
from check_platform.context import Context, parse_instant, state_dir
from check_platform.declared_sections import board_registry
from check_platform.rows import Row, Status

SECTION = "archive"
PLACE = 10
ROW = "archive_full_board_ran"
ACTION = ("run `scripts/check-platform --archive-tick` and read why the scheduled archiver did not run "
          "(`scripts/check-platform --print-schedule` prints its launchd agent)")


def _full_online(summary: dict[str, object], repo: str, sections: set[str]) -> bool:
    flags = summary["flags"]
    return (str(summary["repo"]).lower() == repo.lower() and isinstance(flags, dict) and flags["offline"] is False
            and isinstance(flags["sections"], list) and set(flags["sections"]) == sections
            and len(flags["sections"]) == len(sections))


def full_online_readings(ctx: Context, archive_dir: Path) -> list[dict[str, object]]:
    """The archived summaries of this repository's full online boards, oldest first."""
    from check_platform.sections import SECTIONS  # noqa: PLC0415 - the registry imports this module

    full = set(board_registry(SECTIONS, ctx.board.sections))
    return [row for row in archive.read_history(archive_dir) if _full_online(row, ctx.repo, full)]


def collect(ctx: Context) -> list[Row]:
    settings = kpi_config.load()
    target = f"a completed full-board online archive within {settings.weekly_max_age_days} days"
    archive_dir = archive.directory(state_dir(ctx.board, ctx.home))
    candidates = full_online_readings(ctx, archive_dir)
    if not candidates:
        return [Row(ROW, SECTION, Status.UNMEASURED, f"no completed full-board online archive in {archive_dir}",
                    target, (), ACTION)]
    latest = candidates[-1]
    when = parse_instant(str(latest["timestamp"]))
    if when > datetime.now(UTC):
        raise ValueError(f"the newest full-board archive {latest['archive']} is future-dated")
    archive.read_snapshot(archive_dir, latest)
    # The board reads its clock once, then runs for minutes: another board can complete an archive in between.
    age = max(ctx.now - when, timedelta(0))
    ok = age <= timedelta(days=settings.weekly_max_age_days)
    value = f"completed {ctx.when(when)}, {age.total_seconds() / 86400:.2f} days ago"
    return [Row(ROW, SECTION, Status.PASS if ok else Status.FAIL, value, target, (str(latest["archive"]),),
                "" if ok else ACTION)]
