"""When a ``warn`` verdict of the row ``ci_revert_proof`` has ended after the merge (hstack#8562).

A merged branch gets no new head, so its last verdict would stay in the row for the whole window whatever its author
does. It is settled once the pull request is merged and EVERY test it names, on the default branch,

* does something else than on the judged head (comments, docstrings and line breaks do not count), or
* carries ``# revert-proof: exempt <reason>``, or
* is gone.

The names come from the annotation the workflow ends with: a run whose annotation is missing, was cut at its length
limit, or names another number of tests than it counts settles nothing. An open pull request is never settled here: its
new tests are not on the default branch yet, and its next head brings a new verdict.

One verdict costs at most three calls and two per named file. What cannot change (the annotation, the judged file) is
kept for the window of the row.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from check_platform.context import TTL_SETTLED_SECONDS, Context
from check_platform.rows import GitHubNotFound, MeasureError

KEPT_SECONDS = 7 * 86400
TITLE = "Revert proof"
_COUNT = re.compile(r"^WARN: (\d+) new or changed test")
_NAME = re.compile(r"[^\s,]+\.py::[^\s,]+")
_WORKDIR = re.compile(r"^\s*REVERT_PROOF_WORKDIR:\s*[\"']?([^\"'\s]+)", re.MULTILINE)


def _rows(ctx: Context, path: str, ttl: float, key: str = "") -> list[Mapping[str, object]]:
    """The objects of one listing, which is the answer itself or its field ``key``."""
    answer = ctx.gh.json(path, ttl=ttl)
    rows = answer.get(key) if key and isinstance(answer, dict) else answer
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise MeasureError(f"gh api {path}", f"no list of objects: {str(answer)[:200]}")
    return rows


def _merged(ctx: Context, sha: str, run: Mapping[str, object]) -> bool:
    """Whether the pull request of the branch of ``run`` is merged. Another branch that holds the same commit does not
    count, nor does the branch of that name in another fork."""
    branch, home = run.get("head_branch"), run.get("head_repository_id")
    if type(home) is not int:
        raise MeasureError(f"revert proof run {run.get('id')}", f"its artifact names no head repository: {home!r}")
    pulls = _rows(ctx, f"repos/{ctx.repo}/commits/{sha}/pulls", TTL_SETTLED_SECONDS)
    heads = [pull.get("head") for pull in pulls if pull.get("merged_at")]
    return any(isinstance(head, dict) and head.get("ref") == branch and isinstance(repo := head.get("repo"), dict)
               and repo.get("id") == home for head in heads)


def named_tests(ctx: Context, run_id: object) -> list[str]:
    """The tests that the annotation of ``run_id`` names, all of them or a :class:`MeasureError`."""
    for job in _rows(ctx, f"repos/{ctx.repo}/actions/runs/{run_id}/jobs?per_page=100", KEPT_SECONDS, "jobs"):
        path = f"repos/{ctx.repo}/check-runs/{job.get('id')}/annotations?per_page=100"
        for note in _rows(ctx, path, KEPT_SECONDS):
            message = str(note.get("message"))
            count = _COUNT.match(message)
            if note.get("title") != TITLE or count is None:
                continue
            names = _NAME.findall(message)
            if message.endswith("...") or len(names) != int(count[1]):
                raise MeasureError(f"gh api {path}", f"the annotation names {len(names)} of {count[1]} test(s)")
            return names
    raise MeasureError(f"revert proof run {run_id}", "no annotation names its tests")


def _file(ctx: Context, path: str, ref: str = "") -> str:
    """The text of ``path`` at ``ref``, by default the default branch."""
    call = f"repos/{ctx.repo}/contents/{quote(path)}" + (f"?ref={ref}" if ref else "")
    answer = ctx.gh.json(call, ttl=KEPT_SECONDS if ref else TTL_SETTLED_SECONDS)
    content = answer.get("content") if isinstance(answer, dict) and answer.get("encoding") == "base64" else None
    if not isinstance(content, str):
        raise MeasureError(f"gh api {call}", f"expected base64 content, got {str(answer)[:200]}")
    return base64.b64decode(content).decode("utf-8")


def _still_owed(ctx: Context, sha: str, path: str, suffixes: set[str]) -> bool:
    """Whether a test of ``path`` stands on the default branch as it was judged at ``sha``, without the marker."""
    from _revert_proof_plan import standing_tests  # why: ships with the workflow; a board without it never comes here

    judged = standing_tests(path, _file(ctx, path, sha))
    if not suffixes <= judged.keys():
        raise MeasureError(f"{path} at {sha[:9]}", f"no test named {', '.join(sorted(suffixes - judged.keys()))}")
    try:
        now = standing_tests(path, _file(ctx, path))
    except GitHubNotFound:
        return False
    return any(suffix in now and now[suffix].code == judged[suffix].code and not now[suffix].exempt_reason
               for suffix in suffixes)


def settled(ctx: Context, workflow: Path, run: Mapping[str, object]) -> bool:
    """Whether nothing is owed any more for the ``warn`` verdict of ``run`` (an artifact's ``workflow_run``)."""
    sha = run.get("head_sha")
    if not isinstance(sha, str) or not sha:
        raise MeasureError(f"revert proof run {run.get('id')}", "its artifact names no commit")
    if not _merged(ctx, sha, run):
        return False
    folder = _WORKDIR.search(workflow.read_text(encoding="utf-8"))
    files: dict[str, set[str]] = {}
    for name in named_tests(ctx, run.get("id")):
        path, _, suffix = name.partition("::")
        files.setdefault(str(PurePosixPath(folder[1] if folder else ".") / path), set()).add(suffix)
    return not any(_still_owed(ctx, sha, path, suffixes) for path, suffixes in sorted(files.items()))
