"""Whose tokens they are: the calls of ONE account among this machine's transcripts.

Claude Code writes the login of a session on its ``bridge-session`` lines (``ownerAccountUuid``), again after each
change of login; a subagent's own file names none. So a call belongs to the last account its SESSION named before it,
or to the first one named after it. Measured 2026-12-23: one week of one machine held four accounts, and 99.5 % of the
tokens found their account this way.
"""

from __future__ import annotations

import json
from bisect import bisect_left
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

from claude_usage_burn_model import BurnError, Call

MARK = b'"ownerAccountUuid"'
STAMP = b'"timestamp"'
Timeline = list[tuple[float, str]]


def _field(raw: bytes, name: str) -> str:
    """A text field of a transcript line, or ``""``: a torn or malformed line is the scan's to report, not ours."""
    try:
        record: object = json.loads(raw)
    except ValueError:
        return ""
    value = record.get(name) if isinstance(record, dict) else None
    return value if isinstance(value, str) else ""


def _instant(raw: bytes) -> float | None:
    try:
        return datetime.fromisoformat(_field(raw, "timestamp").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def timeline(path: Path) -> Timeline:
    """(from when, account id) at each change of login of one session. An owner line carries no time of its own: it
    takes the time of the line before it, which was still the earlier login's, and the first owner also covers
    everything above it."""
    found: Timeline = []
    before = b""
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if MARK in raw and (owner := _field(raw, "ownerAccountUuid")):
                    if not found or found[-1][1] != owner:
                        at = _instant(before) if found and before else None
                        found.append((at if at is not None else (found[-1][0] if found else 0.0), owner))
                elif STAMP in raw:
                    before = raw
    except OSError as exc:
        raise BurnError(f"cannot read the account of the session in {path}: {exc}") from exc
    return found


def own_calls(
    calls: Iterable[Call], root: Path, account: str, name_of: Callable[[str], str]
) -> tuple[list[Call], int, int]:
    """(the calls of ``account``, how many were another account's, how many of the kept ones name no account).

    A call whose session names no account is KEPT and counted, so the caller can say so."""
    timelines: dict[tuple[str, str], Timeline] = {}
    kept: list[Call] = []
    others = unnamed = 0
    for call in calls:
        key = (call.project, call.session)
        if key not in timelines:
            path = root / call.project / f"{call.session}.jsonl"
            timelines[key] = timeline(path) if path.is_file() else []
        owners = timelines[key]
        if not owners:
            unnamed += 1
        elif name_of(owners[max(bisect_left(owners, (call.ts.timestamp(), "")) - 1, 0)][1]) != account:
            others += 1
            continue
        kept.append(call)
    return kept, others, unnamed
