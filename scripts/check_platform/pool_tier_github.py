"""GitHub's own job timings for ``ci_pool_tier_wait_<tier>``: each job's ``created_at`` -> ``started_at`` wait.

The served ledger only holds jobs the scaler minted a box for, so a job a listening box took in about 3 s never
appears there and the row overstated the wait (2026-12-10: p90 208 s on the ledger against 115 s on GitHub's timings).
Here every job of each sampled run counts, whoever served it.

The tier of a GitHub job comes from the ledger, as before: the tier its records give the same ``(repository, job
name)``. A job whose name the ledger never recorded in the window has no tier and is not counted.

THE SAMPLE IS DESIGNED (hstack#5711; the plan is in ``pool_tier_sample``): the runs of the whole window are LISTED
(cheap: 100 a page), the jobs of a stratified sample of them (K per member and 12-hour slice, spread evenly) and of
every bulk candidate are READ. Listing and reading together stay within :data:`MAX_LIVE_CALLS` GitHub calls per board
run. A sample that read everything it planned covers every slice and may grade PASS; one a read error or the call
budget cut short is TRUNCATED (:attr:`Sample.truncated`) and never does.

A run's job pages GitHub answers with a 502, 503 or 504 at ``per_page=100`` are read again at a smaller page size
(``pool_tier_jobs``); a run still unreadable is DROPPED BY NAME (:attr:`Sample.dropped`): it truncates the sample only
when it leaves a hole (it is a bulk candidate, or no other run of its member and slice was read), so it never sinks the
other runs' rows. Each sampled job carries its stratum's weight, listed runs / read runs (:func:`weigh`), because the
sample reads a different fraction of a sparse and of a busy slice: the p90 is the weighted one. A listing of several
pages has its first page read again, live, after the others, to catch a shift the total and the run ids do not show.

The window is the exact instant (``since``): a run created before it is dropped. GitHub returns at most
:data:`LISTING_RESULT_CAP` results to a filtered runs listing, so a member with more runs than that in the window
is listed slice by slice (``created=<start>..<end>``, the slice boundaries fixed, so settled slices stay cached).

A BULK run (:func:`is_bulk`: at least :data:`BULK_MIN_JOBS` tiered jobs that started, from ``workflow_dispatch`` or
``schedule``) queues all its jobs at once, so its wait is queue arithmetic, not a tier fault. Its jobs never enter the
per-tier waits; :class:`BulkRun` keeps what its own row grades (``pool_tier_wait.bulk_row``).

GitHub cost, through the board's counted and cached reader (:func:`check_platform.owner_reader.owner_json`): the
listing pages (cached :data:`LISTING_TTL_SECONDS`, a settled slice :data:`SETTLED_SLICE_TTL_SECONDS`) and the job pages
of each read run's LATEST ATTEMPT (a finished attempt's jobs never change: cached :data:`JOBS_TTL_SECONDS` and in the
host's shared immutable cache, ``gh_immutable_cache``; a rerun is another attempt, so another key). The budget is
checked on a cache MISS only, before the call is counted: a fresh cached page is served even once the budget is spent,
and a run whose job pages it cannot finish is dropped whole, never graded from a partial page set.
"""

from __future__ import annotations

import contextlib
import hashlib
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import NoReturn

from check_platform.context import CACHE_RETENTION_SECONDS, TTL_SETTLED_SECONDS, Context, as_list, parse_instant
from check_platform.gh_immutable_cache import immutable_pages
from check_platform.owner_reader import owner_json, owner_json_key, owner_json_uncached, owner_runner
from check_platform.pool_tier_bulk import BulkRun, bulk_run, is_bulk, job_wait, started_jobs
from check_platform.pool_tier_jobs import JOB_PAGE_SIZES, RunUnreadable, jobs_path, read_jobs, run_memo
from check_platform.pool_tier_sample import (
    Run,
    Weighted,
    by_slice,
    fit_plan,
    is_bulk_candidate,
    slice_end,
    slice_index,
    slice_start,
    window_slices,
    workflow_file,
)
from check_platform.rows import GitHubNotFound, MeasureError

RUN_PAGE = 100
#: What GitHub returns of a runs listing filtered by ``status`` or ``created``, however many runs match.
LISTING_RESULT_CAP = 1000
MAX_LIVE_CALLS = 400
LISTING_TTL_SECONDS = TTL_SETTLED_SECONDS
#: A slice that ended this long ago is settled: a run still completing into it is rare, one board run a day suffices.
SETTLED_SLICE_AFTER_SECONDS = 6 * 3600
SETTLED_SLICE_TTL_SECONDS = 86400
#: A finished attempt's jobs never change, so a read is kept as long as the cache keeps anything (7 d, the window).
JOBS_TTL_SECONDS = CACHE_RETENTION_SECONDS
#: Events whose unread runs are counted on the bulk row. Scheduled runs are left out: the janitors and watchdogs that
#: make up a member's ~2,600 weekly runs carry a few jobs each, and a scheduled bulk workflow is a bulk CANDIDATE.
UNREAD_BULK_EVENTS = ("workflow_dispatch",)
RUNS_JQ = "{total_count, runs: [.workflow_runs[]|{id,run_attempt,event,created_at,path}]}"
JOBS_JQ = "[.jobs[]|{name,created_at,started_at,completed_at,conclusion}]"
#: ``(repository lowercased, job name)`` -> tier, from the ledger's tiered records.
TierOf = dict[tuple[str, str], str]


class CallBudgetExhausted(Exception):
    """The board run's GitHub call budget is spent: the read it was about to make did not happen."""


@dataclass
class Sample:
    #: Per tier, each sampled job's wait and its stratum weight (:func:`weigh`), once the reading is done.
    waits: dict[str, list[Weighted]] = field(default_factory=dict)
    bulk: list[BulkRun] = field(default_factory=list)
    #: Why the sample is NOT complete (a read error, the call budget, a listing a cap cut); empty: it is.
    truncated: list[str] = field(default_factory=list)
    #: Runs listed in the window, and runs whose jobs were read (the sample plus the bulk candidates).
    listed: int = 0
    read: int = 0
    #: Runs dropped after a server error at every page size, named; a drop that leaves its slice covered is no
    #: truncation.
    dropped: list[str] = field(default_factory=list)
    #: Job-page failures the reading met (a retry, a smaller page size, a dropped run): named, never a truncation.
    recovered: list[str] = field(default_factory=list)
    #: Dispatched runs the sample neither picked nor read as a bulk candidate: a bulk run could be among them.
    unread_bulk_eligible: int = 0
    #: ``(member, slice)`` -> sampled runs read there, and every sampled tiered job as ``(stratum, tier, wait)``.
    read_by_stratum: dict[tuple[str, int], int] = field(default_factory=dict)
    raw: list[tuple[tuple[str, int], str, float]] = field(default_factory=list)


def _stamp(instant: datetime) -> str:
    return instant.strftime("%Y-%m-%dT%H%%3A%M%%3A%SZ")


def runs_path(member: str, created: str, page: int) -> str:
    return f"repos/{member}/actions/runs?status=completed&per_page={RUN_PAGE}&page={page}&created={created}"


def _answer(ctx: Context, member: str, path: str, jq: str, ttl: float, limit: int, *, fresh: bool = False) -> object:
    def before_live() -> None:
        if ctx.gh.calls >= limit:
            raise CallBudgetExhausted(f"live GitHub call cap reached before gh api {path}")

    runner = owner_runner(ctx.repo.split("/", 1)[0], member)
    if fresh:
        return owner_json_uncached(ctx, path, jq=jq, runner=runner, before_live=before_live)
    return owner_json(ctx, path, jq=jq, ttl=ttl, runner=runner, before_live=before_live)


def _run_of(entry: dict[str, object], path: str) -> Run:
    """The listed run; a misshapen entry raises naming the call."""
    run_id, attempt, event = entry.get("id"), entry.get("run_attempt"), entry.get("event")
    if type(run_id) is not int or type(attempt) is not int or attempt < 1 or not isinstance(event, str):
        raise MeasureError(f"gh api {path}", f"invalid run entry {str(entry)[:200]}")
    try:
        created = parse_instant(str(entry.get("created_at")))
    except ValueError as exc:
        raise MeasureError(f"gh api {path}", f"run {run_id} created_at {entry.get('created_at')!r}: {exc}") from exc
    return Run(run_id, attempt, event, created, workflow_file(str(entry.get("path") or "")))


def _page(ctx: Context, member: str, created: str, page: int, ttl: float, limit: int,
          *, fresh: bool = False) -> tuple[int, list[Run]]:
    """One listing page: the listing's ``total_count`` and its runs; ``fresh`` reads GitHub now, never the cache."""
    path = runs_path(member, created, page)
    answer = _answer(ctx, member, path, RUNS_JQ, ttl, limit, fresh=fresh)
    if not isinstance(answer, dict) or type(answer.get("total_count")) is not int:
        raise MeasureError(f"gh api {path}", "expected a listing with an integer total_count")
    entries = as_list(answer.get("runs"), f"gh api {path}")
    return answer["total_count"], [_run_of(entry, path) for entry in entries]


def _listing_changed(ctx: Context, member: str, created: str, pages: int, page: int, detail: str) -> NoReturn:
    """Evict every cached page of the rejected listing, then raise: the pages already read may be the stale ones, and
    left in the cache a settled slice would serve them (and fail again) for a day."""
    owned = owner_runner(ctx.repo.split("/", 1)[0], member) is not None
    ctx.gh.discard([owner_json_key(runs_path(member, created, number), RUNS_JQ, owned=owned)
                    for number in range(1, pages + 1)])
    raise MeasureError(f"gh api {runs_path(member, created, page)}",
                       f"completed listing changed during pagination: {detail}")


def _page_problem(total: int, seen: set[int], again: int, runs: list[Run], page: int) -> str | None:
    """Why page ``page`` does not belong to the listing page 1 counted, or ``None``."""
    if again != total:
        return f"page 1 counted {total} runs, page {page} counts {again}"
    repeated = [run.id for run in runs if run.id in seen]
    # a run left the front and another entered: the same total, shifted pages
    return f"run {repeated[0]} repeated on page {page} at total_count {total}" if repeated else None


def _first_page_change(total: int, first: list[tuple[int, int]], again: int, now: list[tuple[int, int]]) -> str:
    """What moved on page 1, as the runs that left and entered (never the 100 entries of each read: the row value is
    cut at a few hundred characters and would hide the change)."""
    gone, new = [pair for pair in first if pair not in now], [pair for pair in now if pair not in first]
    return (f"the first page changed at total_count {total} -> {again}: left {gone[:4]} ({len(gone)}), entered "
            f"{new[:4]} ({len(new)})" + ("" if gone or new else ", same runs in another order"))


def _verify_listing(ctx: Context, member: str, created: str, limit: int, pages: int, total: int,
                    listed: list[Run]) -> None:
    """Page 1 read again, live and uncached, after the others: a run rerun at the front while an older one completed
    keeps the total and repeats no run, yet shifts every later page (hstack#5711, deferred MEDIUM of #6206). The pass
    is kept as a RECEIPT keyed by the whole listing: online it is always measured again (ttl -1), offline the receipt
    of an earlier verified listing stands in, so a cached listing replays with no live call."""
    pairs = [(run.id, run.attempt) for run in listed]
    key = f"tier-wait:verified:{member}:{created}:{hashlib.sha256(repr(pairs).encode()).hexdigest()[:16]}"

    def verify() -> None:
        again, runs = _page(ctx, member, created, 1, 0.0, limit, fresh=True)
        first, now = pairs[:RUN_PAGE], [(run.id, run.attempt) for run in runs]
        if again != total or now != first:
            _listing_changed(ctx, member, created, pages, 1, _first_page_change(total, first, again, now))

    ctx.gh.remember(key, -1.0, verify)


def _read_listing(ctx: Context, member: str, created: str, ttl: float, limit: int, sink: list[Run],
                  *, stop_over_cap: bool = False) -> int:
    """The pages of one filtered listing into ``sink``, and the listing's total. Every page must count the same
    total as page 1 and repeat no run of an earlier page, and page 1 must still read the same after the others: a
    completed run rerun between two page reads leaves the listing and shifts the next page, so a shifted listing
    raises naming the counts, the repeated run or both first pages, never a short page read as a complete listing
    (hstack#5711)."""
    start = len(sink)
    total, runs = _page(ctx, member, created, 1, ttl, limit)
    sink.extend(runs)
    seen = {run.id for run in runs}
    if stop_over_cap and total >= LISTING_RESULT_CAP:
        return total
    pages = min((total + RUN_PAGE - 1) // RUN_PAGE, LISTING_RESULT_CAP // RUN_PAGE)
    for page in range(2, pages + 1):
        again, runs = _page(ctx, member, created, page, ttl, limit)
        problem = _page_problem(total, seen, again, runs, page)
        if problem:
            _listing_changed(ctx, member, created, pages, page, problem)
        seen.update(run.id for run in runs)
        sink.extend(runs)
    if pages > 1:
        _verify_listing(ctx, member, created, limit, pages, total, sink[start:])
    return total


def _list_slices(ctx: Context, member: str, since: datetime, limit: int, sink: list[Run], notes: list[str]) -> None:
    for index in window_slices(since, ctx.now):
        start, end = slice_start(index), slice_end(index)
        settled = (ctx.now - end).total_seconds() >= SETTLED_SLICE_AFTER_SECONDS
        total = _read_listing(ctx, member, f"{_stamp(start)}..{_stamp(end)}",
                              SETTLED_SLICE_TTL_SECONDS if settled else LISTING_TTL_SECONDS, limit, sink)
        if total >= LISTING_RESULT_CAP:
            notes.append(f"{member}: the slice from {start:%Y-%m-%d %H:%M}Z holds {total} runs, more than the "
                         f"{LISTING_RESULT_CAP} a listing returns")


def list_runs(ctx: Context, member: str, since: datetime, limit: int) -> tuple[list[Run], list[str]]:
    """The member's completed runs created since ``since``, newest first, and why the listing is incomplete (empty
    when it is whole). The whole window is listed in one go while GitHub returns it all; a member with more runs
    than that is listed slice by slice."""
    sink: list[Run] = []
    notes: list[str] = []
    whole = f"%3E%3D{_stamp(slice_start(slice_index(since)))}"
    try:
        total = _read_listing(ctx, member, whole, LISTING_TTL_SECONDS, limit, sink, stop_over_cap=True)
        if total >= LISTING_RESULT_CAP:
            sink.clear()
            _list_slices(ctx, member, since, limit, sink, notes)
    except CallBudgetExhausted:
        notes.append(f"{member}: listing unread past the cap of {MAX_LIVE_CALLS} GitHub calls per board run")
    unique = {run.id: run for run in sink if run.created >= since}
    return sorted(unique.values(), key=lambda run: (run.created, run.id), reverse=True), notes


def _fetcher(ctx: Context, member: str, limit: int) -> Callable[[str], object]:
    return immutable_pages(lambda path: _answer(ctx, member, path, JOBS_JQ, JOBS_TTL_SECONDS, limit),
                           scope=f"{member}|{JOBS_JQ}")


def _grade_run(sample: Sample, member: str, run: Run, tier_of: TierOf, jobs: list[dict[str, object]],
               *, sampled: bool) -> None:
    """A bulk run feeds the bulk row, sampled or not. Any other run feeds the tier rows only when the sample picked
    it: a bulk candidate read besides must not tilt the stratified sample."""
    tiered = [job for job in jobs if (member, str(job.get("name"))) in tier_of]
    if is_bulk(run, len(started_jobs(tiered))):  # a skipped or never-started job never counts toward bulk
        sample.bulk.append(bulk_run(member, run, tiered))
        return
    for job in tiered if sampled else []:
        try:
            wait = job_wait(job)
        except ValueError as exc:
            raise MeasureError(f"gh api {jobs_path(member, run, 1)}", str(exc)) from exc
        if wait is not None:
            sample.raw.append(((member, slice_index(run.created)), tier_of[(member, str(job.get("name")))], wait))


@dataclass
class _Unread:
    """What the reading could not do: runs the budget refused, runs that answered 404, runs dropped after a server
    error at every page size (member, run, picked by the sample, why)."""

    refused: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    dropped: list[tuple[str, Run, bool, str]] = field(default_factory=list)


@contextlib.contextmanager
def _naming_met_errors(sample: Sample) -> Iterator[None]:
    """A failure that ends the reading carries the job-page errors met before it: they are on the rows and on stderr
    even when the board never reaches the sample's own notes."""
    try:
        yield
    except MeasureError as exc:
        if not sample.recovered:
            raise
        met = "; ".join(sample.recovered[:2])
        print(f"check-platform: job-page errors met before the failure: {'; '.join(sample.recovered)}", file=sys.stderr)
        raise MeasureError(exc.command, f"{exc.detail} (job-page errors met before: {met})") from exc


def _read_one(ctx: Context, sample: Sample, member: str, run: Run, limit: int) -> list[dict[str, object]]:
    """The run's jobs, trying first the page size that last worked for this attempt (online and offline); the size
    that works is recorded, so a heavy run costs its failed 100-page call once, not on every board run."""
    key = f"tier-wait:jobsize:{member}:{run.id}:{run.attempt}"
    hint = ctx.gh.peek(key, JOBS_TTL_SECONDS)
    known = hint if type(hint) is int and hint in JOB_PAGE_SIZES else JOB_PAGE_SIZES[0]
    sizes = (known, *(size for size in JOB_PAGE_SIZES if size != known))
    size, jobs = read_jobs(_fetcher(ctx, member, limit), member, run, sample.recovered.append, sizes,
                           run_memo(ctx.gh))
    if size != known:
        ctx.gh.discard([key])
        ctx.gh.remember(key, JOBS_TTL_SECONDS, lambda: size)
    return jobs


def _read_runs(ctx: Context, sample: Sample, tier_of: TierOf, limit: int,
               order: list[tuple[str, Run, bool]]) -> set[tuple[str, Run]]:
    """Read the jobs of ``order`` (member, run, picked by the sample) and grade them. A run that answers 404 (deleted
    since it was listed) is skipped and truncates the sample. A run the call budget refuses is skipped too, and the
    reading goes on: a later run whose pages are cached needs no call. A run whose pages stay a server error at every
    page size is dropped by name (:func:`_account`). Any other failure, a malformed answer included, raises (every
    row UNKNOWN). Returns the runs whose jobs were read."""
    unread, read = _Unread(), set()
    for member, run, sampled in order:
        try:
            jobs = _read_one(ctx, sample, member, run, limit)
        except CallBudgetExhausted as exc:
            unread.refused.append(str(exc))
            continue
        except GitHubNotFound as exc:
            unread.missing.append(str(exc))
            continue
        except RunUnreadable as exc:
            unread.dropped.append((member, run, sampled, str(exc)))
            continue
        sample.read += 1
        read.add((member, run))
        if sampled:
            key = (member, slice_index(run.created))
            sample.read_by_stratum[key] = sample.read_by_stratum.get(key, 0) + 1
        _grade_run(sample, member, run, tier_of, jobs, sampled=sampled)
    _account(sample, unread)
    return read


def _account(sample: Sample, unread: _Unread) -> None:
    """Name what was not read. A budget refusal and a 404 truncate. A dropped run is named in ``dropped`` and truncates
    only when it leaves a hole: it is a bulk candidate (a bulk run could hide in it), or no run of its member and slice
    was read, so that slice is not covered (a slice still covered by one read run keeps its weight: :func:`weigh`)."""
    if unread.refused:
        sample.truncated.append(f"{len(unread.refused)} run(s) unread: cap of {MAX_LIVE_CALLS} GitHub calls per board "
                                f"run, first: {unread.refused[0]}")
    if unread.missing:
        sample.truncated.append(f"{len(unread.missing)} run(s) unread after a read error, first: {unread.missing[0]}")
    for member, run, sampled, why in unread.dropped:
        sample.dropped.append(f"{member} {why}")
        if is_bulk_candidate(run):
            sample.truncated.append(f"bulk candidate dropped, {member} {why}")
        elif sampled and not sample.read_by_stratum.get((member, slice_index(run.created))):
            sample.truncated.append(f"no run read in the {slice_start(slice_index(run.created)):%Y-%m-%d %H:%M}Z slice "
                                    f"of {member}, {why}")


def weigh(sample: Sample, strata: dict[tuple[str, int], list[Run]]) -> None:
    """Each sampled job stands for ``listed runs / read runs`` of its stratum (member and 12-hour slice), so a sparse
    slice read whole and a busy one read at 6 runs weigh what they hold: the p90 is the window's, not the sample's."""
    for key, tier, wait in sample.raw:
        sample.waits.setdefault(tier, []).append((wait, len(strata[key]) / sample.read_by_stratum[key]))


def github_waits(ctx: Context, tier_of: TierOf, since: datetime, *, limit: int | None = None) -> Sample:
    """The tiers' job waits in seconds (each with its stratum weight) and the bulk runs, over a stratified sample of
    the runs created since ``since`` of every member the ledger names, plus every bulk candidate; a failed listing call
    or a malformed timestamp raises a ``MeasureError`` naming it. What the sample could not read is in ``truncated``.
    ``limit`` is an absolute ``ctx.gh.calls`` ceiling. The default is :data:`MAX_LIVE_CALLS` more calls from now; a
    retry passes the ceiling of its first attempt so the two reads share one allowance."""
    sample = Sample()
    if limit is None:
        limit = ctx.gh.calls + MAX_LIVE_CALLS
    strata: dict[tuple[str, int], list[Run]] = {}
    candidates: list[tuple[str, Run]] = []
    every: list[tuple[str, Run]] = []
    for member in sorted({repo for repo, _name in tier_of}):
        runs, notes = list_runs(ctx, member, since, limit)
        sample.truncated.extend(notes)
        sample.listed += len(runs)
        strata.update({(member, index): group for index, group in by_slice(runs).items()})
        candidates.extend((member, run) for run in runs if is_bulk_candidate(run))
        every.extend((member, run) for run in runs)
    picks = fit_plan(strata, candidates, limit - ctx.gh.calls)
    picked, known = set(picks), set(candidates)
    order = [(member, run, (member, run) in picked) for member, run in candidates]
    order += [(member, run, True) for member, run in picks if (member, run) not in known]
    with _naming_met_errors(sample):
        read = _read_runs(ctx, sample, tier_of, limit, order)
    sample.unread_bulk_eligible = sum(
        1 for item in every if item[1].event in UNREAD_BULK_EVENTS and item not in known and item not in read)
    weigh(sample, strata)
    return sample
