"""The cycle table of a review round cap escalation (DECIDED on hstack#4783, part c, comment 7262759578).

``_own_pr_review_state_round_cap`` escalates a PR whose review round is past
``review.round_cap`` instead of routing it to one more fix round. The
``USER DECISION REQUIRED:`` comment it renders carries one row per reviewed
head, read from the verdicts already published on the PR: round, head, HIGH,
MEDIUM and the first HIGH (else MEDIUM) finding of that head's latest verdict.

A head counts as a round exactly as ``_own_pr_review_state_bound.review_round``
counts it (the runner's ``read_history``): a canonical ``## Agent Review``
verdict, whatever its verdict word. A verdict whose head does not read is left
out of the table; the cap itself is never applied to an unprovable round.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from _own_pr_review_state_bound import UnprovableRound, _round_head
from _own_pr_review_state_citations import _section_body
from _own_pr_review_state_locate import (
    _bounded_sha_matches,
    _publication_created_at,
    automated_inline_findings,
    latest_review_at_head,
)
from _own_pr_review_state_parse import JsonObject, _review_counts, is_automated_review_body
from _own_pr_review_state_records import extract_finding_records

#: Closes every round cap escalation body, so a later read can tell it from any
#: other ``USER DECISION REQUIRED:`` comment (a step-back, a DESIGN_CONFLICT).
ROUND_CAP_MARKER = "<!-- hstack:review-round-cap -->"
ESCALATION_PREFIX = "USER DECISION REQUIRED:"
_HIGH_SECTION_RE = re.compile(r"^### HIGH\b", re.MULTILINE)
_MEDIUM_SECTION_RE = re.compile(r"^### MEDIUM\b", re.MULTILINE)
_SUMMARY_CHARS = 100


class CycleRow(NamedTuple):
    """One reviewed head of the PR, from its latest canonical verdict."""

    round: int
    head: str
    high: int
    medium: int
    summary: str


def recorded_rounds(publications: list[JsonObject]) -> list[CycleRow]:
    """One row per distinct reviewed head, oldest first; a head re-reviewed keeps its latest verdict."""
    # A dict keeps insertion order: the first review of a head fixes its row, a later rerun only its body.
    latest: dict[str, str] = {}
    for publication in sorted(publications, key=_publication_created_at):
        head = _verdict_head(publication)
        if head is not None:
            latest[head] = str(publication.get("body") or "")
    return [_row(index + 1, head, body) for index, (head, body) in enumerate(latest.items())]


def _verdict_head(publication: JsonObject) -> str | None:
    """The lower-cased head a canonical verdict names, else ``None`` (also when it does not read)."""
    try:
        return _round_head(publication, "cycle table")
    except UnprovableRound:
        return None


def _row(number: int, head: str, body: str) -> CycleRow:
    counts = _review_counts(body)
    return CycleRow(number, head, counts["high"], counts["medium"], _first_finding(body))


def _first_finding(body: str) -> str:
    """The first HIGH finding of *body*, else its first MEDIUM, as one table cell; ``-`` when there is none."""
    for header in (_HIGH_SECTION_RE, _MEDIUM_SECTION_RE):
        records = extract_finding_records(_section_body(header, body))
        if records:
            citation, description = records[0]
            return table_cell(f"{citation} {description}")
    return "-"


def table_cell(text: str) -> str:
    """*text* on one line, its pipes escaped, cut to :data:`_SUMMARY_CHARS` characters."""
    flat = " ".join(text.split()).replace("|", "\\|")
    return flat if len(flat) <= _SUMMARY_CHARS else flat[: _SUMMARY_CHARS - 3].rstrip() + "..."


def escalation_rows(publications: list[JsonObject], head_sha: str, round_no: int) -> list[CycleRow]:
    """The escalation rows: :func:`recorded_rounds`, plus the current head when only an automated review graded it.

    The runner counts the current head as a round whatever its verdict shape
    (``review_round``), so the table ends on that round and its finding
    (hstack#5461 round 1). The current-head row is built from the verdict the
    route selected, in both shapes (hstack#5461 round 2). An automated review
    on an EARLIER head stays out, as the runner skips it.
    """
    rows = recorded_rounds(publications)
    body = latest_review_at_head(publications, head_sha)
    if body is None:
        return rows
    earlier = [row for row in rows if not _bounded_sha_matches(row.head, head_sha)]
    earlier = [row._replace(round=index) for index, row in enumerate(earlier, 1)]
    if not is_automated_review_body(body):
        # The verdict the route selected (a same-head finding survives a later PASS of the same PR body, hstack#1798), not the latest rerun.
        return [*earlier, _row(round_no, head_sha.lower(), body)]
    findings = automated_inline_findings(body)
    summary = next((text for level in ("HIGH", "MEDIUM") for tag, text in findings if tag == level), "-")
    counts = _review_counts(body)
    cell = table_cell(summary) if findings else "-"
    current = CycleRow(round_no, head_sha.lower(), counts["high"], counts["medium"], cell)
    return [*earlier, current]


def render_table(rows: list[CycleRow]) -> list[str]:
    """The markdown cycle table: round, head, HIGH, MEDIUM, finding."""
    lines = ["| Round | Head | HIGH | MEDIUM | Finding |", "|---:|---|---:|---:|---|"]
    lines.extend(f"| {r.round} | `{r.head[:12]}` | {r.high} | {r.medium} | {r.summary} |" for r in rows)
    return lines


def render_escalation(rows: list[CycleRow], *, head_sha: str, round_no: int, cap: int, routed_state: str) -> str:
    """The ``USER DECISION REQUIRED:`` body a capped PR posts once per head."""
    lines = [
        f"{ESCALATION_PREFIX} review round {round_no} is past the review round cap of {cap}: "
        "escalating instead of another fix round.",
        "",
        f"**Head:** `{head_sha}`",
        f"**Routed state without the cap:** `{routed_state}`",
        f"**Rule:** `review.round_cap` = {cap}, read from the base `.hstack.yaml` "
        "(DECIDED on hstack#4783, part c, comment 7262759578).",
        "",
        *render_table(rows),
        "",
        "Decision needed:",
        "1. Continue: the operator posts a top-level `DECIDED: continue` comment from the repository owner "
        "account (or a `review.round_cap_operator_logins` login; a bot or reviewer account never clears it). "
        "The cap then counts only the rounds reviewed after it.",
        "2. Redesign: post `DECIDED: redesign`; the next push changes the shape so the finding class "
        "cannot recur, or the PR is closed and opened fresh.",
        "3. Merge as is: the operator merges through the GitHub UI (Agent PR Review, rule 8); no agent does.",
        "",
        ROUND_CAP_MARKER,
    ]
    return "\n".join(lines) + "\n"
