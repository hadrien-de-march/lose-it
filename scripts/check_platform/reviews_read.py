"""The ``reviews`` section's reader (hstack#4862): the window's merged PRs, each reduced to its Agent Review verdicts.

One listing of the window's merged PRs (``reviews_listing.merged_since``, hstack#5237: no search cap, cached an
hour), then one reduced record per merged PR, cached for :data:`CACHE_RETENTION_SECONDS`: a merged PR never changes,
so a daily board reads only the PRs merged since its last run. The record keeps what the rows grade and nothing
else, because verdict bodies run to tens of KB each. #4864 measured why the cache matters: two uncached 30-day runs
spent about 160 calls on the day six sessions emptied the shared 5,000/h quota and broke a guarded merge mid-way.
Inside that record, a head's first verdict waits from the head's first pull_request run on THIS PR's head branch,
one REST run listing per head (:data:`RUNS_PATH`, hstack#5069), so a head two PRs share never lends one PR's run to
the other.

A verdict is a TRUSTED Agent Review publication (``trusted_publications``, the classifier's own reader: comments and
submitted reviews by the Actions bot), so a lookalike comment never counts. Its severities come from the canonical
``_review_counts``, the parser ``own_pr_review_state.py`` routes on.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from urllib.parse import quote

from _own_pr_review_state_locate import trusted_publications
from _own_pr_review_state_parse import _review_counts

from check_platform.context import CACHE_RETENTION_SECONDS, Context, parse_instant
from check_platform.reviews_listing import MAX_PAGES, merged_since
from check_platform.reviews_listing import as_object as _dict
from check_platform.reviews_listing import fail as _fail
from check_platform.reviews_listing import nodes_and_cursor as _nodes
from check_platform.reviews_listing import objects as _objects
from check_platform.reviews_listing import page_info as _page_info
from check_platform.reviews_listing import whole as _whole

#: ``__NUMBER__`` is replaced by the PR number, an int this module produced: ``GhReader`` sends every variable as a
#: string, and ``pullRequest(number:)`` takes an ``Int``. Reviews and commits ride on the first page only.
PR_QUERY = """
query($owner: String!, $name: String!, $after: String, $first: Boolean!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: __NUMBER__) {
      mergedAt createdAt headRefName additions deletions
      comments(first: 100, after: $after) {
        nodes { createdAt author { login } body }
        pageInfo { hasNextPage endCursor }
      }
      reviews(first: 100) @include(if: $first) {
        nodes { submittedAt author { login } body }
        pageInfo { hasNextPage }
      }
      commits(last: 100) @include(if: $first) { nodes { commit { oid } } }
    }
  }
}
"""
#: A re-review's own trigger (2026-11-27): every Agent Review attempt on the heads that carry a later verdict, read
#: in ONE extra call per PR that has such a head. ``checkType: ALL`` keeps the attempts a rerun replaced; the
#: default (LATEST) would show only the newest. ``__HEADS__`` is one ``ATTEMPTS_HEAD`` per head, whose oid this
#: module parsed from a verdict's ``**SHA:**`` line (40 hex characters), so it is safe to inline.
ATTEMPTS_QUERY = """
query($owner: String!, $name: String!, $review: String!) {
  repository(owner: $owner, name: $name) {
__HEADS__
  }
}
"""
ATTEMPTS_HEAD = ('    h__OID__: object(oid: "__OID__") { ... on Commit { checkSuites(first: 50) { nodes { app { slug } '
                 'checkRuns(first: 50, filterBy: {checkName: $review, checkType: ALL}) { nodes { startedAt status } '
                 'pageInfo { hasNextPage } } } pageInfo { hasNextPage } } } }')
ACTIONS_APP = "github-actions"
#: The event of the CI run that dispatches a head's first Agent Review. A push-event run (a consumer's push-only
#: backstop workflow) can start before the PR exists, so it is never a review's start.
PR_EVENT = "pull_request"
#: A head's pull_request-event runs from ONE branch, read over REST (hstack#5069). The check suites GraphQL lists are
#: the COMMIT's, so on a head two PRs share they hold both PRs' runs, and a suite's ``branch`` reads null once the
#: branch is deleted, as it is on most merged PRs; a REST run keeps its ``head_branch``. ``{branch}`` is URL-quoted.
RUNS_PATH = ("repos/{repo}/actions/runs?head_sha={oid}&event=" + PR_EVENT
             + "&branch={branch}&per_page={per_page}&page={page}")
RUNS_PER_PAGE = 100
RUNS_JQ = "[.total_count, [.workflow_runs[] | [.head_sha, .head_branch, .event, .created_at]]]"
#: Which start a verdict's wait counts from (definition of 2026-11-27): the head's first verdict from its
#: pull_request CI run's creation, a later verdict of the same head from its own Agent Review attempt.
RULES = ("first", "rereview")
_INFRASTRUCTURE = re.compile(r"^## Agent Review . INFRASTRUCTURE")
_VERDICT = re.compile(r"^## Agent Review\b")
_SHA = re.compile(r"^\*\*SHA:\*\*\s*`([0-9a-f]{40})`", re.MULTILINE)
#: A reused verdict re-affirms an earlier one on an unchanged head: no reviewer ran, so it is no review of a rung.
_REUSED = re.compile(r"^\*\*Reused verdict:\*\*", re.MULTILINE)
#: ``**Used reviewer:** `codex` (`gpt-6.2-sol, effort medium, …`)``: the rung is engine AND model, because the model
#: behind one engine changes with its weekly headroom (#4864: astra, then sol).
_RUN = re.compile(r"^\*\*Run:\*\*\s*\S*/actions/runs/(\d+)", re.MULTILINE)
_USED = re.compile(r"^\*\*(?:Used reviewer|Reviewed by):\*\*\s*`(?P<engine>[\w.-]+)`(?:\s*\(`(?P<model>[^,`]+))?",
                   re.MULTILINE)


@dataclass(frozen=True)
class Review:
    """One trusted, non-INFRASTRUCTURE Agent Review verdict on a merged PR, reduced to what the rows grade."""

    pr: int
    head: str
    rung: str
    high: int
    medium: int
    #: False for a reused verdict, which counts as a round of its head but as no review of a rung.
    fresh: bool
    #: The verdict's time minus its start (:data:`RULES`); None when it cannot be measured.
    wait_seconds: float | None
    #: Why ``wait_seconds`` is None: a key of :data:`UNMEASURED`; None when the wait was measured.
    unmeasured: str | None = None
    #: The rule that chose the start: ``first`` (the head's pull_request CI run) or ``rereview`` (its own attempt).
    rule: str = "first"
    #: The PR's changed lines (additions plus deletions, from the PR object): the HIGH row grades its low side only
    #: on PRs this large or larger (hstack#4783).
    size: int = 0
    #: The Actions run id of the verdict's ``**Run:**`` line, ``""`` when it has none; the claude_review_unclaimed
    #: row matches it to the ledger's claims. ``at`` is the verdict's publication time (ISO 8601).
    run_id: str = ""
    at: str = ""


#: The cache key of a PR's reduced record. Versioned (DECIDED on hstack#5014): #4999's records carry no reason, v2's
#: waits count from the head's first check suite (before 2026-11-27), v3's can count from a pull_request run created
#: after the verdict (hstack#5292), v4's from another PR's run on a head two PRs share (hstack#5069), v5's carry no
#: PR size (hstack#4783), v6's carry no run id (programme claude-review-budget-2026-12 row 7), so none is read and
#: every PR in the window is read again once.
CACHE_KEY = "reviews-pr:v7"

#: Why a fresh verdict's wait was not measured, as the wait row words it (hstack#5008: the two are different facts).
#: A start that cannot be read is never guessed: the verdict is counted here instead.
UNMEASURED = {
    "unlisted": "on a head no longer in its PR's last 100 commits",
    "no_pr_run": "first verdicts on a head with no pull_request-event CI run from its PR's own branch",
    "pr_run_after_verdict": "first verdicts published before their head's first pull_request-event CI run",
    "no_trigger": "re-reviews with no Agent Review attempt started since the head's previous verdict",
    "attempts_partial": "re-reviews on a head with more Agent Review attempts than one page lists",
}


def _pr_pages(ctx: Context, number: int) -> tuple[dict[str, object], list[dict[str, object]]]:
    """The PR node of the first page and every comment of every page."""
    owner, _, name = ctx.repo.partition("/")
    query = PR_QUERY.replace("__NUMBER__", str(number))
    variables: dict[str, str | bool] = {"owner": owner, "name": name, "first": True}
    first: dict[str, object] | None = None
    comments: list[dict[str, object]] = []
    for _ in range(MAX_PAGES):
        data = _dict(_dict(ctx.gh.graphql_uncached(query, variables), "answer").get("data"), "data")
        pr = _dict(_dict(data.get("repository"), "repository").get("pullRequest"), f"PR #{number}")
        first = first or pr
        page, cursor = _nodes(pr.get("comments"), f"PR #{number} comments")
        comments += page
        if cursor is None:
            return first, comments
        variables.update(after=cursor, first=False)
    raise _fail(f"PR #{number} has more than {MAX_PAGES * 100} comments; its verdicts may be partial")


def _app_slug(suite: dict[str, object], what: str) -> str:
    """The app that ran a suite; one without a slug cannot be told apart from GitHub Actions, so it is refused."""
    app = suite.get("app")
    slug = app.get("slug") if isinstance(app, dict) else None
    if not isinstance(slug, str) or not slug:
        raise _fail(f"a check suite of {what} names no app slug ({app!r}); its Actions suite cannot be told apart")
    return slug


def _listed_heads(pr: dict[str, object], number: int) -> set[str]:
    """The PR's last 100 commits, listed with no page info: an older head is absent, the same answer as a head a
    force-push dropped."""
    heads: set[str] = set()
    for node in _objects(pr.get("commits"), f"PR #{number} commits"):
        oid = _dict(node.get("commit"), f"PR #{number} commit").get("oid")
        if not isinstance(oid, str) or not oid:
            raise _fail(f"a listed commit of PR #{number} carries no oid; whether a head is absent cannot be told")
        heads.add(oid)
    return heads


def _own_run(run: object, oid: str, branch: str, opened: datetime, what: str) -> datetime | None:
    """When a listed run was created, if it is a pull_request run of ``oid`` on the PR's own head ``branch``, created
    once the PR was open (an earlier one belongs to an earlier PR of that branch); None for any other run."""
    fields = run if isinstance(run, list) else []
    if len(fields) != 4 or not all(isinstance(field, str) and field for field in fields):
        raise _fail(f"a run listed for {what} lacks its head_sha, head_branch, event or created_at ({run!r})")
    sha, ref, event, created = fields
    at = parse_instant(created)
    return at if (sha, ref, event) == (oid, branch, PR_EVENT) and at >= opened else None


def _first_run(ctx: Context, oid: str, branch: str, opened: datetime) -> datetime | None:
    """The earliest pull_request-event run of ``oid`` from the PR's own head ``branch``; None without one: a run of
    another PR sharing the head is never borrowed (hstack#5069)."""
    what, seen = f"head {oid} on branch {branch!r}", 0
    created: list[datetime] = []
    for page in range(1, MAX_PAGES + 1):
        path = RUNS_PATH.format(repo=ctx.repo, oid=oid, branch=quote(branch, safe=""), per_page=RUNS_PER_PAGE,
                                page=page)
        answer = ctx.gh.json_uncached(path, jq=RUNS_JQ)
        total, runs = answer if isinstance(answer, list) and len(answer) == 2 else (None, None)
        if isinstance(total, bool) or not isinstance(total, int) or not isinstance(runs, list):
            raise _fail(f"the run listing of {what} is not [total_count, runs] ({str(answer)[:200]})")
        created += [at for run in runs if (at := _own_run(run, oid, branch, opened, what)) is not None]
        seen += len(runs)
        if seen >= total or not runs:
            return min(created) if created else None
    raise _fail(f"{what} lists more than {MAX_PAGES * RUNS_PER_PAGE} pull_request runs; its first one is unread")


def _first_runs(ctx: Context, pr: dict[str, object], number: int, heads: set[str]) -> dict[str, datetime | None]:
    """Each head's first pull_request run from THIS PR's head branch: one REST read per head with a first verdict."""
    if not heads:
        return {}
    branch = pr.get("headRefName")
    if not isinstance(branch, str) or not branch.strip():
        raise _fail(f"PR #{number} has an invalid headRefName ({branch!r}); its own runs cannot be told apart")
    opened = parse_instant(str(pr.get("createdAt")))
    return {oid: _first_run(ctx, oid, branch, opened) for oid in sorted(heads)}


def _attempt_start(run: dict[str, object], what: str) -> datetime | None:
    """When an attempt started, None for one still waiting to start; any other unreadable start is refused."""
    at, status = run.get("startedAt"), run.get("status")
    if at is None and "startedAt" in run and status in ("QUEUED", "PENDING", "REQUESTED", "WAITING"):
        return None
    if not isinstance(at, str) or not at:
        raise _fail(f"an Agent Review attempt on {what} has status {status!r} and unreadable startedAt {at!r}")
    return parse_instant(at)


def _head_attempts(commit: object, oid: str) -> list[datetime] | None:
    """When each Agent Review attempt on ``oid`` started; None when a suite lists only its first page of them."""
    what = f"head {oid}"
    suites = _whole(_dict(commit, f"{what} (attempts read)").get("checkSuites"), f"{what} check suites",
                    f"{what} has more than 50 check suites; its Agent Review attempts are partial")
    started: list[datetime] = []
    for suite in suites:
        if _app_slug(suite, what) != ACTIONS_APP:
            continue
        runs, (more, _) = _objects(suite.get("checkRuns"), what), _page_info(suite.get("checkRuns"), what)
        if more:
            return None
        started += [at for run in runs if (at := _attempt_start(run, what)) is not None]
    return started


def _attempts(ctx: Context, heads: Sequence[str]) -> dict[str, list[datetime] | None]:
    """Every Agent Review attempt on ``heads``, in one call; no call when no head carries a later verdict."""
    if not heads:
        return {}
    owner, _, name = ctx.repo.partition("/")
    query = ATTEMPTS_QUERY.replace("__HEADS__", "\n".join(ATTEMPTS_HEAD.replace("__OID__", oid) for oid in heads))
    answer = ctx.gh.graphql_uncached(query, {"owner": owner, "name": name, "review": ctx.board.review_check})
    repo = _dict(_dict(_dict(answer, "answer").get("data"), "data").get("repository"), "repository")
    return {oid: _head_attempts(repo.get(f"h{oid}"), oid) for oid in heads}


def _rung(body: str) -> str:
    used = _USED.search(body)
    if used is None:
        return "unnamed"
    model = (used.group("model") or "").strip()
    return f"{used.group('engine')}:{model}" if model else used.group("engine")


def _run_id(body: str) -> str:
    """The Actions run id of the verdict's ``**Run:**`` link; ``""`` for a verdict that names none."""
    named = _RUN.search(body)
    return named.group(1) if named else ""


def _is_verdict(publication: dict[str, object]) -> bool:
    """An Agent Review verdict that decides something: an INFRASTRUCTURE one decides nothing."""
    body = str(publication.get("body") or "")
    return bool(_VERDICT.match(body)) and not _INFRASTRUCTURE.match(body)


def _published_at(publication: dict[str, object]) -> datetime:
    return parse_instant(str(publication.get("createdAt") or publication.get("submittedAt")))


def _head(number: int, publication: dict[str, object]) -> str:
    sha = _SHA.search(str(publication.get("body") or ""))
    if sha is None:
        raise _fail(f"a trusted Agent Review verdict on PR #{number} names no **SHA:** line")
    return sha.group(1)


def _start(head: str, at: datetime, previous: datetime | None, starts: dict[str, datetime | None],
           attempts: dict[str, list[datetime] | None]) -> tuple[str, datetime | None, str | None]:
    """The rule, the start and why it is missing: a first verdict from the head's pull_request run, a later one
    from the newest Agent Review attempt started after the head's previous verdict and before this one."""
    rule = RULES[0] if previous is None else RULES[1]
    if head not in starts:
        return rule, None, "unlisted"
    if previous is None:
        pushed = starts[head]  # a run created after the verdict is no start: never a negative wait (hstack#5292)
        gap = "no_pr_run" if pushed is None else ("pr_run_after_verdict" if pushed > at else None)
        return rule, (pushed if gap is None else None), gap
    tries = attempts.get(head)
    if tries is None:
        return rule, None, "attempts_partial"
    own = [t for t in tries if previous < t <= at]
    return rule, (max(own) if own else None), (None if own else "no_trigger")


def _size(pr: dict[str, object], number: int) -> int:
    """The PR's changed lines, additions plus deletions; a missing or negative count is refused, never a 0."""
    counts = (pr.get("additions"), pr.get("deletions"))
    if not all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in counts):
        raise _fail(f"PR #{number} has unreadable additions or deletions {counts!r}; its size cannot be graded")
    return sum(c for c in counts if isinstance(c, int))


def _review(number: int, publication: dict[str, object], start: tuple[str, datetime | None, str | None],
            size: int) -> dict[str, object]:
    """One verdict publication as a review record."""
    body = str(publication.get("body") or "")
    at, head, counts = _published_at(publication), _head(number, publication), _review_counts(body)
    rule, began, gap = start
    return {"pr": number, "head": head, "rung": _rung(body), "high": counts["high"], "medium": counts["medium"],
            "fresh": _REUSED.search(body) is None, "at": at.isoformat(), "unmeasured": gap, "rule": rule,
            "wait_seconds": None if began is None else (at - began).total_seconds(), "size": size,
            "run": _run_id(body)}


def _read_pr(ctx: Context, number: int) -> list[dict[str, object]]:
    """The PR's verdicts published before its merge, as JSON the board's cache can keep."""
    pr, comments = _pr_pages(ctx, number)
    reviews = _whole(pr.get("reviews"), f"PR #{number} reviews",
                     f"PR #{number} has more than 100 reviews; its verdicts may be partial")
    merged = parse_instant(str(pr.get("mergedAt")))
    listed = _listed_heads(pr, number)
    # The cutoff comes BEFORE parsing (hstack#5008): a post-merge publication is outside the sample, so even a
    # malformed one cannot make the section UNKNOWN.
    # The verdict test runs before the date is parsed (hstack#5014 review): an ordinary bot comment is no sample.
    verdicts = [p for p in trusted_publications({"comments": comments, "reviews": reviews}) if _is_verdict(p)]
    kept = sorted(((_published_at(p), _head(number, p), p) for p in verdicts if _published_at(p) <= merged),
                  key=lambda item: item[0])
    previous: dict[str, datetime] = {}
    befores: list[datetime | None] = []
    for at, head, _ in kept:
        befores.append(previous.get(head))
        previous[head] = at
    # Only the listed heads that carry a verdict are read; a head absent from ``starts`` is unlisted.
    starts = _first_runs(ctx, pr, number, listed & set(previous))
    attempts = _attempts(ctx, sorted({head for (_, head, _), before in zip(kept, befores, strict=True)
                                      if before is not None and head in starts}))
    size = _size(pr, number)
    return [_review(number, p, _start(head, at, before, starts, attempts), size)
            for (at, head, p), before in zip(kept, befores, strict=True)]


def _as_review(record: object) -> Review:
    row = _dict(record, "a cached review record")
    where = f"the cached record of PR #{row.get('pr')} head {str(row.get('head'))[:12]}"
    if "wait_seconds" not in row:
        raise _fail(f"{where} has no wait_seconds field; an omitted wait is not a null one. "
                    "Delete the board's cache.json")
    wait, gap, rule = row["wait_seconds"], row.get("unmeasured"), row.get("rule")
    # Types first: a boolean is an int in Python, and an unhashable reason would raise a bare TypeError.
    if isinstance(wait, bool) or not (wait is None or isinstance(wait, (int, float))):
        raise _fail(f"{where} has wait_seconds {wait!r}, not a number or null; delete the board's cache.json")
    if wait is None and not (isinstance(gap, str) and gap in UNMEASURED):
        raise _fail(f"{where} has an unmeasured wait with reason {gap!r}, not one of {sorted(UNMEASURED)}; "
                    "delete the board's cache.json")
    if rule not in RULES:
        raise _fail(f"{where} has rule {rule!r}, not one of {list(RULES)}; delete the board's cache.json")
    size = row.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise _fail(f"{where} has size {size!r}, not a count of changed lines; delete the board's cache.json")
    measured = None if wait is None else float(wait)
    reason = None if measured is not None else str(gap)
    run, at = row.get("run"), row.get("at")
    if not isinstance(run, str) or not isinstance(at, str):
        raise _fail(f"{where} has run {run!r} and at {at!r}, not two texts; delete the board's cache.json")
    return Review(int(str(row["pr"])), str(row["head"]), str(row["rung"]), int(str(row["high"])),
                  int(str(row["medium"])), row.get("fresh") is True, measured, reason, str(rule), size, run, at)


def read(ctx: Context) -> list[Review]:
    """Every verdict on every PR merged in the window; each PR read once per cache retention."""
    out: list[Review] = []
    for number in merged_since(ctx):
        cached = ctx.gh.remember(f"{CACHE_KEY}:{number}", CACHE_RETENTION_SECONDS, partial(_read_pr, ctx, number))
        if not isinstance(cached, list):
            raise _fail(f"the cached review record of PR #{number} is not a list")
        out += [_as_review(record) for record in cached]
    return out
