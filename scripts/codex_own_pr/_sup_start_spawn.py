"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import sys
import time
from types import ModuleType
from typing import Any

from codex_own_pr._sup_core import (
    _child_instance_index,
    _coerce_pid,
)
from codex_own_pr._sup_owners import (
    _child_log_path,
    _restore_initial_overflow_baseline_state,
)
from codex_own_pr._sup_pids import (
    _ChildSpawnSettings,
    _SupervisorPlan,
)
from codex_own_pr._sup_start_guard import (
    _DEFAULT_MAX_INSTANCES_PER_AGENT,
    _child_covered_owned_refs,
    _reserve_initial_overflow,
    _roll_back_started_children,
    _StartupSpawn,
    find_overflow_dispatch_targets,
)
from codex_own_pr.state import (
    read_excluded_watch_refs,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _spawn_owner_children(
    repo_root: str, supervisor_path: str, plan: _SupervisorPlan, settings: _ChildSpawnSettings
) -> _StartupSpawn:
    """Spawn one child per owner with requested refs, priming overflow exclusions; failures are collected."""
    spawn = _StartupSpawn([], [], {}, set() if plan.all_open else plan.explicit_refs)
    excluded_refs_by_agent = _seam()._excluded_watch_refs_by_agent(
        repo_root=repo_root,
        by_owner=plan.by_owner,
    )
    _refuse_excluded_explicit_refs(plan, excluded_refs_by_agent)
    initial_overflow_assignments_by_agent = _seam()._initial_overflow_assignments_by_agent(
        repo_root=repo_root,
        by_owner=plan.by_owner,
        excluded_refs_by_agent=excluded_refs_by_agent,
    )
    for agent, refs in sorted(plan.by_owner.items()):
        agent_refs = sorted(set(refs) & spawn.ref_filter) if spawn.ref_filter else list(refs)
        excluded_refs = excluded_refs_by_agent.get(agent, set())
        if excluded_refs:
            agent_refs = [ref for ref in agent_refs if ref not in excluded_refs]
        if spawn.ref_filter and not agent_refs:
            # Operator listed explicit PRs but none belong to this
            # agent — skip rather than spawn an empty child.
            continue
        agent_refs_or_none = _reserve_initial_overflow(
            repo_root, agent, agent_refs, initial_overflow_assignments_by_agent, spawn
        )
        if agent_refs_or_none is not None:
            _spawn_one_owner_child(repo_root, supervisor_path, plan, settings, spawn, agent, agent_refs_or_none)
    return spawn


def _refuse_excluded_explicit_refs(plan: _SupervisorPlan, excluded_refs_by_agent: dict[str, set[int]]) -> None:
    if not plan.all_open and plan.explicit_refs:
        excluded_requested_refs = sorted(
            {
                ref
                for ref in plan.explicit_refs
                for excluded_refs in excluded_refs_by_agent.values()
                if ref in excluded_refs
            }
        )
        if excluded_requested_refs:
            print(
                "supervisor: requested PR refs include non-recoverable "
                "baseline exclusions. Refusing to start a partial "
                "supervisor so no requested PR is silently skipped. "
                f"requested_refs={sorted(plan.explicit_refs)} "
                f"excluded_requested_refs={excluded_requested_refs} "
                "excluded_refs_by_agent="
                f"{ {agent: sorted(refs) for agent, refs in sorted(excluded_refs_by_agent.items()) if refs} }",
                file=sys.stderr,
            )
            sys.exit(1)


def _spawn_one_owner_child(
    repo_root: str, supervisor_path: str, plan: _SupervisorPlan, settings: _ChildSpawnSettings,
    spawn: _StartupSpawn, agent: str, agent_refs: list[int],
) -> None:
    log_path = _child_log_path(supervisor_path, agent)
    try:
        pid, child_state_dir, command_text, _ = _seam().spawn_child_daemon(
            repo_root=repo_root,
            agent=agent,
            refs=agent_refs,
            interval=settings.interval,
            max_runs=settings.max_runs,
            max_concurrent=settings.max_concurrent,
            model=settings.model,
            extra_instructions=plan.extra_instructions,
            log_path=log_path,
            all_open=plan.all_open,
            engine=settings.engine,
        )
    except (OSError, RuntimeError) as exc:
        _record_child_spawn_failure(spawn, agent, exc)
        return
    _record_spawned_child(spawn, settings, agent, agent_refs, pid, child_state_dir, log_path, command_text)


def _record_spawned_child(
    spawn: _StartupSpawn, settings: _ChildSpawnSettings, agent: str, agent_refs: list[int],
    pid: int, child_state_dir: str, log_path: str, command_text: str,
) -> None:
    spawn.children_meta.append(
        {
            "agent": agent,
            "pid": pid,
            "refs": agent_refs,
            "state_dir": child_state_dir,
            "log_path": log_path,
            "command": command_text,
            "spawned_at": time.time(),
            "max_concurrent": settings.max_concurrent,
        }
    )
    print(
        f"supervisor: spawned child agent={agent} pid={pid} "
        f"refs={agent_refs} log={log_path}"
    )


def _record_child_spawn_failure(spawn: _StartupSpawn, agent: str, exc: Exception) -> None:
    if agent in spawn.startup_overflow_rollbacks:
        try:
            _restore_initial_overflow_baseline_state(
                spawn.startup_overflow_rollbacks.pop(agent)
            )
        except (OSError, TypeError, ValueError) as restore_exc:
            spawn.spawn_failures.append(
                (
                    agent,
                    f"{exc}; baseline restore failed after spawn error: "
                    f"{type(restore_exc).__name__}: {restore_exc}",
                )
            )
            return
    spawn.spawn_failures.append((agent, str(exc)))


def _exit_unless_every_child_started(repo_root: str, plan: _SupervisorPlan, spawn: _StartupSpawn) -> None:
    if not spawn.children_meta:
        _exit_with_no_children(plan, spawn)
    if spawn.spawn_failures:
        stopped_agents, stop_failures, restore_failures = _roll_back_started_children(repo_root, spawn)
        print(
            "supervisor: partial start; some children failed to spawn: "
            f"{spawn.spawn_failures}. Rolled back started children: {stopped_agents}",
            file=sys.stderr,
        )
        if stop_failures:
            print(
                "supervisor: failed to stop some already-started children after "
                f"partial spawn failure: {stop_failures}. Manual cleanup may be "
                f"required; child metadata={spawn.children_meta}",
                file=sys.stderr,
            )
        if restore_failures:
            print(
                "supervisor: failed to restore primed baseline overflow state after "
                f"partial startup failure: {restore_failures}",
                file=sys.stderr,
            )
        sys.exit(1)


def _exit_with_no_children(plan: _SupervisorPlan, spawn: _StartupSpawn) -> None:
    if spawn.spawn_failures:
        print(
            f"supervisor: every child failed to spawn: {spawn.spawn_failures}",
            file=sys.stderr,
        )
    elif spawn.ref_filter:
        open_owned_refs = sorted({ref for refs in plan.by_owner.values() for ref in refs})
        unmatched_refs = sorted(spawn.ref_filter - set(open_owned_refs))
        print(
            "supervisor: no child daemons spawned because none of "
            "the requested PR refs matched open same-repo PRs owned "
            "by configured agents. "
            f"requested_refs={sorted(spawn.ref_filter)} "
            f"unmatched_refs={unmatched_refs} "
            f"open_owned_refs={open_owned_refs} "
            f"unowned_prs={plan.unowned}",
            file=sys.stderr,
        )
    else:
        print("supervisor: no child daemons spawned", file=sys.stderr)
    sys.exit(1)


def _initial_supervisor_state(
    repo_root: str, coordinator_agent: str, plan: _SupervisorPlan, spawn: _StartupSpawn
) -> dict[str, Any]:
    return {
        "pid": spawn.children_meta[0]["pid"],
        "coordinator_agent": coordinator_agent,
        "repo_root": repo_root,
        "children": spawn.children_meta,
        "unowned_prs": [
            {"number": n, "head_ref": h} for n, h in plan.unowned
        ],
        # hstack#636: persist the unowned-PR cover assignment so
        # ``daemon status`` can render an "=== UNOWNED PRS ===" banner
        # at the top instead of forcing the operator to re-read the
        # supervisor's startup line from minutes ago.
        "unowned_assigned_to": plan.unowned_assigned_to,
        "unowned_refs_assigned": sorted(plan.unowned_refs_assigned),
        "all_open": plan.all_open,
        "explicit_refs": sorted(plan.explicit_refs),
    }


def _excluded_watch_refs_by_agent(
    *,
    repo_root: str,
    by_owner: dict[str, list[int]],
    children_meta: list[dict[str, Any]] | None = None,
    max_instances_per_agent: int = _DEFAULT_MAX_INSTANCES_PER_AGENT,
) -> dict[str, set[int]]:
    """Return excluded refs that should stay out of overflow planning.

    ``excluded_watch_refs`` carries both permanently retired/manual-
    remove refs and transient overflow reservations. A ref stays
    recoverable whenever a live overflow child or any overflow-slot
    watch list still claims it, so it must remain eligible for
    respawn/capacity planning instead of being treated like a
    permanent exclusion.
    """
    baseline_state_dirs, children_by_agent = _baseline_state_dirs_and_children(repo_root, children_meta or [])
    excluded_refs_by_agent: dict[str, set[int]] = {}
    for agent, owned in by_owner.items():
        excluded_refs = _agent_permanently_excluded_refs(
            repo_root,
            agent,
            owned,
            state_dir=baseline_state_dirs.get(agent),
            agent_children=children_by_agent.get(agent, []),
            max_instances_per_agent=max_instances_per_agent,
        )
        if excluded_refs:
            excluded_refs_by_agent[agent] = excluded_refs
    return excluded_refs_by_agent


def _baseline_state_dirs_and_children(
    repo_root: str, children_meta: list[dict[str, Any]]
) -> tuple[dict[str, str], dict[str, list[dict[str, Any]]]]:
    """Each agent's baseline state dir (its first slot-less child's, else the scoped default) and children."""
    baseline_state_dirs: dict[str, str] = {}
    children_by_agent: dict[str, list[dict[str, Any]]] = {}
    for child in children_meta:
        agent = str(child.get("agent") or "")
        if agent:
            children_by_agent.setdefault(agent, []).append(child)
        if _child_instance_index(child) is not None:
            continue
        if not agent or agent in baseline_state_dirs:
            continue
        state_dir = str(child.get("state_dir") or "").strip()
        if not state_dir:
            state_dir = _seam()._agent_scoped_state_dir(repo_root, agent)
        baseline_state_dirs[agent] = state_dir
    return baseline_state_dirs, children_by_agent


def _agent_permanently_excluded_refs(
    repo_root: str,
    agent: str,
    owned: list[int],
    *,
    state_dir: str | None,
    agent_children: list[dict[str, Any]],
    max_instances_per_agent: int,
) -> set[int]:
    """The agent's owned, excluded refs that no overflow child or overflow-slot watch list still claims."""
    owned_prs = sorted({_coerce_pid(pr) for pr in owned if _coerce_pid(pr) > 0})
    if not owned_prs:
        return set()
    owned_pr_set = set(owned_prs)
    if state_dir is None:
        state_dir = _seam()._agent_scoped_state_dir(repo_root, agent)
    excluded_refs = {
        ref
        for ref in (_coerce_pid(value) for value in read_excluded_watch_refs(state_dir))
        if ref > 0 and ref in owned_pr_set
    }
    if not excluded_refs:
        return set()
    excluded_refs.difference_update(
        _recoverable_owned_refs(repo_root, agent, agent_children, owned_pr_set, max_instances_per_agent)
    )
    return excluded_refs


def _recoverable_owned_refs(
    repo_root: str,
    agent: str,
    agent_children: list[dict[str, Any]],
    owned_pr_set: set[int],
    max_instances_per_agent: int,
) -> set[int]:
    """Owned refs a non-baseline child covers or any overflow slot (2..max) still watches."""
    has_baseline_child = False
    recoverable_refs: set[int] = set()
    for child in agent_children:
        instance_index = _child_instance_index(child)
        if instance_index is None and not has_baseline_child:
            has_baseline_child = True
            continue
        recoverable_refs.update(_child_covered_owned_refs(child, owned_pr_set))
    for slot in range(2, max_instances_per_agent + 1):
        recoverable_state_dir = _seam()._agent_scoped_state_dir(repo_root, agent, instance_index=slot)
        recoverable_refs.update(
            {
                ref
                for ref in (_coerce_pid(value) for value in _seam().read_watch_refs(recoverable_state_dir))
                if ref > 0 and ref in owned_pr_set
            }
        )
    return recoverable_refs


def _initial_overflow_assignments_by_agent(
    *,
    repo_root: str,
    by_owner: dict[str, list[int]],
    excluded_refs_by_agent: dict[str, set[int]],
) -> dict[str, list[tuple[int, int]]]:
    """Return planned ``(pr, instance_index)`` overflow assignments."""
    agents = sorted(by_owner)
    requests = find_overflow_dispatch_targets(
        by_owner=by_owner,
        children_meta=[{"agent": agent, "pid": 0} for agent in agents],
        excluded_refs_by_agent=excluded_refs_by_agent,
    )
    planned: dict[str, list[tuple[int, int]]] = {}
    for agent, pr, instance_index in requests:
        planned.setdefault(agent, []).append((pr, instance_index))
    return planned
