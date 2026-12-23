"""One board row's history, from the readings ``scripts/check-platform --archive`` published on this host.

No GitHub call. The board ships in another template group, so it is imported on first use: without it, or with an
archive that is empty, damaged or stale, the row is UNREADABLE and no issue closes on it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .model import IssueReadError


@dataclass(frozen=True)
class Reading:
    """What one archived board reading said of the row; ``status`` is ``""`` when the reading does not hold it."""

    at: datetime
    status: str
    name: str
    collector_sha: str


def row_history(repo: str, row: str, now: datetime) -> tuple[Reading, ...]:
    """``row`` in every archived reading of ``repo``, oldest first; the newest one is fresh by the board's own rule."""
    try:
        from check_platform import archive, kpi, kpi_config
        from check_platform import config as board_config
        from check_platform.context import state_dir
    except ImportError as exc:
        raise IssueReadError(f"board row `{row}`: this repository has no check-platform board: {exc}") from exc
    try:
        board, settings = board_config.load(), kpi_config.load()
        folder = archive.directory(state_dir(board, Path.home()))
        history = archive.read_history(folder)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise IssueReadError(f"board row `{row}`: the board's archive cannot be read: {exc}") from exc
    found = readings_of(history, repo, row)
    if not found:
        raise IssueReadError(f"board row `{row}`: no archived reading of {repo} in {folder}")
    stale = kpi.staleness(found[-1].at, now, settings, board.timezone)
    if stale:
        raise IssueReadError(f"board row `{row}`: {stale}")
    return found


def readings_of(history: Sequence[Mapping[str, object]], repo: str, row: str) -> tuple[Reading, ...]:
    """The readings of ``repo`` among the archive's summaries (validated and sorted by the archive's own reader)."""
    found = []
    for summary in history:
        statuses = summary["row_statuses"]
        if str(summary["repo"]).casefold() == repo.casefold() and isinstance(statuses, dict):
            found.append(Reading(datetime.fromisoformat(str(summary["timestamp"])), str(statuses.get(row, "")),
                                 str(summary["archive"]), str(summary["collector_sha"])))
    return tuple(found)
