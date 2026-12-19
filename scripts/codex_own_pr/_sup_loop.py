"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import os
import signal
import subprocess
import sys
import time
from types import ModuleType
from typing import Any

from codex_own_pr._sup_core import (
    _assign_unowned_prs_to_cover_agent,
    _child_label,
    _supervisor_children_list,
)
from codex_own_pr._sup_overflow_prune import (
    _abandon_unstarted_overflow_child,
    _gc_worktree_slots_on_exit,
    _overflow_dispatch_include_refs,
    _persist_pending_overflow_child,
    _persist_pruned_overflow_state,
    _persist_started_overflow_child,
    _prune_inactive_overflow_children,
    _reserve_into_instance_state,
    _signal_children_for_shutdown,
    _snapshot_overflow_state,
)
from codex_own_pr._sup_overflow_route import (
    _carve_overflow_pr_from_baseline_child,
)
from codex_own_pr._sup_overflow_spawn import (
    _OverflowSpawn,
)
from codex_own_pr._sup_owners import (
    _supervisor_bootstrap_path,
)
from codex_own_pr._sup_pids import (
    _pid_matches_tokens,
)
from codex_own_pr._sup_start import (
    _OVERFLOW_DISPATCH_INTERVAL_S,
)
from codex_own_pr._sup_start_guard import (
    find_overflow_dispatch_targets,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _run_persistent_supervisor_loop(
    supervisor_state: dict[str, Any],
    *,
    repo_root: str,
    supervisor_path: str,
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
) -> None:
    """Block on signals; propagate SIGTERM/SIGINT to spawned children.

    Idempotent — re-entry via a second signal in the same shutdown
    is a no-op (the ``_shutting_down`` guard).
    """
    children_meta = _supervisor_children_list(supervisor_state)
    state = {"shutting_down": False}

    def _shutdown(signum: int, frame: object) -> None:  # noqa: ARG001
        if state["shutting_down"]:
            return
        state["shutting_down"] = True
        print(f"supervisor: received signal {signum}.", file=sys.stderr)
        failures = _signal_children_for_shutdown(children_meta, repo_root=repo_root)
        # Reclaim DEAD_CLAIM worktree slots leaked by abnormal child
        # exits (hstack#978). Runs regardless of children-shutdown
        # outcome — the supervisor is exiting either way, and leaked
        # slots from prior cycles need cleanup even when this exit
        # fails partway.
        _gc_worktree_slots_on_exit()
        _exit_after_shutdown(failures)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    spawn = _OverflowSpawn(
        repo_root=repo_root, supervisor_path=supervisor_path, interval=interval, max_runs=max_runs,
        max_concurrent=max_concurrent, model=model, extra_instructions=extra_instructions, engine=engine,
    )
    _poll_overflow_until_shutdown(state, supervisor_state, spawn)


def _exit_after_shutdown(failures: list[str]) -> None:
    """Report propagation failures and exit 1, or exit 0 after a clean shutdown."""
    if failures:
        for failure in failures:
            print(
                f"supervisor: shutdown propagation issue: {failure}",
                file=sys.stderr,
            )
        print(
            "supervisor: shutdown completed with propagation errors; exiting non-zero.",
            file=sys.stderr,
        )
        sys.exit(1)
    print("supervisor: shutdown complete; exiting.", file=sys.stderr)
    sys.exit(0)


def _poll_overflow_until_shutdown(
    state: dict[str, bool], supervisor_state: dict[str, Any], spawn: _OverflowSpawn
) -> None:
    """Sleep in 1s steps until shutdown, running overflow dispatch every ``_OVERFLOW_DISPATCH_INTERVAL_S``."""
    # Let the foreground start path persist the bootstrap state before the
    # background loop attempts its first overflow-state rewrite.
    last_overflow_check = time.monotonic()
    while not state["shutting_down"]:
        # Sleep in 1-second increments so signals are processed
        # promptly. ``signal.pause()`` would block forever on macOS
        # if a signal arrived in the same instant we were entering
        # pause, so a polling sleep is the portable safe-stop.
        time.sleep(1.0)
        now = time.monotonic()
        if now - last_overflow_check >= _OVERFLOW_DISPATCH_INTERVAL_S:
            last_overflow_check = now
            # PR B.5: dispatch extra instances for over-loaded agents
            # (alfred bottleneck). Transient gh/state recovery cases are
            # handled inside ``_maybe_dispatch_overflow_instances``;
            # unexpected exceptions should terminate the loop so the
            # supervisor does not keep running with overflow disabled.
            _seam()._maybe_dispatch_overflow_instances(
                supervisor_state=supervisor_state, repo_root=spawn.repo_root,
                supervisor_path=spawn.supervisor_path, interval=spawn.interval, max_runs=spawn.max_runs,
                max_concurrent=spawn.max_concurrent, model=spawn.model,
                extra_instructions=spawn.extra_instructions, engine=spawn.engine,
            )


def _maybe_dispatch_overflow_instances(
    *,
    supervisor_state: dict[str, Any],
    repo_root: str,
    supervisor_path: str,
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
) -> None:
    """Re-enumerate open PRs and spawn extras for over-loaded agents.

    Called from the supervisor's persistent loop on a cadence of
    ``_OVERFLOW_DISPATCH_INTERVAL_S``. Mutates and persists the
    supervisor state's ``children`` list so overflow workers are
    visible to ``status`` and recoverable by fallback stop paths.

    Stateless beyond ``supervisor_state`` — re-enumerates from gh each
    cycle. If gh fails (transient network), skips this cycle (best-
    effort, no orphan spawns on stale data).
    """
    spawn = _OverflowSpawn(
        repo_root=repo_root, supervisor_path=supervisor_path, interval=interval, max_runs=max_runs,
        max_concurrent=max_concurrent, model=model, extra_instructions=extra_instructions, engine=engine,
    )
    _run_overflow_cycle(spawn, supervisor_state)


def _run_overflow_cycle(spawn: _OverflowSpawn, supervisor_state: dict[str, Any]) -> None:
    """Prune dead overflow children, plan this cycle's spawns, dispatch them, persist any prune."""
    children_meta = _supervisor_children_list(supervisor_state)
    pruned_dead_children = _prune_inactive_overflow_children(repo_root=spawn.repo_root, children_meta=children_meta)
    supervisor_state["supervisor_start_pid"] = os.getpid()
    planned = _plan_overflow_requests(supervisor_state, children_meta, spawn, pruned_dead_children)
    if planned is None:
        return
    requests, unowned_pr_numbers = planned
    for agent, pr, instance_index in requests:
        _dispatch_overflow_request(
            spawn, supervisor_state, children_meta, (agent, pr, instance_index), pr in unowned_pr_numbers
        )
    if pruned_dead_children:
        _persist_pruned_overflow_state(
            supervisor_path=spawn.supervisor_path, supervisor_state=supervisor_state,
            context="dead-overflow prune after replacement attempts",
        )


def _plan_overflow_requests(
    supervisor_state: dict[str, Any],
    children_meta: list[dict[str, Any]],
    spawn: _OverflowSpawn,
    pruned_dead_children: bool,
) -> tuple[list[tuple[str, int, int]], set[int]] | None:
    """This cycle's ``(requests, unowned PR numbers)``; ``None`` when the cycle has nothing (more) to do."""
    enumerated = _enumerate_for_overflow(supervisor_state, spawn, pruned_dead_children)
    if enumerated is None:
        return None
    by_owner, _unowned = enumerated
    _recover_unowned_into_cover_agent(supervisor_state, spawn.repo_root, by_owner, _unowned)
    # The set of PRs that are FOREIGN to their spawning agent: only the
    # coordinator-covered unowned PRs above. An overflow instance gets a
    # cross-agent watch_override seed ONLY for these (hstack#1123 cycle-6 HIGH):
    # normal same-owner overflow must keep its boundary failing closed.
    unowned_pr_numbers: set[int] = {pr_num for pr_num, _head in _unowned}
    excluded = _seam()._excluded_watch_refs_by_agent(
        repo_root=spawn.repo_root, by_owner=by_owner, children_meta=children_meta)
    requests = find_overflow_dispatch_targets(
        by_owner=by_owner, children_meta=children_meta, excluded_refs_by_agent=excluded)
    if not requests:
        if pruned_dead_children:
            _persist_pruned_overflow_state(
                supervisor_path=spawn.supervisor_path, supervisor_state=supervisor_state,
                context="dead-overflow prune with no replacement spawn needed",
            )
        return None
    print(
        f"supervisor: overflow-dispatch detected {len(requests)} extra "
        f"instance(s) to spawn: {[(a, pr) for a, pr, _ in requests]}",
        file=sys.stderr,
    )
    return requests, unowned_pr_numbers


def _enumerate_for_overflow(
    supervisor_state: dict[str, Any], spawn: _OverflowSpawn, pruned_dead_children: bool
) -> tuple[dict[str, list[int]], list[tuple[int, str]]] | None:
    """``enumerate_open_pr_owners`` for this cycle; ``None`` (cycle skipped, prune persisted) when gh fails."""
    include_refs = _overflow_dispatch_include_refs(supervisor_state)
    try:
        return _seam().enumerate_open_pr_owners(repo_root=spawn.repo_root, include_refs=include_refs)
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        if pruned_dead_children:
            _persist_pruned_overflow_state(
                supervisor_path=spawn.supervisor_path, supervisor_state=supervisor_state,
                context="dead-overflow prune before gh re-enumeration failure",
            )
        print(
            f"supervisor: overflow-dispatch skipping cycle — "
            f"enumerate_open_pr_owners raised {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return None


def _recover_unowned_into_cover_agent(
    supervisor_state: dict[str, Any], repo_root: str, by_owner: dict[str, list[int]], unowned: list[tuple[int, str]]
) -> None:
    # hstack#1123: re-apply the hstack#636 unowned-cover on EVERY overflow
    # cycle, not just at startup. Under --all-open, enumerate_open_pr_owners
    # groups by branch prefix, so no-agent-prefix PRs land in `_unowned` and
    # were dropped here. Without re-covering them into the coordinator's
    # `by_owner`, a second unowned PR that startup carved into an overflow
    # instance is never re-requested by find_overflow_dispatch_targets and
    # stays excluded on the baseline child forever (the #1051 strand
    # recurrence: "owning 1/1 ... ignoring 0" while a no-prefix PR is stuck
    # for ~1h). The helper is idempotent — set-union into by_owner plus an
    # additive watch-override seed — so re-applying each cycle is safe.
    if bool(supervisor_state.get("all_open")) and unowned:
        cover_agent = supervisor_state.get("coordinator_agent")
        if cover_agent:
            _assign_unowned_prs_to_cover_agent(
                repo_root=repo_root,
                cover_agent=str(cover_agent),
                unowned=unowned,
                by_owner=by_owner,
            )


def _dispatch_overflow_request(
    spawn: _OverflowSpawn,
    supervisor_state: dict[str, Any],
    children_meta: list[dict[str, Any]],
    request: tuple[str, int, int],
    cross_agent_pr: bool,
) -> None:
    """Reserve, persist, spawn and record ONE overflow child; every failure rolls back and is reported."""
    agent, pr, instance_index = request
    rollbacks = _reserve_overflow_slot(spawn.repo_root, children_meta, request)
    if rollbacks is None:
        return
    pending_child = _persist_pending_overflow_child(spawn, supervisor_state, children_meta, request, rollbacks)
    if pending_child is None:
        return
    child_meta = _spawn_reserved_overflow_child(spawn, request, pending_child, cross_agent_pr)
    if child_meta is None:
        _abandon_unstarted_overflow_child(spawn, supervisor_state, children_meta, pending_child, request, rollbacks)
        return
    if child_meta is not pending_child:
        pending_index = children_meta.index(pending_child)
        children_meta[pending_index] = child_meta
    _persist_started_overflow_child(spawn, supervisor_state, children_meta, child_meta, request, rollbacks)


def _spawn_reserved_overflow_child(
    spawn: _OverflowSpawn, request: tuple[str, int, int], pending_child: dict[str, Any], cross_agent_pr: bool
) -> dict[str, Any] | None:
    agent, pr, instance_index = request
    return _seam().spawn_overflow_instance(
        repo_root=spawn.repo_root, agent=agent, pr=pr, instance_index=instance_index,
        supervisor_path=spawn.supervisor_path, interval=spawn.interval, max_runs=spawn.max_runs,
        max_concurrent=spawn.max_concurrent, model=spawn.model, extra_instructions=spawn.extra_instructions,
        engine=spawn.engine, child_meta=pending_child, cross_agent_pr=cross_agent_pr,
    )


def _reserve_overflow_slot(
    repo_root: str, children_meta: list[dict[str, Any]], request: tuple[str, int, int]
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Carve ``pr`` off the baseline and reserve it in the instance state dir; ``None`` (rolled back) on failure."""
    agent, pr, instance_index = request
    label = _child_label(agent, instance_index)
    overflow_state_dir = _seam()._agent_scoped_state_dir(repo_root, agent, instance_index=instance_index)
    try:
        rollback = _carve_overflow_pr_from_baseline_child(
            repo_root=repo_root, children_meta=children_meta, agent=agent, pr=pr,
        )
    except RuntimeError as exc:
        print(
            "supervisor: failed to reserve PR for overflow child; "
            f"child={label} pr={pr}; "
            f"error={exc}",
            file=sys.stderr,
        )
        return None
    overflow_state_rollback = _snapshot_overflow_state(overflow_state_dir, rollback, label=label, pr=pr)
    if overflow_state_rollback is None:
        return None
    if not _reserve_into_instance_state(overflow_state_dir, (rollback, overflow_state_rollback), label=label, pr=pr):
        return None
    return rollback, overflow_state_rollback


def _pid_is_codex_supervisor_probe(
    pid: int,
    supervisor_path: str | None = None,
) -> tuple[bool | None, str]:
    if supervisor_path:
        return _pid_matches_tokens(
            pid,
            (
                "_supervisor-loop",
                "--bootstrap-file",
                _supervisor_bootstrap_path(supervisor_path),
            ),
        )
    return _pid_matches_tokens(
        pid,
        ("_supervisor-loop", "--bootstrap-file"),
        ("codex_own_pr", "daemon", "start", "--multi-agent"),
    )


def _pid_is_codex_loop(pid: int) -> bool:
    """True iff ``pid`` is the expected daemon-loop process."""
    matched, _detail = _seam()._pid_is_codex_loop_probe(pid)
    return matched is True


def _pid_is_codex_supervisor(
    pid: int,
    *,
    supervisor_path: str | None = None,
) -> bool:
    """True iff ``pid`` is the expected multi-agent supervisor process."""
    matched, _detail = _seam()._pid_is_codex_supervisor_probe(
        pid,
        supervisor_path=supervisor_path,
    )
    return matched is True
