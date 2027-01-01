#!/usr/bin/env python3
"""Tell a pre-merge retry fanout from a deliberate post-merge rerun, for sweep 1.

Ported from the reference consumer (its #15352 and #15359, 2026-10-19). ``run_attempt >= 2``
alone does not prove a post-merge recovery: a retry submitted on the PR head
BEFORE the merge (an exact-job review rerun, or one sweep 2 asked for) also
re-runs that attempt, and after the merge nobody needs it any more. The
authoritative proof is the order of the attempt start and the exact PR merge
instant, both read from the API.

Prints ONE line and always exits 0, so the shell caller reads the token:

* ``premerge|<why>``: the attempt started before its PR merged; it is disposable.
* ``postmerge|<why>``: it started after the merge; the caller keeps its bounded
  activity grace.
* ``unproven|<why>``: anything else (no single exact-head PR, a PR closed
  without merging, an equal-second timestamp, a read fault). Uncertainty never
  authorises the early reap, and the caller never cancels such a run of a
  deleted branch: it keeps it, and turns its tick red once the attempt is idle.

Usage: ci_janitor_post_merge.py <repo> <run_id> <attempt> <attempt_started_at>
<head_sha> <head_branch> <workflow_path>
"""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone


class Unproven(ValueError):
    """The API evidence cannot prove the merge/attempt order."""


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise Unproven("API object is missing or malformed")
    return value


def _stamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise Unproven(f"unusable timestamp {value!r}")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)  # noqa: UP017 - runs under Python 3.9 too
    except ValueError as exc:
        raise Unproven(f"unparseable timestamp {value!r}") from exc


def _api(repo: str, path: str, *, pages: bool = False) -> object:
    command = ["gh", "api"]
    if pages:
        command.extend(["--paginate", "--slurp"])
    command.append(f"repos/{repo}/{path}")
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        raise Unproven(f"{path} read failed (exit {result.returncode}): {' '.join(result.stderr.split())}")
    return json.loads(result.stdout)


def _head_matches(pr: dict[str, object], repo: str, sha: str, branch: str) -> bool:
    head = _object(pr.get("head"))
    repository = _object(head.get("repo"))
    return head.get("sha") == sha and head.get("ref") == branch and repository.get("full_name") == repo


def _exact_pr(repo: str, sha: str, branch: str) -> dict[str, object]:
    pages = _api(repo, f"commits/{sha}/pulls?per_page=100", pages=True)
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise Unproven("commit-to-PR pages malformed")
    matches = [_object(row) for page in pages for row in page if _head_matches(_object(row), repo, sha, branch)]
    if len(matches) != 1:
        raise Unproven(f"expected one exact-head PR, found {len(matches)}")
    number = matches[0].get("number")
    if type(number) is not int or number <= 0:
        raise Unproven("exact-head PR has an unusable number")
    pr = _object(_api(repo, f"pulls/{number}"))
    if not _head_matches(pr, repo, sha, branch):
        raise Unproven(f"PR #{number} head changed during the lookup")
    return pr


def _check_run_identity(repo: str, run_id: str, expected: tuple[object, ...]) -> None:
    run = _object(_api(repo, f"actions/runs/{run_id}"))
    head_repo = _object(run.get("head_repository"))
    identity = (run.get("path"), run.get("event"), run.get("head_sha"), run.get("head_branch"),
                head_repo.get("full_name"), run.get("run_attempt"), run.get("run_started_at"))
    if identity != expected:
        raise Unproven("the live run attempt or head identity changed, or it is not same-repository PR CI")


def classify(args: argparse.Namespace) -> str:
    """Return the ``premerge|`` or ``postmerge|`` token; raise :class:`Unproven` otherwise."""
    pr = _exact_pr(args.repo, args.sha, args.branch)
    if pr.get("state") != "closed" or pr.get("merged_at") is None:
        raise Unproven(f"exact-head PR state is {pr.get('state')!r} with no merge instant")
    merged, start = _stamp(pr.get("merged_at")), _stamp(args.started)
    _check_run_identity(args.repo, args.run_id, (args.workflow_path, "pull_request", args.sha, args.branch,
                                                 args.repo, args.attempt, args.started))
    if start == merged:
        raise Unproven("attempt start equals the merge instant; second-resolution ordering is ambiguous")
    if start < merged:
        return f"premerge|attempt {args.attempt} started {args.started} before its PR merged at {pr['merged_at']}"
    return "postmerge|the attempt started after its PR merged; the bounded activity grace applies"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "run_id"):
        parser.add_argument(name)
    parser.add_argument("attempt", type=int)
    for name in ("started", "sha", "branch", "workflow_path"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    try:
        token = classify(args)
    except (Unproven, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        token = f"unproven|post-merge attempt proof: {exc}"
    print(token.replace("\n", " "))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
