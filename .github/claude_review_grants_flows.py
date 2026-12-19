"""The ledger flows of the Claude review grants: reserve a slot, ask for an approval, settle, probe, report.

Founders' decisions, 2026-12-16 (hstack#6573); design: ``docs/plans/2026-12-16-claude-review-budget.md``,
"1. The ledger", whose reservation protocol this file follows step by step:

1. list the slot labels and every grant issue (open and closed); take the valid grants with a free slot,
   oldest approval first;
2. create ``crg-<approval>-<k>`` from the lowest free k: created holds the slot; ``already_exists`` tries
   k + 1; anything else is UNCERTAIN, counted as spent (the label is created again, so every run sees the
   slot taken), never given back;
3. a grant whose every slot label exists is skipped; no grant left: one open request lists this review.

The labels are the reservation; claim comments are the audit record. Every failure raises
:class:`Unprovable`.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_review_grants_ops as ops  # noqa: E402
import claude_review_grants_rules as rules  # noqa: E402
from claude_review_grants_ledger import CREATED, TAKEN, Api, Unprovable  # noqa: E402

REQUEST_TITLE = "Claude review approval requested"


@dataclass(frozen=True)
class Held:
    """A reserved slot: the grant issue, its approval, the slot, the grant's size and the claim comment."""

    grant: int
    approval: int
    slot: int
    size: int
    claim: int
    label: str


def warn(message: str) -> None:
    """A loud line on stderr for a display-only step that failed."""
    print(f"claude-review-grants: WARNING: {message}", file=sys.stderr)


def claim_body(slot: int, key: rules.ReviewKey, state: str, rungs: Sequence[str]) -> str:
    """A claim comment: the marker line, then one human line."""
    marker = rules.claim_marker(slot, key, state, rungs)
    return (f"{marker}\n\nClaude review slot {slot}: {key.repo}#{key.pr} at {key.head[:12]}, run {key.run} attempt "
            f"{key.attempt}. An audit record only: the slot label is the reservation.")


def request_body(max_reviews: int) -> str:
    """The body of a new approval request."""
    return (
        "Agent reviews are waiting for a Claude reviewer rung, and no approval has Claude reviews left "
        "(founders' decision, 2026-12-16).\n\n"
        f"The repository owner approves {max_reviews} Claude reviews by posting a comment on this issue whose "
        "first line is exactly `/approve-claude-reviews`. Closing this issue without that comment means "
        "\"not now\": nothing is re-run.\n\nEach waiting review is one comment below."
    )


def reserve(api: Api, ledger: str, key: rules.ReviewKey, rung: str, max_reviews: int) -> Held | None:
    """Reserve one slot of the oldest valid grant with a free one; None when no grant has a slot left."""
    labels = ops.slot_labels(api, ledger)
    issues = ops.issues_by_label(api, ledger, rules.GRANT_LABEL, "all")
    for grant, free in rules.candidates(rules.grants(issues), labels, max_reviews):
        if ops.approval_of(api, ledger, grant.approval) is None:
            continue
        held = _reserve_in(api, ledger, grant, free, (key, rung, max_reviews, labels))
        if held is not None:
            return held
    return None


def _reserve_in(
    api: Api, ledger: str, grant: rules.Grant, free: Sequence[int],
    asking: tuple[rules.ReviewKey, str, int, Sequence[str]],
) -> Held | None:
    key, rung, max_reviews, labels = asking
    size = rules.grant_size(grant, max_reviews)
    for k in free:
        name = rules.slot_label(grant.approval, k)
        description = f"Claude review slot {k} of {size}, approval {grant.approval}"
        try:
            created = ops.create_label(api, ledger, name, description)
        except Unprovable as original:
            _post_quietly(api, ledger, grant.issue, claim_body(k, key, "uncertain", [rung]))
            _spend_uncertain(api, ledger, (name, description), original)
            raise
        if created == CREATED:
            return _hold(api, ledger, grant, (k, size, name), (key, rung, labels))
    return None


def _spend_uncertain(api: Api, ledger: str, label: tuple[str, str], original: Unprovable) -> None:
    """Make an uncertain slot spent for every other run: create its label again (CREATED or TAKEN both
    prove it exists now). The caller still exits 11; a second failure leaves the slot to reconcile by hand."""
    name, description = label
    try:
        ops.create_label(api, ledger, name, description)
    except Unprovable as recovery:
        detail = f"{ledger}: {name} needs reconciliation after {original.detail}; recovery failed: {recovery.detail}"
        raise Unprovable("reservation_uncertain", detail) from None


def _post_quietly(api: Api, ledger: str, number: int, body: str) -> None:
    try:
        ops.post_comment(api, ledger, number, body)
    except Unprovable as exc:
        warn(f"the uncertain claim could not be posted on #{number}: {exc}")


def _hold(
    api: Api, ledger: str, grant: rules.Grant, slot: tuple[int, int, str],
    asking: tuple[rules.ReviewKey, str, Sequence[str]],
) -> Held:
    k, size, name = slot
    key, rung, labels = asking
    try:
        claim = ops.post_comment(api, ledger, grant.issue, claim_body(k, key, "claimed", [rung]))
    except Unprovable as exc:
        raise Unprovable("claim_post_failed", f"slot {k} of approval {grant.approval} is held and stays spent, "
                                              f"but its claim was not posted: {exc}") from None
    return Held(grant.issue, grant.approval, k, size, claim, name)


def open_requests(api: Api, ledger: str) -> tuple[list[rules.Issue], dict[int, list[rules.Comment]], frozenset[int]]:
    """The open requests, the comments of each, and those carrying a valid approval."""
    issues = ops.issues_by_label(api, ledger, rules.REQUEST_LABEL, "open")
    comments = {issue.number: ops.issue_comments(api, ledger, issue.number) for issue in issues}
    return issues, comments, rules.approved_requests(issues, comments)


def canonical(api: Api, ledger: str) -> tuple[rules.Issue | None, list[rules.Comment]]:
    """The canonical request (lowest open one with no valid approval) and its comments."""
    issues, comments, approved = open_requests(api, ledger)
    number = rules.canonical_request(issues, approved)
    issue = next((issue for issue in issues if issue.number == number), None)
    return issue, comments.get(number, []) if number is not None else []


def ensure_request(api: Api, ledger: str, key: rules.ReviewKey, max_reviews: int) -> str:
    """Make sure one canonical request is open and lists this review once; its URL."""
    issue, comments = canonical(api, ledger)
    if issue is None:
        issue, comments = _open_request(api, ledger, max_reviews)
    if not rules.waiting_listed(comments, key):
        ops.post_comment(api, ledger, issue.number, rules.waiting_marker(key))
    return issue.url or f"https://github.com/{ledger}/issues/{issue.number}"


def _open_request(api: Api, ledger: str, max_reviews: int) -> tuple[rules.Issue, list[rules.Comment]]:
    """Open a request, then use only what the re-listing shows eligible: the new request may already carry an
    approval (it is then never written to, nor closed), and an empty re-listing proves nothing."""
    mine = ops.create_issue(api, ledger, REQUEST_TITLE, request_body(max_reviews), rules.REQUEST_LABEL)
    issues, comments, approved = open_requests(api, ledger)
    number = rules.canonical_request(issues, approved)
    issue = next((issue for issue in issues if issue.number == number), None)
    if issue is None:
        raise Unprovable("request_unconfirmed", f"{ledger}: no eligible open request after creating #{mine.number}")
    # Merge the new request away only when the re-listing shows it: an unlisted one may carry an approval.
    if issue.number < mine.number and mine.number in comments and mine.number not in approved:
        ops.post_comment(api, ledger, mine.number, rules.format_marker("merged", {"into": str(issue.number)}))
        ops.close_issue(api, ledger, mine.number, "not_planned")
    return issue, comments[issue.number]


def settle(api: Api, ledger: str, held: Held, key: rules.ReviewKey, outcome: str, rungs: Sequence[str]) -> None:
    """Mark the claim with its outcome; ``released:*`` also deletes the slot label so it can be reserved again."""
    try:
        ops.edit_comment(api, ledger, held.claim, claim_body(held.slot, key, outcome, rungs))
    except Unprovable as exc:
        detail = f"claim {held.claim} not marked {outcome}; the slot stays spent: {exc}"
        raise Unprovable("settle_failed", detail) from None
    if not outcome.startswith("released:"):
        return
    try:
        ops.delete_label(api, ledger, held.label)
    except Unprovable as exc:
        try:
            ops.edit_comment(api, ledger, held.claim, claim_body(held.slot, key, "no-verdict", rungs))
        except Unprovable as again:
            warn(f"claim {held.claim} still reads {outcome} and the owner of label {held.label} is unknown: {again}")
        detail = (f"{ledger}: the deletion of label {held.label} has an unknown outcome; it is never retried, "
                  f"reconcile claim {held.claim} and the label by hand: {exc}")
        raise Unprovable("slot_release_failed", detail) from None


def probe(api: Api, ledger: str, name: str) -> tuple[bool, str]:
    """Create ``name``, require a second create to be refused ``already_exists``, delete it."""
    try:
        if ops.create_label(api, ledger, name, "hstack claude-review-grants probe") != CREATED:
            return False, f"FAIL create: label {name} already existed [probe_label_exists]"
    except Unprovable as exc:
        return False, f"FAIL create: {exc}"
    try:
        second = ops.create_label(api, ledger, name, "hstack claude-review-grants probe")
        verdict = (True, f"PASS {ledger}: create, refused duplicate, delete") if second == TAKEN else (
            False, f"FAIL duplicate: GitHub accepted a second label {name} [probe_duplicate_accepted]")
    except Unprovable as exc:
        verdict = (False, f"FAIL duplicate: {exc}")
    try:
        ops.delete_label(api, ledger, name)
    except Unprovable as exc:
        return False, f"FAIL delete: {exc}"
    return verdict


def close_exhausted(api: Api, ledger: str, max_reviews: int) -> list[int]:
    """Display only: close each OPEN grant issue whose every slot label exists, and return their numbers.

    The relay calls it, never a review (a review that closed the grant it just filled raced a release of that
    slot). Exhaustion is still read from the slot labels, so a closed grant whose slot is released is found again.
    """
    labels = ops.slot_labels(api, ledger)
    closed: list[int] = []
    for grant in rules.grants(ops.issues_by_label(api, ledger, rules.GRANT_LABEL, "open")):
        size = rules.grant_size(grant, max_reviews)
        if not rules.free_slots(size, rules.taken_slots(labels, grant.approval, size)):
            try:
                ops.close_issue(api, ledger, grant.issue, "completed")
            except Unprovable as exc:
                raise Unprovable(
                    exc.cause, f"{ledger}: closing grant #{grant.issue} failed after closing {closed}: {exc.detail}",
                ) from exc
            closed.append(grant.issue)
    return closed


def report(api: Api, ledger: str, max_reviews: int, now: datetime, hours: float) -> dict[str, object]:
    """The read-only ledger report: every grant, claims per rung in the window, the open request.

    The grants are read with no activity cutoff, as ``reserve`` reads them: a grant whose issue saw no update
    inside the window can still hold free slots (hstack#6675). Only ``rules.rung_counts`` applies the window.
    """
    labels = ops.slot_labels(api, ledger)
    rows: list[dict[str, object]] = []
    claims: list[tuple[str, Mapping[str, str]]] = []
    for grant in rules.grants(ops.issues_by_label(api, ledger, rules.GRANT_LABEL, "all")):
        row, grant_claims = _grant_row(api, ledger, grant, labels, max_reviews)
        rows.append(row)
        claims.extend(grant_claims if row["valid"] else [])
    return {"ledger": ledger, "now": rules.iso(now), "window_hours": hours, "grants": rows,
            "claims_per_rung": rules.rung_counts(claims, now, hours), **_requests_row(api, ledger, now)}


def _grant_row(
    api: Api, ledger: str, grant: rules.Grant, labels: Sequence[str], max_reviews: int,
) -> tuple[dict[str, object], list[tuple[str, Mapping[str, str]]]]:
    approval = ops.approval_of(api, ledger, grant.approval)
    size = rules.grant_size(grant, max_reviews)
    claims: list[tuple[str, Mapping[str, str]]] = []
    for comment in ops.issue_comments(api, ledger, grant.issue):
        fields = rules.parse_marker("claim", comment.body)
        if fields is not None:
            claims.append((comment.created_at, fields))
    row = rules.grant_summary(grant, size, labels, [fields for _, fields in claims])
    row.update(valid=approval is not None, approved_by=approval.author if approval else "",
               approved_at=approval.created_at if approval else "")
    return row, claims


def _requests_row(api: Api, ledger: str, now: datetime) -> dict[str, object]:
    issues, comments, approved = open_requests(api, ledger)
    number = rules.canonical_request(issues, approved)
    issue = next((issue for issue in issues if issue.number == number), None)
    request: dict[str, object] | None = None
    if issue is not None:
        waiting = [fields for c in comments[issue.number] if (fields := rules.parse_marker("waiting", c.body))]
        request = {"issue": issue.number, "url": issue.url, "age_hours": rules.age_hours(issue.created_at, now),
                   "waiting": waiting}
    return {"request": request, "approved_requests": sorted(approved)}
