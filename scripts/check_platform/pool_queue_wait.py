"""Section ``ci``: how long the universal pool's member runs queue before the pool serves them (hstack#3839 phase 5).

The pool's scaler records every job it served in a local ledger (``hcloud_ci_scaler_pool_served.py``): when GitHub
queued the job and when the pool minted its runner, plus a heartbeat on every tick. This row reads it per RUN: the
wait of each run's first-served job (``served_at - queued_at``), then the p90 of those waits per member repository
over the last ``WINDOW_DAYS``, against ``check_platform.pool_queue_wait_warn_seconds``. A p90 past it WARNs: the
permanent boxes and the pooled cap no longer admit that member's runs fast enough, the signal #3839 asked for.

Each run counts once, by its FIRST box (operator ruling 2026-11-09). Graded per job, one full-suite run fanning out
28 shards added 28 samples, most of them shards waiting behind their own siblings while the cost cap holds the box
count, which is the cap working as designed; the suite's finish is graded by the main and shard rows. A run whose
first job waits for a box is a member the pool is not serving, so that is what WARNs.

Unset ``check_platform.pool_served_ledger`` reads NA, as does a week in which the pool served nothing. A missing
ledger or a stale heartbeat is UNMEASURED: the scaler is not recording, so a quiet week cannot be told from a stopped
scaler.

A consumer declares ``check_platform.pool_member_ledger`` instead (hstack#6302): the same file, but this row grades
only the board's own repository, and the fleet rows (tier waits over the pool host's runs, spend by member) stay NA,
so the consumer's board makes none of their GitHub calls and needs none of the pool's prices.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.config import BoardConfig
from check_platform.context import Context, as_list, expand, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_queue_wait"
#: The ledger's schema version; equal to the scaler's ``SERVED_LEDGER_VERSION`` (a test pins it).
LEDGER_VERSION = 1
WINDOW_DAYS = 7
#: The scaler ticks every minute, so a heartbeat this old means it stopped recording.
STALE_HEARTBEAT_SECONDS = 1800
#: ``(member repository, run id, queued_at, served_at)`` of one served job.
Served = tuple[str, int, datetime, datetime]


def _ledger(path: Path) -> tuple[datetime, list[Served]]:
    """The heartbeat and every recorded job; an unreadable or misshapen file raises naming it."""
    where = f"read {path}"
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(node, dict) or node.get("v") != LEDGER_VERSION:
            raise ValueError(f"expected a version-{LEDGER_VERSION} ledger object, got {str(node)[:200]}")
        jobs = [(str(job["repo"]).lower(), int(job["run_id"]), parse_instant(str(job["queued_at"])),
                 parse_instant(str(job["served_at"]))) for job in as_list(node.get("jobs"), f"{path} jobs")]
        return parse_instant(str(node["heartbeat"])), jobs
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(where, f"{type(exc).__name__}: {exc}") from exc


def p90(values: list[float]) -> float:
    """The nearest-rank 90th percentile: the smallest value at or above 90 % of them."""
    ordered = sorted(values)
    return ordered[math.ceil(0.9 * len(ordered)) - 1]


def _duration(seconds: float) -> str:
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m{whole % 60:02d}s"
    return f"{whole // 3600}h{whole // 60 % 60:02d}m"


def _waits(jobs: list[Served], since: datetime) -> dict[str, list[float]]:
    """Each member's waits, in seconds, one per run whose first job the pool served since ``since``.

    A run's wait is its first-served job's, so a ``needs`` chain whose later jobs are served at once still reads the
    wait of the job that waited for the run's first box; on a tie the earlier-queued job is the first.
    """
    first: dict[tuple[str, int], tuple[datetime, datetime]] = {}
    for repo, run_id, queued, served in jobs:
        if (repo, run_id) not in first or (served, queued) < first[repo, run_id]:
            first[repo, run_id] = (served, queued)
    waits: dict[str, list[float]] = {}
    for (repo, _run_id), (served, queued) in first.items():
        if served >= since:
            # A serve stamped before its queue time is clock skew between GitHub and the scaler host: no wait.
            waits.setdefault(repo, []).append(max(0.0, (served - queued).total_seconds()))
    return waits


def pool_ledger(ctx: Context) -> tuple[str | None, str | None]:
    """The ledger the member-scoped rows read, and the repository they are limited to (``None``: every member).

    ``pool_served_ledger`` is the pool host's (every member); ``pool_member_ledger`` a consumer's (its own repository
    only). The policy refuses both set, so neither silently wins."""
    return ledger_of(ctx.board, ctx.repo)


def ledger_of(board: BoardConfig, repo: str) -> tuple[str | None, str | None]:
    """:func:`pool_ledger` for a caller with no board run (the hourly room notice)."""
    if board.pool_served_ledger is not None:
        return board.pool_served_ledger, None
    return board.pool_member_ledger, None if board.pool_member_ledger is None else repo.lower()


def _row(ctx: Context, path: Path, warn: int, target: str, member: str | None = None) -> Row:
    evidence = (str(path),)
    if not path.exists():
        return Row(ROW, SECTION, Status.UNMEASURED, f"no ledger at {path}", target, evidence,
                   action="the pool's scaler writes it from hstack#3839 phase 5a on: install a scaler snapshot that "
                          "carries it (its next tick writes the file), or unset check_platform.pool_served_ledger on "
                          "a host that runs no pool scaler")
    heartbeat, jobs = _ledger(path)
    age = (ctx.now - heartbeat).total_seconds()
    if age > STALE_HEARTBEAT_SECONDS:
        return Row(ROW, SECTION, Status.UNMEASURED, f"heartbeat {ctx.when(heartbeat)}, {_duration(age)} old", target,
                   evidence, action="the pool's scaler stopped recording: read its launchd log for FATAL and bring "
                                    "it back; its next tick moves the heartbeat")
    waits = _waits([job for job in jobs if member in (None, job[0])], ctx.now - timedelta(days=WINDOW_DAYS))
    if not waits:
        return Row(ROW, SECTION, Status.NA, f"no pool-served job{'' if member is None else ' of ' + member} in the "
                                            f"last {WINDOW_DAYS} d (heartbeat "
                                            f"{ctx.when(heartbeat)})", target, evidence)
    p90s = {repo: p90(values) for repo, values in sorted(waits.items())}
    value = "; ".join(f"{repo} p90 {_duration(wait)} (n={len(waits[repo])} runs)" for repo, wait in p90s.items())
    slow = [repo for repo, wait in p90s.items() if wait > warn]
    if not slow:
        return Row(ROW, SECTION, Status.PASS, value, target, evidence)
    return Row(ROW, SECTION, Status.WARN, value, target, evidence,
               action=f"{', '.join(slow)} runs wait past {_duration(warn)} at p90 before the pool serves their first "
                      f"job, so its boxes and cap no longer keep up: read which runs waited in {path}, then add "
                      "capacity (the pooled cap, #3839 phase 4) or move work off the pool")


def collect(ctx: Context) -> list[Row]:
    ledger, member = pool_ledger(ctx)
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool ledger declared: check_platform.pool_served_ledger is unset, "
                                             "as is pool_member_ledger", "no target")]
    warn = ctx.board.pool_queue_wait_warn_seconds
    whose = "each pool member's" if member is None else f"{member}'s"
    target = (f"{whose} p90 wait from a run's queueing to its first pool box at most {_duration(warn)}, "
              f"over {WINDOW_DAYS} d")
    return guarded(ROW, SECTION, target, lambda: _row(ctx, expand(ledger, ctx.home), warn, target, member))
