"""Row ``claude_review_request`` (programme claude-review-budget-2026-12, row 7; hstack#6573): the open request for a
founders' approval of Claude reviews, and what the relay did with it.

PASS with no open request. WARN, each finding naming what to do:

* an unapproved request is open: its age, how many reviews wait and in which repositories; the founders comment
  ``/approve-claude-reviews`` on it. More than one unapproved request open is its own finding (the relay merges
  them into the lowest-numbered one);
* an approved request whose reconciliation is not finished 30 minutes after the approval. With no relay record on it
  the relay is down, and the jobs not yet recorded are named; with records on it the relay is running and a job still
  without one is pending verification (the job's verdict is not yet there);
* a notice-uncertain record: the room was unreadable when the founders were to be told.

The records are the relay's (row 6): a waiting record is ``hstack-claude-review-waiting`` (a review job asking), a
final record is ``hstack-claude-review-rerun`` with ``repo=``, ``run=``, ``job=`` and a ``result=``, and the room
notice's doubt is ``hstack-claude-review-notice-uncertain``. Only a comment by the Actions bot or the ledger's OWNER
counts, as for the relay. The waiting format is the grant helper's (``parse_marker``); the two relay-only markers are
read here, field by field.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta

import claude_review_grants_rules as rules

from check_platform.claude_reviews_ledger import Ledger, RequestReading
from check_platform.context import Context
from check_platform.rows import Row, Status

SECTION = "claude_reviews"
ROW = "claude_review_request"
TARGET = "no open request for a founders' approval; an approved one reconciled within 30 minutes"
RECONCILE_MINUTES = 30
TRUSTED_BOT = "github-actions[bot]"
_RELAY_RE = re.compile(r"<!-- hstack-claude-review-(rerun|notice-uncertain) v1 (.*) -->")
_PAIR = re.compile(r"[a-z]+=[A-Za-z0-9_.:,/-]*")


@dataclass(frozen=True)
class Finding:
    """One thing to WARN about, with the action that clears it."""

    text: str
    action: str


def _trusted(comment: rules.Comment) -> bool:
    return comment.association == rules.APPROVER_ASSOCIATION or comment.author == TRUSTED_BOT


def _relay_fields(comment: rules.Comment, kind: str) -> dict[str, str] | None:
    """The fields of a relay marker of ``kind`` on a trusted comment's first line; None otherwise."""
    match = _RELAY_RE.fullmatch(rules.first_line(comment.body))
    if match is None or match.group(1) != kind or not _trusted(comment):
        return None
    tokens = match.group(2).split()
    if not all(_PAIR.fullmatch(token) for token in tokens):
        return None
    return dict(token.split("=", 1) for token in tokens)


def waiting(comments: Iterable[rules.Comment]) -> list[tuple[dict[str, str], rules.Comment]]:
    """The valid waiting records of a request, with their comments."""
    return [(fields, c) for c in comments if _trusted(c) and (fields := rules.parse_marker("waiting", c.body))]


def _recorded(comments: Iterable[rules.Comment]) -> set[tuple[str, str, str]]:
    fields = (_relay_fields(c, "rerun") for c in comments)
    return {(f.get("repo", ""), f.get("run", ""), f.get("job", "")) for f in fields if f is not None}


def _unapproved(requests: list[RequestReading], ledger: Ledger) -> list[Finding]:
    first = min(requests, key=lambda r: r.issue.number)
    records = waiting(first.comments)
    repos = sorted({fields["repo"] for fields, _ in records})
    age = rules.age_hours(first.issue.created_at, ledger.now)
    url = first.issue.url or f"https://github.com/{ledger.repo}/issues/{first.issue.number}"
    where = f" in {', '.join(repos)}" if repos else ""
    found = [Finding(f"request #{first.issue.number} open {age} h, {len(records)} reviews wait{where}",
                     f"the founders comment {rules.APPROVE_LINE} on {url}")]
    if len(requests) > 1:
        extra = ", ".join(f"#{r.issue.number}" for r in requests if r is not first)
        found.append(Finding(f"more than one unapproved request is open (also {extra})",
                             f"the relay merges them into #{first.issue.number}; run it, or copy each waiting "
                             "record there and close the others"))
    return found


def _job(fields: dict[str, str]) -> str:
    return f"{fields['repo']} run {fields['run']} job {fields['job']}"


def _approved(request: RequestReading, ledger: Ledger, ctx: Context) -> list[Finding]:
    approval = request.approval
    if approval is None or ledger.now - rules.parse_time(approval.created_at) <= timedelta(minutes=RECONCILE_MINUTES):
        return []
    done = _recorded(request.comments)
    missing = [(fields, c) for fields, c in waiting(request.comments)
               if (fields["repo"], fields["run"], fields["job"]) not in done]
    number, at = request.issue.number, ctx.when(rules.parse_time(approval.created_at))
    if not done:
        names = "; ".join(_job(fields) for fields, _ in missing) or "no waiting job listed"
        return [Finding(f"request #{number} approved at {at} and the relay has recorded nothing on it; jobs not yet "
                        f"recorded: {names}",
                        "run the relay of the Claude review grants on the development host "
                        "(`hstack review-grant relay --once`) and read why it did not")]
    late = [fields for fields, c in missing if ledger.now - rules.parse_time(c.created_at)
            > timedelta(minutes=RECONCILE_MINUTES)]
    if not late:
        return []
    return [Finding(f"request #{number}: {len(late)} jobs pending verification over {RECONCILE_MINUTES} minutes: "
                    + "; ".join(_job(fields) for fields in late),
                    "read each job's verdict on its PR: the relay re-runs a job only after its INFRASTRUCTURE "
                    "verdict naming the approval is there; a job that stays pending 2 hours is recorded refused")]


def _uncertain(request: RequestReading) -> list[Finding]:
    if not any(_relay_fields(c, "notice-uncertain") is not None for c in request.comments):
        return []
    url = request.issue.url or f"#{request.issue.number}"
    return [Finding(f"request #{request.issue.number}: the room notice to the founders is uncertain",
                    f"tell the founders directly that {url} waits for {rules.APPROVE_LINE}")]


def request_row(ledger: Ledger, ctx: Context) -> Row:
    """The request row; see the module docstring."""
    if not ledger.requests:
        return Row(ROW, SECTION, Status.PASS, f"no open request in the ledger {ledger.repo}", TARGET)
    unapproved = [r for r in ledger.requests if r.approval is None]
    found = _unapproved(unapproved, ledger) if unapproved else []
    for request in ledger.requests:
        found += _approved(request, ledger, ctx) + _uncertain(request)
    if not found:
        return Row(ROW, SECTION, Status.PASS, f"{len(ledger.requests)} approved request(s) being reconciled", TARGET)
    return Row(ROW, SECTION, Status.WARN, "; ".join(f.text for f in found)[:400], TARGET, (),
               "; ".join(f.action for f in found))
