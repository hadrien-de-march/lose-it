"""The ONE MEDIUM-deferral anchor rule, shared by the guarded merge and the merge janitor (hstack#6591).

A ``MEDIUMs deferred to issue #<N>`` cross-link discharges the MEDIUMs of a head only when it was posted at
or after the ANCHOR: the moment every same-head Agent Review carrying the latest review's MEDIUM section
was observable.

- No matching review was edited in place: the anchor is the EARLIEST creation time, inclusive, so a pure
  duplicate rerun of the same findings keeps an earlier deferral valid (hstack#461).
- One was edited: the anchor is the LATEST last-modified time, strict, because an edit could have changed
  the findings at that second (hstack#481, hstack#1428 round 5).

A newer same-head verdict whose MEDIUM section differs is a new findings set: it is not "matching", so its
own creation time becomes the anchor and an older cross-link no longer counts. ``guarded-gh-pr-merge.sh``
and ``merge_sweep_deferral.lookup_deferral`` both call this module, so the janitor never reads a deferral
as current while the guard refuses it on every tick (the loop hstack#6591 observed on PR #6589).

Only verdicts of the AUTHORITATIVE review attempt are pooled: the job of the newest Agent Review check, or the job
that executed it when GitHub carried its result into a later attempt (:func:`resolve_carried_over_origin_job_id`,
hstack#2025). A clean PASS there leaves the earlier findings in force, so it pools every same-head verdict.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

#: The canonical ``### MEDIUM (N)`` section header of an Agent Review body.
MEDIUM_HEADER_RE = re.compile(r"^### MEDIUM \((\d+)\)", re.MULTILINE)
#: The authors whose Agent Review verdicts count (the guard's ``AGENT_REVIEW_BOT_LOGINS``): a participant's
#: verdict-shaped comment never moves the anchor.
REVIEW_BOT_LOGINS = frozenset({"github-actions[bot]", "github-actions"})
#: The CI run and job a verdict names, from its own ``**Run:**`` line only: a finding may quote another job's URL.
_VERDICT_RUN_RE = re.compile(r"^\*\*Run:\*\*[ \t]+.*?/actions/runs/(\d+)(?:/job/(\d+))?", re.MULTILINE)
#: What stays identical when GitHub carries a finished job into a later attempt under a new job id (hstack#2025).
_EXECUTION_FINGERPRINT_FIELDS = ("name", "started_at", "completed_at", "runner_name")


def canonical_medium_section(body: str) -> str:
    """The ``### MEDIUM (N)`` block of a canonical review body, up to the next ``### `` header ("" if none)."""
    start = MEDIUM_HEADER_RE.search(body)
    if start is None:
        return ""
    tail = body[start.start():]
    nxt = re.search(r"\n### ", tail[1:])
    return tail[: nxt.start() + 1] if nxt else tail


def governing_section(sections: Sequence[str]) -> str | None:
    """The latest MEDIUM section with at least one finding, ``None`` when no verdict has one: a later clean PASS on
    the same head leaves the earlier findings in force (``same_head_findings_survive``, which
    hstack's own merge gate calls)."""
    for section in reversed(sections):
        header = MEDIUM_HEADER_RE.match(section)
        if header is not None and int(header.group(1)) > 0:
            return section
    return None


def verdict_source(body: str) -> str:
    """The CI job id on the verdict's ``**Run:**`` line, ``run:<id>`` when it names only a run, ``""`` when neither."""
    match = _VERDICT_RUN_RE.search(body)
    if match is None:
        return ""
    return match.group(2) or f"run:{match.group(1)}"


@dataclass(frozen=True)
class Attempt:
    """The authoritative Agent Review attempt: its job id (and the job that executed it), its run, its start, and
    whether every other review row finished before that start (``window_proven``)."""

    jobs: frozenset[str]
    run_id: str
    started_at: str
    window_proven: bool

    def binds(self, created_at: str, source: str) -> bool:
        """Whether a verdict is this attempt's: by its job id, else (it names no job) by no other run and a post after
        the attempt started, when no other review overlapped it. That is the guard's publication window
        (hstack#1392): a missing job id alone proves nothing."""
        if source and not source.startswith("run:"):
            return source in self.jobs
        return self.window_proven and source in ("", f"run:{self.run_id}") and created_at > self.started_at


def attempt_pool(
    reviews: Sequence[tuple[str, str, str, str]], attempt: Attempt
) -> list[tuple[str, str, str, str]]:
    """The ``(created_at, effective_at, MEDIUM section, verdict source)`` reviews, oldest first, the anchor may pool:
    the ones ``attempt`` binds, or every review when it binds none or its newest verdict has no finding."""
    bound = [review for review in reviews if attempt.binds(review[0], review[3])]
    if not bound or governing_section([bound[-1][2]]) is None:
        return list(reviews)
    return bound


def medium_anchor(matching: Sequence[tuple[str, str]]) -> tuple[str, bool]:
    """``(anchor, strict)`` over the ``(created_at, effective_at)`` of the reviews matching the latest section.

    ``effective_at`` is the later of creation and last update. Raises on an empty list: the latest review
    always matches itself, so an empty list is a caller defect, never "no anchor".
    """
    if not matching:
        raise ValueError("medium_anchor: no same-head review matches the latest MEDIUM section (caller defect)")
    if any(effective > created for created, effective in matching):
        return max(effective for _created, effective in matching), True
    return min(created for created, _effective in matching), False


def posted_at_or_after(created_at: str, anchor: str, strict: bool) -> bool:
    """Whether a cross-link created at ``created_at`` (ISO-8601 UTC, second precision) clears ``anchor``."""
    return created_at > anchor if strict else created_at >= anchor


def _job_execution_fingerprint(job: object) -> tuple[str, ...] | None:
    """The fields that stay identical when GitHub carries a finished job over."""
    if not isinstance(job, dict) or job.get("status") != "completed":
        return None
    values = tuple(value for field in _EXECUTION_FINGERPRINT_FIELDS
                   if isinstance(value := job.get(field), str) and value)
    return values if len(values) == len(_EXECUTION_FINGERPRINT_FIELDS) else None


def _gh_api_json(endpoint: str, paginate: bool = False) -> tuple[object, str]:
    """(payload, diagnostic) for one gh api read; diagnostic is empty on success."""
    argv = ["gh", "api", *(["--paginate", "--slurp"] if paginate else []), endpoint]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"gh api {endpoint} failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        return None, f"gh api {endpoint} exited {proc.returncode}: {detail}"
    try:
        payload: object = json.loads(proc.stdout or "null")
    except ValueError as exc:
        return None, f"gh api {endpoint} returned unparseable JSON: {exc}"
    return payload, ""


def _attempt_jobs_with_fingerprint(
    repo: str, run_id: object, attempt: int, fingerprint: tuple[str, ...]
) -> tuple[list[str], str]:
    """(ids of the jobs of one run attempt that carry the fingerprint, diagnostic)."""
    endpoint = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
    pages, diagnostic = _gh_api_json(endpoint, paginate=True)
    if diagnostic:
        return [], diagnostic
    if not isinstance(pages, list):
        return [], f"gh api {endpoint} did not return a page list"
    return [str(job.get("id")) for page in pages if isinstance(page, dict) for job in page.get("jobs") or []
            if _job_execution_fingerprint(job) == fingerprint], ""


def resolve_carried_over_origin_job_id(repo: str, job_id: str) -> tuple[str, str]:
    """(job id of the attempt that EXECUTED job_id, diagnostic) - hstack#2025.

    An EMPTY diagnostic means the answer was proven: either the returned id is the originating job, or job_id itself
    ran (attempt 1 always executes, and an earlier attempt with no matching job means this one ran again). Every
    UNDECIDED case (a read failure, a job payload that cannot be fingerprinted, several matching jobs in one attempt)
    returns job_id with a non-empty diagnostic, so it keeps the strict binding and is never reported as proven.
    """
    job, diagnostic = _gh_api_json(f"repos/{repo}/actions/jobs/{job_id}")
    if diagnostic:
        return job_id, diagnostic
    if not isinstance(job, dict):
        return job_id, f"gh api repos/{repo}/actions/jobs/{job_id} did not return a job object"
    fingerprint, attempt = _job_execution_fingerprint(job), job.get("run_attempt")
    if fingerprint is None or isinstance(attempt, bool) or not isinstance(attempt, int):
        return job_id, (f"job {job_id} is not a completed job with a run_attempt and a non-empty "
                        + ", ".join(_EXECUTION_FINGERPRINT_FIELDS))
    origin = job_id
    for earlier in range(attempt - 1, 0, -1):
        ids, diagnostic = _attempt_jobs_with_fingerprint(repo, job.get("run_id"), earlier, fingerprint)
        if diagnostic:
            return job_id, diagnostic
        if len(ids) > 1:
            return job_id, f"several jobs of attempt {earlier} match job {job_id} ({','.join(ids)})"
        if not ids:
            break
        origin = ids[0]
    return origin, ""
