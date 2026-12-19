#!/usr/bin/env python3
"""``gh pr view <pr> --json <fields>`` for the merge gate, read over REST (hstack#6502, PR C slice 2).

BEFORE: ``pr-merge-preflight.sh``, ``guarded-gh-pr-merge.sh`` and the pre-push hook read the PR with
``gh pr view --json statusCheckRollup,mergeable,...``, which is GraphQL. GitHub's GraphQL burst limit answers
``{"type":"RATE_LIMIT","code":"graphql_rate_limit"}`` while thousands of hourly points remain, so every merge
stalled exactly when pushes did (slice 1, #6522, moved the push path's reads).

NOW the same payload is assembled from REST reads behind :mod:`_gh_rest_etag_cache` (a ``304`` costs no quota) and
translated into the exact GraphQL shape and enum values the gates compare against. The translation lives in ONE
place, :mod:`_own_pr_review_state_rest` (which the review-state classifier already reads through), plus the few
fields only the gates ask for, below:

* ``pulls/N``: ``state`` (``MERGED`` when ``merged_at`` is set, else ``open``/``closed`` upper-cased), ``isDraft``,
  ``mergeable`` (true/false/null -> ``MERGEABLE``/``CONFLICTING``/``UNKNOWN``: null is "GitHub is still computing
  it", kept explicit so the guarded merge's retry loop still waits on it), ``mergeStateStatus`` (``mergeable_state``
  upper-cased, the same enum), head/base refs and oids, the head repository and owner, title, url, body, labels;
* ``commits/<sha>/check-runs`` + ``commits/<sha>/status``: ``statusCheckRollup`` rows;
* ``pulls/N/files``, FIRST page of 100 only: ``gh pr view --json files`` stops at 100 entries too, and every
  consumer already pages the complete list itself when it sees 100, so a longer list must not change its reading;
* ``issues/N/comments``: ``comments``, a bot's ``[bot]`` login suffix dropped as GraphQL drops it.

No REST equivalent, so still GraphQL: ``closingIssuesReferences`` (through the classifier's cache, reused while the
PR's ``updated_at`` and head stand still) and ``reviewDecision`` (one small query).

A field this module cannot build is refused (exit 2), never guessed. When REST cannot answer, the reason is named
on stderr and the legacy ``gh pr view`` read runs instead; when that fails too, exit 1 names both causes, so the
caller fails closed exactly as it did on a failed ``gh pr view``. ``$HSTACK_PR_VIEW_TRANSPORT=graphql`` pins the
legacy read (a kill switch); unset or ``rest`` reads REST first.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable, Dict  # noqa: UP035 -- the gates may run Python 3.8

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _gh_rest_etag_cache import (  # noqa: E402
    RestRateLimited,
    RestUnavailable,
    Runner,
    get_all,
    get_json,
    get_page,
    run_gh,
)
from _own_pr_review_state_parse import JsonObject  # noqa: E402
from _own_pr_review_state_rest import (  # noqa: E402
    _dict_at,
    _dicts,
    _pull_fields,
    _pull_repo,
    check_run_row,
    closing_refs,
    comment_row,
    status_row,
)
from gh_backoff import refusal_line, run_with_backoff  # noqa: E402

TRANSPORT_ENV = "HSTACK_PR_VIEW_TRANSPORT"
USAGE_EXIT = 2
READ_FAILED_EXIT = 1
#: ``gh pr view --json files`` returns at most this many entries; so does this module (see the docstring).
FILES_PAGE = 100

_REVIEW_DECISION_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){reviewDecision}}}"
)

Extra = Callable[[JsonObject, str, int, Runner], object]


def _state(pull: JsonObject) -> str:
    if pull.get("merged_at"):
        return "MERGED"
    return str(pull.get("state") or "").upper()


def _repo_ref(repo: object) -> object:
    if not isinstance(repo, dict):
        return None
    return {"id": repo.get("node_id"), "name": repo.get("name")}


def _owner_ref(repo: object) -> object:
    owner = repo.get("owner") if isinstance(repo, dict) else None
    if not isinstance(owner, dict):
        return None
    return {"id": owner.get("node_id"), "login": owner.get("login")}


def pull_payload(pull: JsonObject) -> JsonObject:
    """Every field one ``pulls/N`` answer gives, in the ``gh pr view --json`` shape."""
    head = _dict_at(pull, "head")
    payload = _pull_fields(pull)
    payload.update({
        "number": pull.get("number"), "state": _state(pull), "isDraft": bool(pull.get("draft")),
        "baseRefOid": _dict_at(pull, "base").get("sha"), "mergedAt": pull.get("merged_at"),
        "headRepository": _repo_ref(head.get("repo")), "headRepositoryOwner": _owner_ref(head.get("repo")),
    })
    return payload


def _rollup(pull: JsonObject, repo: str, _pr: int, run: Runner) -> object:
    sha = str(_dict_at(pull, "head").get("sha") or "")
    if not sha:
        raise RestUnavailable("pulls answer carries no head.sha, so its checks cannot be read")
    checks = _dicts(get_all(f"repos/{repo}/commits/{sha}/check-runs", "check_runs", run))
    statuses = _dicts(get_all(f"repos/{repo}/commits/{sha}/status", "statuses", run))
    return [check_run_row(r) for r in checks] + [status_row(r) for r in statuses]


def _files(_pull: JsonObject, repo: str, pr: int, run: Runner) -> object:
    endpoint = f"repos/{repo}/pulls/{pr}/files?per_page={FILES_PAGE}&page=1"
    body, _link = get_page(endpoint, run)
    try:
        rows = json.loads(body)
    except ValueError as exc:
        raise RestUnavailable(f"gh api {endpoint}: body is not JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise RestUnavailable(f"gh api {endpoint}: answered {type(rows).__name__}, not list")
    return [{"path": r.get("filename"), "additions": r.get("additions"), "deletions": r.get("deletions")}
            for r in _dicts(rows)]


def _comments(_pull: JsonObject, repo: str, pr: int, run: Runner) -> object:
    return [comment_row(r) for r in _dicts(get_all(f"repos/{repo}/issues/{pr}/comments", run=run))]


def _closing(pull: JsonObject, repo: str, pr: int, run: Runner) -> object:
    sha = str(_dict_at(pull, "head").get("sha") or "")
    return closing_refs(repo, pr, str(pull.get("updated_at") or ""), sha, run)


def _review_decision(_pull: JsonObject, repo: str, pr: int, run: Runner) -> object:
    owner, name = repo.split("/", 1)
    argv = ["gh", "api", "graphql", "-f", f"query={_REVIEW_DECISION_QUERY}", "-f", f"owner={owner}",
            "-f", f"name={name}", "-F", f"number={pr}"]
    done = run_with_backoff(lambda: run(argv), f"gh api graphql reviewDecision {repo}#{pr}")
    limited = refusal_line(done)
    if limited is not None:
        raise RestRateLimited(f"reviewDecision of {repo}#{pr}: {limited}")
    if done.returncode != 0:
        raise RestUnavailable(f"reviewDecision of {repo}#{pr}: gh api graphql exited {done.returncode}: "
                              f"{(done.stderr or done.stdout or '').strip()[:200]}")
    try:
        value = json.loads(done.stdout)["data"]["repository"]["pullRequest"]["reviewDecision"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RestUnavailable(f"reviewDecision of {repo}#{pr}: unreadable answer ({exc}): "
                              f"{(done.stdout or '').strip()[:200]}") from exc
    return value or ""


#: The fields a read beyond ``pulls/N`` builds, each with its reader.
EXTRA_FIELDS: Dict[str, Extra] = {  # noqa: UP006 -- Python 3.8
    "statusCheckRollup": _rollup, "files": _files, "comments": _comments,
    "closingIssuesReferences": _closing, "reviewDecision": _review_decision,
}
#: The fields ``pulls/N`` alone gives.
PULL_FIELDS = frozenset(pull_payload({}))
SUPPORTED_FIELDS = PULL_FIELDS | frozenset(EXTRA_FIELDS)


def rest_view(pr: int, repo: str | None, fields: list[str], run: Runner = run_gh) -> JsonObject:
    """The ``gh pr view <pr> --json <fields>`` payload, read over REST; any failure is :class:`RestUnavailable`."""
    pull = get_json(f"repos/{repo or '{owner}/{repo}'}/pulls/{pr}", run)
    full = _pull_repo(pull, pr)
    base = pull_payload(pull)
    payload: JsonObject = {}
    for field in fields:
        payload[field] = EXTRA_FIELDS[field](pull, full, pr, run) if field in EXTRA_FIELDS else base[field]
    return payload


def legacy_argv(pr: int, repo: str | None, fields: list[str]) -> list[str]:
    """The ``gh pr view`` call the gates made before, unchanged."""
    argv = ["gh", "pr", "view", str(pr)]
    if repo:
        argv += ["--repo", repo]
    return [*argv, "--json", ",".join(fields)]


def parse_fields(raw: str) -> list[str]:
    """The ``--json`` list; an unknown or empty one is a usage error naming what is supported."""
    fields = [f.strip() for f in raw.split(",") if f.strip()]
    unknown = sorted(set(fields) - SUPPORTED_FIELDS)
    if not fields or unknown:
        raise SystemExit(f"gh_pr_view_rest: --json {raw!r}: unsupported field(s) {unknown or '<none given>'}; "
                         f"supported: {','.join(sorted(SUPPORTED_FIELDS))}")
    return fields


def _transport() -> str:
    transport = os.environ.get(TRANSPORT_ENV) or "rest"
    if transport not in ("rest", "graphql"):
        raise SystemExit(f"gh_pr_view_rest: {TRANSPORT_ENV}={transport!r} is neither 'rest' nor 'graphql'")
    return transport


def _legacy(pr: int, repo: str | None, fields: list[str], run: Runner, rest_error: str) -> int:
    argv = legacy_argv(pr, repo, fields)
    try:
        done = run_with_backoff(lambda: run(argv), f"gh pr view {pr}")
    except RestUnavailable as exc:
        print(f"gh_pr_view_rest: PR #{pr}: {' '.join(argv)} could not run ({exc}){rest_error}", file=sys.stderr)
        return READ_FAILED_EXIT
    if done.returncode != 0:
        print(f"gh_pr_view_rest: PR #{pr}: {' '.join(argv)} exited {done.returncode}: "
              f"{(done.stderr or '').strip()}{rest_error}", file=sys.stderr)
        return READ_FAILED_EXIT
    sys.stdout.write(done.stdout)
    return 0


def view(pr: int, repo: str | None, fields: list[str], run: Runner = run_gh) -> int:
    """Print the payload on stdout and answer 0; a read that fails both ways answers 1 (see the docstring)."""
    if _transport() == "graphql":
        return _legacy(pr, repo, fields, run, "")
    try:
        payload = rest_view(pr, repo, fields, run)
    except RestRateLimited as exc:
        # The GraphQL gh pr view draws on the same limited account: no fallback, a named refusal.
        print(f"gh_pr_view_rest: REST read of PR #{pr} refused by GitHub's rate limit ({exc}); not reading it with "
              "gh pr view, which shares the account's limit", file=sys.stderr)
        return READ_FAILED_EXIT
    except RestUnavailable as exc:
        print(f"gh_pr_view_rest: REST read of PR #{pr} unavailable ({exc}); reading it with gh pr view instead",
              file=sys.stderr)
        return _legacy(pr, repo, fields, run, f"; the REST read failed first: {exc}")
    sys.stdout.write(json.dumps(payload) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gh pr view --json, read over REST for the merge gate")
    parser.add_argument("pr", type=int, help="the PR number")
    parser.add_argument("--repo", default=None, help="owner/name; default: the checkout's own repository")
    parser.add_argument("--json", dest="fields", required=True, help="comma-separated gh pr view fields")
    args = parser.parse_args(argv)
    try:
        fields = parse_fields(args.fields)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return USAGE_EXIT
    return view(args.pr, args.repo, fields)


if __name__ == "__main__":
    sys.exit(main())
