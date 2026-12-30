"""The ``reviews`` section's GitHub reads, many merged PRs per call (hstack#6447).

Until hstack#6447 each unread merged PR cost one GraphQL call, one REST run listing per head and one more GraphQL call
for its re-reviews: about 2.3 calls per PR, 599 calls for a cold window of about 260 PRs, which did not fit in the
section's 900 s deadline. A batch of :data:`PRS_PER_CALL` PRs is now read in two GraphQL calls:

- :func:`read_prs`: each PR's node with its first comment page, its submitted reviews and its last 100 commits. Only a
  PR with more than 100 comments costs more calls, one per further page;
- :func:`read_heads`: the check suites of every head that carries a verdict, with the Agent Review attempts of the
  heads that carry more than one.

A head's FIRST pull_request run (:func:`first_run`) comes from those suites when they settle it: every Actions suite
names its workflow run, every pull_request one still names its branch, and one page holds them all. Otherwise (the
branch was deleted, so ``branch`` reads null) the REST run listing of the head decides, as it did for every head since
hstack#5069. Both apply one rule, :func:`_own_run`'s: the PR's own head branch, created once the PR was open.

A batch GitHub answers with a server error or a timeout is read again in halves, down to one PR or head, each split
named on stderr; one alone that still fails raises. Any other failure raises at once.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from check_platform.context import Context, parse_instant
from check_platform.reviews_listing import MAX_PAGES, as_object, fail, nodes_and_cursor, objects, page_info, whole
from check_platform.rows import MeasureError

#: Merged PRs per GraphQL call. Measured on 2026-12-22 on this repository: 40 PRs answer in 7 s and 60 in 10 s, GitHub's
#: own limit, where a call for one trivial field took 5 s on the same loaded host. Larger bodies are halved (above).
#: The ``files`` list added on 2026-12-24 costs no call: 40 PRs of this repository answered in 8.3 and 4.2 s without it,
#: 10.2 and 5.2 s with it; 40 of a consumer with large sync PRs in 6.7 and 3.2 s without, 6.6 and 5.9 s with it.
PRS_PER_CALL = 40
#: PRs whose runs are asked for at the same time. A repository that deletes merged branches costs one REST listing per
#: head (:func:`_listed_runs`); measured on 2026-12-29 on one that merges 400 PRs a day: 87 listings one after the other
#: took 120 of the section's first 137 s, and 900 s were enough for about 600 PRs of its week of 2,900. Each listing under way when the
#: quota's reserve is reached is one refusal in the row ``gh_rest_floor``, a FAIL above 10 in 24 h: with 4, two such runs
#: in a day stay under it.
READERS = 4
_COMMENTS = """nodes { createdAt author { login } body }
        pageInfo { hasNextPage endCursor }"""
#: ``__PULLS__`` is one :data:`PR_NODE` per PR. ``__NUMBER__`` is an int this board's listing produced: ``GhReader``
#: sends every variable as a string, and ``pullRequest(number:)`` takes an ``Int``.
PRS_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
__PULLS__
  }
}
"""
PR_NODE = """    p__NUMBER__: pullRequest(number: __NUMBER__) {
      mergedAt createdAt headRefName additions deletions
      files(first: 100) { nodes { path additions deletions } pageInfo { hasNextPage } }
      comments(first: 100) {
        """ + _COMMENTS + """
      }
      reviews(first: 100) {
        nodes { submittedAt author { login } body }
        pageInfo { hasNextPage }
      }
      commits(last: 100) { nodes { commit { oid } } }
    }"""
#: The comment pages after the first, of one PR.
COMMENTS_QUERY = """
query($owner: String!, $name: String!, $after: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: __NUMBER__) {
      comments(first: 100, after: $after) {
        """ + _COMMENTS + """
      }
    }
  }
}
"""
#: ``__HEADS__`` is one :data:`HEAD_NODE` per head, whose oid was parsed from a verdict's ``**SHA:**`` line (40 hex
#: characters), so it is safe to inline. ``$review`` is declared only when a head asks :data:`ATTEMPTS`: GraphQL
#: refuses a declared variable no field uses.
HEADS_QUERY = """
query($owner: String!, $name: String!__REVIEW__) {
  repository(owner: $owner, name: $name) {
__HEADS__
  }
}
"""
HEAD_NODE = ('    h__OID__: object(oid: "__OID__") { ... on Commit { checkSuites(first: 50) { nodes { app { slug } '
             'branch { name } workflowRun { event createdAt }__ATTEMPTS__ } pageInfo { hasNextPage } } } }')
#: A re-review's own trigger (2026-11-27): every Agent Review attempt on a head that carries a later verdict.
#: ``checkType: ALL`` keeps the attempts a rerun replaced; the default (LATEST) would show only the newest.
ATTEMPTS = (' checkRuns(first: 50, filterBy: {checkName: $review, checkType: ALL}) { nodes { startedAt status } '
            'pageInfo { hasNextPage } }')
ACTIONS_APP = "github-actions"
#: The event of the CI run that dispatches a head's first Agent Review. A push-event run (a consumer's push-only
#: backstop workflow) can start before the PR exists, so it is never a review's start.
PR_EVENT = "pull_request"
#: A head's pull_request-event runs from ONE branch, read over REST (hstack#5069): a REST run keeps its
#: ``head_branch`` once the branch is deleted, where a check suite's ``branch`` reads null. ``{branch}`` is URL-quoted.
RUNS_PATH = ("repos/{repo}/actions/runs?head_sha={oid}&event=" + PR_EVENT
             + "&branch={branch}&per_page={per_page}&page={page}")
RUNS_PER_PAGE = 100
RUNS_JQ = "[.total_count, [.workflow_runs[] | [.head_sha, .head_branch, .event, .created_at]]]"
#: What a call too heavy for GitHub's own time limit answers: a gateway error, or GraphQL's timeout wording.
_TOO_HEAVY = re.compile(r"HTTP 50[234]|something went wrong while executing your query", re.IGNORECASE)


@dataclass(frozen=True)
class HeadOf:
    """A head as ONE PR sees it: whose runs count for that PR's first verdict."""

    oid: str
    branch: str
    opened: datetime


def _repository(ctx: Context, query: str, **variables: str) -> dict[str, object]:
    """The ``repository`` node of one uncached GraphQL answer."""
    owner, _, name = ctx.repo.partition("/")
    answer = as_object(ctx.gh.graphql_uncached(query, {"owner": owner, "name": name, **variables}), "answer")
    return as_object(as_object(answer.get("data"), "data").get("repository"), "repository")


def _in_halves[K](keys: Sequence[K], read: Callable[[Sequence[K]], dict[K, object]], what: str) -> dict[K, object]:
    """``read(keys)``; when GitHub could not serve that many in one answer, the same read of each half."""
    try:
        return read(keys)
    except MeasureError as exc:
        if len(keys) < 2 or _TOO_HEAVY.search(exc.detail) is None:
            raise
        print(f"check-platform: GitHub could not answer {len(keys)} {what} in one call ({exc.detail[:160]}); reading "
              "them in halves", file=sys.stderr)
    middle = len(keys) // 2
    return {**_in_halves(keys[:middle], read, what), **_in_halves(keys[middle:], read, what)}


def side_by_side[K, V](keys: Sequence[K], read: Callable[[K], V]) -> dict[K, V]:
    """``read(key)`` of every key, :data:`READERS` at a time. After a failure no further read starts, those under way
    end, and the failure raised is the first of theirs in the order of ``keys``. The section's deadline interrupts the
    wait itself: it is raised at once and starts no read either."""
    failures: dict[int, BaseException] = {}

    def one(at: int) -> list[V]:
        """The answer in a list; empty for a read that failed or was not started, and then ``failures`` says why."""
        if failures:
            return []
        try:
            return [read(keys[at])]
        except BaseException as exc:
            failures[at] = exc
            return []

    pool = ThreadPoolExecutor(max_workers=READERS)
    try:
        answers = list(pool.map(one, range(len(keys))))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if failures:
        raise failures[min(failures)]
    return {key: answer for key, (answer,) in zip(keys, answers, strict=True)}


def read_prs(ctx: Context, numbers: Sequence[int]) -> dict[int, tuple[dict[str, object], list[dict[str, object]]]]:
    """Per PR: its node, and every comment of every page."""
    def nodes(some: Sequence[int]) -> dict[int, object]:
        pulls = "\n".join(PR_NODE.replace("__NUMBER__", str(number)) for number in some)
        repo = _repository(ctx, PRS_QUERY.replace("__PULLS__", pulls))
        return {number: repo.get(f"p{number}") for number in some}

    out: dict[int, tuple[dict[str, object], list[dict[str, object]]]] = {}
    for number, node in _in_halves(numbers, nodes, "merged PRs").items():
        pr = as_object(node, f"PR #{number}")
        out[number] = pr, _comments(ctx, number, pr)
    return out


def _comments(ctx: Context, number: int, pr: dict[str, object]) -> list[dict[str, object]]:
    """The first page of ``pr``'s comments, already read, then each further page, one call each."""
    what = f"PR #{number} comments"
    comments, cursor = nodes_and_cursor(pr.get("comments"), what)
    for _ in range(MAX_PAGES - 1):
        if cursor is None:
            break
        repo = _repository(ctx, COMMENTS_QUERY.replace("__NUMBER__", str(number)), after=cursor)
        page, cursor = nodes_and_cursor(as_object(repo.get("pullRequest"), f"PR #{number}").get("comments"), what)
        comments = comments + page
    if cursor is not None:
        raise fail(f"PR #{number} has more than {MAX_PAGES * 100} comments; its verdicts may be partial")
    return comments


def read_heads(ctx: Context, heads: Mapping[str, bool]) -> dict[str, object]:
    """Per head its commit node with its check suites, and their Agent Review attempts where ``heads`` says True; no
    call when no head is asked."""
    def nodes(some: Sequence[str]) -> dict[str, object]:
        asked = "\n".join(HEAD_NODE.replace("__OID__", oid).replace("__ATTEMPTS__", ATTEMPTS if heads[oid] else "")
                          for oid in some)
        review = {"review": ctx.board.review_check} if any(heads[oid] for oid in some) else {}
        query = HEADS_QUERY.replace("__REVIEW__", ", $review: String!" if review else "").replace("__HEADS__", asked)
        repo = _repository(ctx, query, **review)
        return {oid: repo.get(f"h{oid}") for oid in some}

    return _in_halves(sorted(heads), nodes, "heads") if heads else {}


def _app_slug(suite: dict[str, object], what: str) -> str:
    """The app that ran a suite; one without a slug cannot be told apart from GitHub Actions, so it is refused."""
    app = suite.get("app")
    slug = app.get("slug") if isinstance(app, dict) else None
    if not isinstance(slug, str) or not slug:
        raise fail(f"a check suite of {what} names no app slug ({app!r}); its Actions suite cannot be told apart")
    return slug


def _suite_runs(commit: object, oid: str) -> list[object] | None:
    """The head's pull_request runs as :data:`RUNS_JQ` rows, read from its check suites; None when the suites do not
    settle them all: no commit, more than one page, an app, a run or an event that cannot be read, a deleted branch."""
    suites = commit.get("checkSuites") if isinstance(commit, dict) else None
    if not isinstance(suites, dict) or page_info(suites, f"head {oid} check suites")[0]:
        return None
    rows: list[object] = []
    for suite in objects(suites, f"head {oid} check suites"):
        app, run, ref = suite.get("app"), suite.get("workflowRun"), suite.get("branch")
        slug = app.get("slug") if isinstance(app, dict) else None
        if isinstance(slug, str) and slug and slug != ACTIONS_APP:
            continue  # another app's suite carries no workflow run
        event = run.get("event") if isinstance(run, dict) else None
        branch = ref.get("name") if isinstance(ref, dict) else None
        if slug != ACTIONS_APP or not event or (event == PR_EVENT and not branch):
            return None
        if event == PR_EVENT and isinstance(run, dict):
            rows.append([oid, branch, event, run.get("createdAt")])
    return rows


def _own_run(run: object, head: HeadOf) -> datetime | None:
    """When a listed run was created, if it is a pull_request run of the head on the PR's own head branch, created
    once the PR was open (an earlier one belongs to an earlier PR of that branch); None for any other run."""
    fields = run if isinstance(run, list) else []
    if len(fields) != 4 or not all(isinstance(field, str) and field for field in fields):
        raise fail(f"a run listed for head {head.oid} on branch {head.branch!r} lacks its head_sha, head_branch, event "
                   f"or created_at ({run!r})")
    sha, ref, event, created = fields
    at = parse_instant(created)
    return at if (sha, ref, event) == (head.oid, head.branch, PR_EVENT) and at >= head.opened else None


def _listed_runs(ctx: Context, head: HeadOf) -> list[object]:
    """Every pull_request run GitHub's REST listing holds for the head on the PR's own branch."""
    what = f"head {head.oid} on branch {head.branch!r}"
    found: list[object] = []
    for page in range(1, MAX_PAGES + 1):
        path = RUNS_PATH.format(repo=ctx.repo, oid=head.oid, branch=quote(head.branch, safe=""),
                                per_page=RUNS_PER_PAGE, page=page)
        answer = ctx.gh.json_uncached(path, jq=RUNS_JQ)
        total, runs = answer if isinstance(answer, list) and len(answer) == 2 else (None, None)
        if isinstance(total, bool) or not isinstance(total, int) or not isinstance(runs, list):
            raise fail(f"the run listing of {what} is not [total_count, runs] ({str(answer)[:200]})")
        found += runs
        if len(found) >= total or not runs:
            return found
    raise fail(f"{what} lists more than {MAX_PAGES * RUNS_PER_PAGE} pull_request runs; its first one is unread")


def first_run(ctx: Context, commit: object, head: HeadOf) -> datetime | None:
    """The earliest pull_request-event run of the head from the PR's own head branch; None without one: a run of
    another PR sharing the head is never borrowed (hstack#5069)."""
    settled = _suite_runs(commit, head.oid)
    runs = _listed_runs(ctx, head) if settled is None else settled
    return min((at for run in runs if (at := _own_run(run, head)) is not None), default=None)


def _attempt_start(run: dict[str, object], what: str) -> datetime | None:
    """When an attempt started, None for one still waiting to start; any other unreadable start is refused."""
    at, status = run.get("startedAt"), run.get("status")
    if at is None and "startedAt" in run and status in ("QUEUED", "PENDING", "REQUESTED", "WAITING"):
        return None
    if not isinstance(at, str) or not at:
        raise fail(f"an Agent Review attempt on {what} has status {status!r} and unreadable startedAt {at!r}")
    return parse_instant(at)


def attempts(commit: object, oid: str) -> list[datetime] | None:
    """When each Agent Review attempt on ``oid`` started; None when a suite lists only its first page of them."""
    what = f"head {oid}"
    suites = whole(as_object(commit, f"{what} (attempts read)").get("checkSuites"), f"{what} check suites",
                   f"{what} has more than 50 check suites; its Agent Review attempts are partial")
    started: list[datetime] = []
    for suite in suites:
        if _app_slug(suite, what) != ACTIONS_APP:
            continue
        runs, (more, _) = objects(suite.get("checkRuns"), what), page_info(suite.get("checkRuns"), what)
        if more:
            return None
        started += [at for run in runs if (at := _attempt_start(run, what)) is not None]
    return started
