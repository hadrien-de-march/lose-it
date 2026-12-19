#!/usr/bin/env python3
"""Reading the push record — and refusing to trust a malformed entry.

Split from ``pr_push_record.py`` so the WRITE path, the READ path and the
evidence parser are three modules rather than one over-long one. The rule this
half exists to hold: MALFORMED EVIDENCE IS UNKNOWN, NEVER OWN. Entries were
once accepted unvalidated and object names compared by PREFIX, so an entry
reading ``"sha": "a"`` claimed every head starting with ``a`` — the takeover
mechanism handing a session ownership of arbitrary work (agent-review HIGH on
#8768). Every entry is schema-checked here — full 40-hex object names, non-empty
identity strings, a finite timestamp — and the CAUSE of a refusal travels back
with the empty result instead of being swallowed, because "the file is not
there" and "the file is there and I cannot trust it" are different findings and
only the first is a normal fresh-session state.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Final

#: FULL object names only. An abbreviation cannot be compared without a prefix
#: rule, and a prefix rule is how a one-character ``sha`` claims every head.
SHA_RE: Final = re.compile(r"^[0-9a-f]{40}$")

#: Every identity field an entry must carry as a non-empty string.
_REQUIRED_TEXT_FIELDS: Final = ("repo", "branch", "sha", "session_id")


class PushRecordReadError(RuntimeError):
    """Raised only when an UNVALIDATED entry reaches a validated-only read."""


def entry_failure(entry: dict[str, object], lineno: int, path: Path) -> str | None:
    """Why this entry cannot be trusted, or None when it is well-formed."""
    for field in _REQUIRED_TEXT_FIELDS:
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            return (
                f"the push record at {path} has a malformed {field!r} at line "
                f"{lineno}: {value!r}"
            )
    sha = entry["sha"]
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        return (
            f"the push record at {path} has a non-40-hex 'sha' at line "
            f"{lineno}: {sha!r}. A short or malformed object name cannot "
            "establish ownership of anything."
        )
    return timestamp_failure(entry.get("recorded_at"), lineno, path)


def timestamp_failure(stamped: object, lineno: int, path: Path) -> str | None:
    if isinstance(stamped, bool) or not isinstance(stamped, (int, float)):
        return (
            f"the push record at {path} has a non-numeric 'recorded_at' at "
            f"line {lineno}: {stamped!r}"
        )
    if not math.isfinite(float(stamped)):
        return (
            f"the push record at {path} has a non-finite 'recorded_at' at "
            f"line {lineno}: {stamped!r}. A NaN or infinity would make every "
            "staleness comparison meaningless."
        )
    return None


def parse_entries(raw: str, path: Path) -> tuple[list[dict[str, object]], str | None]:
    """Every WELL-FORMED entry, or the first cause that stops the read."""
    entries: list[dict[str, object]] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return [], f"the push record at {path} is corrupt at line {lineno}: {exc}"
        if not isinstance(parsed, dict):
            return [], (
                f"the push record at {path} has a non-object entry at line "
                f"{lineno}: {parsed!r}"
            )
        failure = entry_failure(parsed, lineno, path)
        if failure is not None:
            return [], failure
        entries.append(parsed)
    return entries, None


def read_entries(path: Path) -> tuple[list[dict[str, object]], str | None]:
    """The record's contents, or the CAUSE it could not be read.

    The cause travels back with the (empty) list instead of being swallowed:
    "the file is not there" and "the file is there and I cannot trust it" are
    different findings, and only the first is a normal fresh-session state.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], None
    except UnicodeDecodeError as exc:
        return [], f"the push record at {path} is not valid UTF-8: {exc}"
    except OSError as exc:
        return [], f"the push record at {path} could not be read: {exc}"
    return parse_entries(raw, path)


def matching_entries(
    entries: list[dict[str, object]], repo: str, branch: str, head: str
) -> list[dict[str, object]]:
    """Entries recording a push of exactly this repo, branch and object."""
    return [
        entry
        for entry in entries
        if entry["repo"] == repo and entry["branch"] == branch and entry["sha"] == head
    ]


def recorded_at(entry: dict[str, object]) -> float:
    """The entry's timestamp. Schema-checked at read, so never substituted."""
    value = entry["recorded_at"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PushRecordReadError(
            f"entry {entry!r} reached the timestamp read with a non-numeric "
            "'recorded_at'. `_read_entries` validates this, so reaching here "
            "means an unvalidated entry was constructed in-process."
        )
    return float(value)
