"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr._sup_pids import (
    _ChildSpawnSettings,
    _plan_supervisor_children,
    _report_unowned_prs,
    _SupervisorPlan,
)
from codex_own_pr._sup_start_guard import (
    _persist_supervisor_state_or_roll_back,
    _refuse_start_beside_running_supervisor,
    _refuse_start_beside_unscoped_daemon,
    _roll_back_started_children,
    _StartupSpawn,
)
from codex_own_pr._sup_start_spawn import (
    _exit_unless_every_child_started,
    _initial_supervisor_state,
    _spawn_owner_children,
)
from codex_own_pr.state import (
    resolve_coordinator_agent,
    write_excluded_watch_refs,
    write_watch_refs,
)

if TYPE_CHECKING:
    from pathlib import Path

    from codex_own_pr._orphan_gc_records import OrphanChild


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def cmd_supervisor_start(args: argparse.Namespace) -> None:
    """Start the multi-agent supervisor (hstack#421).

    Enumerates open PRs, groups by branch-owner, and spawns one
    single-agent child daemon per group. Each child runs the
    existing code path unchanged (cross-agent guard preserved). The
    supervisor itself idles after spawning — periodic re-enumeration
    is left to the operator (re-run ``daemon start --multi-agent``
    when new branch-owners appear) so the supervisor process stays
    trivially small.

    Refuses to start when a supervisor is already running for this
    repo (the existing supervisor file's PID is alive). Operator
    must ``daemon stop --multi-agent`` first or pass refs to the
    existing supervisor's children directly.
    """
    # Late import: ``cli`` lazily registers ``_detect_repo_root`` etc
    # through its module namespace, so import it inside the handler
    # to avoid the import cycle that a top-level import would hit
    # (``cli`` imports this module via ``_cli_daemon_lifecycle``).
    cli = sys.modules["codex_own_pr.cli"]

    repo_root = cli._detect_repo_root()
    coordinator_agent = resolve_coordinator_agent(repo_root)
    _refuse_start_beside_unscoped_daemon(repo_root, cli)
    _gc_orphan_children_before_start(repo_root)
    supervisor_path = _seam().compute_supervisor_state_path(repo_root)
    _refuse_start_beside_running_supervisor(supervisor_path)
    plan = _plan_supervisor_children(args, cli, repo_root, coordinator_agent)

    cli._finalize_daemon_start_args(args)
    settings = _ChildSpawnSettings.from_args(args)

    os.makedirs(os.path.dirname(supervisor_path), exist_ok=True)

    spawn = _spawn_owner_children(repo_root, supervisor_path, plan, settings)
    _exit_unless_every_child_started(repo_root, plan, spawn)
    supervisor_state = _initial_supervisor_state(repo_root, coordinator_agent, plan, spawn)
    supervisor_pid = _start_persistent_supervisor_or_roll_back(
        repo_root, supervisor_path, supervisor_state, plan, settings, spawn
    )
    supervisor_state["supervisor_start_pid"] = supervisor_pid
    _persist_supervisor_state_or_roll_back(repo_root, supervisor_path, supervisor_state, supervisor_pid, spawn)
    _report_unowned_prs(plan)
    print(
        f"Supervisor active  pid={supervisor_pid}  state={supervisor_path}  "
        f"coordinator={coordinator_agent}  "
        f"children={[m['agent'] for m in spawn.children_meta]}"
    )


# GC orphan children from prior supervisor incarnations BEFORE
# checking whether a supervisor is already running. Placing it here
# ensures clean-orphans fires even when _read_existing_supervisor
# would see a live child and exit early — that live child is exactly
# the orphan we need to remove (observed 2026-05-18: 11 orphans
# accumulated across hstack/KLLM/QTP after repeated start --all-open).
# Unlike the old best-effort path, any cleanup failure aborts start:
# proceeding with spawn would preserve the overlapping children this
# GC is meant to eliminate.
# Orphan-GC failure handling splits two distinct cases:
#
# * A ``ModuleNotFoundError`` whose ``.name`` is the orphan-GC module
#   ITSELF (``codex_own_pr._orphan_gc``) / the ``state`` helpers means
#   the running hstack version doesn't expose the orphan-GC module
#   at all — e.g., a transitional consumer pinned to a pre-orphan-
#   GC hstack version. Soft-skip with a warning so the supervisor
#   can still start; the legacy "no orphan-GC" behavior is
#   acceptable while the consumer hasn't yet synced to a version
#   that ships the module.
#
# * A ``ModuleNotFoundError`` for a DIFFERENT module (a broken
#   transitive dependency of an orphan-GC module that DOES exist),
#   or any other import failure, is NOT "no orphan-GC available" —
#   it is a real broken-environment failure of the orphan-GC step.
#   Re-raise into the hard-abort handler below so the supervisor
#   refuses to start: silently skipping cleanup here would let it
#   spawn fresh children on top of the overlapping orphans this GC
#   is meant to eliminate.
#
# * Any OTHER exception (runtime failure from
#   ``find_orphan_children`` / ``terminate_orphans``,
#   permission-error reading state dirs, etc.) is a real failure
#   of the orphan-GC step itself. Hard-abort start with the repo
#   state-root context so the operator can investigate; proceeding
#   would preserve the overlapping children this GC is meant to
#   eliminate.
#
# Issue: hstack#753 (item 3 of 3, deferred from QTP #2263 MEDIUM).
_ORPHAN_GC_OPTIONAL_MODULES = frozenset(
    {
        "codex_own_pr._orphan_gc",
        "codex_own_pr.state",
        "codex_own_pr",
    }
)


def _gc_orphan_children_before_start(repo_root: str) -> None:
    """Terminate prior incarnations' orphan children; exit 1 when cleanup is incomplete."""
    try:
        # hstack#1150: list_child_runtime_prs + stop_child_runtime_for_pr reap
        # each terminated orphan's per-PR WRITER children BEFORE sweeping leases
        # by the orphan's (loop) pid — mirroring the clean cmd_daemon_stop path.
        # The lease owner pid is the loop, but the actual writer is a
        # separate-session child orphan-GC does not kill; sweeping the loop-pid
        # lease while that writer is still pushing is a double-writer race.
        # stop_child_runtime_for_pr os.killpg's the writer pgid and (with the
        # #1150 force-release guard) frees the lease only once the writer is
        # confirmed not running.
        from pathlib import Path

        from codex_own_pr._orphan_gc import (
            find_orphan_children,
            reap_and_sweep_terminated_orphans,  # noqa: F401 - imported here so a missing name refuses like the module
            terminate_orphans,  # noqa: F401 - same: resolved before any orphan is touched
        )
        from codex_own_pr.state import repo_env_prefix_for_repo, state_dir_segment
    except ImportError as exc:
        _skip_or_refuse_missing_orphan_gc(exc, repo_root)
        return
    try:
        repo_state_root = Path.home() / ".codex" / state_dir_segment(
            repo_env_prefix_for_repo(repo_root)
        )
        orphans = find_orphan_children(repo_state_root)
        if orphans:
            _terminate_startup_orphans(orphans, repo_state_root)
    except Exception as exc:  # noqa: BLE001 — log GC runtime failure before aborting start
        print(
            "supervisor: orphan-gc runtime step raised "
            f"{type(exc).__name__}: {exc} (repo_root={repo_root}); "
            "refusing to start while orphan cleanup is incomplete.",
            file=sys.stderr,
        )
        sys.exit(1)


def _skip_or_refuse_missing_orphan_gc(exc: ImportError, repo_root: str) -> None:
    # Only treat a genuinely-absent orphan-GC/state module as the
    # soft-skip ``pre-orphan-GC pin`` case. A broken transitive
    # dependency (``exc.name`` is some OTHER module) is a real
    # failure — hard-abort rather than spawn on top of orphans.
    missing = getattr(exc, "name", None)
    if not isinstance(exc, ModuleNotFoundError) or missing not in _ORPHAN_GC_OPTIONAL_MODULES:
        print(
            "supervisor: orphan-gc step raised "
            f"{type(exc).__name__}: {exc} (repo_root={repo_root}); "
            "refusing to start while orphan cleanup is incomplete.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(
        "supervisor: orphan-gc module not available "
        f"({type(exc).__name__}: {exc}); skipping orphan cleanup "
        "(consumer probably pinned to a pre-orphan-GC hstack "
        "version). Start continues; orphan children from a prior "
        "supervisor incarnation will NOT be terminated.",
        file=sys.stderr,
    )


def _terminate_startup_orphans(orphans: list[OrphanChild], repo_state_root: Path) -> None:
    from codex_own_pr._orphan_gc import (
        reap_and_sweep_terminated_orphans,
        terminate_orphans,
    )

    print(
        f"supervisor: found {len(orphans)} orphan child daemon(s) "
        f"under {repo_state_root}; terminating before spawning fresh "
        "children.",
        file=sys.stderr,
    )
    results = terminate_orphans(orphans)
    failures = 0
    for result in results:
        tag = "OK" if result.ok else "FAIL"
        if not result.ok:
            failures += 1
        print(
            f"supervisor: orphan-gc [{tag}] {result.message}",
            file=sys.stderr,
        )
    # hstack#1150: reap each terminated orphan's per-PR WRITER
    # children BEFORE sweeping leases by the orphan loop pid (the raw
    # sweep alone re-opened the double-writer race — the writers run in
    # separate sessions orphan-GC's single-pid kill never touched).
    # Shared with the `daemon clean-orphans` CLI so both entry points
    # close the window identically.
    swept, reap_failures = reap_and_sweep_terminated_orphans(results)
    _report_orphan_sweep(swept, failures, reap_failures, repo_state_root)


def _report_orphan_sweep(swept: int, failures: int, reap_failures: int, repo_state_root: Path) -> None:
    if swept:
        print(
            f"supervisor: orphan-gc released {swept} PR-writer "
            "lease(s) held by reaped orphan(s) (hstack#1122)",
            file=sys.stderr,
        )
    # hstack#1150: a child-reap failure means a terminated orphan's
    # per-PR WRITER could not be stopped AND its lease could not be
    # re-homed off the dead loop pid — i.e. the lease is stealable and
    # cleanup is incomplete. Abort like a termination failure rather
    # than spawn fresh children on top of an unprotected live writer.
    if failures or reap_failures:
        print(
            "supervisor: orphan-gc incomplete "
            f"({failures} termination + {reap_failures} child-reap "
            f"failure(s)) under {repo_state_root}; refusing to start "
            "while overlap may remain.",
            file=sys.stderr,
        )
        sys.exit(1)


def _start_persistent_supervisor_or_roll_back(
    repo_root: str, supervisor_path: str, supervisor_state: dict[str, Any],
    plan: _SupervisorPlan, settings: _ChildSpawnSettings, spawn: _StartupSpawn,
) -> int:
    try:
        return _seam()._start_persistent_supervisor(
            repo_root=repo_root,
            supervisor_path=supervisor_path,
            supervisor_state=supervisor_state,
            interval=settings.interval,
            max_runs=settings.max_runs,
            max_concurrent=settings.max_concurrent,
            model=settings.model,
            extra_instructions=plan.extra_instructions,
            engine=settings.engine,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        stopped_agents, stop_failures, restore_failures = _roll_back_started_children(repo_root, spawn)
        print(
            "supervisor: failed to start the persistent supervisor after child "
            f"spawn; error={type(exc).__name__}: {exc}. Rolled back started "
            f"children: {stopped_agents}",
            file=sys.stderr,
        )
        _report_persistent_start_rollback_failures(stop_failures, restore_failures, spawn)
        sys.exit(1)


def _report_persistent_start_rollback_failures(
    stop_failures: list[tuple[str, int, str]], restore_failures: list[str], spawn: _StartupSpawn
) -> None:
    if stop_failures:
        print(
            "supervisor: failed to stop some children after persistent-"
            f"supervisor startup failure: {stop_failures}. Manual cleanup "
            f"may be required; child metadata={spawn.children_meta}",
            file=sys.stderr,
        )
    if restore_failures:
        print(
            "supervisor: failed to restore primed baseline overflow state after "
            f"persistent-supervisor startup failure: {restore_failures}",
            file=sys.stderr,
        )


_OVERFLOW_DISPATCH_INTERVAL_S = 60.0


def _restore_baseline_child_assignment(rollback: dict[str, Any]) -> None:
    """Restore a baseline child's refs/watch state from a rollback snapshot."""
    baseline_child = rollback["baseline_child"]
    baseline_child["refs"] = list(rollback["meta_refs"])
    state_dir = str(rollback["state_dir"])
    write_watch_refs(state_dir, list(rollback["watch_refs"]))
    write_excluded_watch_refs(state_dir, list(rollback["excluded_refs"]))


def _start_persistent_supervisor(
    *,
    repo_root: str,
    supervisor_path: str,
    supervisor_state: dict[str, Any],
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
) -> int:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _start_persistent_supervisor as implementation

    return implementation(
        repo_root=repo_root,
        supervisor_path=supervisor_path,
        supervisor_state=supervisor_state,
        interval=interval,
        max_runs=max_runs,
        max_concurrent=max_concurrent,
        model=model,
        extra_instructions=extra_instructions,
        engine=engine,
    )
