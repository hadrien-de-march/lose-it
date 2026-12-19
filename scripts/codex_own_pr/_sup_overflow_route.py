"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import os
import subprocess
from types import ModuleType
from typing import Any

from codex_own_pr._sup_core import (
    _child_instance_index,
    _child_label,
    _coerce_pid,
    _expected_child_state_dir,
)
from codex_own_pr._sup_owners import (
    _restore_overflow_state_entry,
)
from codex_own_pr._sup_pids import (
    _pid_matches_tokens,
)
from codex_own_pr._sup_spawn import (
    _child_stop_result_is_stale,
)
from codex_own_pr._sup_start import (
    _restore_baseline_child_assignment,
)
from codex_own_pr._sup_start_guard import (
    _DEFAULT_MAX_INSTANCES_PER_AGENT,
)
from codex_own_pr.state import (
    read_excluded_watch_refs,
    write_excluded_watch_refs,
    write_watch_refs,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _carve_overflow_pr_from_baseline_child(
    *,
    repo_root: str,
    children_meta: list[dict[str, Any]],
    agent: str,
    pr: int,
) -> dict[str, Any]:
    """Exclude ``pr`` from the baseline child's all-open watch state.

    PR B.5's extra instances are meant to take ownership of a specific
    PR. The baseline ``--all-open`` child therefore must stop watching
    that PR, or both daemons can drive it concurrently. This helper
    updates BOTH the in-memory supervisor metadata and the baseline
    child's persisted watch/excluded refs, returning a rollback
    snapshot so the caller can restore the baseline state if a later
    step (such as writing supervisor_state) fails.
    """
    baseline_child = _find_baseline_child(children_meta, agent)
    if baseline_child is None:
        raise RuntimeError(
            "overflow-dispatch could not find a baseline child for "
            f"agent={agent}; refusing to overlap PR #{pr} onto an "
            "already-running all-open child"
        )

    baseline_state_dir = _expected_child_state_dir(repo_root, baseline_child)
    if not baseline_state_dir:
        raise RuntimeError(
            "overflow-dispatch could not resolve the baseline state dir for "
            f"agent={agent}; refusing to overlap PR #{pr}")
    os.makedirs(baseline_state_dir, exist_ok=True)
    rollback = {
        "baseline_child": baseline_child,
        "meta_refs": list(baseline_child.get("refs") or []),
        "state_dir": baseline_state_dir,
        "watch_refs": _seam().read_watch_refs(baseline_state_dir),
        "excluded_refs": read_excluded_watch_refs(baseline_state_dir),
    }
    _exclude_pr_from_baseline_child(rollback, agent=agent, pr=pr)
    return rollback


def _find_baseline_child(children_meta: list[dict[str, Any]], agent: str) -> dict[str, Any] | None:
    """The agent's baseline (non-overflow) child entry, if any."""
    for child in children_meta:
        if str(child.get("agent") or "") != agent:
            continue
        if _child_instance_index(child) is None:
            return child
    return None


def _exclude_pr_from_baseline_child(rollback: dict[str, Any], *, agent: str, pr: int) -> None:
    """Drop ``pr`` from the baseline's meta and watch refs and exclude it; roll back on a write failure."""
    baseline_child, baseline_state_dir = rollback["baseline_child"], rollback["state_dir"]
    baseline_child["refs"] = [ref for ref in rollback["meta_refs"] if ref != pr]
    try:
        write_watch_refs(
            baseline_state_dir,
            [ref for ref in rollback["watch_refs"] if ref != pr],
        )
        write_excluded_watch_refs(
            baseline_state_dir,
            sorted(set(rollback["excluded_refs"]) | {pr}),
        )
    except (OSError, TypeError, ValueError) as exc:
        try:
            _restore_baseline_child_assignment(rollback)
        except (OSError, TypeError, ValueError) as restore_exc:
            raise RuntimeError(
                "overflow-dispatch failed to exclude PR "
                f"#{pr} from baseline child agent={agent}, and rollback "
                f"also failed: {type(restore_exc).__name__}: {restore_exc}"
            ) from exc
        raise RuntimeError(
            "overflow-dispatch failed to exclude PR "
            f"#{pr} from baseline child agent={agent}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _restore_overflow_dispatch_rollbacks(
    *,
    baseline_rollback: dict[str, Any],
    overflow_state_rollback: dict[str, Any],
) -> tuple[str, str]:
    try:
        _restore_baseline_child_assignment(baseline_rollback)
    except (OSError, TypeError, ValueError) as restore_exc:
        baseline_detail = (
            "baseline restore failed: "
            f"{type(restore_exc).__name__}: {restore_exc}"
        )
    else:
        baseline_detail = "baseline restored"
    try:
        _restore_overflow_state_entry(overflow_state_rollback)
    except (OSError, TypeError, ValueError) as restore_exc:
        overflow_state_detail = (
            "overflow slot restore failed: "
            f"{type(restore_exc).__name__}: {restore_exc}"
        )
    else:
        overflow_state_detail = "overflow slot restored"
    return baseline_detail, overflow_state_detail


def _restore_overflow_pr_to_baseline_child(
    *,
    repo_root: str,
    children_meta: list[dict[str, Any]],
    agent: str,
    pr: int,
) -> None:
    """Return an overflow PR to the baseline child after the extra dies."""
    baseline_child = _baseline_child_for_restore(children_meta, agent, pr)
    baseline_state_dir = _expected_child_state_dir(repo_root, baseline_child)
    if not baseline_state_dir:
        raise RuntimeError(
            "overflow-dispatch could not resolve the baseline state dir for "
            f"agent={agent}; refusing to restore PR #{pr}"
        )
    os.makedirs(baseline_state_dir, exist_ok=True)
    _add_pr_to_baseline_child(baseline_child, baseline_state_dir, agent=agent, pr=pr)


def _baseline_child_for_restore(children_meta: list[dict[str, Any]], agent: str, pr: int) -> dict[str, Any]:
    """The agent's baseline (non-overflow) child; refuses the restore when there is none."""
    baseline_child = _find_baseline_child(children_meta, agent)
    if baseline_child is None:
        raise RuntimeError(
            "overflow-dispatch could not restore PR "
            f"#{pr} because agent={agent} has no baseline child"
        )
    return baseline_child


def _add_pr_to_baseline_child(
    baseline_child: dict[str, Any], baseline_state_dir: str, *, agent: str, pr: int
) -> None:
    """Watch ``pr`` again in the baseline child (meta + watch refs, un-excluded); meta rolls back on failure."""
    original_meta_refs = list(baseline_child.get("refs") or [])
    original_watch_refs = _seam().read_watch_refs(baseline_state_dir)
    original_excluded_refs = read_excluded_watch_refs(baseline_state_dir)
    baseline_child["refs"] = sorted(set(original_meta_refs) | {pr})
    try:
        write_watch_refs(
            baseline_state_dir,
            sorted(set(original_watch_refs) | {pr}),
        )
        write_excluded_watch_refs(
            baseline_state_dir,
            [ref for ref in original_excluded_refs if ref != pr],
        )
    except (OSError, TypeError, ValueError) as exc:
        baseline_child["refs"] = original_meta_refs
        raise RuntimeError(
            "overflow-dispatch failed to restore PR "
            f"#{pr} to baseline child agent={agent}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _overflow_child_should_restore_pr_to_baseline(
    *,
    repo_root: str,
    child: dict[str, Any],
    pr: int,
) -> bool:
    """Return whether a dead overflow child still owns ``pr``.

    If the child already removed ``pr`` from its explicit watch set,
    the PR was intentionally retired or manually removed and the
    baseline exclusion must stay in place. Missing metadata falls
    back to the slot's expected state dir; only a truly missing state
    dir falls back to restore so an unexpectedly dead child does not
    silently drop coverage for an open PR.
    """
    state_dir = _expected_child_state_dir(repo_root, child)
    if not state_dir or not os.path.isdir(state_dir):
        return True
    try:
        child_watch_refs = _seam().read_watch_refs(state_dir)
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "overflow-dispatch could not read dead child watch refs for "
            f"PR #{pr} in state_dir={state_dir!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    return pr in child_watch_refs


def _clear_pruned_overflow_child_watch_state(
    *,
    repo_root: str,
    children_meta: list[dict[str, Any]],
    child: dict[str, Any],
    pr: int,
) -> None:
    """Remove ``pr`` from stale overflow-slot watch files after pruning.

    Missing-slot recovery intentionally scans overflow-slot watch files
    even when the corresponding child metadata is gone, because a prior
    supervisor-state loss can leave a real reservation behind. Once the
    supervisor itself has pruned a dead child and either restored that PR
    to the baseline or confirmed it is retired, no stale overflow slot
    should keep advertising that PR as a recoverable reservation.
    """
    agent = str(child.get("agent") or "")
    if not agent:
        return
    baseline_state_dir = _seam()._agent_scoped_state_dir(repo_root, agent)
    preserved_state_dirs = _live_overflow_state_dirs_for_pr(repo_root, children_meta, child, agent, pr)
    for slot in range(2, _DEFAULT_MAX_INSTANCES_PER_AGENT + 1):
        state_dir = _seam()._agent_scoped_state_dir(
            repo_root,
            agent,
            instance_index=slot,
        )
        if (
            state_dir == baseline_state_dir
            or state_dir in preserved_state_dirs
            or not os.path.isdir(state_dir)
        ):
            continue
        _drop_pr_from_slot_watch_refs(state_dir, pr)


def _live_overflow_state_dirs_for_pr(
    repo_root: str, children_meta: list[dict[str, Any]], child: dict[str, Any], agent: str, pr: int
) -> set[str]:
    """State dirs of OTHER overflow children of ``agent`` still live on ``pr`` (their reservation stays)."""
    preserved_state_dirs: set[str] = set()
    for other_child in children_meta:
        if other_child is child:
            continue
        if str(other_child.get("agent") or "") != agent:
            continue
        if _child_instance_index(other_child) is None:
            continue
        other_expected_state_dir = _expected_child_state_dir(repo_root, other_child)
        if not other_expected_state_dir:
            continue
        if _coerce_pid(other_child.get("overflow_pr")) != pr:
            continue
        other_pid = _coerce_pid(other_child.get("pid"))
        if other_pid <= 0 or not _seam()._is_pid_running(other_pid):
            continue
        child_matches, _detail = _seam()._pid_is_codex_loop_probe(
            other_pid, expected_state_dir=other_expected_state_dir
        )
        if child_matches is False:
            continue
        preserved_state_dirs.add(other_expected_state_dir)
    return preserved_state_dirs


def _drop_pr_from_slot_watch_refs(state_dir: str, pr: int) -> None:
    """Rewrite one slot's watch refs without ``pr`` (untouched when absent); I/O errors are refusals."""
    try:
        original_watch_refs = _seam().read_watch_refs(state_dir)
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "overflow-dispatch could not read pruned child watch refs for "
            f"PR #{pr} in state_dir={state_dir!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    remaining_watch_refs = [
        ref for ref in original_watch_refs if _coerce_pid(ref) != pr
    ]
    if len(remaining_watch_refs) == len(original_watch_refs):
        return
    try:
        write_watch_refs(state_dir, remaining_watch_refs)
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "overflow-dispatch could not clear pruned child watch refs for "
            f"PR #{pr} in state_dir={state_dir!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _stop_overflow_child_after_failure(
    *,
    repo_root: str,
    agent: str,
    instance_index: int,
) -> str:
    """Best-effort stop helper used when overflow assignment rolls back."""
    label = _child_label(agent, instance_index)
    try:
        rc, stdout, stderr = _seam().stop_child_daemon(
            repo_root=repo_root,
            agent=agent,
            instance_index=instance_index,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{label} stop failed: {type(exc).__name__}: {exc}"
    if rc == 0 or _child_stop_result_is_stale(rc, stdout, stderr):
        return f"{label} stopped"
    return (
        f"{label} stop rc={rc}; detail="
        f"{(stderr.strip() or stdout.strip())!r}"
    )


def _pid_is_codex_loop_probe(
    pid: int,
    expected_state_dir: str | None = None,
) -> tuple[bool | None, str]:
    if expected_state_dir:
        return _pid_matches_tokens(
            pid,
            ("_daemon-loop", "--state-dir", expected_state_dir),
        )
    return _pid_matches_tokens(
        pid,
        ("_daemon-loop", "--state-dir"),
    )
