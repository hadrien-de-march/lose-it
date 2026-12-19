#!/usr/bin/env python3
"""``gh`` payload parsing for ``find_existing_ruling.py``: schema checks and identities.

Split out of ``ruling_search_github.py`` by RESPONSIBILITY so no module of this
tool sits at or over the 400-physical-line file cap: this module knows what a
well-formed ``gh`` response looks like and nothing about which queries are run.
``ruling_search_github.py`` re-imports every name here, so callers (and tests)
that reach them through that module keep working unchanged.

Every function here fails LOUD. An exit-0 blank body, a ``[null]`` or a row with
no identity would otherwise pass through as a *successful empty search*, which is
indistinguishable from "no ruling exists".
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ruling_search_core import RulingSearchError  # noqa: E402 — sys.path bootstrap must precede the import


def _parse_json(raw: str, what: str, context: str) -> object:
    """Parse a ``gh`` payload, refusing an empty body as loudly as a broken one.

    An exit-0 empty stdout is NOT an empty result set: ``gh`` prints ``[]`` for
    that. Treating a blank body as zero hits is how a broken invocation reads as
    "no ruling exists".
    """
    stripped = raw.strip()
    if not stripped:
        raise RulingSearchError(
            f"`{what}` exited 0 but returned an EMPTY body for {context} — expected JSON. "
            "A blank response is NOT an empty result set and is never read as one."
        )
    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise RulingSearchError(
            f"`{what}` returned unparseable JSON for {context}: {exc}"
        ) from exc


def _gh_rows(raw: str, context: str,
             what: str = "gh search issues") -> list[dict[str, object]]:
    """The response rows, or a loud failure naming the command and the context."""
    parsed = _parse_json(raw, what, context)
    if not isinstance(parsed, list):
        raise RulingSearchError(
            f"`{what}` returned {type(parsed).__name__} for {context}, expected a list"
        )
    rows: list[dict[str, object]] = []
    for index, row in enumerate(parsed):
        if not isinstance(row, dict):
            raise RulingSearchError(
                f"`{what}` row {index} is {type(row).__name__} for {context}, "
                "expected an object — the response schema is not what this tool searched for"
            )
        rows.append(row)
    return rows


#: The calendar day of a GitHub timestamp. Its own pattern rather than
#: ``ruling_search_core.DATE_PATTERN``: that one is a word-BOUNDARY search over
#: prose, and an ISO-8601 instant has no boundary between the day and the ``T``
#: — so ``2026-09-01T08:00:00Z`` reads as UNDATED under it and a real ruling
#: date silently disappears from the hit line.
ISO_DATE_PATTERN = re.compile(r"^(20\d{2}-\d{2}-\d{2})")


def _iso_date(value: object) -> str | None:
    """The ``YYYY-MM-DD`` prefix of a GitHub timestamp, or ``None``."""
    found = ISO_DATE_PATTERN.match(str(value or ""))
    return found.group(1) if found else None


def _gh_location(row: dict[str, object], context: str) -> str:
    """The thread's identity. A row with neither a URL nor a number is malformed.

    Without this check a ``[{}]`` response yields a hit reading ``#None`` — a
    result that looks like evidence and points nowhere.
    """
    url = row.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    number = row.get("number")
    if isinstance(number, int):
        return f"#{number}"
    raise RulingSearchError(
        f"`gh search issues` returned a row with neither a url nor an integer number "
        f"for {context}: {row!r}"
    )
