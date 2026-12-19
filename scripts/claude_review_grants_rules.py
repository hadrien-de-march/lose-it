"""Pure rules of the Claude review grant ledger: markers, the approval test, grants, slots and the report.

Founders' decisions, 2026-12-16 (hstack#6573): every Claude reviewer rung runs only with the founders'
approval, 20 reviews per approval, the 21st needing a new one even when reviews race; one fleet ledger; an
approval is a GitHub comment by the founders' account; an unreadable ledger fails closed. The design is
``docs/plans/2026-12-16-claude-review-budget.md``, "1. The ledger".

- An APPROVAL is a comment, on an issue labelled ``claude-review-grant-request``, whose first non-empty line
  is exactly ``/approve-claude-reviews`` and whose ``author_association`` is ``OWNER``. Its comment id is
  the grant's identity.
- A GRANT ISSUE (label ``claude-review-grant``) names one approval in its first body line. Grant issues are
  grouped by approval, so a copy shares the approval's slots and never adds a review.
- A SLOT is the label ``crg-<approval>-<k>``; reserving it is creating it, which GitHub refuses for a
  second creator. The labels are the only truth about what is spent: a claim comment is an audit record.

This module does no I/O and reads no clock; ``claude_review_grants_ledger.py`` talks to GitHub and
``claude_review_grants.py`` is the command line. Standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

REQUEST_LABEL = "claude-review-grant-request"
GRANT_LABEL = "claude-review-grant"
APPROVE_LINE = "/approve-claude-reviews"
#: Only the ledger repository's owner approves (founders' decision, 2026-12-16, hstack#6573); MEMBER and
#: COLLABORATOR never count.
APPROVER_ASSOCIATION = "OWNER"
SLOT_PREFIX = "crg-"
_SLOT_RE = re.compile(r"crg-([1-9][0-9]{0,19})-([1-9][0-9]{0,5})")
_MARKER_RE = re.compile(r"<!-- hstack-claude-review-([a-z]+) v1 (.*) -->")
_VALUE_RE = re.compile(r"[A-Za-z0-9_.:,/-]*")
MARKER_FIELDS: Mapping[str, tuple[str, ...]] = {
    "grant": ("approval", "reviews"),
    "claim": ("slot", "repo", "run", "attempt", "job", "pr", "head", "state", "rungs"),
    "waiting": ("repo", "pr", "head", "run", "attempt", "job"),
    "merged": ("into",),
}
_COUNTED_STATES = ("claimed", "verdict:", "no-verdict")


@dataclass(frozen=True)
class Comment:
    """An issue comment of the ledger: ids, author, server-side creation time and body."""

    id: int
    issue: int
    author: str
    association: str
    body: str
    created_at: str


@dataclass(frozen=True)
class Issue:
    """A ledger issue (never a pull request): number, state, labels, body and server-side times."""

    number: int
    state: str
    labels: tuple[str, ...]
    body: str
    created_at: str
    url: str = ""


@dataclass(frozen=True)
class Grant:
    """A grant: the approval it spends, the lowest-numbered issue naming it, and its declared size."""

    approval: int
    issue: int
    declared: int
    state: str


@dataclass(frozen=True)
class ReviewKey:
    """The review asking for a slot: repository, PR, head, and the job's run, attempt and id."""

    repo: str
    pr: int
    head: str
    run: int
    attempt: int
    job: int


def first_line(body: str) -> str:
    """The first non-empty line of ``body``, stripped; ``""`` for a blank body."""
    for line in body.splitlines():
        if line.strip():
            return line.strip()
    return ""


def format_marker(kind: str, fields: Mapping[str, str]) -> str:
    """The one-line marker of ``kind``; refuses a missing field or a value a parser would split."""
    names = MARKER_FIELDS[kind]
    if set(fields) != set(names):
        raise ValueError(f"{kind} marker needs exactly {names}, got {sorted(fields)}")
    for name in names:
        if not _VALUE_RE.fullmatch(fields[name]):
            raise ValueError(f"{kind} marker field {name}={fields[name]!r} holds a character outside "
                             f"{_VALUE_RE.pattern}")
    pairs = " ".join(f"{name}={fields[name]}" for name in names)
    return f"<!-- hstack-claude-review-{kind} v1 {pairs} -->"


def parse_marker(kind: str, body: str) -> dict[str, str] | None:
    """The fields of the ``kind`` marker on ``body``'s first non-empty line; None unless exact and complete."""
    match = _MARKER_RE.fullmatch(first_line(body))
    if match is None or match.group(1) != kind:
        return None
    fields: dict[str, str] = {}
    for token in match.group(2).split():
        name, sep, value = token.partition("=")
        if not sep or name in fields or name not in MARKER_FIELDS[kind] or not _VALUE_RE.fullmatch(value):
            return None
        fields[name] = value
    return fields if set(fields) == set(MARKER_FIELDS[kind]) else None


def is_approval(comment: Comment, issue_labels: Iterable[str]) -> bool:
    """The approval test: an OWNER comment, first line exactly the approve line, on a request issue."""
    return (
        comment.association == APPROVER_ASSOCIATION
        and first_line(comment.body) == APPROVE_LINE
        and REQUEST_LABEL in set(issue_labels)
    )


def grants(issues: Iterable[Issue]) -> list[Grant]:
    """One grant per approval named by a well-formed grant issue, oldest approval first.

    Two issues naming one approval are one grant (the lowest-numbered issue), so a copy never adds slots.
    Validity of the approval itself is checked by the caller against GitHub (:func:`is_approval`).
    """
    best: dict[int, Grant] = {}
    for issue in issues:
        fields = parse_marker("grant", issue.body) if GRANT_LABEL in issue.labels else None
        if fields is None or not (fields["approval"].isdigit() and fields["reviews"].isdigit()):
            continue
        approval, declared = int(fields["approval"]), int(fields["reviews"])
        if approval < 1 or declared < 1:
            continue
        held = best.get(approval)
        if held is None or issue.number < held.issue:
            best[approval] = Grant(approval, issue.number, declared, issue.state)
    return [best[approval] for approval in sorted(best)]


def grant_size(grant: Grant, max_reviews: int) -> int:
    """A grant is worth what it declares, never more than the policy's reviews per approval."""
    if max_reviews < 1:
        raise ValueError(f"max reviews per approval must be at least 1, got {max_reviews}")
    return min(grant.declared, max_reviews)


def slot_label(approval: int, k: int) -> str:
    """The label whose creation reserves slot ``k`` of ``approval``."""
    return f"{SLOT_PREFIX}{approval}-{k}"


def parse_slot_label(name: str) -> tuple[int, int] | None:
    """``(approval, k)`` of a slot label; None for any other label (a probe label included)."""
    match = _SLOT_RE.fullmatch(name)
    return (int(match.group(1)), int(match.group(2))) if match else None


def taken_slots(labels: Iterable[str], approval: int, size: int) -> frozenset[int]:
    """The slots of ``approval`` within ``1..size`` whose label exists."""
    taken: set[int] = set()
    for name in labels:
        parsed = parse_slot_label(name)
        if parsed is not None and parsed[0] == approval and 1 <= parsed[1] <= size:
            taken.add(parsed[1])
    return frozenset(taken)


def free_slots(size: int, taken: frozenset[int]) -> list[int]:
    """The slots to try, lowest first; a stale ``taken`` only costs a refused create."""
    return [k for k in range(1, size + 1) if k not in taken]


def full_after(size: int, taken: frozenset[int], k: int) -> bool:
    """Whether reserving ``k`` on top of ``taken`` spends every slot of the grant."""
    return taken | {k} >= set(range(1, size + 1))


def candidates(all_grants: Sequence[Grant], labels: Sequence[str], max_reviews: int) -> list[tuple[Grant, list[int]]]:
    """The grants the listed labels show with a free slot, oldest approval first, with the slots to try.

    The grant issue's open or closed state plays no part: exhaustion is read from the slot labels only, so a
    closed grant whose slot was released is still found.
    """
    found: list[tuple[Grant, list[int]]] = []
    for grant in all_grants:
        size = grant_size(grant, max_reviews)
        free = free_slots(size, taken_slots(labels, grant.approval, size))
        if free:
            found.append((grant, free))
    return found


def approved_requests(requests: Iterable[Issue], comments: Mapping[int, Sequence[Comment]]) -> frozenset[int]:
    """The request issues that carry a valid approval comment."""
    return frozenset(
        issue.number
        for issue in requests
        if any(is_approval(comment, issue.labels) for comment in comments.get(issue.number, ()))
    )


def canonical_request(open_requests: Iterable[Issue], approved: frozenset[int]) -> int | None:
    """The lowest-numbered open request with no valid approval; None when there is none."""
    numbers = [issue.number for issue in open_requests if issue.state == "open" and issue.number not in approved]
    return min(numbers) if numbers else None


def review_fields(key: ReviewKey) -> dict[str, str]:
    """The marker fields that name a review."""
    return {
        "repo": key.repo, "pr": str(key.pr), "head": key.head,
        "run": str(key.run), "attempt": str(key.attempt), "job": str(key.job),
    }


def waiting_marker(key: ReviewKey) -> str:
    """The first line of a waiting record on the request."""
    return format_marker("waiting", review_fields(key))


def waiting_listed(comments: Iterable[Comment], key: ReviewKey) -> bool:
    """Whether the request already lists this repository, head, run and attempt."""
    wanted = review_fields(key)
    for comment in comments:
        fields = parse_marker("waiting", comment.body)
        if fields is not None and all(fields[name] == wanted[name] for name in ("repo", "head", "run", "attempt")):
            return True
    return False


def claim_marker(slot: int, key: ReviewKey, state: str, rungs: Sequence[str]) -> str:
    """The first line of a claim comment."""
    return format_marker("claim", {"slot": str(slot), **review_fields(key), "state": state, "rungs": ",".join(rungs)})


def valid_outcome(outcome: str) -> bool:
    """A settle outcome: ``verdict:<V>``, ``no-verdict`` or ``released:<reason>``."""
    head, sep, tail = outcome.partition(":")
    if outcome == "no-verdict":
        return True
    return bool(sep) and head in ("verdict", "released") and bool(re.fullmatch(r"[A-Za-z0-9_.-]+", tail))


def parse_time(text: str) -> datetime:
    """A GitHub ISO-8601 time (``Z`` or an offset) as an aware datetime."""
    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if parsed.tzinfo is None:
        raise ValueError(f"time {text!r} carries no zone; expected a trailing Z or an offset")
    return parsed


def iso(moment: datetime) -> str:
    """An aware time as GitHub writes it (UTC, trailing ``Z``)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_window(created_at: str, now: datetime, hours: float) -> bool:
    """Whether a server-side time falls in the last ``hours`` before ``now``."""
    return parse_time(created_at) >= now - timedelta(hours=hours)


def counted_claim(fields: Mapping[str, str]) -> bool:
    """A claim that spent a review: claimed, with a verdict or without; never released or uncertain."""
    return fields["state"].startswith(_COUNTED_STATES)


def rung_counts(claims: Iterable[tuple[str, Mapping[str, str]]], now: datetime, hours: float) -> dict[str, int]:
    """Per Claude rung, the counted claims created in the window (``(created_at, fields)`` pairs)."""
    counts: dict[str, int] = {}
    for created_at, fields in claims:
        if not counted_claim(fields) or not in_window(created_at, now, hours):
            continue
        for rung in filter(None, fields["rungs"].split(",")):
            counts[rung] = counts.get(rung, 0) + 1
    return dict(sorted(counts.items()))


def slot_label_count(labels: Iterable[str], approval: int) -> int:
    """Every slot label of ``approval``, those beyond its size included (the board FAILs on them)."""
    return sum(1 for name in labels if (parsed := parse_slot_label(name)) is not None and parsed[0] == approval)


def grant_summary(
    grant: Grant, size: int, labels: Sequence[str], claims: Sequence[Mapping[str, str]],
) -> dict[str, object]:
    """One grant's arithmetic for the report: slots taken and left, its counted claims, and any excess."""
    taken = taken_slots(labels, grant.approval, size)
    every = slot_label_count(labels, grant.approval)
    counted = [fields for fields in claims if counted_claim(fields)]
    return {
        "issue": grant.issue, "approval": grant.approval, "state": grant.state, "size": size,
        "slot_labels": every, "slots_left": size - len(taken), "valid_claims": len(counted),
        # Any label outside 1..size is excess, whatever gaps the in-range slots have.
        "over": every > len(taken) or len(counted) > size,
    }


def age_hours(created_at: str, now: datetime) -> float:
    """Hours since a server-side time, one decimal."""
    return round((now - parse_time(created_at)).total_seconds() / 3600, 1)
