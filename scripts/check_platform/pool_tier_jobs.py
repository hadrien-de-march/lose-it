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
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary

from check_platform.context import as_list
from check_platform.pool_tier_sample import Run
from check_platform.rows import MeasureError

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

#: ``(page path) -> the page's jobs`` as the caller reads it (cached, counted, budget-checked).
Fetch = Callable[[str], object]
#: Where a recovered failure is named (a retry or a smaller page size).
Report = Callable[[str], None]
Jobs = list[dict[str, object]]


class RunUnreadable(Exception):
    """A run whose job pages stay a server error at every page size: dropped from the sample, named."""

    def __init__(self, run: Run, reason: str) -> None:
        super().__init__(f"run {run.id} attempt {run.attempt}: {reason}")
        self.run = run
        self.reason = reason


@dataclass
class RunMemo:
    """What one board run learnt about job pages: the runs it dropped (``(member, id, attempt)`` -> why) and the
    same-page retries it may still spend."""

    unreadable: dict[tuple[str, int, int], str] = field(default_factory=dict)
    retries_left: int = RETRIES_PER_RUN


_MEMOS: WeakKeyDictionary[object, RunMemo] = WeakKeyDictionary()


def run_memo(reader: object) -> RunMemo:
    """The memo of the board run ``reader`` (its ``GhReader``) serves: one per run, gone with the reader."""
    return _MEMOS.setdefault(reader, RunMemo())


def jobs_path(member: str, run: Run, page: int, size: int = JOB_PAGE_SIZES[0]) -> str:
    return f"repos/{member}/actions/runs/{run.id}/attempts/{run.attempt}/jobs?per_page={size}&page={page}"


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
