"""``ci`` row ``review_delivery``: did Agent Review answer with a verdict, or publish that it could not?

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``reviewers_review_completion``.
When every reviewer of the cascade refuses, the job still publishes a comment (``## Agent Review`` ... INFRASTRUCTURE)
with no verdict, and the PR waits without a word: the review rows count the verdicts that came, and
``reviewer_credentials`` covers only a dead login. On 2026-10-17 a whole day of PRs sat like that with no FAIL row.

* FAIL when an open PR's CURRENT head has such a comment as its newest Agent Review one: nothing re-runs it by itself;
* WARN when only superseded heads had one in the last :data:`WINDOW_HOURS` h: the chain failed, the PRs moved on;
* PASS otherwise, with the number of current heads that carry a verdict; NA with no open PR.

Whatever the grade, a head without a review in the comments read is named when it has older ones, and each review
without a verdict says in the evidence which reviewers refused and with what (:mod:`review_refusals`).

Reads: one GraphQL call per 50 open PRs (their head and newest :data:`COMMENTS` comments), cached as a reduction: a
comment body runs to tens of KB and is never kept. Comments count only from the logins the merge gate trusts. The
same reading serves ``merge_flow_clean_reviews_open``, ``merge_flow_deferred_unmerged`` and
``issues_followup_unowned``: :func:`open_prs`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Final

from _own_pr_review_state_deferral import _crosslinks, _newest, _scan_deferral_crosslinks
from _own_pr_review_state_parse import _SHA_RE, _TRUSTED_AGENT_REVIEW_LOGINS, _structured_current_review_counts

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, guarded, parse_instant
from check_platform.review_refusals import refusals, told
from check_platform.reviews_listing import as_object, fail, nodes_and_cursor, objects
from check_platform.rows import VALUE_CHARS, Row, Status

ROW: Final = "review_delivery"
SECTION: Final = "ci"
PLACE: Final = 30
WINDOW_HOURS: Final = 6
MAX_PAGES: Final = 10
COMMENTS: Final = 20
VERDICTS: Final = ("PASS", "FAIL")
#: What the merge gate takes: a list of findings kept in an ISSUE.
ISSUE_FORM: Final = "MEDIUMs deferred to issue #"
TITLE: Final = re.compile(r"^## Agent Review . (?P<label>[A-Z_]+)")
TARGET: Final = ("no open PR's current head is left with a review that gave no verdict; none on a superseded head in "
                 f"{WINDOW_HOURS} h")
ACTION: Final = ("read the `Reviewer Diagnostics` of each PR's newest Agent Review comment for why each reviewer "
                 "refused, fix that (a dead login: row reviewer_credentials), then rerun its job: "
                 "`gh run rerun --job <the Agent Review job id>`")
QUERY: Final = f"""
query($owner: String!, $name: String!__DECLARED__) {{
  repository(owner: $owner, name: $name) {{
    pullRequests(states: OPEN, first: 50__AFTER__) {{
      nodes {{ number headRefOid title body isDraft mergeable headRefName labels(first: 100) {{ nodes {{ name }} }}
        comments(last: {COMMENTS}) {{
        totalCount nodes {{ createdAt author {{ login }} body }}
      }} }}
      pageInfo {{ hasNextPage endCursor }}
    }}
  }}
}}
"""


def _counts(body: str, sha: str) -> dict[str, int] | None:
    """How many findings of each severity a verdict has, by the classifier's own reader; None when it refuses it."""
    try:
        return _structured_current_review_counts(body, sha)
    except ValueError:
        return None


def _deferral(comments: Sequence[Mapping[str, object]], head: str,
              reviews: Sequence[Mapping[str, object]]) -> dict[str, object] | None:
    """The issue and time of the newest ``MEDIUMs deferred to issue #N`` comment, when it names *head* and came after
    that head's first review, by the classifier's own scan; None otherwise."""
    given = [str(row["at"]) for row in reviews if row["sha"] and head.startswith(str(row["sha"]))]
    rows = [dict(comment) for comment in comments]
    if not given or not _scan_deferral_crosslinks(rows, head, min(given)).latest_names_current_head:
        return None
    link = _newest(_crosslinks(rows, head))
    if link is None or not link.body.startswith(ISSUE_FORM):  # the gate refuses the older form, which names no issue
        return None
    return {"issue": link.issue, "at": link.created_at}


def publication(comment: Mapping[str, object]) -> dict[str, object] | None:
    """A trusted Agent Review comment as its label, commit and time; None for any other comment."""
    author, body = comment.get("author"), str(comment.get("body") or "").lstrip()
    title = TITLE.match(body)
    login = author.get("login") if isinstance(author, dict) else None
    if title is None or login not in _TRUSTED_AGENT_REVIEW_LOGINS:
        return None
    sha = _SHA_RE.search(body)
    return {"label": title["label"], "sha": sha.group(1) if sha else "", "at": str(comment.get("createdAt")),
            "counts": _counts(body, sha.group(1)) if sha and title["label"] in VERDICTS else None,
            "refused": [] if title["label"] in VERDICTS else refusals(body)}


def _reduced(node: Mapping[str, object]) -> dict[str, object]:
    """One PR as its number, head and Agent Review comments; ``cut`` when it has comments this read did not take."""
    what = f"PR #{node.get('number')} comments"
    comments, total = objects(node.get("comments"), what), as_object(node.get("comments"), what).get("totalCount")
    if isinstance(total, bool) or not isinstance(total, int):
        raise fail(f"{what} carry no totalCount")
    reviews = [found for comment in comments if (found := publication(comment)) is not None]
    return {"pr": node.get("number"), "head": node.get("headRefOid"), "cut": total > len(comments),
            "title": node.get("title"), "body": node.get("body"), "branch": node.get("headRefName"),
            "draft": node.get("isDraft"), "mergeable": node.get("mergeable"), "labels": node.get("labels"),
            "comments": total, "reviews": reviews,
            "deferral": _deferral(comments, str(node.get("headRefOid")), reviews)}


def _page(ctx: Context, cursor: str | None) -> tuple[list[dict[str, object]], str | None]:
    owner, name = ctx.repo.split("/", 1)
    variables: dict[str, str | bool] = {"owner": owner, "name": name, **({"after": cursor} if cursor else {})}
    query = QUERY.replace("__DECLARED__", ", $after: String!" if cursor else "")
    answer = as_object(ctx.gh.graphql_uncached(query.replace("__AFTER__", ", after: $after" if cursor else ""),
                                               variables), "the open PR listing")
    if answer.get("errors"):
        raise fail(f"the open PR listing answered errors: {str(answer['errors'])[:200]}")
    repository = as_object(as_object(answer.get("data"), "data").get("repository"), "data.repository")
    nodes, following = nodes_and_cursor(repository.get("pullRequests"), "open PR listing")
    return [_reduced(node) for node in nodes], following


def _listing(ctx: Context) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        found, cursor = _page(ctx, cursor)
        rows += found
        if cursor is None:
            return rows
    raise fail(f"over {MAX_PAGES * 50} open PRs; a part is never graded")


def _by_time(pr: Mapping[str, object]) -> list[dict[str, object]]:
    return sorted(as_list(pr.get("reviews"), "cached reviews"), key=lambda row: parse_instant(str(row["at"])))


def on_head(pr: Mapping[str, object]) -> list[dict[str, object]]:
    """The Agent Review comments on the pull request's current head, oldest first."""
    return [row for row in _by_time(pr) if row["sha"] and str(pr.get("head")).startswith(str(row["sha"]))]


def _behind(ctx: Context, pr: Mapping[str, object]) -> list[dict[str, object]]:
    """The reviews without a verdict that superseded heads got in the window."""
    current, since = on_head(pr), ctx.now - timedelta(hours=WINDOW_HOURS)
    return [row for row in _by_time(pr) if row not in current and row["label"] not in VERDICTS
            and parse_instant(str(row["at"])) >= since]


def _told(pr: Mapping[str, object], review: Mapping[str, object]) -> str:
    causes = review.get("refused")
    if not isinstance(causes, list):
        raise fail(f"PR #{pr.get('pr')}: a cached review carries no list of refusals")
    return f"#{pr.get('pr')} at {str(review['sha'])[:9] or 'a commit it does not name'}: {told(causes)}"


def _refused(ctx: Context, pr: Mapping[str, object]) -> list[str]:
    """Who refused, for each review of the current head without a verdict, then for those of the superseded heads."""
    current = [row for row in on_head(pr) if row["label"] not in VERDICTS]
    return [_told(pr, row) for row in (*current, *_behind(ctx, pr))]


def grade(ctx: Context, prs: Sequence[Mapping[str, object]]) -> Row:
    stuck: list[str] = []
    passed_by: set[str] = set()
    unread: list[str] = []
    answered = 0
    for pr in prs:
        current = on_head(pr)
        if current and current[-1]["label"] in VERDICTS:
            answered += 1
        elif current:
            stuck.append(f"#{pr.get('pr')} ({current[-1]['label']}, {ctx.when(parse_instant(str(current[-1]['at'])))})")
        elif pr.get("cut"):
            unread.append(f"#{pr.get('pr')}")
        passed_by |= {f"#{pr.get('pr')}" for _ in _behind(ctx, pr)}
    refused = [line for pr in prs for line in _refused(ctx, pr)]
    notice = (f"; no review in the newest {COMMENTS} comments, older ones not read: {', '.join(unread)}"
              if unread else "")
    if stuck:
        return Row(ROW, SECTION, Status.FAIL, f"{len(stuck)} open PR(s) whose current head has a review without a "
                   f"verdict: {', '.join(stuck)}{notice}"[:VALUE_CHARS], TARGET,
                   (*stuck, *refused, *(f"older comments not read: {pr}" for pr in unread)), ACTION)
    said = f"{answered} of {len(prs)} current heads carry a verdict{notice}"
    if passed_by:
        return Row(ROW, SECTION, Status.WARN, f"{said}; in {WINDOW_HOURS} h a superseded head got none on "
                   f"{', '.join(sorted(passed_by))}"[:VALUE_CHARS], TARGET, tuple(refused), ACTION)
    return Row(ROW, SECTION, Status.PASS if prs else Status.NA, said if prs else "no open PR", TARGET, tuple(refused))


def open_prs(ctx: Context) -> list[dict[str, object]]:
    """Every open pull request as this row reads it: ``pr head title body branch draft mergeable labels ...``."""
    listed = ctx.gh.remember(f"review-delivery:v3:{ctx.repo}", TTL_LIVE_SECONDS, lambda: _listing(ctx))
    return as_list(listed, "cached open PR reviews")


def _measure(ctx: Context) -> Row:
    return grade(ctx, open_prs(ctx))


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _measure(ctx))
