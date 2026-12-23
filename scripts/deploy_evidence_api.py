"""Read GitHub for the deploy-evidence group: one ``gh api`` call per read, never a guess.

Every read goes through the group's ONE ``gh`` seam (``deploy_evidence_gh.gh``,
pinned to ``repo.github_login``), so a host logged into several accounts never
answers a private repository as the wrong one. A transient failure (an HTTP
5xx, or an HTTP/2 stream the server reset) is retried a bounded number of times;
anything else -- or the last transient one -- raises
:class:`EvidenceUnavailableError` naming the path, so an unreadable answer can
never be read as "no run" or "no job".

Three things keep the shared REST bucket (and the shared deadline) from being
spent on rereads (hstack#4324, ported from the reference consumer's seam):

* a conditional GET: once an entry point calls :func:`configure_reads`, a read
  carries ``If-None-Match`` and a ``304`` replays the cached body at no core
  quota (``deploy_evidence_etag``);
* a rate-limited answer (429, or a 403 that says so) waits for ``Retry-After`` /
  ``X-RateLimit-Reset``, never past the shared deadline or
  ``rate_limit_max_wait_seconds``, and refuses loudly otherwise
  (``deploy_evidence_ratelimit``);
* a jobs listing that answers a gateway error (502/503/504) is re-asked at a
  smaller page size instead of the same one (:data:`JOBS_PAGE_SIZE_LADDER`).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs

from deploy_evidence_config import DEFAULT_RATE_LIMIT_MAX_WAIT_SECONDS, EvidenceConfig
from deploy_evidence_deadline import CallStalled, ask_twice, pause
from deploy_evidence_etag import CachedResponse, EtagCache, Response, parse_response, valid_etag
from deploy_evidence_gh import gh, token_identity
from deploy_evidence_ratelimit import RATE_LIMIT_ATTEMPTS, RateLimitRefused, is_rate_limited, plan_wait

#: The pause before each retry of a read (seconds); one attempt more than there are pauses. The last pause is
#: long on purpose: on 2026-11-10 a run's jobs listing answered HTTP 502 three times within the 7 s that
#: ``(2.0, 5.0)`` allowed, and the pass ended UNKNOWN after three minutes with no banking run dispatched
#: (hstack#4141). A pause never outlives the pass's own budget (``deploy_evidence_deadline.pause``).
READ_RETRY_SECONDS: tuple[float, ...] = (2.0, 5.0, 15.0)
READ_ATTEMPTS = len(READ_RETRY_SECONDS) + 1
#: A read failure worth retrying: an HTTP 5xx, or an HTTP/2 stream reset mid-answer, which gh prints as
#: ``stream error: stream ID 1; CANCEL; received from peer`` (refresher run 40505420527 died on one, hstack#3561).
#: Only READS retry: a dispatch that saw a reset may have been accepted (``ensure_exact_quality.dispatch``).
_TRANSIENT_READ = re.compile(r"\bHTTP 5\d\d\b|\bstream error: stream ID \d+\b")
#: Jobs per page of a run's jobs listing. ``per_page=100`` 502'd on large runs (hstack#3553, #3559, #3561).
JOBS_PAGE_SIZE = 30
#: The page sizes a jobs listing is read at, largest first. A gateway error on a page steps DOWN to the next size
#: and re-asks the SAME offset (hstack#4324). Each size divides the one before it, so the offset already read is
#: always a whole number of pages at the next size (:func:`_step_down` asserts it).
JOBS_PAGE_SIZE_LADDER: tuple[int, ...] = (JOBS_PAGE_SIZE, 15, 5)
#: Most pages :func:`run_jobs` reads at the first size; a run with more jobs RAISES (never a partial answer).
MAX_JOB_PAGES = 20
#: Statuses of a gateway that could not build an answer; a jobs page answering one is re-asked smaller.
GATEWAY_STATUSES = frozenset({502, 503, 504})
_STATUS_IN_STDERR = re.compile(r"\bHTTP (\d{3})\b")


class EvidenceUnavailableError(RuntimeError):
    """A GitHub answer could not be read; whoever asked must treat it as UNKNOWN."""


class EvidenceServerError(EvidenceUnavailableError):
    """A gateway error (``status`` 502/503/504) that outlasted this read's retries."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ReadPolicy:
    """How this process's reads behave; set once by an entry point (:func:`configure_reads`)."""

    etag_cache_dir: Path | None
    rate_limit_max_wait_seconds: float


#: Unconfigured = no cache (every read is a plain GET) and the default wait cap.
_policy = ReadPolicy(etag_cache_dir=None, rate_limit_max_wait_seconds=DEFAULT_RATE_LIMIT_MAX_WAIT_SECONDS)
_caches: dict[tuple[Path, str], EtagCache] = {}


def configure_reads(etag_cache_dir: Path | None, rate_limit_max_wait_seconds: float) -> None:
    """Turn the conditional GETs on (``None`` = off) and set the rate-limit wait cap for this process."""

    global _policy
    _policy = ReadPolicy(etag_cache_dir=etag_cache_dir, rate_limit_max_wait_seconds=rate_limit_max_wait_seconds)


def configure_reads_from(config: EvidenceConfig) -> None:
    """:func:`configure_reads` from the rendered policy (``etag_cache_dir``, ``rate_limit_max_wait_seconds``)."""

    configure_reads(config.etag_cache_path, float(config.rate_limit_max_wait_seconds))


def _cache(login: str) -> EtagCache | None:
    """The ETag cache of the account this read runs as, or ``None`` (off, or the account cannot be told)."""

    root = _policy.etag_cache_dir
    if root is None:
        return None
    identity = token_identity(login)
    if identity is None:
        print("deploy-evidence: no credential identity could be resolved (`gh auth token` printed nothing), so "
              "the ETag cache is off for this read; reads are plain GETs", file=sys.stderr)
        return None
    if (root, identity) not in _caches:
        cache = _caches[(root, identity)] = EtagCache(root, identity)
        try:
            cache.prune()
        except OSError as exc:
            print(f"deploy-evidence: ETag cache {root} could not be pruned ({type(exc).__name__}: {exc}); "
                  "continuing", file=sys.stderr)
    return _caches[(root, identity)]


def report_retry(what: str, attempt: int, attempts: int, stderr: str, delay: float) -> None:
    """Name a transient failure on stderr BEFORE retrying it, so a later success never erases it."""

    print(f"deploy-evidence: {what} failed (attempt {attempt}/{attempts}): {stderr.strip() or 'no stderr'}; "
          f"retrying in {delay:g}s", file=sys.stderr)


def gh_api(
    path: str, *, login: str = "", sleep: Callable[[float], None] = time.sleep, gateway_retries: int | None = None
) -> object:
    """``gh api <path>`` as parsed JSON, retried only on a transient failure; any other failure raises.

    A rate limit waits (:func:`_wait_for_limit`); a ``304`` replays the cached body. ``gateway_retries`` caps the
    retries of a gateway error (502/503/504) below the transient budget, for a caller that re-asks smaller
    itself (:func:`run_jobs`); the error raised is then :class:`EvidenceServerError`.
    """

    cache = _cache(login)
    cached = cache.lookup(path) if cache is not None else None
    failures = limited = 0
    while True:
        try:
            proc = ask_twice(lambda: gh(_request(path, cached), login=login))
        except CallStalled as exc:
            raise EvidenceUnavailableError(str(exc)) from exc
        response = parse_response(proc.stdout)
        if response is not None and response.status == 304:
            return _replay(path, cached)
        if proc.returncode == 0:
            return _decode(path, proc.stdout, response, cache)
        if response is not None and is_rate_limited(response):
            limited += 1
            _wait_for_limit(path, response, limited, sleep)
            continue
        failures += 1
        _retry_or_raise(path, proc, response, failures, gateway_retries, sleep)


def _request(path: str, cached: CachedResponse | None) -> list[str]:
    """The ``gh`` argv: ``--include`` exposes the status and headers; a cached ETag makes the GET conditional."""

    conditional = ["-H", f"If-None-Match: {cached.etag}"] if cached is not None else []
    return ["api", path, "--include", *conditional]


def _replay(path: str, cached: CachedResponse | None) -> object:
    """A 304 means the body GitHub holds is the cached one."""

    if cached is None:
        raise EvidenceUnavailableError(f"`gh api {path}` answered HTTP 304 to a request that sent no If-None-Match")
    return json.loads(cached.body)


def _decode(path: str, stdout: str, response: Response | None, cache: EtagCache | None) -> object:
    """The JSON of a successful read; a 200 with an ETag refreshes the cache (a changed ETag replaces the entry)."""

    body = stdout if response is None else response.body
    try:
        parsed: object = json.loads(body)
    except json.JSONDecodeError as exc:
        raise EvidenceUnavailableError(f"`gh api {path}` printed non-JSON: {exc}") from exc
    etag = None if response is None else response.headers.get("etag")
    if cache is not None and response is not None and response.status == 200 and etag and valid_etag(etag):
        cache.store(path, etag, body)
    return parsed


def _wait_for_limit(path: str, response: Response, limited: int, sleep: Callable[[float], None]) -> None:
    """Wait out a rate limit inside the bounds, naming the wait; refuse (UNKNOWN) when it cannot be."""

    try:
        seconds, source = plan_wait(response, limited, max_wait=_policy.rate_limit_max_wait_seconds)
    except RateLimitRefused as exc:
        raise EvidenceUnavailableError(f"`gh api {path}` is rate limited (HTTP {response.status}): {exc}") from exc
    print(f"deploy-evidence: `gh api {path}` rate limited (HTTP {response.status}, {source}); waiting {seconds:g}s "
          f"(wait {limited}/{RATE_LIMIT_ATTEMPTS})", file=sys.stderr)
    pause(seconds, sleep)


def _failure_status(proc: subprocess.CompletedProcess[str], response: Response | None) -> int | None:
    match = _STATUS_IN_STDERR.search(proc.stderr)
    if match is not None:
        return int(match[1])
    return None if response is None else response.status


def _retry_or_raise(
    path: str, proc: subprocess.CompletedProcess[str], response: Response | None, failures: int,
    gateway_retries: int | None, sleep: Callable[[float], None],
) -> None:
    """Pause before the next try of a transient failure, or raise the read's error."""

    status = _failure_status(proc, response)
    gateway = status in GATEWAY_STATUSES
    allowed = READ_ATTEMPTS if not gateway or gateway_retries is None else min(READ_ATTEMPTS, gateway_retries + 1)
    if failures >= allowed or not _TRANSIENT_READ.search(proc.stderr):
        message = f"`gh api {path}` exited {proc.returncode}: {proc.stderr.strip()}"
        if gateway and status is not None:
            raise EvidenceServerError(message, status=status)
        raise EvidenceUnavailableError(message)
    report_retry(f"`gh api {path}`", failures, READ_ATTEMPTS, proc.stderr, READ_RETRY_SECONDS[failures - 1])
    pause(READ_RETRY_SECONDS[failures - 1], sleep)


def as_mapping(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise EvidenceUnavailableError(f"{what} is not an object: {value!r}"[:300])
    return {str(key): item for key, item in value.items()}


def as_list(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise EvidenceUnavailableError(f"{what} is not a list: {value!r}"[:300])
    return value


def field_text(row: dict[str, object], key: str, what: str, *, optional: bool = False) -> str | None:
    """``row[key]`` as a string; ``None`` only when ``optional`` and the value is null."""

    value = row.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise EvidenceUnavailableError(f"{what}: `{key}` is {value!r}, expected a string")
    return value


def field_int(row: dict[str, object], key: str, what: str) -> int:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise EvidenceUnavailableError(f"{what}: `{key}` is {value!r}, expected an integer")
    return value


#: Most pages :func:`workflow_runs` reads; a listing longer than that RAISES (never a partial answer).
MAX_RUN_PAGES = 10


def workflow_runs(repo: str, workflow: str, query: str, *, login: str = "") -> list[dict[str, object]]:
    """EVERY run of a workflow matching ``query`` (``event=...&branch=...``), newest first.

    Paged by the listing's ``total_count``: a truncated answer could hide a red
    run and read as "no run", so a listing that cannot be read completely
    within :data:`MAX_RUN_PAGES` pages, or that ends short, raises instead.
    """

    runs: list[dict[str, object]] = []
    for page in range(1, MAX_RUN_PAGES + 1):
        path = f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=100&page={page}&{query}"
        listing = as_mapping(gh_api(path, login=login), f"the {workflow} runs listing")
        rows = as_list(listing.get("workflow_runs"), "workflow_runs")
        runs.extend(as_mapping(run, f"a {workflow} run") for run in rows)
        total = field_int(listing, "total_count", f"the {workflow} runs listing")
        if len(runs) >= total:  # the raw count ends the paging; only then are foreign rows dropped
            return [run for run in runs if _on_queried_branch(query, run)]
        if not rows:
            raise EvidenceUnavailableError(f"{workflow} runs ({query}): page {page} is empty at {len(runs)} of {total}")
    raise EvidenceUnavailableError(
        f"{workflow} runs ({query}): more than {MAX_RUN_PAGES * 100} match; narrow the query rather than read a "
        "partial listing")


def run_jobs(repo: str, run_id: int, *, login: str = "") -> list[dict[str, object]]:
    """Every job of a run's LATEST attempt, :data:`JOBS_PAGE_SIZE` per page, up to its ``total_count``.

    A Deploy Candidate run carries 58 shard jobs plus control jobs, so this
    pages. A gateway error on a page (502/503/504 after the transport's own
    retries, none of them at a size that can still shrink) re-asks the SAME
    offset at the next size of :data:`JOBS_PAGE_SIZE_LADDER`, keeping the rows
    already read; the smallest size keeps every retry and then raises. A
    listing that ends short of ``total_count``, a run of more than
    ``MAX_JOB_PAGES * JOBS_PAGE_SIZE`` jobs, or a row read twice after a
    step-down raises: the job left unread could be the red shard.
    """

    jobs: list[dict[str, object]] = []
    rung, page = 0, 1
    while True:
        size = JOBS_PAGE_SIZE_LADDER[rung]
        path = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page={size}&page={page}"
        retries = 0 if rung < len(JOBS_PAGE_SIZE_LADDER) - 1 else None
        try:
            answer = gh_api(path, login=login, gateway_retries=retries)
        except EvidenceServerError as exc:
            rung, page = _step_down(rung, page, exc, run_id, len(jobs))
            continue
        payload = as_mapping(answer, f"the jobs of run {run_id}")
        rows = [as_mapping(job, f"a job of run {run_id}") for job in as_list(payload.get("jobs"), "jobs")]
        if rung > 0:
            _refuse_repeats(jobs, rows, run_id, size, page)
        jobs.extend(rows)
        total = field_int(payload, "total_count", f"the jobs of run {run_id}")
        if len(jobs) >= total:
            return jobs
        if not rows:
            raise EvidenceUnavailableError(f"run {run_id} jobs: page {page} is empty at {len(jobs)} of {total}")
        if total > MAX_JOB_PAGES * JOBS_PAGE_SIZE:
            raise EvidenceUnavailableError(
                f"run {run_id} has more than {MAX_JOB_PAGES * JOBS_PAGE_SIZE} jobs; refusing a partial listing")
        page += 1


def _step_down(rung: int, page: int, error: EvidenceServerError, run_id: int, read: int) -> tuple[int, int]:
    """``(next rung, page at that size)`` re-asking the offset whose page just failed, or raise at the smallest."""

    size = JOBS_PAGE_SIZE_LADDER[rung]
    if rung == len(JOBS_PAGE_SIZE_LADDER) - 1:
        raise EvidenceServerError(
            f"run {run_id} jobs: GitHub answered HTTP {error.status} at every page size down to {size} "
            f"(page {page}, {read} job(s) read): {error}", status=error.status) from error
    smaller = JOBS_PAGE_SIZE_LADDER[rung + 1]
    if size % smaller:
        raise AssertionError(f"JOBS_PAGE_SIZE_LADDER: {smaller} does not divide {size}")
    offset = (page - 1) * size
    print(f"deploy-evidence: run {run_id} jobs page {page} at per_page={size} answered HTTP {error.status}; "
          f"re-asking offset {offset} at per_page={smaller} ({read} job(s) already read are kept)", file=sys.stderr)
    return rung + 1, offset // smaller + 1


def _refuse_repeats(read: list[dict[str, object]], rows: list[dict[str, object]], run_id: int, size: int,
                    page: int) -> None:
    """After a step-down a listing whose order moved could double a job; refuse it."""

    seen = {job.get("id") for job in read if job.get("id") is not None}
    repeated = sorted(str(job["id"]) for job in rows if job.get("id") in seen)
    if repeated:
        raise EvidenceUnavailableError(
            f"run {run_id} jobs page {page} at per_page={size} returned job(s) {', '.join(repeated)} already read "
            "before the page size stepped down: the listing's order is not stable, so nothing about this run was "
            "established")


def iter_workflow_runs(repo: str, workflow: str, query: str, *, login: str = "") -> Iterator[dict[str, object]]:
    """A workflow's runs matching ``query``, newest first, fetched LAZILY one page at a time.

    For a walk that stops early: a caller that has its answer stops iterating,
    and no further page is read. A walk that needs more than
    :data:`MAX_RUN_PAGES` pages, or a page that ends short of ``total_count``,
    raises rather than reading a partial history as complete.
    """

    seen = 0
    for page in range(1, MAX_RUN_PAGES + 1):
        path = f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=100&page={page}&{query}"
        listing = as_mapping(gh_api(path, login=login), f"the {workflow} runs listing")
        rows = as_list(listing.get("workflow_runs"), "workflow_runs")
        total = field_int(listing, "total_count", f"the {workflow} runs listing")
        for row in rows:
            run = as_mapping(row, f"a {workflow} run")
            if _on_queried_branch(query, run):
                yield run
        seen += len(rows)
        if seen >= total:
            return
        if not rows:
            raise EvidenceUnavailableError(f"{workflow} runs ({query}): page {page} is empty at {seen} of {total}")
    raise EvidenceUnavailableError(
        f"{workflow} runs ({query}): the walk needed more than {MAX_RUN_PAGES * 100} runs without finding its answer")


def is_on_branch(branch: str, run: dict[str, object]) -> bool:
    """Whether ``run`` is a run of ``branch`` (hstack#6556): ``scripts/remote-tests.sh`` dispatches the producer on
    PR branches about 85 times a day, and a foreign run is no evidence about ``branch``. A listing already asks
    ``branch=``; this keeps one that ignores it from costing a jobs read per foreign run. No ``head_branch`` stays."""
    head_branch = run.get("head_branch")
    return not isinstance(head_branch, str) or head_branch == branch


def _on_queried_branch(query: str, run: dict[str, object]) -> bool:
    """Whether ``run`` is on the ``branch=`` ``query`` asks for (hstack#6550): a listing that ignores the filter must
    neither spend a caller's history cap on foreign runs nor let a foreign producer block a main dispatch."""
    branches = parse_qs(query).get("branch", [])
    return not branches or any(is_on_branch(branch, run) for branch in branches)
