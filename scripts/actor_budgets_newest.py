"""The newest measure of the history, for ``actor_budgets.py check``, without decoding the measures before it.

The check runs on every agent launch and worktree claim and needs ONE line of a 30-day file. MEASURED 2026-12-23 on
one Mac (load 237): decoding all 451 lines (10 MB) twice was a fifth of the check's time. Here each line's time is
found by its ``taken_at`` text alone, and only the line chosen (and each one dated in the future) is decoded.

Every line's time is still read, never only the last lines: a measure recorded late (``history record <file>``, or two
measures that overlapped) sits after a newer one, so the last line need not be the newest measure.
"""
from __future__ import annotations

import datetime
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from actor_budgets_credit import layout_name
from actor_budgets_history import Line, parse_time, read_log, timed_line
from actor_resources_config import Layout

#: ``taken_at`` as ``json.dumps`` writes it, spaced or compact. Inside a JSON string its quotes would be escaped.
_STAMP = re.compile(rb'"taken_at"\s*:\s*"([^"\\]*)"')


@dataclass(frozen=True)
class Newest:
    """``line``: the newest readable measure not dated after the check; with only future ones the newest of them,
    which the caller reads as stale (never fresh); None without any. ``unreadable`` counts the lines this read found
    unreadable: a line cut short, not one broken elsewhere among the measures it did not decode. ``future``: the
    ``taken_at`` of each measure skipped for being dated after the check, newest first."""

    line: Line | None
    unreadable: int = 0
    future: tuple[str, ...] = ()


def _time_of(raw: bytes) -> datetime.datetime | None:
    """The line's time from its one ``taken_at`` text; a line without exactly one usable text is decoded."""
    stamps = _STAMP.findall(raw)
    when = parse_time(stamps[0].decode("utf-8", "replace")) if len(stamps) == 1 else None
    if when is not None:
        return when
    timed = timed_line(raw)
    return None if timed is None else timed[0]


def newest_due(log: Path, now: datetime.datetime) -> Newest:
    """The measure a check at ``now`` judges from; a missing file is an empty history. Of two measures of one instant
    the later line is the newer, as ``actor_budgets_history.read`` orders them."""
    raws = [raw for raw in (read_log(log) or b"").splitlines() if raw.strip()]
    timed = sorted(((when, number) for number, raw in enumerate(raws) if (when := _time_of(raw)) is not None))
    unreadable = len(raws) - len(timed)
    future: list[str] = []
    fallback: Line | None = None
    for when, number in reversed(timed):
        found = timed_line(raws[number])
        if found is None:
            unreadable += 1
            continue
        if when <= now:
            return Newest(found[1], unreadable, tuple(future))
        future.append(str(found[1].get("taken_at")))
        fallback = fallback or found[1]
    return Newest(fallback, unreadable, tuple(future))


def unseen_causes(line: Line, layout: Layout, repo: str, resources: Sequence[str]) -> dict[str, str]:
    """resource -> why ``line`` says nothing of an actor of ``repo`` it has no row for: it holds no row of ``repo`` at
    all, of any runtime. Empty when it holds one: the measure then saw the repo, and an absent actor of it was idle."""
    rows = line.get("actors")
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and (layout_name(layout, str(row.get("repo") or "")) or row.get("repo")) == repo:
            return {}
    return dict.fromkeys(resources, f"the newest measure has no row for any actor of {repo}, so whether this one was "
                                    "idle or was not measured is unknown")
