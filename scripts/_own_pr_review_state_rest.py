"""``own_pr_review_state``'s reads over REST, shaped as ``gh pr view`` / ``gh issue view --json`` (hstack#6502).

BEFORE: every classifier run read the PR with ``gh pr view --json comments,reviews,statusCheckRollup,...`` and each
closing or tracker issue with ``gh issue view --json ...``: all GraphQL, about 1,240 points/h per janitor on average
and 2,857 at peak, until the account's shared GraphQL bucket ran dry. NOW the same payloads are assembled from REST
reads behind :mod:`_gh_rest_etag_cache` (a ``304 Not Modified`` costs no quota), translated field by field into the
GraphQL shape the classifier already reads, so nothing downstream changes:

* ``pulls/N`` gives head/base refs, title, body, url, labels and mergeability: ``mergeable`` true/false/null is
  ``MERGEABLE``/``CONFLICTING``/``UNKNOWN`` and ``mergeable_state`` upper-cased is ``mergeStateStatus`` (the same enum);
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
from typing import Callable, TypeVar  # noqa: UP035 -- the review runner may run Python 3.8

from _gh_rest_etag_cache import (
    RestRateLimited,
    RestUnavailable,
    Runner,
    get_all,
    get_json,
    read_record,
    run_gh,
    write_record,
)
from _own_pr_review_state_parse import JsonObject

T = TypeVar("T")

#: ``rest`` (the default) or ``graphql``: which transport :func:`rest_or_legacy` reads first.
TRANSPORT_ENV = "HSTACK_REVIEW_STATE_TRANSPORT"

#: Longest a cached closing-reference list is trusted while the PR's ``updated_at`` and head stand still: a manual
#: "Development" link is the one change that might not move ``updated_at``, and this bounds how long it can hide.
CLOSING_REFS_MAX_AGE_SECONDS = 900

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


def rest_pr_view(pr: int, repo: str | None, run: Runner = run_gh) -> JsonObject:
    """The ``gh pr view --json ...`` payload of ``own_pr_review_state``, read over REST (see the module docstring)."""
    pull = get_json(f"repos/{repo or '{owner}/{repo}'}/pulls/{pr}", run)
    full = _pull_repo(pull, pr)
    payload = _pull_fields(pull)
    sha = str(payload.get("headRefOid") or "")
    payload["comments"] = [comment_row(r) for r in _dicts(get_all(f"repos/{full}/issues/{pr}/comments", run=run))]
    payload["reviews"] = [review_row(r) for r in _dicts(get_all(f"repos/{full}/pulls/{pr}/reviews", run=run))]
    checks = _dicts(get_all(f"repos/{full}/commits/{sha}/check-runs", "check_runs", run)) if sha else []
    statuses = _dicts(get_all(f"repos/{full}/commits/{sha}/status", "statuses", run)) if sha else []
    payload["statusCheckRollup"] = [check_run_row(r) for r in checks] + [status_row(r) for r in statuses]
    payload["closingIssuesReferences"] = closing_refs(full, pr, str(pull.get("updated_at") or ""), sha, run)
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


def _query_closing_refs(repo: str, pr: int, run: Runner) -> list[object]:
    owner, name = repo.split("/", 1)
    done = run(["gh", "api", "graphql", "-f", f"query={_CLOSING_REFS_QUERY}", "-f", f"owner={owner}",
                "-f", f"name={name}", "-F", f"number={pr}"])
    if done.returncode != 0:
        raise RestUnavailable(f"closingIssuesReferences of {repo}#{pr}: gh api graphql exited {done.returncode}: "
                              f"{(done.stderr or '').strip()[:200]}")
    try:
        nodes = json.loads(done.stdout)["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["nodes"]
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
