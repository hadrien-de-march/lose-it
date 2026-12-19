"""PR-writer lease cleanup after orphan-GC: reap per-PR writers, then sweep loop-pid leases.

Split out of ``_orphan_gc.py`` (hstack#1489 size cap); both entry points are
re-exported from ``codex_own_pr._orphan_gc``. ``_orphan_gc.reap_and_sweep_terminated_orphans``
injects its own ``sweep_terminated_orphan_leases`` binding at call time so a
test patch on ``_orphan_gc`` still reaches the reap.
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Protocol

from codex_own_pr._orphan_gc_records import TerminationResult


class LeaseSweep(Protocol):
    """Shape of ``sweep_terminated_orphan_leases`` as the reap calls it."""

    def __call__(self, results: list[TerminationResult], *, skip_pr_numbers: set[int] | None = None) -> int: ...


class _StopChildRuntime(Protocol):
    """Shape of ``child.stop_child_runtime_for_pr`` as the reap calls it."""

    def __call__(self, state_dir: str, pr_number: int, *, force_release_lease: bool = False) -> None: ...


def _reap_writers_for(
    child_state_dir: str,
    *,
    list_prs: Callable[[str], list[int]],
    stop: _StopChildRuntime,
    reaped_prs: set[int],
) -> int:
    """Stop every live per-PR writer child under one orphan's state dir; return the failure count."""
    reap_failures = 0
    for pr in list_prs(child_state_dir):
        reaped_prs.add(pr)
        try:
            stop(child_state_dir, pr, force_release_lease=True)
        except (OSError, RuntimeError, ValueError) as exc:
            reap_failures += 1
            print(
                "orphan-gc child-reap [FAIL] "
                f"pr={pr} state_dir={child_state_dir}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    return reap_failures


def sweep_terminated_orphan_leases(
    results: list[TerminationResult],
    *,
    dry_run: bool = False,
    skip_pr_numbers: set[int] | None = None,
) -> int:
    """Release every PR-writer lease held by a SUCCESSFULLY terminated orphan
    PID (hstack#1122 follow-up 2).

    Reaping an orphaned ``_daemon-loop`` (its supervisor died) frees the
    process but NOT the PR-writer leases it held — the #1122 zombie held ~28,
    blocking every manual push until the 6h TTL. After termination, free them.
    Only leases of PIDs we CONFIRMED terminated (``result.terminated``) are
    swept — i.e. the PID was positively verified to be OUR codex-loop daemon at
    signal time and then died. The ``ok``-but-not-``terminated`` paths
    (``already gone or recycled``) are deliberately skipped: there the live PID
    was NOT confirmed to be our daemon, so it may have been recycled to a
    DIFFERENT live writer — freeing leases by that PID would stomp the new
    writer's lease and re-introduce the exact double-writer race the leases
    exist to prevent (hstack#1122 follow-up 2 review MEDIUM). A few orphan
    leases left to expire at TTL is the correct, conservative trade.
    ``release_leases_held_by_pid`` is same-host-only, so a coincidental
    foreign-host PID match is never touched. Returns the number of leases freed.

    ``skip_pr_numbers`` (hstack#1150): PRs whose per-PR WRITER child the caller
    already reaped (released if dead, RETAINED if still pushing) — this blanket
    pid-sweep must skip them, else it re-frees a retained live-writer lease and
    re-opens the double-writer race. Only leaked leases (PRs with no live child)
    are swept here.
    """
    if dry_run:
        return 0
    from codex_own_pr.pr_writer_lease import release_leases_held_by_pid

    swept = 0
    for result in results:
        if not result.terminated:
            continue
        try:
            swept += release_leases_held_by_pid(result.pid, skip_pr_numbers=skip_pr_numbers)
        except OSError as exc:
            print(
                "orphan-gc: failed to sweep PR-writer leases for terminated "
                f"orphan pid={result.pid}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    return swept


def reap_and_sweep_terminated_orphans_with(
    results: list[TerminationResult],
    *,
    dry_run: bool,
    sweep: LeaseSweep,
) -> tuple[int, int]:
    """Reap each CONFIRMED-terminated (or confirmed-self-died, hstack#1157)
    orphan's per-PR WRITER children, THEN sweep any leftover loop-pid leases
    — in that ORDER (hstack#1150).

    The PR-writer lease's owner pid is the long-lived ``_daemon-loop``, NOT the
    per-PR writer child (it runs in its own session via ``start_new_session``).
    Terminating an orphan loop therefore does NOT stop its writers, and a blanket
    ``release_leases_held_by_pid`` would free a lease out from under a writer that
    is still pushing → double-writer race. So for every terminated orphan:

      1. ``stop_child_runtime_for_pr(force_release_lease=True)`` per live per-PR
         child — releases the lease if the writer is dead, RETAINS it if the
         writer is still pushing (the #1150 guard inside that call), and records
         the PR so the blanket sweep skips it.
      2. ``sweep_terminated_orphan_leases(skip_pr_numbers=reaped)`` then frees only
         the LEAKED loop-pid leases (PRs with no live per-PR child), never a lease
         the reap deliberately retained.

    Shared by ``cmd_supervisor_start`` and the ``daemon clean-orphans`` CLI so
    BOTH orphan-GC entry points close the double-writer window identically — the
    raw sweep alone (either path) re-opened it (hstack#1150 review). Returns
    ``(leases_swept, reap_failures)``. A ``dry_run`` is a no-op (no children
    stopped, no leases released), matching the prior clean-orphans dry-run.
    """
    if dry_run:
        return 0, 0
    # Lazy imports: avoid an import cycle (child.py imports _orphan_gc) and keep
    # these core-daemon modules out of cmd_supervisor_start's orphan-GC
    # availability gate (which is scoped to _orphan_gc/state only).
    from codex_own_pr._child_runtime import list_child_runtime_prs
    from codex_own_pr.child import stop_child_runtime_for_pr

    reaped_prs: set[int] = set()
    reap_failures = 0
    for result in results:
        # Reap writers for orphans we terminated AND for loops that self-died
        # before we could (loop_confirmed_dead): in both cases the loop-owned
        # per-PR leases have a same-host dead owner and are stealable while
        # the separate-session writers may still push (hstack#1157 hole 3).
        # The per-PR reap probes each WRITER's own liveness (re-home/retain/
        # release), so it is safe even when the loop pid was recycled — unlike
        # the pid-keyed sweep below, which stays gated on ``terminated``.
        if not (result.terminated or result.loop_confirmed_dead):
            continue
        reap_failures += _reap_writers_for(
            str(result.state_dir),
            list_prs=list_child_runtime_prs,
            stop=stop_child_runtime_for_pr,
            reaped_prs=reaped_prs,
        )
    swept = sweep(results, skip_pr_numbers=reaped_prs)
    return swept, reap_failures
