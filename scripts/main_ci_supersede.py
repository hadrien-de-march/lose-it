#!/usr/bin/env python3
"""Decide which superseded Main CI runs to cancel — starvation-bounded.

This module decouples the two production incidents that pull Main CI's
concurrency policy in opposite directions:

  * 2026-07-02 (runner starvation / host load 104): a superseded IN_PROGRESS
    Main CI run holds its self-hosted shards for the whole ~37-min run and
    starves the newest main tip AND every open PR queued behind it. Cancelling
    a superseded run frees the pool for the commit that actually matters.
  * 2026-07-08 (stamp starvation): blanket-cancelling superseded IN_PROGRESS
    *full* runs pinned the last-tested stamp. The stamp advances ONLY after a
    COMPLETED green FULL run, so a merge train in which every run is cancelled
    by its successor never advances it, and every successor re-inherits the same
    full range forever.

The decoupling: cancel superseded IN_PROGRESS *push* Main CI runs to free the
pool, but BOUND the cancel-chain so a run is guaranteed to complete (and thereby
advance, or at least attempt, the stamp). At most ``max_cancels`` (K) Main CI
runs may be cancelled since the last Main CI run that reached a terminal,
non-cancelled conclusion; the next superseded in-progress run is then PROTECTED
so it runs to completion. ONLY in-progress preemptions (runs that occupied a
runner) count toward the bound: a queued run that GitHub concurrency
auto-cancels before it ever starts held no shard and could never have advanced
the stamp, so counting it would trip the bound with no real preemption —
protecting a superseded in-progress run that should be freed and blocking the
newest commit for that run's full duration (the ~3-min backstop-latency
regression fixed 2026-07-12, MEDIUM from #4645).

Production callers disambiguate equal/null-timestamp cancellations through the
per-run jobs API. A direct/raw CLI caller that omits that enrichment cannot
prove the run stayed queued, so it conservatively counts the cancellation as a
preemption; this can protect early, but a single decision pass can never emit
cancellation K+1.

Three runtime callers share this per-process, non-atomic K budget: the
ci-janitor-sweeps.sh sweep-3 path is driven by BOTH the scheduled ci-janitor
tick and the host-janitor launchd tick (the two local lock-holders), and the
push-triggered "Main CI Supersede Cancel" workflow runs the same decision
OUTSIDE that local lock. Each reads the shared GitHub run history with no atomic
reservation, so a cancel one caller just issued may not yet be visible to
another that is concurrently computing its own budget. The worst-case
cross-caller overrun is therefore K+2, not K: the two local lock-holders were
the earlier-accepted K+1, and the independent push-triggered workflow adds at
most one more. This is operator-accepted (2026-07-20, option A -- hstack#1432):
the overrun stays bounded (K+2, never unbounded), self-heals within one tick as
the extra cancels enter the chain and the whole chain recomputes from ground
truth, and only ever cancels genuinely-superseded runs. See ci-janitor-sweeps.sh
sweep 3 for the full rationale and the rejected serialize / shared-budget
alternatives.

Why "since the last COMPLETED run" and not "since the last SUCCESS": when main
is red, no run advances the stamp no matter what, and a completed FAILING run
still gives a verdict and resets the chain — so we keep freeing the pool for the
commit that might be the fix instead of protecting a doomed run forever.

Further guards:
  * VERDICT STARVATION (``main_ci_verdict_starvation``): a second, wider breaker
    that counts every consecutive verdictless run, including the ones this
    module never touched. K is shard accounting and cannot see a GitHub-native
    pending-slot eviction; past ``MAIN_CI_VERDICT_STARVATION_RUNS`` (default 5)
    this module cancels no run that can still give a verdict, and logs LOUD.
  * THE VERDICT CLOCK (``main_ci_verdict_clock``): the same drought in TIME. Once
    a line has asked for a verdict for ``MAIN_CI_VERDICT_OVERDUE_MIN`` (default
    45), its oldest begun run is kept; a run GitHub says was cancelled, and whose
    last job only waits for a machine, is ended so that it stops holding the line.
  * SCHEDULE-event runs (the nightly full-run <=24h backstop, the only routine
    stamp advancer) are NEVER cancelled here.
  * DISPATCH runs (OPERATOR RULING 2026-09-28, ``main_ci_dispatch_supersede``):
    a live ``workflow_dispatch`` run is cancelled only when its verified SHA is
    PROVEN a strict ancestor of the newest live verification run's SHA, whose
    green verdict discharges what the ancestor's waived merge owed. The newest
    run is never cancelled, and unknown ancestry keeps the run. These runs then
    take the same free-reap / K-bound / near-done path as push runs.
  * An in-progress run already older than ``protect_age_sec`` is protected:
    it is near done, so cancelling wastes more shard-time than it saves.

``decide`` is a PURE function (unit-tested exhaustively). The CLI reads the Main
CI run list as JSON on stdin and prints ``<run_id>\t<reason>`` lines for each
run to cancel, so the bash callers (ci-janitor-sweeps.sh sweep 3 and the
push-triggered canceller workflow) keep their proven race-tolerant
``gh api .../cancel`` I/O and fail-loud probe handling.
"""

from __future__ import annotations

import datetime as dt
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_dispatch_supersede import (
    Ancestry,
    verified_sha,  # noqa: F401 — re-exported for callers and tests
)

# The decision and the run-list parsing live in two sibling modules (#1489 size cap). Every name a caller or
# test reads through this module is re-exported here, alongside the breaker below.
from main_ci_supersede_decide import (
    _cancels_since_last_completion,  # noqa: F401 — re-exported for callers and tests
    _log,
    _parse_iso_epoch,  # noqa: F401 — re-exported for callers and tests
    decide,
)
from main_ci_supersede_model import CancelAction, MainCiRun
from main_ci_supersede_parse import (
    _decision_knobs,
    _parse_cli,
    _parse_runs,
    _payload_from_stdin,
    _print_ambiguous_ids,
    _print_ancestry_pairs,
    _require_main_sha,
    _resolve_main_branch,
    _write_actions,
    run_needs_jobs_probe,  # noqa: F401 — re-exported for callers and tests
)
from main_ci_verdict_clock import clock_from_payload

# Re-exported so callers and tests reach the breaker through this module.
from main_ci_verdict_starvation import (
    DEFAULT_VERDICT_STARVATION_RUNS,
    StarvationAttribution,
    attribute_starvation,
    verdict_starvation_chain,
)

__all__ = [
    "DEFAULT_VERDICT_STARVATION_RUNS",
    "Ancestry",
    "CancelAction",
    "MainCiRun",
    "StarvationAttribution",
    "attribute_starvation",
    "decide",
    "verdict_starvation_chain",
]


def main(argv: Sequence[str]) -> int:
    """CLI: read run-list JSON on stdin, print ``<run_id>\\t<reason>`` to stdout.

    Required: ``--main-sha <sha>`` (the current main tip). Optional: ``--now``
    (epoch seconds, defaults to wall clock — supplied by tests for determinism).
    K, PROTECT_AGE, the verdict-starvation threshold and the overdue bound come
    from the environment so both bash callers share one source of truth.
    """
    cli = _parse_cli(argv)
    payload = _payload_from_stdin()
    runs = _parse_runs(payload)
    main_branch = _resolve_main_branch(runs, cli.main_branch)
    if cli.ambiguous_ids_mode:
        return _print_ambiguous_ids(runs, main_branch)
    if cli.ancestry_pairs_mode:
        return _print_ancestry_pairs(runs, main_branch)
    _require_main_sha(cli.main_sha)
    now_epoch = cli.now_epoch if cli.now_epoch is not None else int(dt.datetime.now(dt.UTC).timestamp())
    max_cancels, protect_age_sec, verdict_starvation_runs, overdue_sec = _decision_knobs()
    actions = decide(
        runs,
        main_head_sha=cli.main_sha,
        main_branch=main_branch,
        now_epoch=now_epoch,
        max_cancels=max_cancels,
        protect_age_sec=protect_age_sec,
        verdict_starvation_runs=verdict_starvation_runs,
        clock=clock_from_payload(payload, overdue_sec),
    )
    _write_actions(actions, cli.include_status)
    _log(
        f"decided {len(actions)} cancel(s) from {len(runs)} run(s) "
        f"(K={max_cancels}, protect_age={protect_age_sec}s, "
        f"main {main_branch}@{cli.main_sha[:9]})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
