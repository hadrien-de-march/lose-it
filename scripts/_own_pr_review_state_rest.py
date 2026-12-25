"""``own_pr_review_state``'s reads over REST, shaped as ``gh pr view`` / ``gh issue view --json`` (hstack#6502).

BEFORE: every classifier run read the PR with ``gh pr view --json comments,reviews,statusCheckRollup,...`` and each
closing or tracker issue with ``gh issue view --json ...``: all GraphQL, about 1,240 points/h per janitor on average
and 2,857 at peak, until the account's shared GraphQL bucket ran dry. NOW the same payloads are assembled from REST
reads behind :mod:`_gh_rest_etag_cache` (a ``304 Not Modified`` costs no quota), translated field by field into the
GraphQL shape the classifier already reads, so nothing downstream changes:

* ``pulls/N`` (:func:`read_pull`: ``If-Modified-Since`` while the base tip stands still, because its ETag moves on
  every push to the repository, hstack#6943) gives head/base refs, title, body, url, labels and mergeability:
  ``mergeable`` true/false/null is ``MERGEABLE``/``CONFLICTING``/``UNKNOWN`` and ``mergeable_state`` upper-cased is ``mergeStateStatus`` (the same enum);
* ``issues/N/comments`` and ``pulls/N/reviews`` give the comments and reviews; a bot's REST login carries a
  ``[bot]`` suffix that GraphQL's does not, so it is dropped (``github-actions[bot]`` reads ``github-actions``);
* ``commits/<sha>/check-runs`` (latest per check, as the rollup) and ``commits/<sha>/status`` give
  ``statusCheckRollup`` rows: ``CheckRun`` status/conclusion upper-cased, ``StatusContext`` state upper-cased. REST
  has no ``workflowName`` and no ``EXPECTED`` context (a required status never reported); neither is read here.
* ``closingIssuesReferences`` has NO REST equivalent, so it stays one small GraphQL query, cached per
  ``(repo, PR)`` while the PR's ``updated_at`` and head are unchanged, for at most
  :data:`CLOSING_REFS_MAX_AGE_SECONDS`.

Fields the classifier never reads (``includesCreatedEdit``, ``reactionGroups``, ...) are not fabricated.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Callable, Tuple, TypeVar  # noqa: UP035 -- the review runner may run Python 3.8

from _gh_rest_etag_cache import (
    Record,
    RestRateLimited,
    RestUnavailable,
    Runner,
    cache_key,
    get_all,
    get_json,
    read_record,
    run_gh,
    write_record,
)
from _own_pr_review_state_dirty import is_dirty
from _own_pr_review_state_parse import JsonObject
from gh_backoff import graphql_bucket, refusal_line, run_with_backoff

T = TypeVar("T")

#: ``rest`` (the default) or ``graphql``: which transport :func:`rest_or_legacy` reads first.
TRANSPORT_ENV = "HSTACK_REVIEW_STATE_TRANSPORT"

#: Longest a cached closing-reference list is trusted while the PR's ``updated_at`` and head stand still: a manual
#: "Development" link is the one change that might not move ``updated_at``, and this bounds how long it can hide.
CLOSING_REFS_MAX_AGE_SECONDS = 900

#: ``(base ref, its tip sha, the tip commit's committer date in POSIX seconds)``, as :func:`_base_tip` reads it.
BaseTip = Tuple[str, str, float]  # noqa: UP006 -- runtime alias, Python 3.8

#: Longest a PR body is revalidated by date before an ETag read refreshes it: the backstop for a mergeability GitHub
#: changed without moving the PR's ``updated_at`` or its base tip (hstack#6943).
PULL_BY_DATE_MAX_AGE_SECONDS = 3600

#: A body read within this many seconds of its own ``Last-Modified`` (server clock) is never revalidated by date:
#: ``If-Modified-Since`` has one-second resolution, so a change in that same second would read as unchanged.
PULL_DATE_MARGIN_SECONDS = 2

#: A body GitHub served less than this many seconds after the base tip's commit is never revalidated by date: GitHub
#: recomputes mergeability after the base moves, and a body read meanwhile may carry the old answer.
PULL_SETTLE_SECONDS = 60

_CLOSING_REFS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){closingIssuesReferences(first:100){nodes{"
    "id number url repository{id name owner{id login}}}}}}}"
)


def rest_or_legacy(what: str, rest: Callable[[], T], legacy: Callable[[], T]) -> T:  # noqa: UP047 -- Python 3.8
    """*rest*, or -- named on stderr, never silently -- *legacy* (the GraphQL read) when REST cannot answer.

    ``$HSTACK_REVIEW_STATE_TRANSPORT=graphql`` pins the GraphQL read (a kill switch, and the transport of a test whose
    ``gh`` stub models only ``gh pr view`` / ``gh issue view``); unset or ``rest`` is REST first; anything else refuses.
    """
    transport = os.environ.get(TRANSPORT_ENV) or "rest"
    if transport not in ("rest", "graphql"):
        raise SystemExit(f"own_pr_review_state: {TRANSPORT_ENV}={transport!r} is neither 'rest' nor 'graphql'")
    if transport == "graphql":
        return legacy()
    try:
        return rest()
    except RestRateLimited as exc:
        # GraphQL is the same account's quota: reading it now would spin on the very limit that refused REST.
        raise SystemExit(f"own_pr_review_state: REST read of {what} refused by GitHub's rate limit after the bounded "
                         f"backoff ({exc}); not falling back to GraphQL; retry in a few minutes") from exc
    except RestUnavailable as exc:
        print(f"own_pr_review_state: REST read of {what} unavailable ({exc}); reading it over GraphQL instead",
              file=sys.stderr)
        return legacy()


def _login(user: object) -> JsonObject:
    login = str(user.get("login") or "") if isinstance(user, dict) else ""
    if isinstance(user, dict) and user.get("type") == "Bot" and login.endswith("[bot]"):
        login = login[: -len("[bot]")]
    return {"login": login}


def comment_row(row: JsonObject) -> JsonObject:
    """One ``issues/N/comments`` row as a ``gh ... --json comments`` row."""
    return {"id": row.get("node_id"), "author": _login(row.get("user")),
            "authorAssociation": row.get("author_association"), "body": row.get("body") or "",
            "createdAt": row.get("created_at"), "url": row.get("html_url")}


def review_row(row: JsonObject) -> JsonObject:
    """One ``pulls/N/reviews`` row as a ``gh pr view --json reviews`` row."""
    return {"id": row.get("node_id"), "author": _login(row.get("user")),
            "authorAssociation": row.get("author_association"), "body": row.get("body") or "",
            "submittedAt": row.get("submitted_at"), "state": row.get("state"), "url": row.get("html_url"),
            "commit": {"oid": row.get("commit_id")}}


def _upper(value: object) -> str:
    return str(value).upper() if value else ""


def check_run_row(row: JsonObject) -> JsonObject:
    """One ``check-runs`` row as a ``statusCheckRollup`` ``CheckRun``."""
    return {"__typename": "CheckRun", "name": row.get("name"), "status": _upper(row.get("status")),
            "conclusion": _upper(row.get("conclusion")), "startedAt": row.get("started_at"),
            "completedAt": row.get("completed_at"), "detailsUrl": row.get("details_url")}


def status_row(row: JsonObject) -> JsonObject:
    """One combined-status row as a ``statusCheckRollup`` ``StatusContext``."""
    return {"__typename": "StatusContext", "context": row.get("context"), "state": _upper(row.get("state")),
            "startedAt": row.get("created_at"), "targetUrl": row.get("target_url")}


def _dicts(rows: list[object]) -> list[JsonObject]:
    return [row for row in rows if isinstance(row, dict)]


def _dict_at(obj: JsonObject, key: str) -> JsonObject:
    """``obj[key]`` when it is a JSON object, else ``{}``; one binding, so mypy narrows it."""
    value = obj.get(key)
    return value if isinstance(value, dict) else {}


def _mergeable(value: object) -> str:
    return "MERGEABLE" if value is True else "CONFLICTING" if value is False else "UNKNOWN"


def _pull_fields(pull: JsonObject) -> JsonObject:
    head = _dict_at(pull, "head")
    base = _dict_at(pull, "base")
    labels = [{"id": lab.get("node_id"), "name": lab.get("name"), "description": lab.get("description") or "",
               "color": lab.get("color")} for lab in _dicts(list(pull.get("labels") or []))]
    return {"headRefOid": head.get("sha"), "headRefName": head.get("ref"), "baseRefName": base.get("ref"),
            "title": pull.get("title"), "url": pull.get("html_url"), "body": pull.get("body") or "",
            "mergeable": _mergeable(pull.get("mergeable")), "mergeStateStatus": _upper(pull.get("mergeable_state")),
            "labels": labels}


def _pull_repo(pull: JsonObject, pr: int) -> str:
    base = pull.get("base")
    repo = base.get("repo") if isinstance(base, dict) else None
    full_name = repo.get("full_name") if isinstance(repo, dict) else None
    if not isinstance(full_name, str) or full_name.count("/") != 1:
        raise RestUnavailable(f"pulls/{pr}: no base.repo.full_name in the answer")
    return full_name


def read_pull(pr: int, repo: str | None, run: Runner = run_gh) -> JsonObject:
    """``pulls/N``, a free 304 while the PR is unchanged although every push in the repository moves its ETag.

    BEFORE (hstack#6943): ``pulls/N`` embeds ``head.repo`` and ``base.repo``, whose ``pushed_at`` moves on a push to
    ANY branch, so its ETag changed between nearly every two reads and every classification was charged for it (two
    reads of one idle PR on 2026-12-21 differed ONLY in those two ``pushed_at``). Every field the classifier reads
    moves the PR's ``Last-Modified`` (its ``updated_at``) except mergeability, which follows the head (that moves it)
    and the base tip. So the read offers ``If-Modified-Since`` only when the base tip read just now (an ETag read
    every PR of that base shares) is the tip stored with the body and :func:`_since` finds the body settled; any
    other case is the ETag read it always was. The cache never skips a read: GitHub answers every one.

    The settle clock is the tip commit's committer date: the merge time for every merge made on GitHub, the only way
    these bases move (no push to ``main``). A push of commits dated long before would settle at once; the 1-hour
    :data:`PULL_BY_DATE_MAX_AGE_SECONDS` bounds that case.
    """
    endpoint = f"repos/{repo or '{owner}/{repo}'}/pulls/{pr}"
    key = cache_key(endpoint)
    cached = read_record(key, quiet=True)  # the get_json below names an unreadable entry, once
    prior = _cached_pull(cached)
    if prior is not None and is_dirty(_pull_fields(prior)):  # its tip is optional: rest_pr_view reads it last
        prior = None
    tip = _base_tip(prior, pr, run) if prior is not None else None
    pull = get_json(endpoint, run, since=_since(cached, prior, tip), extra=_tip_fields(tip))
    if prior is None and not is_dirty(_pull_fields(pull)):  # a conflict is known: a throttled tip must not hide it
        _stamp_tip(key, pull, pr, run)
    return pull


def _cached_pull(cached: Record | None) -> JsonObject | None:
    try:
        body = json.loads(str(cached.get("body") or "")) if cached is not None else None
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _tip_fields(tip: BaseTip | None) -> Record | None:
    return {"base_ref": tip[0], "base_tip": tip[1]} if tip is not None else None


def _stamp_tip(key: str, pull: JsonObject, pr: int, run: Runner) -> None:
    """Store *pull*'s base tip with a first read's record. The tip is read AFTER the body, so a tip that moved in
    between has a commit newer than the body: :func:`_since` refuses the record until it settles. No record, no
    read."""
    record = read_record(key)
    if record is None or record.get("base_tip") is not None:
        return
    fields = _tip_fields(_base_tip(pull, pr, run))
    if fields is not None:
        write_record(key, {**record, **fields})


def _base_tip(pull: JsonObject, pr: int, run: Runner) -> BaseTip | None:
    """``(base ref, its tip sha, the tip commit's committer date)`` of *pull*'s base from ``branches/<ref>`` (an ETag
    read every PR of that base shares), or ``None`` (named on stderr) when REST cannot read it; a rate-limit refusal
    is raised. A merge made on GitHub commits with the merge time as its committer date, on GitHub's own clock."""
    ref = str(_dict_at(pull, "base").get("ref") or "")
    if not ref:
        return None
    try:
        branch = get_json(f"repos/{_pull_repo(pull, pr)}/branches/{urllib.parse.quote(ref, safe='/')}", run)
    except RestRateLimited:
        raise
    except RestUnavailable as exc:
        branch = {"unreadable": str(exc)}
    commit = _dict_at(branch, "commit")
    sha = commit.get("sha")
    moved_at = _iso_seconds(_dict_at(_dict_at(commit, "commit"), "committer").get("date"))
    if not isinstance(sha, str) or not sha or moved_at is None:
        cause = branch.get("unreadable") or "no tip sha or committer date in the answer"
        print(f"own_pr_review_state: base tip {ref!r} of PR #{pr} unreadable ({cause}); the PR is read by its ETag",
              file=sys.stderr)
        return None
    return ref, sha, moved_at


def _conflicting_tip(pull: JsonObject, pr: int, run: Runner) -> str | None:
    """The base branch's tip now, which GitHub merges the head of a conflicting PR against. The PR's own
    ``base.sha`` (``baseRefOid``) is not it: it keeps the tip of the PR's last push while the branch moves on. ``None``,
    named on stderr, when it cannot be read: the conflict itself is known, only its files are not."""
    try:
        tip = _base_tip(pull, pr, run)
    except RestRateLimited as exc:
        print(f"own_pr_review_state: base tip of conflicting PR #{pr} not read ({exc})", file=sys.stderr)
        return None
    return tip[1] if tip is not None else None


def _since(cached: Record | None, prior: JsonObject | None, tip: BaseTip | None) -> str | None:
    """The cached ``Last-Modified`` when a date revalidation cannot hide a change the classifier reads, else ``None``.

    It needs: the stored tip IS the base tip now (same ref, same sha) and a known ``mergeable`` (``null`` means
    GitHub is still computing it); a body GitHub served (its ``Date``) :data:`PULL_SETTLE_SECONDS` after the tip
    commit and :data:`PULL_DATE_MARGIN_SECONDS` after its own ``Last-Modified`` (one-second resolution); younger than
    :data:`PULL_BY_DATE_MAX_AGE_SECONDS` on this host's clock, the backstop.
    """
    if cached is None or prior is None or tip is None:
        return None
    ref, sha, moved_at = tip
    same_tip = cached.get("base_ref") == ref == _dict_at(prior, "base").get("ref") and cached.get("base_tip") == sha
    last_modified, fetched = cached.get("last_modified"), cached.get("fetched_at")
    served, modified = _http_seconds(cached.get("date")), _http_seconds(last_modified)
    if not (same_tip and isinstance(prior.get("mergeable"), bool) and isinstance(fetched, (int, float))
            and served is not None and modified is not None):
        return None
    settled = served - modified >= PULL_DATE_MARGIN_SECONDS and served - moved_at >= PULL_SETTLE_SECONDS
    return str(last_modified) if settled and time.time() - fetched < PULL_BY_DATE_MAX_AGE_SECONDS else None


def _http_seconds(value: object) -> float | None:
    """POSIX seconds of an HTTP date, or ``None`` when it does not parse."""
    try:
        return parsedate_to_datetime(str(value)).timestamp() if isinstance(value, str) and value else None
    except (TypeError, ValueError, IndexError):
        return None


def _iso_seconds(value: object) -> float | None:
    """POSIX seconds of an ISO 8601 date (``Z`` or an offset), or ``None`` when it does not parse."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if isinstance(value, str) else None
    except ValueError:
        return None


def rest_pr_view(pr: int, repo: str | None, run: Runner = run_gh) -> JsonObject:
    """The ``gh pr view --json ...`` payload of ``own_pr_review_state``, read over REST (see the module docstring)."""
    pull = read_pull(pr, repo, run)
    full = _pull_repo(pull, pr)
    payload = _pull_fields(pull)
    sha = str(payload.get("headRefOid") or "")
    payload["comments"] = [comment_row(r) for r in _dicts(get_all(f"repos/{full}/issues/{pr}/comments", run=run))]
    payload["reviews"] = [review_row(r) for r in _dicts(get_all(f"repos/{full}/pulls/{pr}/reviews", run=run))]
    checks = _dicts(get_all(f"repos/{full}/commits/{sha}/check-runs", "check_runs", run)) if sha else []
    statuses = _dicts(get_all(f"repos/{full}/commits/{sha}/status", "statuses", run)) if sha else []
    payload["statusCheckRollup"] = [check_run_row(r) for r in checks] + [status_row(r) for r in statuses]
    payload["closingIssuesReferences"] = closing_refs(full, pr, str(pull.get("updated_at") or ""), sha, run)
    if is_dirty(payload):  # last: optional, so a throttle here costs no required read
        payload["baseTipOid"] = _conflicting_tip(pull, pr, run)
    return payload


def closing_refs(repo: str, pr: int, updated_at: str, head: str, run: Runner = run_gh) -> list[object]:
    """``closingIssuesReferences`` (GraphQL only), reused while the PR's ``updated_at`` and head are unchanged."""
    key = f"closing-refs|{repo}#{pr}"
    cached = read_record(key)
    fresh = cached is not None and cached.get("updated_at") == updated_at and cached.get("head") == head
    fetched_at = cached.get("fetched_at") if cached is not None else None
    refs = cached.get("refs") if cached is not None else None
    if fresh and updated_at and isinstance(fetched_at, (int, float)) and isinstance(refs, list) \
            and time.time() - fetched_at < CLOSING_REFS_MAX_AGE_SECONDS:
        return refs
    refs = _query_closing_refs(repo, pr, run)
    write_record(key, {"updated_at": updated_at, "head": head, "fetched_at": time.time(), "refs": refs})
    return refs


def graphql_answer(fields: list[str], what: str, run: Runner = run_gh) -> str:
    """stdout of one GraphQL query under the shared backoff; a throttle is :class:`RestRateLimited`, so no caller
    answers it with one more read of the same limited account (hstack#6676 review), and any error of the answer, a
    partial one included, is :class:`RestUnavailable`."""
    argv = ["gh", "api", "graphql", *fields]
    done = run_with_backoff(lambda: run(argv), f"gh api graphql {what}", probe=lambda: graphql_bucket(run))
    limited = refusal_line(done)
    if limited is not None:
        raise RestRateLimited(f"{what}: {limited}")
    if done.returncode != 0:
        raise RestUnavailable(f"{what}: gh api graphql exited {done.returncode}: {(done.stderr or '').strip()[:200]}")
    return done.stdout


def _query_closing_refs(repo: str, pr: int, run: Runner) -> list[object]:
    owner, name = repo.split("/", 1)
    answer = graphql_answer(["-f", f"query={_CLOSING_REFS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                             "-F", f"number={pr}"], f"closingIssuesReferences of {repo}#{pr}", run)
    try:
        nodes = json.loads(answer)["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["nodes"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RestUnavailable(f"closingIssuesReferences of {repo}#{pr}: unreadable answer ({exc})") from exc
    if not isinstance(nodes, list):
        raise RestUnavailable(f"closingIssuesReferences of {repo}#{pr}: nodes is not a list")
    return nodes


def rest_issue_view(number: int, repo: str, fields: str, run: Runner = run_gh) -> JsonObject:
    """``gh issue view <number> --repo <repo> --json <fields>`` over REST, for the fields this reader asks."""
    issue = get_json(f"repos/{repo}/issues/{number}", run)
    payload: JsonObject = {"number": issue.get("number"), "url": issue.get("html_url"),
                           "title": issue.get("title"), "body": issue.get("body") or ""}
    if "comments" in fields.split(","):
        rows = _dicts(get_all(f"repos/{repo}/issues/{number}/comments", run=run))
        payload["comments"] = [comment_row(row) for row in rows]
    return payload
