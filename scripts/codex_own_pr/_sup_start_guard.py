"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr._sup_core import (
    _child_instance_index,
    _coerce_pid,
    _running_unscoped_daemon_lock,
)

if TYPE_CHECKING:
    import types



def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


@dataclass
class _StartupSpawn:
    """Children started so far, spawn failures, and the overflow state to restore on rollback."""

    children_meta: list[dict[str, Any]]
    spawn_failures: list[tuple[str, str]]
    startup_overflow_rollbacks: dict[str, dict[str, Any]]
    ref_filter: set[int]


def _refuse_start_beside_unscoped_daemon(repo_root: str, cli: types.ModuleType) -> None:
    unscoped_lock = _running_unscoped_daemon_lock(repo_root, cli)
    if unscoped_lock is not None:
        pid, state_dir, lock_path = unscoped_lock
        print(
            "supervisor: refusing to start while a legacy unscoped "
            f"daemon is already running pid={pid} state_dir={state_dir!r} "
            f"lock={lock_path!r}. Stop the single-agent daemon before "
            "starting --multi-agent so scoped children cannot overlap "
            "the existing worker.",
            file=sys.stderr,
        )
        sys.exit(2)


def _refuse_start_beside_running_supervisor(supervisor_path: str) -> None:
    try:
        existing = _seam()._read_existing_supervisor(supervisor_path)
    except RuntimeError as exc:
        print(
            "supervisor: failed to inspect existing supervisor state "
            f"{supervisor_path}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    if existing is not None:
        print(
            f"Supervisor already running with PID {existing['pid']} "
            f"(state: {supervisor_path}). Use 'daemon stop "
            "--multi-agent' first.",
            file=sys.stderr,
        )
        sys.exit(2)


def _reserve_initial_overflow(
    repo_root: str, agent: str, agent_refs: list[int],
    initial_overflow_assignments_by_agent: dict[str, list[tuple[int, int]]], spawn: _StartupSpawn,
) -> list[int] | None:
    """The agent's baseline refs after priming its reserved overflow; ``None`` (failure recorded) if that failed."""
    reserved_overflow_assignments = list(
        initial_overflow_assignments_by_agent.get(agent, [])
    )
    reserved_overflow_refs = sorted(
        {pr for pr, _instance_index in reserved_overflow_assignments}
    )
    if not reserved_overflow_refs:
        return agent_refs
    reserved_overflow_ref_set = set(reserved_overflow_refs)
    agent_refs = [
        ref for ref in agent_refs if ref not in reserved_overflow_ref_set
    ]
    if not _prime_reserved_overflow(repo_root, agent, agent_refs, reserved_overflow_refs,
                                    reserved_overflow_assignments, spawn):
        return None
    return agent_refs


def _prime_reserved_overflow(
    repo_root: str, agent: str, agent_refs: list[int], reserved_overflow_refs: list[int],
    reserved_overflow_assignments: list[tuple[int, int]], spawn: _StartupSpawn,
) -> bool:
    try:
        spawn.startup_overflow_rollbacks[agent] = (
            _seam()._prime_initial_overflow_baseline_state(
                repo_root=repo_root,
                agent=agent,
                baseline_refs=agent_refs,
                overflow_refs=reserved_overflow_refs,
                overflow_assignments=reserved_overflow_assignments,
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        spawn.spawn_failures.append(
            (
                agent,
                "failed to prime initial overflow exclusions: "
                f"{type(exc).__name__}: {exc}",
            )
        )
        return False
    return True


def _roll_back_started_children(
    repo_root: str, spawn: _StartupSpawn
) -> tuple[list[str], list[tuple[str, int, str]], list[str]]:
    """Stop every started child, then restore primed overflow state: ``(stopped, stop failures, restore failures)``."""
    stopped_agents, stop_failures = _seam()._stop_started_children_after_start_failure(
        repo_root=repo_root,
        children_meta=spawn.children_meta,
    )
    restore_failures = _seam()._restore_initial_overflow_baseline_states(
        spawn.startup_overflow_rollbacks
    )
    return stopped_agents, stop_failures, restore_failures


def _persist_supervisor_state_or_roll_back(
    repo_root: str,
    supervisor_path: str,
    supervisor_state: dict[str, Any],
    supervisor_pid: int,
    spawn: _StartupSpawn,
) -> None:
    # hstack#1159 behavior 4: a failed ps-lstart probe ABORTS the start (with
    # full child rollback) instead of persisting a fractional time.time()
    # started_at that orphan-GC would fail loud on much later (#1148). The
    # probe lives INSIDE the rollback try so an unexpected probe failure can
    # no longer crash out of cmd_supervisor_start with children left running.
    phase = "probe persistent supervisor started_at"
    try:
        supervisor_state["started_at"] = _seam()._probe_supervisor_pid_started_at(
            supervisor_pid
        )
        phase = "write supervisor state"
        _seam().write_supervisor_state(supervisor_path, supervisor_state)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        stop_supervisor_error = _seam()._terminate_persistent_supervisor_pid(supervisor_pid)
        stopped_agents, stop_failures, restore_failures = _roll_back_started_children(repo_root, spawn)
        print(
            f"supervisor: failed to {phase} after child "
            f"spawn; state={supervisor_path!r}; supervisor_start_pid={supervisor_pid}; "
            f"error={type(exc).__name__}: {exc}. "
            f"Rolled back started children: {stopped_agents}."
            f"{_supervisor_termination_detail(supervisor_pid, stop_supervisor_error)}",
            file=sys.stderr,
        )
        _report_state_write_rollback_failures(stop_failures, restore_failures, spawn)
        sys.exit(1)


def _supervisor_termination_detail(supervisor_pid: int, stop_supervisor_error: str | None) -> str:
    if stop_supervisor_error:
        return (
            f" Failed to terminate persistent supervisor pid={supervisor_pid}: "
            f"{stop_supervisor_error}."
        )
    return (
        f" Terminated persistent supervisor pid={supervisor_pid}."
    )


def _report_state_write_rollback_failures(
    stop_failures: list[tuple[str, int, str]], restore_failures: list[str], spawn: _StartupSpawn
) -> None:
    if stop_failures:
        print(
            "supervisor: failed to stop some children after state-write "
            f"failure: {stop_failures}. Manual cleanup may be required; "
            f"child metadata={spawn.children_meta}",
            file=sys.stderr,
        )
    if restore_failures:
        print(
            "supervisor: failed to restore primed baseline overflow state after "
            f"supervisor state-write failure: {restore_failures}",
            file=sys.stderr,
        )


_DEFAULT_MAX_INSTANCES_PER_AGENT = 3


def _child_covered_owned_refs(
    child: dict[str, Any],
    owned_pr_set: set[int],
) -> set[int]:
    covered_refs: set[int] = set()
    overflow_pr = _coerce_pid(child.get("overflow_pr"))
    if overflow_pr > 0 and overflow_pr in owned_pr_set:
        covered_refs.add(overflow_pr)
    for ref in list(child.get("refs") or []):
        ref_number = _coerce_pid(ref)
        if ref_number > 0 and ref_number in owned_pr_set:
            covered_refs.add(ref_number)
    return covered_refs


def find_overflow_dispatch_targets(
    *,
    by_owner: dict[str, list[int]],
    children_meta: list[dict[str, Any]],
    excluded_refs_by_agent: dict[str, set[int]] | None = None,
    max_instances_per_agent: int = _DEFAULT_MAX_INSTANCES_PER_AGENT,
) -> list[tuple[str, int, int]]:
    """Identify (agent, pr_number, instance_index) tuples to spawn.

    Returns a list of extra-instance spawn requests for agents whose
    open-PR count exceeds their current child count, capped at
    ``max_instances_per_agent`` per agent. PR B.5 fix for the alfred
    bottleneck: alfred with 3 open PRs (#2226, #2228, #2230) is today
    one child processing them serially; this function returns the
    spawn requests for instances #2 and #3 so the supervisor can
    parallelise the work.

    Pure function so the dispatch policy is unit-testable without
    touching real processes.

    Selection rule:
    * For each agent with a baseline child, subtract the PRs already
      covered by live child metadata (``refs`` / ``overflow_pr``) and
      any PRs the baseline child has explicitly excluded.
    * Request extra spawns for the lowest uncovered PR numbers up to
      the per-agent cap.
    * Instance indices reuse the lowest available child slots so
      a missing ``instance-2`` is backfilled before spawning a new
      ``instance-3``.
    """
    requests: list[tuple[str, int, int]] = []
    children_by_agent: dict[str, list[dict[str, Any]]] = {}
    excluded_refs_by_agent = excluded_refs_by_agent or {}
    for child in children_meta:
        agent = str(child.get("agent") or "")
        if not agent:
            continue
        children_by_agent.setdefault(agent, []).append(child)
    for agent, owned in by_owner.items():
        requests.extend(
            _agent_overflow_requests(
                agent,
                owned,
                children_by_agent.get(agent, []),
                excluded_refs_by_agent.get(agent, set()),
                max_instances_per_agent,
            )
        )
    return requests


def _agent_overflow_requests(
    agent: str,
    owned: list[int],
    agent_children: list[dict[str, Any]],
    agent_excluded: set[int],
    max_instances_per_agent: int,
) -> list[tuple[str, int, int]]:
    """One agent's spawn requests: its lowest uncovered PRs onto its lowest free overflow slots."""
    owned_prs = sorted({_coerce_pid(pr) for pr in owned if _coerce_pid(pr) > 0})
    if not owned_prs or not agent_children:
        # No baseline child for this agent — out of scope for
        # overflow dispatch. The standard initial-dispatch path
        # handles the first child.
        return []
    owned_pr_set = set(owned_prs)
    agent_excluded_prs = {pr for pr in agent_excluded if pr in owned_pr_set}
    has_baseline_child, baseline_candidate_prs, overflow_covered_prs, used_slots = _overflow_child_coverage(
        agent_children, owned_pr_set
    )
    if not has_baseline_child:
        return []
    covered_prs = set(overflow_covered_prs)
    covered_prs.update(agent_excluded_prs)
    baseline_pr = _baseline_pr(baseline_candidate_prs, owned_prs, owned_pr_set, covered_prs)
    if baseline_pr is not None:
        covered_prs.add(baseline_pr)
    pr_count = len([pr for pr in owned_prs if pr not in agent_excluded_prs])
    target_count = min(pr_count, max_instances_per_agent)
    uncovered_prs = [pr for pr in owned_prs if pr not in covered_prs]
    if not uncovered_prs:
        return []
    available_slots = [slot for slot in range(2, target_count + 1) if slot not in used_slots]
    return [(agent, pr, instance_index) for pr, instance_index in zip(uncovered_prs, available_slots)]


def _baseline_pr(
    baseline_candidate_prs: list[int], owned_prs: list[int], owned_pr_set: set[int], covered_prs: set[int]
) -> int | None:
    """The PR the baseline child keeps: its own lowest uncovered ref, else the lowest uncovered owned PR."""
    baseline_pr = next(
        (pr for pr in baseline_candidate_prs if pr in owned_pr_set and pr not in covered_prs),
        None,
    )
    if baseline_pr is None:
        baseline_pr = next((pr for pr in owned_prs if pr not in covered_prs), None)
    return baseline_pr


def _overflow_child_coverage(
    agent_children: list[dict[str, Any]], owned_pr_set: set[int]
) -> tuple[bool, list[int], set[int], set[int]]:
    """``(has_baseline, baseline candidate PRs, PRs overflow children cover, used slots)`` for one agent.

    The FIRST slot-less child is the baseline; a later slot-less (legacy) child takes the next legacy slot.
    """
    used_slots: set[int] = set()
    has_baseline_child = False
    baseline_candidate_prs: list[int] = []
    overflow_covered_prs: set[int] = set()
    next_legacy_slot = 2
    for child in agent_children:
        instance_index = _child_instance_index(child)
        child_covered_refs = _child_covered_owned_refs(child, owned_pr_set)
        if instance_index is None and not has_baseline_child:
            has_baseline_child = True
            baseline_candidate_prs.extend(sorted(child_covered_refs))
            continue
        if instance_index is None:
            used_slots.add(next_legacy_slot)
            next_legacy_slot += 1
        else:
            used_slots.add(instance_index)
        overflow_covered_prs.update(child_covered_refs)
    return has_baseline_child, baseline_candidate_prs, overflow_covered_prs, used_slots


def _terminate_persistent_supervisor_pid(pid: int) -> str | None:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _terminate_persistent_supervisor_pid as implementation

    return implementation(pid)
