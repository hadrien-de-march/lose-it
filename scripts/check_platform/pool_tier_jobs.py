"""One run's jobs for ``ci_pool_tier_wait_<tier>``, read page by page through a heavy answer (hstack#5711).

GitHub answers HTTP 502 for some runs' job pages at ``per_page=100`` every time (2026-12-11: a 3-attempt, 80-job
Deploy Candidate dispatch; the same call at ``per_page=30`` answers). So a page that fails with 502, 503 or 504 is read
again from the first page at a SMALLER page size (:data:`JOB_PAGE_SIZES`: 100, then 30, then 10); any other 5xx is
retried on the same page, up to :data:`TRANSIENT_RETRIES` times with a short backoff. Every attempt is a live call,
counted and budget-checked by the caller's ``fetch``. A run still unreadable after that raises :class:`RunUnreadable`,
which the sample drops by name: it never turns the other runs' rows UNKNOWN.

A page of another size is another request path, so it is another cache entry; the caller records the size that worked
for a run and tries it first next time (``sizes``), online and offline, so a heavy run costs its failed 100-page call
once. Every failure the reading recovered from is handed to ``report``: the board names it, it never hides it.

One board run reads a run's job pages through ONE :class:`RunMemo` (:func:`run_memo`, keyed by the run's reader;
hstack#6443): a run dropped as unreadable is dropped again at once, with no call, when a later read in the same board
run (a listing reread, another section) asks for it, and the same-page retries of every run draw on one allowance of
:data:`RETRIES_PER_RUN`, so a persistent 5xx can never multiply its cost by the runs or the sections that meet it.

THE SAMPLE HAS A TIME LIMIT BESIDE ITS CALL LIMIT (:func:`open_budget`, :func:`may_read`): :data:`TIME_SHARE` of the
section's deadline. On 2026-12-27 its 400 calls took 11 minutes on a loaded host, the section passed its 15 minutes and
all 57 rows of ``ci`` were lost. Past either limit the sample is truncated and says which limit ended it; the pages it
read are cached, so the next board run reads on from there. What the sample PLANS to ask for stays under both limits
(:func:`reads_left`), and a run whose page is kept is not asked for (:func:`is_kept`).

A run a board run could not read (:class:`Unread`: refused by the call budget, a 404, dropped) leaves no page in the
cache. What happened to it is kept instead, so an offline replay names it again and grades the runs that were read.
"""

from __future__ import annotations

import contextlib
import math
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary

from check_platform.context import Context, GhReader, as_list
from check_platform.gh_immutable_cache import shared
from check_platform.pool_tier_sample import Run
from check_platform.rows import GitHubNotFound, MeasureError, OfflineMiss

JOBS_JQ = "[.jobs[]|{name,created_at,started_at,completed_at,conclusion}]"
#: Page sizes tried in order; the first one the run's job pages answer at wins.
JOB_PAGE_SIZES = (100, 30, 10)
MAX_JOBS = 1000
#: A status GitHub answers when a page is too heavy to build: read it again at a smaller page size.
SHRINK_STATUSES = frozenset({502, 503, 504})
TRANSIENT_RETRIES = 2
#: Same-page retries one board run may spend over every run it reads (hstack#6443).
RETRIES_PER_RUN = 6
RETRY_BACKOFF_SECONDS = 1.0
_SERVER_ERROR = re.compile(r"HTTP (5\d\d)")
#: The part of a section's deadline the sample may read for. The rest is for the section's other rows: the slowest of
#: them asked 200 calls in 125 s on the loaded host above.
TIME_SHARE = 0.5
monotonic = time.monotonic

#: ``(page path) -> the page's jobs`` as the caller reads it (cached, counted, budget-checked).
Fetch = Callable[[str], object]
#: Where a recovered failure is named (a retry or a smaller page size).
Report = Callable[[str], None]
Jobs = list[dict[str, object]]


class CallBudgetExhausted(Exception):
    """The sample's calls or its time are spent: the read it was about to make did not happen."""


class RunUnreadable(Exception):
    """A run whose job pages stay a server error at every page size: dropped from the sample, named."""

    def __init__(self, run: Run, reason: str) -> None:
        super().__init__(f"run {run.id} attempt {run.attempt}: {reason}")
        self.run = run
        self.reason = reason


def _cut_key(member: str) -> str:
    return f"tier-wait:listing-cut:{member}"


@contextlib.contextmanager
def one_listing(ctx: Context, member: str) -> Iterator[None]:
    """``member``'s runs listing, from its first step to its last. A live board run lists it again: where the last one
    was cut no longer counts. An offline replay that ends it and still holds a cut never met the step the cut names: the
    record is damaged, whatever its type or text, and is refused by name. Read as "no cut", it would let a listing
    nobody verified pass for a complete one."""
    if not ctx.offline:
        ctx.gh.discard([_cut_key(member)])
    yield
    cut = ctx.gh.peek(_cut_key(member), 0.0) if ctx.offline else None
    if cut is not None:
        raise MeasureError(f"read the cached {_cut_key(member)}",
                           f"expected a step of this listing, got {str(cut)[:200]!r}")


@contextlib.contextmanager
def listing_step(ctx: Context, member: str, step: str) -> Iterator[None]:
    """One read of ``member``'s runs listing. The step the budget refuses is recorded with the reason, and an offline
    replay is refused at that same step for that same reason, whatever older answer the cache still holds for it. A
    record that names no step of the listing is refused where the listing ends (:func:`one_listing`)."""
    if ctx.offline:
        match ctx.gh.peek(_cut_key(member), 0.0):
            case [at, str(why)] if at == step and why:
                raise CallBudgetExhausted(why)
            case str(at) if at == step:  # a record from before the reason was kept
                raise CallBudgetExhausted(f"the recorded board run's call budget refused {step}")
    try:
        yield
    except CallBudgetExhausted as exc:
        if not ctx.offline:
            record = [step, str(exc)]
            ctx.gh.remember(_cut_key(member), -1.0, lambda: record)
        raise


#: What ends the reading of ONE run and not of the others, and the kind it is kept under.
_KINDS: dict[type[Exception], str] = {CallBudgetExhausted: "refused", GitHubNotFound: "missing",
                                      RunUnreadable: "dropped"}
UNREAD_ERRORS = tuple(_KINDS)
UNREAD_KEY = "tier-wait:unread"


@dataclass
class Unread:
    """What the reading could not do: runs the budget refused, runs that answered 404, runs dropped after a server
    error at every page size (member, run, picked by the sample, why)."""

    refused: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    dropped: list[tuple[str, Run, bool, str]] = field(default_factory=list)
    #: ``member:run:attempt`` -> ``[kind, why, the job-page errors it met]``: what :meth:`replay` reads offline.
    kept: dict[str, list[object]] = field(default_factory=dict)

    @classmethod
    def begin(cls, ctx: Context) -> Unread:
        """A new reading. A live one drops the last board run's record first, so a reading that is interrupted before
        :meth:`finish` leaves none: a replay never explains its gaps with an earlier run's reasons, nor grades what
        the interrupted reading left as a whole sample."""
        if not ctx.offline:
            ctx.gh.discard([UNREAD_KEY])
        return cls()

    def add(self, member: str, run: Run, sampled: bool, error: Exception, met: list[str]) -> None:
        """Run ``run`` was not read: ``error`` is one of :data:`UNREAD_ERRORS`."""
        self._name(member, run, sampled, _KINDS[type(error)], str(error), met)

    def _name(self, member: str, run: Run, sampled: bool, kind: str, why: str, met: list[str]) -> None:
        if kind == "dropped":
            self.dropped.append((member, run, sampled, why))
        else:
            (self.refused if kind == "refused" else self.missing).append(why)
        self.kept[f"{member}:{run.id}:{run.attempt}"] = [kind, why, met]

    def finish(self, ctx: Context) -> None:
        """The reading reached its end. A live one records its unread runs, an empty record when it read them all. A
        replay needs that record even when every job page it asked for was cached: without it the last live reading
        was interrupted, and the pages may be those of an earlier one."""
        if not ctx.offline:
            ctx.gh.remember(UNREAD_KEY, -1.0, lambda: self.kept)
            return
        saved = ctx.gh.peek(UNREAD_KEY, 0.0)
        if saved is None:
            raise MeasureError(f"read the cached {UNREAD_KEY}", "absent: the last board run was interrupted before the "
                               "end of its reading (or ran before this record existed); rerun without --offline")
        if not isinstance(saved, dict):
            raise MeasureError(f"read the cached {UNREAD_KEY}", f"expected an object of unread runs, got "
                               f"{str(saved)[:200]!r}; rerun without --offline")

    def replay(self, gh: GhReader, member: str, run: Run, sampled: bool, miss: OfflineMiss) -> list[str]:
        """``run`` named again as the recorded board run named it, and the job-page errors it met then. A page missing
        for any other reason is ``miss``, raised: a run that was read, or never asked for, is no unread run."""
        saved, key = gh.peek(UNREAD_KEY, 0.0), f"{member}:{run.id}:{run.attempt}"
        if saved is None or (isinstance(saved, dict) and key not in saved):
            raise miss
        entry = saved[key] if isinstance(saved, dict) else None
        if not (isinstance(entry, list) and len(entry) == 3 and entry[0] in _KINDS.values()
                and isinstance(entry[1], str) and isinstance(entry[2], list)
                and all(isinstance(error, str) for error in entry[2])):
            raise MeasureError(f"read the cached {UNREAD_KEY}",
                               f"expected [kind, why, errors] under {key}, got {str(entry or saved)[:200]}")
        self._name(member, run, sampled, entry[0], entry[1], entry[2])
        return entry[2]


@dataclass
class RunMemo:
    """What one board run learnt about job pages: the runs it dropped (``(member, id, attempt)`` -> why), the
    same-page retries it may still spend, the reader's calls when its sample began and the instant that sample stops
    reading (:data:`monotonic`)."""

    unreadable: dict[tuple[str, int, int], str] = field(default_factory=dict)
    retries_left: int = RETRIES_PER_RUN
    opened_at: int = 0
    stop_at: float = math.inf


_MEMOS: WeakKeyDictionary[object, RunMemo] = WeakKeyDictionary()


def run_memo(reader: object) -> RunMemo:
    """The memo of the board run ``reader`` (its ``GhReader``) serves: one per run, gone with the reader."""
    return _MEMOS.setdefault(reader, RunMemo())


def sample_seconds(ctx: Context) -> float:
    return ctx.board.section_deadline_seconds * TIME_SHARE


def budget_text(ctx: Context, calls: int) -> str:
    return f"cap of {calls} GitHub calls or {sample_seconds(ctx):g} s per board run"


def open_budget(ctx: Context, calls: int) -> int:
    """The sample begins: its time runs from now, and it may read until the reader's count is the one returned."""
    memo = run_memo(ctx.gh)
    memo.opened_at, memo.stop_at = ctx.gh.calls, monotonic() + sample_seconds(ctx)
    return ctx.gh.calls + calls


def reads_left(ctx: Context, limit: int) -> int:
    """How many runs the sample may plan to ask GitHub for once its listings are read: what is left of its calls and,
    at the pace of the calls it made so far, of its time. One part in five stays free, for the runs of several pages
    and for retries: a plan cut on its way is a truncated sample."""
    memo, left = run_memo(ctx.gh), limit - ctx.gh.calls
    made, seconds = ctx.gh.calls - memo.opened_at, memo.stop_at - monotonic()
    if made and (spent := sample_seconds(ctx) - seconds) > 0:
        left = min(left, int(seconds * made / spent))
    return left * 4 // 5


def may_read(ctx: Context, limit: int, path: str) -> None:
    """Refuse a live read of the sample once its calls or its time are spent. A cached page never asks."""
    if ctx.gh.calls >= limit:
        raise CallBudgetExhausted(f"live GitHub call cap reached before gh api {path}")
    if monotonic() >= run_memo(ctx.gh).stop_at:
        raise CallBudgetExhausted(f"the sample's {sample_seconds(ctx):g} s were over before gh api {path}")


def jobs_path(member: str, run: Run, page: int, size: int = JOB_PAGE_SIZES[0]) -> str:
    return f"repos/{member}/actions/runs/{run.id}/attempts/{run.attempt}/jobs?per_page={size}&page={page}"


def jobs_scope(member: str) -> str:
    """What a kept job page depends on beside its path (``gh_immutable_cache.immutable_pages``)."""
    return f"{member}|{JOBS_JQ}"


def is_kept(item: tuple[str, Run]) -> bool:
    """Whether the host's shared store holds the first job page of ``(member, run)``, at any page size."""
    member, run = item
    return any(shared().path_of(f"{jobs_scope(member)}|{jobs_path(member, run, 1, size)}").exists()
               for size in JOB_PAGE_SIZES)


def server_status(exc: MeasureError) -> int | None:
    """The 5xx status a failed call carries, or ``None`` (a 404, an authorization or a network error)."""
    found = _SERVER_ERROR.search(exc.detail)
    return int(found.group(1)) if found else None


def _page(fetch: Fetch, path: str, report: Report, memo: RunMemo) -> Jobs:
    """One page; a 5xx that is not a heavy-page status is retried on the same path while the call's and the board run's
    retries last, a heavy one raises at once."""
    for attempt in range(TRANSIENT_RETRIES + 1):
        try:
            return as_list(fetch(path), f"gh api {path}")
        except MeasureError as exc:
            status = server_status(exc)
            if status is None or status in SHRINK_STATUSES or attempt == TRANSIENT_RETRIES or memo.retries_left < 1:
                raise
            memo.retries_left -= 1
            delay = RETRY_BACKOFF_SECONDS * (attempt + 1)
            report(f"{exc}; retried in {delay:g}s ({memo.retries_left} same-page retries left this board run)")
            time.sleep(delay)
    raise AssertionError("unreachable: the last attempt returns or raises")


def _read_at(fetch: Fetch, member: str, run: Run, size: int, report: Report, memo: RunMemo) -> Jobs:
    """Every job of the latest attempt at one page size. More than :data:`MAX_JOBS` jobs raises, never a partial
    grade; an attempt of exactly the cap's jobs is read whole (the page after it is empty)."""
    jobs: Jobs = []
    for page in range(1, -(-MAX_JOBS // size) + 2):
        path = jobs_path(member, run, page, size)
        batch = _page(fetch, path, report, memo)
        if len(jobs) + len(batch) > MAX_JOBS:
            raise MeasureError(f"gh api {path}", f"more than {MAX_JOBS} jobs")
        jobs.extend(batch)
        if len(batch) < size:
            break
    return jobs


def read_jobs(fetch: Fetch, member: str, run: Run, report: Report, sizes: tuple[int, ...] = JOB_PAGE_SIZES,
              memo: RunMemo | None = None) -> tuple[int, Jobs]:
    """The page size that answered and the run's jobs, trying ``sizes`` in order; :class:`RunUnreadable` when every
    size fails with a 5xx, or at once, with no call, when ``memo`` already dropped the run this board run. A failure
    that is no 5xx (a 404, a malformed answer, the call budget) is raised as it is."""
    memo = RunMemo() if memo is None else memo
    key = (member, run.id, run.attempt)
    if key in memo.unreadable:
        raise RunUnreadable(run, f"{memo.unreadable[key]} (dropped earlier in this board run, not read again)")
    last = ""
    for index, size in enumerate(sizes):
        try:
            return size, _read_at(fetch, member, run, size, report, memo)
        except MeasureError as exc:
            status = server_status(exc)
            if status is None:
                raise
            last = f"HTTP {status} at per_page={size}"
            report(f"{exc}; " + (f"read again at per_page={sizes[index + 1]}" if index + 1 < len(sizes)
                                 else "no smaller page size left"))
    tried = "/".join(str(size) for size in sizes)
    memo.unreadable[key] = f"every page size ({tried}) answered a server error, the last {last}"
    raise RunUnreadable(run, memo.unreadable[key])
