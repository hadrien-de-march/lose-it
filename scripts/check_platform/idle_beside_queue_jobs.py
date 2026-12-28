"""GitHub's job records for ``idle_beside_queue``, read by run through the board's counted ``gh`` door (hstack#6293).

A board run reads only the runs the scaler's listings name (``idle_beside_queue.jobs_to_read``), one listing of a
run's jobs per call, newest run first, under this reading's OWN allowance of :data:`IDLE_RUN_CORE_CALLS`: it never
spends the board's ceiling. What it reads is kept in a file of its own beside the board's cache, which the board
rewrites whole at each answer, for that cache's retention. No setting of the board changes what GitHub says of a run,
so the file outlives a changed or a new setting; only another login or question starts it anew (:func:`_scope`):

* a run whose wanted jobs have all finished is never read again;
* a run with a wanted job still running is read again after ``TTL_LIVE_SECONDS``;
* a run GitHub answered 404 for is not asked for again, and its jobs stay unread. The board asks as the account of
  each repository's owner (``owner_reader.owner_asker``), so another organization's private run is no 404.

A run that cannot be read (offline with nothing kept, the allowance spent, a GitHub error) is absent from the answer,
never a run whose jobs did not start: ``idle_beside_queue.measure`` leaves the listings that need it unresolved. A run
read only at a smaller page size, after a server error, is named on stderr and beside the figure. The
retrospective reads the same kept answers offline (:func:`kept_offline`), so it calls GitHub for none of them.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Final, NamedTuple

import deploy_evidence_config

from check_platform import config as board_config
from check_platform.api_budget import budget_of
from check_platform.context import (
    CACHE_RETENTION_SECONDS,
    TTL_LIVE_SECONDS,
    GhReader,
    parse_instant,
    state_dir,
)
from check_platform.idle_beside_queue import (
    CLASSES,
    MAX_GAP,
    JobRecord,
    Listing,
    Reading,
    Run,
    Span,
    jobs_to_read,
    measure,
)
from check_platform.pool_tier_jobs import SHRINK_STATUSES, server_status
from check_platform.rows import GitHubNotFound, MeasureError

SCOPE: Final = "idle beside a queue"
# UNVALIDATED: board budget choice. hstack's pool served 4,090 jobs of 2,482 runs in the 24 h to 2026-12-23 17:00
# Paris (142 runs in its last hour), so 200 admits a peak hour's new runs per board run; a cold cache fills over
# several board runs, each naming how many job records it still lacks.
IDLE_RUN_CORE_CALLS: Final = 200
#: 100 jobs a page, then 30 when GitHub answers a server error for a page too heavy to build (hstack#5711).
PAGE_SIZES: Final = (100, 30)
MAX_JOBS: Final = 1000
#: ``filter=all``: a job of an earlier attempt is one the scaler may have listed.
JOBS_JQ: Final = "[.jobs[]|[.id,.runner_name,.started_at,.completed_at]]"
#: Seven days of a busy pool's runs are some 20 MB: read once and written once per board run, never with each answer.
KEPT_NAME: Final = "idle-beside-queue.json"
KEPT_KEY: Final = "runs"
#: All runs are ONE entry of the file, so the cache's bound for one answer (1 MB, some 3,000 runs) would drop them
#: together after a day and a half. UNVALIDATED: judged, ten times the 5 MB of hstack's 2,000 runs a day over seven.
KEPT_MAX_BYTES: Final = 50_000_000
REASONS_SHOWN: Final = 2
#: The runner of a config the scaler stored on a box for a later job is ``<box>-n<8 hex>`` (``labels.next_runner``).
STORED_SUFFIX: Final = re.compile(r"-n[0-9a-f]{8}$")

#: Run key (``<repo>|<run id>``) -> [the epoch it was read at, the jobs as :data:`JOBS_JQ` prints them].
Kept = dict[str, list[object]]
#: One live GitHub read: the path of a page of jobs -> its answer through :data:`JOBS_JQ`.
Ask = Callable[[str], object]


class RunsRead(NamedTuple):
    """What :func:`read_runs` read, and what it must say about it, one line per reason."""

    records: dict[Run, dict[int, JobRecord]]
    #: Why the runs not read could not be.
    reasons: list[str]
    #: The runs read at a smaller page size after a server error: read whole, at the cost of more calls.
    shrunk: list[str]


def _key(run: Run) -> str:
    return f"{run.repo}|{run.id}"


def _page(ask: Ask, path: str) -> list[object]:
    answer = ask(path)
    if not isinstance(answer, list):
        raise MeasureError(f"gh api {path}", f"expected a JSON array of jobs, got {type(answer).__name__}")
    return answer


def _pages(ask: Ask, run: Run, size: int) -> list[object]:
    """Every job of ``run``, all its attempts; past :data:`MAX_JOBS` it raises, never a partial answer."""
    jobs: list[object] = []
    for page in range(1, -(-MAX_JOBS // size) + 1):
        batch = _page(ask, f"repos/{run.repo}/actions/runs/{run.id}/jobs?filter=all&per_page={size}&page={page}")
        jobs.extend(batch)
        if len(batch) < size:
            return jobs
    raise MeasureError(f"gh api {run.repo} run {run.id}", f"{MAX_JOBS} jobs or more")


def _ask(ask: Ask, run: Run, shrunk: dict[Run, str], epoch_now: Callable[[], float]) -> list[object]:
    """``[epoch, jobs]`` of the run, at a smaller page size when the first one is a server error of a heavy page:
    ``shrunk`` and stderr then name the run's error and the size it is read at. The epoch is the start of the attempt
    that answered, never of a failed one before it."""
    for size, smaller in zip(PAGE_SIZES, PAGE_SIZES[1:], strict=False):
        asked_at = epoch_now()
        try:
            return [asked_at, _pages(ask, run, size)]
        except MeasureError as exc:
            if server_status(exc) not in SHRINK_STATUSES:
                raise
            shrunk[run] = f"HTTP {server_status(exc)} at {size} jobs a page, read again at {smaller}"
            print(f"check-platform: {_key(run)}: {shrunk[run]} ({exc})", file=sys.stderr)
    asked_at = epoch_now()
    return [asked_at, _pages(ask, run, PAGE_SIZES[-1])]


def _instant(value: object, what: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MeasureError(what, f"{value!r} is not an instant or null"[:200])
    return parse_instant(value)


def records_of(answer: object, run: Run) -> dict[int, JobRecord]:
    """GitHub's answer as records by job id; any other shape raises naming the run."""
    what = f"gh api {run.repo} run {run.id} jobs"
    if not isinstance(answer, list):
        raise MeasureError(what, f"expected an array of jobs, got {type(answer).__name__}")
    found: dict[int, JobRecord] = {}
    for one in answer:
        if not isinstance(one, list) or len(one) != 4 or isinstance(one[0], bool) or not isinstance(one[0], int):
            raise MeasureError(what, f"expected [id, runner, started, completed], got {one!r}"[:200])
        runner = STORED_SUFFIX.sub("", one[1]) if isinstance(one[1], str) and one[1] else None
        started = _instant(one[2], what)
        # GitHub dates the start of a job no runner took (still queued, or cancelled in the queue) at its creation.
        found[one[0]] = JobRecord(runner, started if runner else None, _instant(one[3], what))
    return found


def _refused(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    raise MeasureError(f"gh {' '.join(argv)[:160]}", f"{KEPT_NAME} only keeps answers: it makes no GitHub call")


def _scope(login: str) -> str:
    """What a kept answer depends on: the question asked, and the login it was asked with (a 404 is that login's)."""
    return "jobs-" + hashlib.sha256(json.dumps([JOBS_JQ, login]).encode()).hexdigest()[:16]


def kept_store(board: board_config.BoardConfig, home: Path, now: datetime, *, login: str, offline: bool) -> GhReader:
    """The file of kept answers: the board's cache mechanics (scope, retention, atomic write), with no GitHub call."""
    store = GhReader(state_dir(board, home) / KEPT_NAME, now, offline=offline, runner=_refused,
                     answer_max_bytes=KEPT_MAX_BYTES)
    store.scope = _scope(login)
    return store


def kept_offline(board: board_config.BoardConfig, home: Path, now: datetime) -> GhReader:
    """What the board's runs kept with the same login, for a reader outside the board."""
    return kept_store(board, home, now, login=deploy_evidence_config.load().github_login, offline=True)


def _kept(store: GhReader) -> Kept:
    saved = store.peek(KEPT_KEY, CACHE_RETENTION_SECONDS)
    if saved is None:
        return {}
    if not isinstance(saved, dict) or not all(
            isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], int | float)
            for entry in saved.values()):
        raise MeasureError(f"read {KEPT_NAME}", "expected [epoch, jobs] by run; delete it from the board's state_dir")
    return dict(saved)


def _reusable(entry: Sequence[object], run: Run, jobs: set[int], epoch: float) -> bool:
    """A kept answer that needs no new read: GitHub's 404, wanted jobs that have all finished, or a fresh answer."""
    if entry[1] is None or epoch - float(str(entry[0])) <= TTL_LIVE_SECONDS:
        return True
    records = records_of(entry[1], run)
    return all(one in records and records[one].completed is not None for one in jobs)


def _save(store: GhReader, kept: Kept, epoch: float) -> None:
    fresh = {key: entry for key, entry in kept.items() if epoch - float(str(entry[0])) <= CACHE_RETENTION_SECONDS}
    store.remember(KEPT_KEY, -1.0, lambda: fresh)


def _read_new(gh: GhReader, ask: Ask, store: GhReader, runs: Sequence[Run], kept: Kept, epoch: float,
              shrunk: dict[Run, str], clock: Callable[[], float]) -> dict[Run, str]:
    """Ask GitHub for ``runs`` into ``kept``; why each run that failed was not read. What was read is saved even when
    the section's deadline or a signal stops the reading, so a slow host gets further at each board run. An answer
    is dated just before the attempt that gave it, by ``clock``: the runs before it may have taken minutes."""
    failed: dict[Run, str] = {}
    began = clock()

    def epoch_now() -> float:
        return epoch + clock() - began

    budget = budget_of(gh)
    try:
        with budget.allowance("core", IDLE_RUN_CORE_CALLS, SCOPE) if budget is not None else nullcontext():
            for run in runs:
                try:
                    kept[_key(run)] = _ask(ask, run, shrunk, epoch_now)
                except GitHubNotFound:  # kept too: a repository this login cannot read must not cost its calls again
                    kept[_key(run)] = [epoch_now(), None]
                except MeasureError as exc:
                    failed[run] = exc.detail[:120]
                    print(f"check-platform: {_key(run)}: job records not read: {exc}", file=sys.stderr)
    finally:
        if len(failed) < len(runs):
            _save(store, kept, epoch)
    return failed


def _by_reason(why: Mapping[Run, str]) -> list[str]:
    reasons: dict[str, list[Run]] = {}
    for run, reason in why.items():
        reasons.setdefault(reason, []).append(run)
    return [f"{len(runs)} run(s), first {_key(runs[0])}: {reason}" for reason, runs in reasons.items()]


def _still_true(entry: Sequence[object], run: Run, epoch: float) -> dict[int, JobRecord]:
    """What a kept answer still proves at ``epoch``: a start and an end stay true, that a job waits only while the
    answer is fresh. A job it saw running carries the instant it was read."""
    read_at = datetime.fromtimestamp(float(str(entry[0])), UTC)
    records = {job: replace(record, observed_at=read_at) if record.started and record.completed is None else record
               for job, record in records_of(entry[1], run).items()}
    if epoch - float(str(entry[0])) <= TTL_LIVE_SECONDS:
        return records
    return {job: record for job, record in records.items() if record.started or record.completed}


def read_runs(gh: GhReader, store: GhReader, wanted: Mapping[Run, set[int]], now: datetime, *,
              offline: bool, clock: Callable[[], float] = monotonic, ask: Ask | None = None) -> RunsRead:
    """Each wanted run's job records, read through ``ask`` (``None``: as ``gh``'s own login). ``offline`` takes what
    is kept, whatever its age. Of an older answer (offline, or a new read that failed) only what :func:`_still_true`
    says is used."""
    kept, epoch = _kept(store), now.timestamp()
    due = [run for run in sorted(wanted, key=lambda one: one.id, reverse=True)
           if _key(run) not in kept or not (offline or _reusable(kept[_key(run)], run, wanted[run], epoch))]
    shrunk: dict[Run, str] = {}
    read = ask or partial(gh.json_uncached, jq=JOBS_JQ)
    why = (dict.fromkeys(due, "not kept by an earlier board run") if offline
           else _read_new(gh, read, store, due, kept, epoch, shrunk, clock))
    records: dict[Run, dict[int, JobRecord]] = {}
    for run in wanted:
        entry = kept.get(_key(run))
        if entry is not None and entry[1] is not None:
            records[run] = _still_true(entry, run, epoch)
            if not wanted[run] <= records[run].keys():
                why.setdefault(run, "a kept answer is too old to prove that a job still waits, or lacks it")
        elif run not in why:
            why[run] = "GitHub answered 404 (a deleted run, or a repository this login cannot read)"
    return RunsRead(records, _by_reason(why), _by_reason(shrunk))


@dataclass(frozen=True)
class Beside:
    """One span's reading, with what each reader must say beside its figure."""

    reading: Reading
    #: Ticks of the span that counted idle boxes and named none: a scaler older than hstack#6293.
    unnamed: int = 0
    reasons: list[str] = field(default_factory=list)
    shrunk: list[str] = field(default_factory=list)

    def nothing(self) -> str:
        """Why this is NO measurement (the figure must not be shown as one); empty when it is."""
        found = self.reading
        if not found.covered_h and not found.listings:
            return ("no two ticks of the window name their idle runners (install a scaler snapshot that carries "
                    "hstack#6293; its ticks then record them)")
        if found.unresolved and len(found.unresolved) == found.listings:
            return self._unresolved()
        return ""

    def _unresolved(self) -> str:
        found = self.reading
        why = f": {'; '.join(self.reasons[:REASONS_SHOWN])}" if self.reasons else ""
        return (f"{len(found.unresolved)} of {found.listings} listing(s) UNRESOLVED and left out, first "
                f"{found.unresolved[0]}; {found.unread_jobs} of {found.wanted_jobs} job record(s) unread{why}")

    def gaps(self) -> list[str]:
        """What the figure leaves out, each of which makes it a LOWER bound; empty when nothing is."""
        found = self.reading
        said = [self._unresolved()] if found.unresolved else []
        missing_s = round((found.uncovered_h - found.pending_h) * 3600.0, 3)  # the next tick covers the pending part
        if missing_s > 0:
            length = f"{missing_s / 3600.0:.1f} h" if missing_s >= 3600.0 else f"{missing_s / 60.0:.1f} min"
            said.append(f"{length} with no two named ticks within {MAX_GAP.total_seconds():.0f} s")
        if self.unnamed:
            said.append(f"{self.unnamed} tick(s) named no idle runner")
        return said

    def describe(self) -> str:
        parts = ", ".join(f"{name} {self.reading.hours[name]:.2f}" for name in CLASSES)
        least = "at least " if self.gaps() else ""
        return (f"{least}{self.reading.total():.2f} runner-h idle beside a queue ({parts}) over "
                f"{self.reading.covered_h:.1f} h of ticks, {self.reading.listings} listing(s)")

    def notes(self) -> list[str]:
        """What the reading worked around: the figure is whole, but GitHub's errors are said. A run whose read failed
        is named here when its kept records resolved every listing, else beside the unresolved ones."""
        kept = [] if self.reading.unresolved else self.reasons[:REASONS_SHOWN]
        return [*(f"smaller pages for {one}" for one in self.shrunk[:REASONS_SHOWN]),
                *(f"kept records used for {one}" for one in kept)]


def beside(gh: GhReader, store: GhReader, listings: Sequence[Listing], span: Span, *, unnamed: int, now: datetime,
           offline: bool, ask: Ask | None = None) -> Beside:
    """``span``'s runner-hours idle beside a queue, from the scaler's listings and GitHub's job records."""
    found = read_runs(gh, store, jobs_to_read(listings, span), now, offline=offline, ask=ask)
    return Beside(measure(listings, found.records, span), unnamed, found.reasons, found.shrunk)
