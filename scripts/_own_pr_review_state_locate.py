"""Which publication on a PR IS the Agent Review verdict, for ``own_pr_review_state.py``.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it.
"""

from __future__ import annotations

import re

from _own_pr_review_state_parse import (
    _AUTOMATED_REVIEW_SHA_RE,
    _INFRASTRUCTURE_TITLE_RE,
    _SHA_RE,
    _TRUSTED_AGENT_REVIEW_LOGINS,
    JsonObject,
    _automated_inline_findings,
    _establishes_findings,
    is_automated_review_body,
)
from _own_pr_review_state_records import same_head_findings_survive


def _bounded_sha_matches(candidate: str, head_sha: str) -> bool:
    """Match canonical 7-40 hex abbreviations against the current head.

    GitHub normally supplies a full head SHA, while QTP intentionally publishes
    bounded abbreviations. The symmetric prefix comparison also keeps fixtures
    and API surfaces that expose a shortened head deterministic; arbitrary
    substrings and fewer-than-seven-character tokens remain invalid.
    """

    candidate_lower = candidate.lower()
    head_lower = head_sha.lower()
    if re.fullmatch(r"[0-9a-f]{7,40}", candidate_lower) is None:
        return False
    if re.fullmatch(r"[0-9a-f]{7,40}", head_lower) is None:
        return False
    return head_lower.startswith(candidate_lower) or candidate_lower.startswith(
        head_lower
    )


def _trusted_publication_author(publication: JsonObject) -> bool:
    """Match the merge gate and watchdog trusted Agent Review actors."""
    actor = publication.get("author") or publication.get("user")
    login = actor.get("login") if isinstance(actor, dict) else ""
    return str(login or "") in _TRUSTED_AGENT_REVIEW_LOGINS


def trusted_publications(pr_data: JsonObject) -> list[JsonObject]:
    """Every TRUSTED Agent Review publication on a PR: comments AND reviews.

    A consumer may publish its authoritative verdict as a SUBMITTED PR REVIEW
    rather than a top-level comment, so a reader that looks only at comments
    misses the verdict :func:`classify` routes on. Pending (unsubmitted)
    reviews are dropped: they carry no stable publication timestamp and are
    not visible verdicts. Untrusted authors are dropped on both sides, so a
    contributor's lookalike comment is never a verdict.

    :func:`classify` reads through this, and so must any tool that ACTS on the
    verdict this classifier routed (a deferral re-stamp, say): two readers
    with two answers to "where does the verdict live?" is how a round routed
    ``medium_only_defer`` here then found "no verdict" there.
    """
    raw_comments = pr_data.get("comments") or []
    comments = [row for row in raw_comments if isinstance(row, dict)]
    raw_reviews = pr_data.get("reviews") or []
    reviews = [
        review
        for review in raw_reviews
        if isinstance(review, dict)
        and (review.get("submittedAt") or review.get("submitted_at"))
    ]
    return [
        publication
        for publication in [*comments, *reviews]
        if _trusted_publication_author(publication)
    ]


def _publication_created_at(publication: JsonObject) -> str:
    """The IMMUTABLE publication timestamp: when the review was posted.

    Creation/submission only — never an edit stamp. Two independent reasons,
    both of which a ``max()`` over edit fields got wrong (review round 6 on
    #1585):

    1. ``gh pr view --json comments`` does not export one. The payload carries
       ``createdAt`` and the ``includesCreatedEdit`` boolean, and nothing else
       time-like; ``reviews`` carries ``submittedAt``. So ``updatedAt`` /
       ``lastEditedAt`` were read from keys that are never present, and the
       "edit-aware" maximum silently degraded to the creation time it claimed
       to improve on. Inferring an edit time this fetcher cannot observe is
       exactly the defect it was written to fix.
    2. Even where an edit time IS observable, it is the wrong key for choosing
       WHICH same-SHA review is latest. ``guarded-gh-pr-merge.sh`` sorts its
       same-SHA reviews by ``(created_at, source_index)`` and documents why at
       length (hstack#430, reverting hstack#392): the Agent Review workflow
       either posts a fresh comment per run — so creation order IS run order —
       or edits one comment in place, in which case there is only one same-SHA
       review and any key works. Sorting by edit time lets an OLDER review
       whose body was later touched outrank the NEWER run that replaced it.

    Selection is therefore keyed on immutable data here too. Deferral
    eligibility does not need an edit stamp at all — see
    ``_latest_review_and_anchor_at_head``, which derives a provable LOWER BOUND on the
    gate's anchor instead of trying to reproduce it.
    """

    for name in ("submittedAt", "submitted_at", "createdAt", "created_at"):
        stamp = str(publication.get(name) or "")
        if stamp:
            return stamp
    return ""


def _review_publication_sha(publication: JsonObject) -> tuple[str, str, bool] | None:
    """``(body, reviewed_sha, is_canonical)`` if *publication* is a review verdict.

    ``None`` for anything that is not a review verdict this reader may act on:
    a non-review comment, a verdict carrying no parseable SHA, or a canonical
    INFRASTRUCTURE verdict (those describe runner-side issues, not review
    findings, and never satisfy the deferral contract on their own).

    Shared by ``_latest_review_and_anchor_at_head`` and ``_latest_review_any_sha`` so the
    two cannot drift on what counts as a review — they differ only in whether
    the SHA must match the head.
    """

    body = publication.get("body") or ""
    canonical = body.lstrip().startswith("## Agent Review")
    loseit = is_automated_review_body(body)
    if not canonical and not loseit:
        return None
    if canonical and _INFRASTRUCTURE_TITLE_RE.match(body):
        return None
    sha = (
        _SHA_RE.search(body)
        if canonical
        else _AUTOMATED_REVIEW_SHA_RE.search(body)
    )
    if sha is None:
        return None
    return body, sha.group(1), canonical


def _reviewed_sha_matches_head(reviewed_sha: str, head_sha: str, canonical: bool) -> bool:
    """A canonical verdict names the FULL head; an automated one may abbreviate it."""
    return (
        reviewed_sha.lower() == head_sha.lower()
        if canonical
        else _bounded_sha_matches(reviewed_sha, head_sha)
    )


def _latest_review_and_anchor_at_head(
    publications: list[JsonObject],
    head_sha: str,
) -> tuple[str, str] | None:
    """Return ``(body, deferral_anchor)`` for the latest review at *head_sha*.

    Skips infrastructure-failure verdicts (those whose first line includes
    ``INFRASTRUCTURE``) because they describe runner-side issues, not
    review findings, and never satisfy the deferral contract on their own.

    The body is the LATEST same-head review by immutable creation time, ties
    broken toward the later-iterated publication (gh returns comments in
    ascending creation order, so that mirrors the gate's ``source_index``
    tiebreak).

    When the latest is a clean verdict but an earlier review of the SAME head
    established a HIGH, MEDIUM or DESIGN_CONFLICT finding, the body is the
    newest such finding-bearing review instead (hstack#1798), leaving out each
    one whose ``**Body SHA256:**`` differs from the clean re-review's (it judged
    a changed PR body, so it replaces those findings). The decision, per review,
    is ``same_head_findings_survive``, which hstack's own merge gate calls too
    (a repository that keeps a gate of its own: see that function).

    ``deferral_anchor`` is the EARLIEST same-head review creation time, and it
    is deliberately NOT an attempt to reproduce the gate's anchor. The gate
    picks one of two values (``guarded-gh-pr-merge.sh``, hstack#461/#481/#1428):

    * some matching same-head review was edited in place →
      ``max(effective_at)``, and a defer must be STRICTLY later;
    * none was edited → ``min(created_at)`` over the same-head reviews whose
      MEDIUM section equals the latest one's (the identical-rerun carve-out).

    Both are ``>=`` the minimum creation time over ALL same-head reviews: the
    first because ``effective_at >= created_at``, the second because a minimum
    over a subset is ``>=`` the minimum over the whole set. So this value is a
    provable LOWER BOUND on whichever branch the gate takes, computed from
    stamps this fetcher actually receives — no edit time, no MEDIUM-section
    matching, no guess about which branch applies.

    Being a lower bound is what makes the ``deferral_stale`` signal sound in
    the direction it claims: the reader's eligible cross-link set is a SUPERSET
    of the gate's, so the reader can only ever be more permissive, never less.
    An earlier attempt inverted this — it took a maximum so the anchor would be
    ``>=`` the gate's — which made the reader stricter and produced the
    opposite defect: cross-links reported stale that the gate accepts, costing
    a pointless re-stamp on every duplicate review rerun (review round 6
    MEDIUM on #1585).
    """
    latest_body: str | None = None
    latest_created = ""
    earliest_created = ""
    latest_key = ("", -1)
    findings: list[tuple[tuple[str, int], str]] = []
    for position, publication in enumerate(publications):
        parsed = _review_publication_sha(publication)
        if parsed is None:
            continue
        body, reviewed_sha, canonical = parsed
        if not _reviewed_sha_matches_head(reviewed_sha, head_sha, canonical):
            continue
        created = _publication_created_at(publication)
        if not earliest_created or created < earliest_created:
            earliest_created = created
        if _establishes_findings(body):
            findings.append(((created, position), body))
        if latest_created and created < latest_created:
            continue
        latest_body, latest_created = body, created
        latest_key = (created, position)
    if latest_body is None:
        return None
    return _surviving_finding_body(latest_body, latest_key, findings), earliest_created


def _surviving_finding_body(
    latest_body: str,
    latest_key: tuple[str, int],
    findings: list[tuple[tuple[str, int], str]],
) -> str:
    """The latest same-head body, unless it is clean and earlier findings survive it.

    Then it is the NEWEST SURVIVING finding-bearing body: a finding on another PR
    body never hides an earlier one on the body the clean re-review read (#6126).
    Whether each one survives is ``same_head_findings_survive``. hstack's own merge
    gate makes the same call, so with that gate ``clean_pass`` here never routes to
    a merge it refuses and it never merges a head this reads as still failing.
    """
    if _establishes_findings(latest_body):
        return latest_body
    surviving = [
        (key, body) for key, body in findings if same_head_findings_survive(latest_body, latest_key, body, key)
    ]
    return max(surviving)[1] if surviving else latest_body


def _latest_review_at_head(
    publications: list[JsonObject],
    head_sha: str,
) -> str | None:
    """The verdict body :func:`classify` routes on at *head_sha*, or ``None``.

    The body half of :func:`_latest_review_and_anchor_at_head` -- the same
    selection (latest same-head review, a same-head finding-bearing review
    surviving a later PASS of the same PR body per hstack#1798), without the deferral anchor that
    only the classifier's staleness check needs. Published as
    :data:`latest_review_at_head` for tools that act on the verdict.
    """
    located = _latest_review_and_anchor_at_head(publications, head_sha)
    return None if located is None else located[0]


#: The verdict-source API a tool that ACTS on a verdict (rather than routing
#: one) must read through, so "which publication is the current-head verdict?"
#: and "how is an inline severity tag parsed?" have ONE answer across the
#: classifier and every such tool. A consumer whose authoritative verdict is a
#: SUBMITTED PR REVIEW with inline tags hit the failure this closes: a
#: re-implemented comments-only reader in the tool found "no verdict" for a
#: round this classifier had just routed as ``medium_only_defer``. Aliases,
#: not copies, so they cannot drift from what :func:`classify` itself calls.
latest_review_at_head = _latest_review_at_head
automated_inline_findings = _automated_inline_findings


def _latest_review_any_sha(
    publications: list[JsonObject],
) -> tuple[str, str, str] | None:
    """Return ``(body, sha, created_at)`` of the most recent non-infrastructure
    ``## Agent Review`` comment at ANY SHA, or ``None`` if there is none.

    Distinguishes a PR that was NEVER reviewed from one whose latest verdict is
    STALE (posted for an older head). A lingering old verdict reads as settled
    even though the head advanced and a re-review is pending — the misleading
    old-PASS case this surfaces.
    """
    latest: tuple[str, str, str] | None = None
    latest_created = ""
    for publication in publications:
        parsed = _review_publication_sha(publication)
        if parsed is None:
            continue
        body, reviewed_sha, _canonical = parsed
        created = _publication_created_at(publication)
        if latest_created and created < latest_created:
            continue
        latest = (body, reviewed_sha, created)
        latest_created = created
    return latest

