"""The ONE MEDIUM-deferral anchor rule, shared by the guarded merge and the merge janitor (hstack#6591).

A ``MEDIUMs deferred to issue #<N>`` cross-link discharges the MEDIUMs of a head only when it was posted at
or after the ANCHOR: the moment every same-head Agent Review carrying the latest review's MEDIUM section
was observable.

- No matching review was edited in place: the anchor is the EARLIEST creation time, inclusive, so a pure
  duplicate rerun of the same findings keeps an earlier deferral valid (hstack#461).
- One was edited: the anchor is the LATEST last-modified time, strict, because an edit could have changed
  the findings at that second (hstack#481, hstack#1428 round 5).

A newer same-head verdict whose MEDIUM section differs is a new findings set: it is not "matching", so its
own creation time becomes the anchor and an older cross-link no longer counts. ``guarded-gh-pr-merge.sh``
and ``merge_sweep_deferral.lookup_deferral`` both call this module, so the janitor never reads a deferral
as current while the guard refuses it on every tick (the loop hstack#6591 observed on PR #6589).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

#: The canonical ``### MEDIUM (N)`` section header of an Agent Review body.
MEDIUM_HEADER_RE = re.compile(r"^### MEDIUM \((\d+)\)", re.MULTILINE)
#: The authors whose Agent Review verdicts count (the guard's ``AGENT_REVIEW_BOT_LOGINS``): a participant's
#: verdict-shaped comment never moves the anchor.
REVIEW_BOT_LOGINS = frozenset({"github-actions[bot]", "github-actions"})


def canonical_medium_section(body: str) -> str:
    """The ``### MEDIUM (N)`` block of a canonical review body, up to the next ``### `` header ("" if none)."""
    start = MEDIUM_HEADER_RE.search(body)
    if start is None:
        return ""
    tail = body[start.start():]
    nxt = re.search(r"\n### ", tail[1:])
    return tail[: nxt.start() + 1] if nxt else tail


def governing_section(sections: Sequence[str]) -> str | None:
    """The latest MEDIUM section with at least one finding, ``None`` when no verdict has one: a later clean PASS on
    the same head leaves the earlier findings in force (the guard's ``same_head_findings_survive``)."""
    for section in reversed(sections):
        header = MEDIUM_HEADER_RE.match(section)
        if header is not None and int(header.group(1)) > 0:
            return section
    return None


def medium_anchor(matching: Sequence[tuple[str, str]]) -> tuple[str, bool]:
    """``(anchor, strict)`` over the ``(created_at, effective_at)`` of the reviews matching the latest section.

    ``effective_at`` is the later of creation and last update. Raises on an empty list: the latest review
    always matches itself, so an empty list is a caller defect, never "no anchor".
    """
    if not matching:
        raise ValueError("medium_anchor: no same-head review matches the latest MEDIUM section (caller defect)")
    if any(effective > created for created, effective in matching):
        return max(effective for _created, effective in matching), True
    return min(created for created, _effective in matching), False


def posted_at_or_after(created_at: str, anchor: str, strict: bool) -> bool:
    """Whether a cross-link created at ``created_at`` (ISO-8601 UTC, second precision) clears ``anchor``."""
    return created_at > anchor if strict else created_at >= anchor
