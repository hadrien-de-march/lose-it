"""Section ``ci``: how long the universal pool's queued jobs wait for a box, per serve tier (hstack#4715 P4).

Since P1 (#5224) the pool serves queued jobs by tier (review > quality > control > tests), then member class, then
age, and its served ledger (``hcloud_ci_scaler_pool_served.py``) records each served job's ``tier``. This module
grades that order: one row per tier, ``ci_pool_tier_wait_<tier>``, the nearest-rank p90 over the last
``pool_queue_wait.WINDOW_DAYS`` of each job's wait, measured from GitHub's own job timings
(``started_at - created_at``, see ``pool_tier_github``): a job a listening box took in seconds counts with its
seconds, a cold-boot job with its full wait. The ledger only names the tier of each ``(repository, job name)``; read
alone it holds just the jobs the scaler minted a box for and overstated the wait (hstack#4715, 2026-12-10).

Targets (plan ``docs/plans/2026-11-24-universal-runner-pool.md`` section 3): ``quality`` at most
``check_platform.pool_tier_wait_quality_seconds`` (120 s), every other tier at most
``check_platform.pool_tier_wait_warn_seconds`` (600 s). A tier past its target WARNs; a tier with no sample in the
window is UNMEASURED, never PASS. A record written before P1 has no ``tier``: it is counted under
``ci_pool_tier_wait_untiered`` (NA, informational) and never guessed into a tier.

NA without ``check_platform.pool_served_ledger`` or when the pool served no job at all in the window; UNMEASURED when
the ledger is missing or its heartbeat is stale; UNKNOWN, on every tier row, when it cannot be read.

Bulk runs (``pool_tier_github.is_bulk``: 20 or more tiered jobs queued at once by ``workflow_dispatch`` or ``schedule``,
such as the after-batch full proof) leave the tier rows, whose bound is for jobs that arrive a few at a time, and are
graded on ``ci_pool_tier_wait_bulk`` against a bound that grows with the run: see :func:`bulk_bound`.

The GitHub read is a DESIGNED SAMPLE (``pool_tier_github``, ``pool_tier_sample``; hstack#5711): every row says
``sampled N of M runs over 7 d``, and only an accidental shortfall (a run whose jobs answer 404, the call budget
running out, a slice a listing cap cut) makes it truncated and keeps a tier from grading PASS. The bulk row is never
silently absent: a truncated sample that found no bulk run reads UNMEASURED, a failed read UNKNOWN. It never grades
PASS while a dispatched run's jobs are unread: the worst bulk run of the window could be that one.
A listing stops at an instant before the read, so runs that complete meanwhile do not move it. One that changes all the
same (a deleted run) is read once more in the same run (the raced pages are evicted first); a listing that changes
again stays UNKNOWN.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from check_platform import pool_tier_github
from check_platform.context import Context, as_list, expand, guarded, parse_instant
from check_platform.pool_queue_wait import LEDGER_VERSION, STALE_HEARTBEAT_SECONDS, WINDOW_DAYS, _duration, p90
from check_platform.pool_tier_bulk import BulkRun
from check_platform.pool_tier_github import Sample, TierOf, github_waits
from check_platform.pool_tier_sample import Weighted, weighted_p90
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW_PREFIX = "ci_pool_tier_wait_"
#: The scaler's serve tiers, in serve order; equal to ``hcloud_ci_scaler_labels.JOB_TIERS`` (a test pins it).
TIERS = ("review", "quality", "control", "tests")
UNTIERED = "untiered"
BULK_ROW = ROW_PREFIX + "bulk"
#: A sample a read error, the call budget or a listing cap cut short is never graded green: the unread runs could
#: change the verdict. A DESIGNED sample (``pool_tier_sample``) that read everything it planned is not truncated.
_CAPPED_ACTION = ("the sample was truncated (a read error, the GitHub call budget or a listing cap), so a PASS is not "
                  "proven: the next board run reads on from the cache; read the truncation named in the value if it "
                  "stays")
_COVERAGE_ACTION = ("the jobs of some dispatched runs were not read (outside the sample, or a failed read), so a "
                    "worse bulk run could be among them: read their job counts, or add their workflow to "
                    "pool_tier_sample.BULK_WORKFLOW_FILES")
#: Live boxes the shard kind may run at once (``.hstack.yaml`` ``linux_runners`` kind ``shard``, ``max_live``; a test
#: pins it): a bulk run's jobs are served that many at a time.
BULK_MAX_LIVE = 14
#: One box boot, added once to a bulk run's expected time (the pool boots throwaway boxes for a queue this size).
BULK_BOOT_SECONDS = 120
#: A bulk run passes while its last job started within this multiple of its expected time.
BULK_SLACK = 1.25
#: ``(tier or UNTIERED, member repository, run id, queued_at, served_at, job name)`` of one served job.
Tiered = tuple[str, str, int, datetime, datetime, str]


def _tier_of(job: dict[str, object]) -> str:
    """The record's tier; an ABSENT one (a record written before P1) is :data:`UNTIERED`, any other value outside
    :data:`TIERS` refused, an explicit ``null`` included: the scaler omits the key, it never writes null."""
    if "tier" not in job:
        return UNTIERED
    tier = job["tier"]
    if tier not in TIERS:
        raise ValueError(f"job tier {tier!r} is not one of {TIERS}")
    return str(tier)


def _ledger(path: Path) -> tuple[datetime, list[Tiered]]:
    """The heartbeat and every recorded job with its tier; an unreadable or misshapen file raises naming it."""
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(node, dict) or node.get("v") != LEDGER_VERSION:
            raise ValueError(f"expected a version-{LEDGER_VERSION} ledger object, got {str(node)[:200]}")
        jobs = [(_tier_of(job), str(job["repo"]).lower(), int(str(job["run_id"])),
                 parse_instant(str(job["queued_at"])), parse_instant(str(job["served_at"])), str(job["job"]))
                for job in as_list(node.get("jobs"), f"{path} jobs")]
        return parse_instant(str(node["heartbeat"])), jobs
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def tier_waits(jobs: list[Tiered], since: datetime) -> dict[str, list[float]]:
    """The LEDGER's waits in seconds: one per (run, tier), its first-served job's, served since ``since``. Only the
    untiered records still read it; the graded tiers read GitHub's timings (:func:`tier_of_jobs`)."""
    first: dict[tuple[str, str, int], tuple[datetime, datetime]] = {}
    for tier, repo, run_id, queued, served, _name in jobs:
        key = (tier, repo, run_id)
        if key not in first or (served, queued) < first[key]:
            first[key] = (served, queued)
    waits: dict[str, list[float]] = {}
    for (tier, _repo, _run_id), (served, queued) in first.items():
        if served >= since:
            # A serve stamped before its queue time is clock skew between GitHub and the scaler host: no wait.
            waits.setdefault(tier, []).append(max(0.0, (served - queued).total_seconds()))
    return waits


def tier_of_jobs(jobs: list[Tiered], since: datetime) -> TierOf:
    """``(repository, job name)`` -> tier from the tiered records served since ``since``; the latest serve wins."""
    latest: dict[tuple[str, str], tuple[datetime, str]] = {}
    for tier, repo, _run_id, _queued, served, name in jobs:
        key = (repo, name)
        if tier != UNTIERED and served >= since and (key not in latest or served >= latest[key][0]):
            latest[key] = (served, tier)
    return {key: tier for key, (_served, tier) in latest.items()}


def target_of(ctx: Context, tier: str) -> int:
    """The tier's p90 bound in seconds: ``quality`` has its own, every other tier the shared one."""
    return ctx.board.pool_tier_wait_quality_seconds if tier == "quality" else ctx.board.pool_tier_wait_warn_seconds


def _target(ctx: Context, tier: str) -> str:
    return (f"p90 wait (GitHub created -> started) of a {tier}-tier job at most "
            f"{_duration(target_of(ctx, tier))}, over {WINDOW_DAYS} d")


def _tier_row(ctx: Context, tier: str, waits: list[Weighted], evidence: tuple[str, ...], note: str = "",
              capped: bool = False) -> Row:
    row_id, target = ROW_PREFIX + tier, _target(ctx, tier)
    if not waits:
        return Row(row_id, SECTION, Status.UNMEASURED, f"no {tier}-tier job measured in the last "
                   f"{WINDOW_DAYS} d{note}", target, evidence,
                   action=f"no sample, so the {tier} tier's wait is not measured: read whether its kinds still ask "
                          "the pool for boxes")
    wait, bound = weighted_p90(waits), target_of(ctx, tier)
    value = f"p90 {_duration(wait)} (n={len(waits)} jobs){note}"
    if wait <= bound and capped:
        return Row(row_id, SECTION, Status.WARN, value, target, evidence, action=_CAPPED_ACTION)
    if wait <= bound:
        return Row(row_id, SECTION, Status.PASS, value, target, evidence)
    return Row(row_id, SECTION, Status.WARN, value, target, evidence,
               action=f"{tier}-tier runs wait past {_duration(bound)} at p90 to start: read which "
                      "jobs waited in the Actions job timings, then check the tier order and the pooled cap (plan "
                      "section 3, decision D4)")


def bulk_bound(run: BulkRun) -> tuple[float, float]:
    """``(expected, bound)`` seconds for a bulk run's last job to start: its jobs at their median run time, served
    :data:`BULK_MAX_LIVE` at a time, plus one boot; the bound is :data:`BULK_SLACK` times that."""
    expected = run.jobs * run.median_seconds / BULK_MAX_LIVE + BULK_BOOT_SECONDS
    return expected, BULK_SLACK * expected


def _bulk_target() -> str:
    return (f"a bulk run (20 or more tiered jobs, workflow_dispatch or schedule): its last job starts within "
            f"{BULK_SLACK} x (jobs x median job time / {BULK_MAX_LIVE} live boxes + {BULK_BOOT_SECONDS} s boot), "
            f"over {WINDOW_DAYS} d")


def bulk_row(runs: list[BulkRun], evidence: tuple[str, ...], note: str = "", capped: bool = False) -> Row:
    """One row for every bulk run of the window, graded on its worst: the run whose last start overshoots its bound
    the most (or, all passing, the one closest to it)."""
    ratio, worst = max(((run.span_seconds / bulk_bound(run)[1], run) for run in runs), key=lambda pair: pair[0])
    expected, bound = bulk_bound(worst)
    value = (f"{len(runs)} bulk run(s); worst {worst.member} run {worst.run_id}: {worst.jobs} jobs, last started "
             f"{_duration(worst.span_seconds)} after the first was queued, expected {_duration(expected)}, "
             f"bound {_duration(bound)}{note}")
    if ratio <= 1 and capped:
        return Row(BULK_ROW, SECTION, Status.WARN, value, _bulk_target(), evidence, action=_CAPPED_ACTION)
    if ratio <= 1:
        return Row(BULK_ROW, SECTION, Status.PASS, value, _bulk_target(), evidence)
    return Row(BULK_ROW, SECTION, Status.WARN, value, _bulk_target(), evidence,
               action=f"run {worst.run_id} of {worst.member} waited past its size-aware bound: the pool served its "
                      f"{worst.jobs} jobs slower than {BULK_MAX_LIVE} boxes at the median job time would; read its "
                      "job timings and the scaler's live-box count for that window")


def _untiered_row(waits: list[float], evidence: tuple[str, ...]) -> Row:
    return Row(ROW_PREFIX + UNTIERED, SECTION, Status.NA,
               f"{len(waits)} run(s) from records without a tier (written before #5224), p90 {_duration(p90(waits))}; "
               "not graded, never guessed into a tier", "informational: records written before the tier field",
               evidence)


def _rows(ctx: Context, path: Path) -> list[Row]:
    evidence = (str(path),)
    if not path.exists():
        return [Row(ROW_PREFIX + tier, SECTION, Status.UNMEASURED, f"no ledger at {path}", _target(ctx, tier),
                    evidence, action="the pool scaler writes it on its next tick; read ci_pool_queue_wait")
                for tier in TIERS]
    heartbeat, jobs = _ledger(path)
    age = (ctx.now - heartbeat).total_seconds()
    if age > STALE_HEARTBEAT_SECONDS:
        return [Row(ROW_PREFIX + tier, SECTION, Status.UNMEASURED, f"heartbeat {ctx.when(heartbeat)}, "
                    f"{_duration(age)} old", _target(ctx, tier), evidence,
                    action="the scaler stopped recording; read ci_pool_queue_wait") for tier in TIERS]
    since = ctx.now - timedelta(days=WINDOW_DAYS)
    # NA only when the pool served NO job in the window; a tier with no measured job is UNMEASURED (hstack#5241).
    if not any(job[4] >= since for job in jobs):
        return [Row(ROW_PREFIX + tier, SECTION, Status.NA, f"no pool-served job in the last {WINDOW_DAYS} d",
                    _target(ctx, tier), evidence) for tier in TIERS]
    untiered = tier_waits(jobs, since).get(UNTIERED)
    # The GitHub read fails alone: the ledger-only untiered row stays visible beside the four UNKNOWN tier rows.
    github_rows = guarded(ROW_PREFIX + "all", SECTION, "per-tier p90 pool wait",
                          lambda: _github_rows(ctx, jobs, since, evidence))
    rows = _expand_tier_error(ctx, github_rows)
    if [row.id for row in github_rows] == [ROW_PREFIX + "all"]:
        # The bulk row is "unavailable" with the same diagnostic, never silently absent (hstack#5711).
        rows.append(replace(github_rows[0], id=BULK_ROW, target=_bulk_target()))
    return rows + ([_untiered_row(untiered, evidence)] if untiered else [])


_LISTING_RACE = "completed listing changed during pagination"


def _read_sample(ctx: Context, tier_of: TierOf, since: datetime) -> tuple[Sample, str]:
    """One pagination race is read again, on the first attempt's call ceiling. A second race stays the failure, so a
    listing that keeps moving never grades PASS, and the reread is not a fresh budget."""
    limit = ctx.gh.calls + pool_tier_github.MAX_LIVE_CALLS
    try:
        return github_waits(ctx, tier_of, since, limit=limit), ""
    except MeasureError as exc:
        if not exc.detail.startswith(f"{_LISTING_RACE}:"):
            raise
        print(f"check-platform: {exc}; retrying the tier-wait listing once", file=sys.stderr)
    return github_waits(ctx, tier_of, since, limit=limit), "; listing reread once"


def _github_rows(ctx: Context, jobs: list[Tiered], since: datetime, evidence: tuple[str, ...]) -> list[Row]:
    sample, retry_note = _read_sample(ctx, tier_of_jobs(jobs, since), since)
    note = f"; sampled {sample.read} of {sample.listed} runs over {WINDOW_DAYS} d{retry_note}"
    capped = bool(sample.truncated)
    if sample.dropped:
        note += f"; dropped {len(sample.dropped)} unreadable run(s): {'; '.join(sample.dropped)}"
        print(f"check-platform: the tier-wait sample since {since.isoformat()} dropped: {'; '.join(sample.dropped)}",
              file=sys.stderr)
    if sample.recovered:
        note += f"; met {len(sample.recovered)} job-page error(s), first: {sample.recovered[0]}"
        print(f"check-platform: the tier-wait sample since {since.isoformat()} job-page errors met: "
              f"{'; '.join(sample.recovered)}", file=sys.stderr)
    if capped:
        note += f"; sample truncated ({'; '.join(sample.truncated)})"
        print(f"check-platform: the tier-wait sample since {since.isoformat()} is truncated: "
              f"{'; '.join(sample.truncated)}", file=sys.stderr)
    rows = [_tier_row(ctx, tier, sample.waits.get(tier, []), evidence, note, capped) for tier in TIERS]
    rows.extend(_bulk_rows(sample, evidence, note, since))
    return rows


def _bulk_rows(sample: Sample, evidence: tuple[str, ...], note: str, since: datetime) -> list[Row]:
    """The bulk row: present when a bulk run was measured, or when the sample cannot say none exists (truncated, or
    dispatched runs it did not read); the unread dispatches are counted on it, and a measured bulk run within its bound
    then WARNs instead of passing: the row grades the WORST run, which could be unread (hstack#5711, hstack#6877)."""
    capped, unread = bool(sample.truncated), sample.unread_bulk_eligible
    if unread:
        note += f"; {unread} dispatched run(s) outside bulk coverage (jobs not read)"
        print(f"check-platform: bulk coverage since {since.isoformat()}: {unread} dispatched run(s) unread",
              file=sys.stderr)
    if sample.bulk:
        row = bulk_row(sample.bulk, evidence, note, capped)
        unproven = unread and row.status is Status.PASS
        return [replace(row, status=Status.WARN, action=_COVERAGE_ACTION) if unproven else row]
    if capped or unread:  # an unread bulk run could be hiding: a missing row must mean a COMPLETE sample found none
        action = _CAPPED_ACTION if capped else _COVERAGE_ACTION
        return [Row(BULK_ROW, SECTION, Status.UNMEASURED, f"no bulk run measured{note}", _bulk_target(), evidence,
                    action=action)]
    return []


def _expand_tier_error(ctx: Context, rows: list[Row]) -> list[Row]:
    """A single failure row (``ci_pool_tier_wait_all``) carried on every documented tier row (hstack#5241): a consumer
    reading ci_pool_tier_wait_<tier> finds it UNKNOWN, never missing."""
    if [row.id for row in rows] == [ROW_PREFIX + "all"]:
        return [replace(rows[0], id=ROW_PREFIX + tier, target=_target(ctx, tier)) for tier in TIERS]
    return rows


def collect(ctx: Context) -> list[Row]:
    ledger = ctx.board.pool_served_ledger
    if ledger is None:
        return [Row(ROW_PREFIX + tier, SECTION, Status.NA, "no pool ledger declared: "
                    "check_platform.pool_served_ledger is unset", "no target") for tier in TIERS]
    return _expand_tier_error(ctx, guarded(ROW_PREFIX + "all", SECTION, "per-tier p90 pool wait",
                                           lambda: _rows(ctx, expand(ledger, ctx.home))))
