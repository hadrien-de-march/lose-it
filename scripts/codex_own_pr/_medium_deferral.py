"""Helpers for detecting deferred MEDIUM-only Agent Review findings.

The merge guard owns the authoritative, network-verified policy. These
helpers are intentionally read-only and status-oriented: they let daemon
status output name the common "review failed only because MEDIUMs were
deferred to a follow-up PR" state without teaching the scheduler to
bypass HIGH findings or required non-review checks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class MediumDeferral:
    """Detected current-head MEDIUM deferral metadata."""

    followup_pr: str
    review_sha: str
    medium_count: int


_SHA_RE = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-f]+)`")
_HIGH_HEADER_RE = re.compile(r"^### HIGH \((\d+)\)", re.MULTILINE)
_MEDIUM_HEADER_RE = re.compile(r"^### MEDIUM \((\d+)\)", re.MULTILINE)
_DESIGN_CONFLICT_HEADER_RE = re.compile(
    r"^### DESIGN_CONFLICT \((\d+)\)", re.MULTILINE
)
_INFRASTRUCTURE_TITLE_RE = re.compile(r"^## Agent Review . INFRASTRUCTURE")
# Match BOTH the canonical issue form (``MEDIUMs deferred to issue #N``) and
# the legacy PR form (``MEDIUMs deferred to #N``) so status output keeps
# naming the deferral after producers switched to issues (A1b, hstack#1102).
# ``followup_pr`` thus carries an ISSUE number under the new form.
_DEFERRED_FIRST_LINE_RE = re.compile(r"^MEDIUMs deferred to (?:issue )?#(\d+)$")


def _comment_created_at(comment: dict[str, str]) -> str:
    return (
        comment.get("created_at")
        or comment.get("createdAt")
        or comment.get("publishedAt")
        or ""
    )


def _comment_updated_at(comment: dict[str, str]) -> str:
    return comment.get("updated_at") or comment.get("updatedAt") or ""


def _comment_effective_at(comment: dict[str, str]) -> str:
    created_at = _comment_created_at(comment)
    updated_at = _comment_updated_at(comment)
    return max(created_at, updated_at)


def _extract_medium_section(body: str) -> str:
    match = _MEDIUM_HEADER_RE.search(body)
    if match is None:
        return ""
    tail = body[match.start() :]
    next_header = re.search(r"\n### ", tail[1:])
    if next_header is not None:
        return tail[: next_header.start() + 1]
    return tail


def detect_medium_deferral(snapshot: object | None) -> MediumDeferral | None:
    """Return current-head MEDIUM-only deferral info when visible.

    A deferral is visible when the latest current-head ``Agent Review``
    comment has no HIGH or DESIGN_CONFLICT findings, has at least one
    MEDIUM finding, and a later top-level comment starts with the
    canonical ``MEDIUMs deferred to issue #N`` cross-link (or the legacy
    ``MEDIUMs deferred to #N`` PR form). This mirrors the merge guard's
    comment-shape rules, except it does not call GitHub to verify that
    ``#N`` is still OPEN.
    """
    if snapshot is None:
        return None
    head_sha = str(getattr(snapshot, "head_oid", "") or "").strip()
    if not head_sha:
        return None
    comments = getattr(snapshot, "comments", []) or []
    if not isinstance(comments, list):
        return None

    same_sha_reviews = _same_sha_reviews(comments, head_sha)
    if not same_sha_reviews:
        return None

    same_sha_reviews.sort(key=lambda row: (row[0], row[1]))
    _created_at, _source_index, review_body, review_effective_at = (
        same_sha_reviews[-1]
    )
    medium_count = _medium_only_count(review_body)
    if medium_count is None:
        return None

    anchor = _deferral_anchor(same_sha_reviews, review_body, review_effective_at)
    selected_followup = _latest_deferral_link(comments, anchor)
    if selected_followup is None:
        return None
    review_sha_match = _SHA_RE.search(review_body)
    return MediumDeferral(
        followup_pr=selected_followup,
        review_sha=review_sha_match.group(1) if review_sha_match else head_sha,
        medium_count=medium_count,
    )


def _same_sha_reviews(comments: list[object], head_sha: str) -> list[tuple[str, int, str, str]]:
    """``(created_at, source_index, body, effective_at)`` for every Agent Review comment on ``head_sha``."""
    same_sha_reviews: list[tuple[str, int, str, str]] = []
    for source_index, comment in enumerate(comments):
        if not isinstance(comment, dict):
            continue
        body = comment.get("body") or ""
        if not body.lstrip().startswith("## Agent Review"):
            continue
        sha_match = _SHA_RE.search(body)
        if sha_match is None or sha_match.group(1) != head_sha:
            continue
        same_sha_reviews.append(
            (
                _comment_created_at(comment),
                source_index,
                body,
                _comment_effective_at(comment),
            )
        )
    return same_sha_reviews


def _medium_only_count(review_body: str) -> int | None:
    """The MEDIUM count of a non-infrastructure verdict with no HIGH / DESIGN_CONFLICT; None otherwise."""
    if _INFRASTRUCTURE_TITLE_RE.match(review_body):
        return None
    high_match = _HIGH_HEADER_RE.search(review_body)
    medium_match = _MEDIUM_HEADER_RE.search(review_body)
    design_match = _DESIGN_CONFLICT_HEADER_RE.search(review_body)
    if high_match is None or medium_match is None:
        return None
    high_count = int(high_match.group(1))
    medium_count = int(medium_match.group(1))
    design_count = int(design_match.group(1)) if design_match is not None else 0
    if high_count > 0 or design_count > 0 or medium_count <= 0:
        return None
    return medium_count


def _deferral_anchor(
    same_sha_reviews: list[tuple[str, int, str, str]], review_body: str, review_effective_at: str
) -> str:
    """The earliest time a deferral cross-link may carry to still speak for this MEDIUM section."""
    latest_medium_section = _extract_medium_section(review_body)
    matching_records = [
        (_candidate_created_at, _candidate_effective_at)
        for (
            _candidate_created_at,
            _candidate_source_index,
            candidate_body,
            _candidate_effective_at,
        ) in same_sha_reviews
        if _extract_medium_section(candidate_body) == latest_medium_section
    ]
    anchor = review_effective_at
    if matching_records:
        any_edited = any(
            effective_at > created_at
            for created_at, effective_at in matching_records
        )
        if any_edited:
            anchor = max(effective_at for _created_at, effective_at in matching_records)
        else:
            anchor = min(created_at for created_at, _effective_at in matching_records)
    return anchor


def _latest_deferral_link(comments: list[object], anchor: str) -> str | None:
    """The issue/PR number of the newest ``MEDIUMs deferred to …`` comment created at or after ``anchor``."""
    selected_followup: str | None = None
    selected_created_at = ""
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body") or ""
        first_line = body.splitlines()[0].strip() if body.splitlines() else ""
        match = _DEFERRED_FIRST_LINE_RE.match(first_line)
        created_at = _comment_created_at(comment)
        if (
            match is not None
            and created_at >= anchor
            and (not selected_created_at or created_at > selected_created_at)
        ):
            selected_followup = match.group(1)
            selected_created_at = created_at
    return selected_followup
