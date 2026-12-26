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
sample reads a different fraction of a sparse and of a busy slice: the p90 is the weighted one.

NOTHING THAT RUNS CAN MOVE A LISTING (hstack#6875): it holds every run created between two fixed instants, the second
one (:func:`_horizon`) before the read, WHATEVER its status. A run that completes or is rerun meanwhile keeps its place;
those not completed are dropped after the read. Filtered on ``status=completed`` a busy repository's listing gained a
run every few seconds and could never be read. Runs created in the same second still change places among themselves,
which is no change; a deleted run is one, and its listing is read once more, then left out (``pool_tier_settle``).

A run created before the exact instant ``since`` is dropped. A member over :data:`LISTING_RESULT_CAP` runs, all GitHub
returns of a listing, is listed by slice, a slice over it by halves (``pool_tier_parts``), each at fixed boundaries.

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
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from functools import partial
from typing import NoReturn

from check_platform.context import CACHE_RETENTION_SECONDS, TTL_SETTLED_SECONDS, Context, as_list
from check_platform.gh_immutable_cache import immutable_pages
from check_platform.owner_reader import owner_json, owner_json_key, owner_json_uncached, owner_runner
from check_platform.pool_tier_bulk import BulkRun, bulk_run, is_bulk, job_wait, started_jobs
from check_platform.pool_tier_jobs import (
    JOB_PAGE_SIZES,
    UNREAD_ERRORS,
    CallBudgetExhausted,
    Unread,
    jobs_path,
    listing_step,
    one_listing,
    read_jobs,
    run_memo,
)
from check_platform.pool_tier_parts import read_slices
from check_platform.pool_tier_sample import (
    Run,
    Weighted,
    by_slice,
    is_bulk_candidate,
    recorded_picks,
    run_of,
    slice_index,
    slice_start,
)
from check_platform.pool_tier_settle import ListingMoved, Pages, Unsettled
from check_platform.rows import MeasureError, OfflineMiss

RUN_PAGE = 100
#: What GitHub returns of a runs listing filtered by ``created``, however many runs match.
LISTING_RESULT_CAP = 1000
MAX_LIVE_CALLS = 400
LISTING_TTL_SECONDS = TTL_SETTLED_SECONDS
#: The listings stop this long before the board run: a run created in the last seconds may not be listed yet.
LISTING_LAG_SECONDS = 120
#: A slice that ended this long ago is settled: a run of it still running is rare, one read a day suffices. A page read
#: BEFORE it settled lists runs as running that have finished since, so it is kept no longer than any other page.
SETTLED_SLICE_AFTER_SECONDS = 6 * 3600
SETTLED_SLICE_TTL_SECONDS = 86400
#: A finished attempt's jobs never change, so a read is kept as long as the cache keeps anything (7 d, the window).
JOBS_TTL_SECONDS = CACHE_RETENTION_SECONDS
#: Events whose unread runs are counted on the bulk row. Scheduled runs are left out: the janitors and watchdogs that
#: make up a member's ~2,600 weekly runs carry a few jobs each, and a scheduled bulk workflow is a bulk CANDIDATE.
UNREAD_BULK_EVENTS = ("workflow_dispatch",)
RUNS_JQ = "{total_count, runs: [.workflow_runs[]|{id,run_attempt,event,created_at,status,path}]}"
JOBS_JQ = "[.jobs[]|{name,created_at,started_at,completed_at,conclusion}]"
#: ``(repository lowercased, job name)`` -> tier, from the ledger's tiered records.
TierOf = dict[tuple[str, str], str]


@dataclass
class Sample:
    #: Per tier, each sampled job's wait and its stratum weight (:func:`weigh`), once the reading is done.
    waits: dict[str, list[Weighted]] = field(default_factory=dict)
    bulk: list[BulkRun] = field(default_factory=list)
    #: Why the sample is NOT complete (a read error, the call budget, a listing a cap cut); empty: it is.
    truncated: list[str] = field(default_factory=list)
    #: Listings read twice or left out because their runs changed while they were read.
    unsettled: Unsettled = field(default_factory=Unsettled)
    #: Runs listed in the window, and runs whose jobs were read (the sample plus the bulk candidates).
    listed: int = 0
    read: int = 0
    #: Runs dropped after a server error at every page size, named; a drop that leaves its slice covered is no
    #: truncation.
    dropped: list[str] = field(default_factory=list)
    #: Job-page failures the reading met (a retry, a smaller page size, a dropped run): named, never a truncation.
    recovered: list[str] = field(default_factory=list)
    #: Dispatched runs whose jobs were not read, a bulk candidate's failed read included: a bulk run could hide there.
    unread_bulk_eligible: int = 0
    #: ``(member, slice)`` -> sampled runs read there, and every sampled tiered job as ``(stratum, tier, wait)``.
    read_by_stratum: dict[tuple[str, int], int] = field(default_factory=dict)
    raw: list[tuple[tuple[str, int], str, float]] = field(default_factory=list)


def _stamp(instant: datetime) -> str:
    return instant.strftime("%Y-%m-%dT%H%%3A%M%%3A%SZ")


def runs_path(member: str, created: str, page: int) -> str:
    return f"repos/{member}/actions/runs?per_page={RUN_PAGE}&page={page}&created={created}"


def _answer(ctx: Context, member: str, path: str, jq: str, ttl: float, limit: int, *, fresh: bool = False) -> object:
    def before_live() -> None:
        if ctx.gh.calls >= limit:
            raise CallBudgetExhausted(f"live GitHub call cap reached before gh api {path}")

    runner = owner_runner(ctx.repo.split("/", 1)[0], member)
    if fresh:
        return owner_json_uncached(ctx, path, jq=jq, runner=runner, before_live=before_live)
    return owner_json(ctx, path, jq=jq, ttl=ttl, runner=runner, before_live=before_live)


def _page(ctx: Context, member: str, created: str, page: int, ttl: float, limit: int,
          *, fresh: bool = False) -> tuple[int, list[Run]]:
    """One listing page: the listing's ``total_count`` and its runs; ``fresh`` reads GitHub now, never the cache."""
    path = runs_path(member, created, page)
    with listing_step(ctx, member, f"verify {path}" if fresh else path):
        answer = _answer(ctx, member, path, RUNS_JQ, ttl, limit, fresh=fresh)
    if not isinstance(answer, dict) or type(answer.get("total_count")) is not int:
        raise MeasureError(f"gh api {path}", "expected a listing with an integer total_count")
    entries = as_list(answer.get("runs"), f"gh api {path}")
    return answer["total_count"], [run_of(entry, path) for entry in entries]


def _listing_changed(ctx: Context, member: str, paths: list[str], page: int, detail: str) -> NoReturn:
    """Evict every cached page of the rejected listing, then raise: a settled slice would serve them for a day."""
    owned = owner_runner(ctx.repo.split("/", 1)[0], member) is not None
    ctx.gh.discard([owner_json_key(path, RUNS_JQ, owned=owned) for path in paths])
    raise ListingMoved(f"gh api {paths[page - 1]}", f"completed listing changed during pagination: {detail}")


def _verify_listing(ctx: Context, member: str, created: str, limit: int, paths: list[str], pages: Pages) -> None:
    """Page 1 read again, live and uncached, after the others: a run gone from the front while another entered keeps
    the total and repeats no run, yet shifts every later page (hstack#5711). Only the runs are compared: a rerun
    changes a run's attempt and status, never its place. The pass is kept as a RECEIPT keyed by the whole listing:
    online it is always measured again (ttl -1), offline an earlier one stands in, so a replay makes no live call."""
    key = f"tier-wait:verified:{member}:{created}:{hashlib.sha256(repr(list(pages.runs)).encode()).hexdigest()[:16]}"

    def verify() -> None:
        again, runs = _page(ctx, member, created, 1, 0.0, limit, fresh=True)
        if problem := pages.first_page_change(again, [run.id for run in runs]):
            _listing_changed(ctx, member, paths, 1, problem)

    with listing_step(ctx, member, f"verify {paths[0]}"):
        ctx.gh.remember(key, -1.0, verify)


def _read_listing(ctx: Context, member: str, created: str, ttl: float, limit: int, sink: list[Run],
                  *, stop_over_cap: bool = False) -> int:
    """The pages of one filtered listing into ``sink`` (a run may be there twice), and the listing's total. Of several
    pages each must count page 1's total, together they must hold that many distinct runs, and page 1 must still hold
    the same runs after the others: a shifted listing raises, never read as a complete one (hstack#5711). The
    creation second of a run read twice is read alone, for the run it hid (``pool_tier_settle``)."""
    total, runs = _page(ctx, member, created, 1, ttl, limit)
    sink.extend(runs)
    last = min((total + RUN_PAGE - 1) // RUN_PAGE, LISTING_RESULT_CAP // RUN_PAGE)
    if last < 2 or (stop_over_cap and total >= LISTING_RESULT_CAP):
        return total
    pages, paths = Pages(total, runs), [runs_path(member, created, page) for page in range(1, last + 1)]
    for page in range(2, last + 1):
        again, runs = _page(ctx, member, created, page, ttl, limit)
        if problem := pages.add(page, again, runs):
            _listing_changed(ctx, member, paths, page, problem)
        sink.extend(runs)
    for second in pages.tied_seconds():
        alone = f"{_stamp(second)}..{_stamp(second)}"
        paths.append(runs_path(member, alone, 1))
        _count, runs = _page(ctx, member, alone, 1, ttl, limit)
        pages.add_second(runs)
        sink.extend(runs)
    if problem := pages.missing(LISTING_RESULT_CAP):
        _listing_changed(ctx, member, paths, last, problem)
    _verify_listing(ctx, member, created, limit, paths, pages)
    return total


def _horizon(ctx: Context) -> datetime:
    """The instant every listing stops at, fixed before the first page is read. It is kept as long as the pages listed
    under it, so a later board run and an offline one ask for the same window and read the same cached pages."""
    key = "tier-wait:horizon"
    at = ctx.gh.remember(key, LISTING_TTL_SECONDS, lambda: int(ctx.now.timestamp()) - LISTING_LAG_SECONDS)
    if type(at) is not int:
        raise MeasureError(f"read the cached {key}", f"expected a whole epoch second, got {at!r}")
    return datetime.fromtimestamp(at, tz=UTC)


def _list_slices(ctx: Context, member: str, since: datetime, horizon: datetime, limit: int, sink: list[Run],
                 notes: list[str], unsettled: Unsettled) -> None:
    """A ``created`` range holds both ends: a part stops 1 s before the next, so a boundary run has ONE listing."""
    def read(start: datetime, end: datetime, splits: bool) -> int:
        settled_for = (ctx.now - end).total_seconds() - SETTLED_SLICE_AFTER_SECONDS
        ttl = min(SETTLED_SLICE_TTL_SECONDS, max(LISTING_TTL_SECONDS, settled_for))
        created = f"{_stamp(start)}..{_stamp(min(end - timedelta(seconds=1), horizon))}"
        listing = partial(_read_listing, ctx, member, created, ttl, limit, sink, stop_over_cap=splits)
        return unsettled.read(ctx, member, created, sink, listing)

    for cut in read_slices(since, horizon, read, sink, LISTING_RESULT_CAP):
        notes.append(f"{member}: {cut}")


def list_runs(ctx: Context, member: str, since: datetime, limit: int,
              unsettled: Unsettled) -> tuple[list[Run], list[str]]:
    """The member's completed runs created from ``since`` to the :func:`_horizon`, newest first, and why the listing is
    incomplete (empty when it is whole). The window is listed in one go while GitHub returns it all, else slice by
    slice, from the ``oldest`` instant of the board run that fixed the horizon: a replay asks for the same pages."""
    sink: list[Run] = []
    notes: list[str] = []
    horizon = _horizon(ctx)
    oldest = horizon + timedelta(seconds=LISTING_LAG_SECONDS) - (ctx.now - since)
    whole = f"{_stamp(slice_start(slice_index(oldest)))}..{_stamp(horizon)}"
    try:
        with one_listing(ctx, member):
            total = unsettled.read(ctx, member, whole, sink, partial(
                _read_listing, ctx, member, whole, LISTING_TTL_SECONDS, limit, sink, stop_over_cap=True))
            if total >= LISTING_RESULT_CAP:
                sink.clear()
                _list_slices(ctx, member, oldest, horizon, limit, sink, notes, unsettled)
    except CallBudgetExhausted:
        notes.append(f"{member}: listing unread past the cap of {MAX_LIVE_CALLS} GitHub calls per board run")
    unique = {run.id: run for run in sink if run.created >= since and run.completed}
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


@contextlib.contextmanager
def _naming_met_errors(sample: Sample, unread: Unread) -> Iterator[None]:
    """A failure that ends the reading carries what the reading met before it (runs that answered 404, runs the budget
    refused, job-page errors): the first of each kind on the rows, all of them on stderr, even though the board never
    reaches the sample's own notes."""
    try:
        yield
    except MeasureError as exc:
        kinds = [errors for errors in (unread.missing, unread.refused, sample.recovered) if errors]
        if not kinds:
            raise
        met = "; ".join(errors[0] for errors in kinds)
        every = "; ".join(error for errors in kinds for error in errors)
        print(f"check-platform: job-page errors met before the failure: {every}", file=sys.stderr)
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
               order: list[tuple[str, Run, bool]], unread: Unread) -> set[tuple[str, Run]]:
    """Read the jobs of ``order`` (member, run, picked by the sample) and grade them. A run that answers 404 (deleted
    since it was listed) is skipped and truncates the sample. A run the call budget refuses is skipped too, and the
    reading goes on: a later run whose pages are cached needs no call. A run whose pages stay a server error at every
    page size is dropped by name (:func:`_account`). Any other failure, a malformed answer included, raises (every
    row UNKNOWN). ``unread`` is the caller's, so what was met before such a failure is not lost with it. Offline, a run
    the recorded board run could not read is named again (``Unread.replay``). Returns the runs whose jobs were read."""
    read: set[tuple[str, Run]] = set()
    for member, run, sampled in order:
        met = len(sample.recovered)
        try:
            jobs = _read_one(ctx, sample, member, run, limit)
        except UNREAD_ERRORS as exc:
            unread.add(member, run, sampled, exc, sample.recovered[met:])
            continue
        except OfflineMiss as exc:
            sample.recovered.extend(unread.replay(ctx.gh, member, run, sampled, exc))
            continue
        sample.read += 1
        read.add((member, run))
        if sampled:
            key = (member, slice_index(run.created))
            sample.read_by_stratum[key] = sample.read_by_stratum.get(key, 0) + 1
        _grade_run(sample, member, run, tier_of, jobs, sampled=sampled)
    _account(sample, unread)
    return read


def _account(sample: Sample, unread: Unread) -> None:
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
    slice read whole and a busy one read at 6 runs weigh what they hold: the p90 is the window's, not the sample's.
    The weight is an exact fraction: a sum of rounded thirds misses the 90 % rank by a hair and reads the next wait."""
    for key, tier, wait in sample.raw:
        weight = Fraction(len(strata[key]), sample.read_by_stratum[key])
        sample.waits.setdefault(tier, []).append((wait, weight))


def github_waits(ctx: Context, tier_of: TierOf, since: datetime) -> Sample:
    """The tiers' job waits in seconds (each with its stratum weight) and the bulk runs, over a stratified sample of
    the runs created since ``since`` of every member the ledger names, plus every bulk candidate; a failed listing call
    or a malformed timestamp raises a ``MeasureError`` naming it. What the sample could not read is in ``truncated``,
    a listing that kept moving included. Every read, a listing's second one too, shares :data:`MAX_LIVE_CALLS`."""
    sample, unread = Sample(), Unread.begin(ctx)  # before any listing record changes: they are replayed together
    limit = ctx.gh.calls + MAX_LIVE_CALLS
    strata: dict[tuple[str, int], list[Run]] = {}
    candidates: list[tuple[str, Run]] = []
    every: list[tuple[str, Run]] = []
    for member in sorted({repo for repo, _name in tier_of}):
        runs, notes = list_runs(ctx, member, since, limit, sample.unsettled)
        sample.truncated.extend(notes)
        sample.listed += len(runs)
        strata.update({(member, index): group for index, group in by_slice(runs).items()})
        candidates.extend((member, run) for run in runs if is_bulk_candidate(run))
        every.extend((member, run) for run in runs)
    sample.unsettled.note(sample.listed, sample.truncated)
    picks = recorded_picks(ctx.gh, strata, candidates, limit - ctx.gh.calls, sample.truncated)
    picked, known = set(picks), set(candidates)
    order = [(member, run, (member, run) in picked) for member, run in candidates]
    order += [(member, run, True) for member, run in picks if (member, run) not in known]
    with _naming_met_errors(sample, unread):
        read = _read_runs(ctx, sample, tier_of, limit, order, unread)
    unread.finish(ctx)
    sample.unread_bulk_eligible = sum(1 for item in every if item[1].event in UNREAD_BULK_EVENTS and item not in read)
    weigh(sample, strata)
    return sample
