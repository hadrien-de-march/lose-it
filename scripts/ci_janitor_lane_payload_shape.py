"""Is a ``ci-lane-failure`` statuses PAYLOAD even readable at all?

Split out of ``ci_janitor_lane_evidence.py`` (agent-review MEDIUM: that
module exceeded the 400-line cap) — this half answers "can the shape of this
payload be trusted at all", a self-contained question
``ci_janitor_lane_evidence.classify`` asks BEFORE it asks anything about
attempts or signatures. See that module's docstring for the shape of the
larger defect (#8408) this closes.
"""

from __future__ import annotations

from typing import Any

#: The two fields every real status-list entry carries. A bare dict missing
#: either is far more likely a GitHub API ERROR body (``{"message": "Bad
#: credentials"}``, a rate-limit response, ...) than a statuses page — ``gh
#: api --paginate`` on a LIST endpoint always emits an ARRAY, never a bare
#: object, so a dict lacking these is the signature of something upstream
#: having gone wrong, not of a clean head (agent-review MEDIUM).
_STATUS_ENTRY_KEYS = frozenset({"context", "state"})


def first_unreadable_item(payload: object) -> str | None:
    """Why a PAGE of ``payload`` contains something ``flatten_pages`` would
    silently DROP rather than collect, or ``None``.

    ``flatten_pages`` only ever keeps dict-shaped items; anything else —
    ``null``, a bare string, a number — is silently filtered out rather than
    raising, so a page like ``[null]`` collects to an EMPTY list and reports
    "no live status" exactly like a genuinely empty page (agent-review
    MEDIUM: stdin ``[[null]]`` exited 0 with ``none|...`` and no diagnostic
    at all). Checked BEFORE flattening, walking the identical shape
    ``flatten_pages`` walks, so nothing it would drop goes unreported.

    A payload that is a dict (a bare status object; ``first_malformed_entry``
    validates it) is not this check's job. Anything else that is not a list
    — including ``None`` and JSON ``null`` — is equally unreadable
    (agent-review MEDIUM, rounds 2 and 4: stdin ``7``, ``"not-a-list"``, an
    empty stdin coerced to ``[]``, and a literal ``null`` all fell through
    every check and read as a clean head with empty stderr; ``gh api
    --paginate`` on a LIST endpoint never legitimately emits any of these).
    """
    if isinstance(payload, dict):
        return None
    if not isinstance(payload, list):
        return (
            f"payload is neither a list nor an object ({payload!r}) — "
            f"'gh api --paginate' on a LIST endpoint never emits this shape"
        )
    for item in payload:
        page = item if isinstance(item, list) else [item]
        for row in page:
            if not isinstance(row, dict):
                return (
                    f"a page contains a non-status item ({row!r}) that "
                    f"flatten_pages would silently drop rather than validate"
                )
    return None


def flatten_pages(payload: object) -> list[dict[str, Any]]:
    """``gh api --paginate`` on a LIST endpoint emits one array per page.

    Reading it as a single object finds nothing beyond page one and reports a
    head that IS carrying a verdict as clean — the silent half of this defect.
    A malformed entry (an API error body mixed into the shape, at ANY level —
    a bare top-level dict, or nested one page deep) is the caller's problem,
    not this function's: it still flattens every dict-shaped item rather than
    raising, since every caller here promises never to raise on shape;
    ``first_unreadable_item`` and ``first_malformed_entry`` are what surface it.
    """
    if isinstance(payload, dict):
        return [payload]
    out: list[dict[str, Any]] = []
    if not isinstance(payload, list):
        return out
    for item in payload:
        if isinstance(item, list):
            out.extend(x for x in item if isinstance(x, dict))
        elif isinstance(item, dict):
            out.append(item)
    return out


def first_malformed_entry(entries: list[dict[str, Any]]) -> str | None:
    """Why ``entries`` cannot be trusted as flattened status rows, or
    ``None``.

    Checked AFTER ``flatten_pages``, over every entry it produced, at ANY
    nesting level — not just a bare top-level payload. A dict missing either
    ``context`` or ``state`` is far more likely a GitHub API ERROR body
    (``{"message": "Bad credentials"}``, a rate-limit response, ...) than a
    real status row — ``gh api --paginate`` on a LIST endpoint never emits
    one — and reporting it as ``none`` (a clean head) hides a genuine API
    error as though the head carried no red at all (agent-review MEDIUM: the
    first fix checked only a bare top-level dict, missing
    ``[[{"message": "..."}]]`` — a properly paginated array whose sole entry
    is the error body).

    KEY PRESENCE is not enough (agent-review MEDIUM, round 2): a status with
    ``state: null`` carries both keys and still names no real state, so it
    matches neither ``"success"`` nor ``FAILING_STATES`` in ``live_failures``
    and silently reads as clean. Both fields must be non-empty STRINGS.
    """
    for entry in entries:
        if not _STATUS_ENTRY_KEYS <= entry.keys():
            return (
                f"a flattened entry is missing 'context' and/or 'state' "
                f"({entry!r}) — this looks like an API error body mixed into "
                f"the page, not a real status entry"
            )
        for field in ("context", "state"):
            if not isinstance(entry.get(field), str) or not entry[field]:
                return (
                    f"a flattened entry's {field!r} is not a non-empty string "
                    f"({entry!r})"
                )
    return None
