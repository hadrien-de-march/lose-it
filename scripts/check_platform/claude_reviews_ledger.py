"""The board's reading of the Claude review ledger (programme claude-review-budget-2026-12, row 7; hstack#6573).

Founders' decisions, 2026-12-16: every Claude reviewer rung runs only with the founders' approval, 20 reviews per
approval; one fleet ledger. The ledger is issues of one repository: grants labelled ``claude-review-grant`` (one
claim comment per review, one ``crg-<approval>-<k>`` label per slot) and requests labelled
``claude-review-grant-request``. The formats, the approval test and the counting rules are the grant helper's
(``claude_review_grants_rules.py``); this module only reads and never restates them.

The ledger repository is ``review.claude_grants.ledger_repo`` of the repository's ``.hstack.yaml`` (absent: this
repository), read the way ``reviewer_auth`` reads ``linux_runners``. The ledger token is the helper's own
(``ledger_token``) for a ledger in another repository, so that one needs its token file, and one that cannot be read is
``MeasureError``: every row built from it is UNKNOWN, never green. This repository's own ledger is read as the account
of the board's other reads, whatever a token file holds. REST only, no GraphQL.

Which grants are read in full (claims, approval): every open grant and every grant touched in the last
:data:`READ_DAYS` days, so a closed, fully spent grant older than that costs no call. Its slot labels are read
with the others, so a slot over its size still shows. Its claims are not read, and ``Ledger.skipped_grants`` says so:
a claim updates its grant, so only claims older than the last :data:`READ_DAYS` days can be missing.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import claude_review_grants_flows as flows
import claude_review_grants_ops as ops
import claude_review_grants_rules as rules
from claude_review_grants_ledger import Api, GhApi, Unprovable, ledger_token, valid_repo
from deploy_evidence_gh import GhCredentialError, gh_env

from check_platform.context import Context
from check_platform.reviews_listing import WINDOW_DAYS
from check_platform.rows import MeasureError

#: The size of one approval (founders' decision, 2026-12-16, hstack#6573); the helper takes it as an argument.
MAX_REVIEWS_PER_APPROVAL = 20
#: Grants touched this recently are read in full: the review window of the ``reviews`` section plus a day.
READ_DAYS = WINDOW_DAYS + 1
API_TIMEOUT_SECONDS = 30.0
CONFIG_NAME = ".hstack.yaml"


@dataclass(frozen=True)
class Claim:
    """One claim comment of a grant issue: its server-side time and its marker fields."""

    at: str
    fields: Mapping[str, str]


@dataclass(frozen=True)
class GrantReading:
    """One grant: the helper's summary of it, its approval test, and what the board still has to flag."""

    grant: rules.Grant
    created_at: str
    size: int
    summary: Mapping[str, object]
    approval: rules.Comment | None
    #: Why the approval fails the approval test; ``""`` when it passes or the grant was not read in full.
    fault: str
    #: Open grant issues that name the same approval as this grant's lowest-numbered one.
    copies: tuple[int, ...]


@dataclass(frozen=True)
class RequestReading:
    """One open request issue, its comments, and the comment that approves it (None: not approved)."""

    issue: rules.Issue
    comments: tuple[rules.Comment, ...]
    approval: rules.Comment | None


@dataclass(frozen=True)
class Ledger:
    """Everything the four rows grade: the ledger repository, the clock, grants, claims and open requests."""

    repo: str
    now: datetime
    grants: tuple[GrantReading, ...]
    claims: tuple[Claim, ...]
    requests: tuple[RequestReading, ...]
    #: The creation time of the oldest grant issue; ``""`` when the ledger holds none.
    first_grant_at: str
    #: Closed grants whose claims were not read (untouched for :data:`READ_DAYS` days); 0: every claim was read.
    skipped_grants: int = 0


def _default_api(ctx: Context, ledger: str) -> Api:
    """The helper's transport, holding the token in the child's environment only.

    A ledger in another repository is read with its token file. This repository's own is read as the board's other
    reads are: with the rendered ``github_login`` when there is one, else as ``gh`` finds its account (an exported
    token, or the isolated ``GH_CONFIG_DIR`` of the scheduled board). :func:`read` has already refused an account that
    did not resolve.
    """
    if ledger.lower() != ctx.repo.lower():
        return GhApi(ledger_token(ledger, ctx.repo, os.environ, ctx.home), API_TIMEOUT_SECONDS)
    try:
        pinned = gh_env(ctx.evidence.github_login)
    except (OSError, GhCredentialError) as exc:
        raise Unprovable("no_job_token", str(exc)) from None
    return GhApi(pinned["GH_TOKEN"] if pinned else None, API_TIMEOUT_SECONDS)


#: Replaced by the tests: the board's one door to GitHub for the ledger.
API_FACTORY: Callable[[Context, str], Api] = _default_api


def _block(path: Path, name: str, value: object) -> dict[object, object]:
    """``value`` as a mapping; anything else is :class:`MeasureError`, never "not configured"."""
    if not isinstance(value, dict):
        raise MeasureError(f"read {path}", f"{name} must be a mapping, got {type(value).__name__}")
    return value


def ledger_repo(ctx: Context) -> str:
    """``review.claude_grants.ledger_repo`` of ``.hstack.yaml``; this repository when absent. A malformed block is
    :class:`MeasureError`: read as absent, it graded the wrong ledger green."""
    path = ctx.repo_root / CONFIG_NAME
    if not path.is_file():
        return ctx.repo
    import yaml

    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise MeasureError(f"read {path}", f"not readable YAML ({type(exc).__name__})") from None
    # The config loader's rules: `review:` with nothing under it is absent, any other present block is a mapping.
    raw = _block(path, "the file", doc).get("review")
    review = {} if raw is None else _block(path, "review", raw)
    block = _block(path, "review.claude_grants", review.get("claude_grants", {}))
    if "ledger_repo" not in block:
        return ctx.repo
    named = block["ledger_repo"]
    if not isinstance(named, str) or not valid_repo(named):
        raise MeasureError(f"read {path}", f"review.claude_grants.ledger_repo is {named!r}, not owner/name")
    return named


def approval_fault(api: Api, ledger: str, approval: int) -> tuple[rules.Comment | None, str]:
    """The approval comment and why it fails the approval test (``""`` when it passes)."""
    comment = ops.fetch_comment(api, ledger, approval)
    if comment is None:
        return None, f"its approval, comment {approval}, does not exist"
    issue = ops.fetch_issue(api, ledger, comment.issue)
    if issue is None or rules.REQUEST_LABEL not in issue.labels:
        return comment, f"its approval, comment {approval}, is not on a {rules.REQUEST_LABEL} issue"
    if comment.association != rules.APPROVER_ASSOCIATION:
        return comment, (f"its approval, comment {approval}, is by {comment.author} "
                         f"({comment.association}), not the {rules.APPROVER_ASSOCIATION}")
    if not rules.is_approval(comment, issue.labels):
        return comment, f"its approval, comment {approval}, does not start with {rules.APPROVE_LINE}"
    return comment, ""


def _claims_of(api: Api, ledger: str, number: int) -> list[Claim]:
    found = [(comment.created_at, rules.parse_marker("claim", comment.body)) for comment in
             ops.issue_comments(api, ledger, number)]
    return [Claim(at, fields) for at, fields in found if fields is not None]


def _copies(issues: list[rules.Issue]) -> dict[int, tuple[int, ...]]:
    """Per approval, the OPEN grant issues beyond its lowest-numbered one (a closed duplicate is harmless)."""
    named: dict[int, list[rules.Issue]] = defaultdict(list)
    for issue in issues:
        fields = rules.parse_marker("grant", issue.body) if rules.GRANT_LABEL in issue.labels else None
        if fields is not None and fields["approval"].isdigit():
            named[int(fields["approval"])].append(issue)
    return {approval: tuple(i.number for i in group[1:] if i.state == "open")
            for approval, group in named.items() if len(group) > 1}


def _grant_reading(api: Api, ledger: str, grant: rules.Grant, created_at: str,
                   labels: list[str], read_fully: bool) -> tuple[GrantReading, list[Claim]]:
    size = rules.grant_size(grant, MAX_REVIEWS_PER_APPROVAL)
    claims = _claims_of(api, ledger, grant.issue) if read_fully else []
    comment, fault = approval_fault(api, ledger, grant.approval) if read_fully else (None, "")
    summary = rules.grant_summary(grant, size, labels, [claim.fields for claim in claims])
    return GrantReading(grant, created_at, size, summary, comment, fault, ()), claims


def _requests(api: Api, ledger: str) -> tuple[RequestReading, ...]:
    issues, comments, _ = flows.open_requests(api, ledger)
    return tuple(RequestReading(issue, tuple(comments[issue.number]), next(
        (c for c in comments[issue.number] if rules.is_approval(c, issue.labels)), None)) for issue in issues)


def read_ledger(api: Api, ledger: str, now: datetime) -> Ledger:
    """One read of the whole ledger; any :class:`Unprovable` propagates."""
    labels = ops.slot_labels(api, ledger)
    issues = ops.issues_by_label(api, ledger, rules.GRANT_LABEL, "all")
    since = rules.iso(now - timedelta(days=READ_DAYS))
    recent = {issue.number for issue in ops.issues_by_label(api, ledger, rules.GRANT_LABEL, "all", since)}
    created = {issue.number: issue for issue in issues}
    copies = _copies(issues)
    readings: list[GrantReading] = []
    claims: list[Claim] = []
    skipped = 0
    for grant in rules.grants(issues):
        issue = created[grant.issue]
        full = issue.state == "open" or grant.issue in recent
        skipped += int(not full)
        reading, found = _grant_reading(api, ledger, grant, issue.created_at, labels, full)
        readings.append(replace(reading, copies=copies.get(grant.approval, ())))
        claims += found
    first = min((issue.created_at for issue in issues), key=rules.parse_time, default="")
    return Ledger(ledger, now, tuple(readings), tuple(claims), _requests(api, ledger), first, skipped)


def read(ctx: Context) -> Ledger:
    """The ledger of this board's configuration; a failed read is :class:`MeasureError` (UNKNOWN rows)."""
    ctx.gh.may_read_uncached("REST")
    ledger = ledger_repo(ctx)
    try:
        return read_ledger(API_FACTORY(ctx, ledger), ledger, ctx.now)
    except Unprovable as exc:
        raise MeasureError(f"read the Claude review ledger {ledger} (issues, labels and comments)", str(exc)) from None
