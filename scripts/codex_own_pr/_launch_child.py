"""Launching a PR child: lease, instructions, spawn and launch state (split out of _daemon_try_launch,
which re-exports these names; #1489).
"""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Callable
from types import ModuleType

from codex_own_pr._launch_merge_labels import (
    _apply_ultramerge_label,
)
from codex_own_pr._launch_verdicts import (
    _advance_floor_to_pre_run_escalation,
    _preserve_synthetic_anchor_for_launch_head,
)
from codex_own_pr.child import ChildMap
from codex_own_pr.pr_writer_lease import (
    DEFAULT_TTL_SECONDS,
    LeaseConflict,
    LeaseNotShared,
    PRWriterLease,
    format_holder,
)
from codex_own_pr.state import (
    DaemonConfig,
    read_pr_state,
    resolve_daemon_agent,
    write_pr_state,
)

logger = logging.getLogger("codex_own_pr.daemon")


def _seam() -> ModuleType:
    """``codex_own_pr._daemon_try_launch``, looked up at call time.

    Tests monkeypatch names on it, and these callers lived there before the size-cap split
    (#1489), so they must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._daemon_try_launch")


def launch_for_pr(
    *, config: DaemonConfig, pr_number: int, launch_fingerprint: str, launch_head_oid: str,
    pre_run_escalation_comment_published_at: str, children: ChildMap,
    check_docker_vm_health: Callable[[], tuple[bool, str]],
    record_preflight_refusal: Callable[[int, str, str, str], None], launch_child: Callable[..., object],
) -> None:
    """Launch child process via ``child.launch_child`` after a Docker
    VM preflight check.

    The ``launch_child`` callable's return value is bound into
    ``children[pr_number]``. Type: ``Callable[..., Child]`` — declared
    as ``object`` here to keep the helper-module imports minimal; the
    runtime type stays exact.
    """
    ok, reason = check_docker_vm_health()
    if not ok:
        logger.warning("Pre-flight Docker VM health check refused launch for PR #%d: %s", pr_number, reason)
        # hstack#338: preflight refusal goes to its OWN budget
        # (``preflight_refusal_count``), NOT the tight
        # ``launch_failure_count`` budget. Transient VM pressure
        # routinely takes more than 2 polls to clear, so capping
        # preflight refusals at the same threshold as actual launch
        # failures retired healthy PRs prematurely (QTP #1693). The
        # new dedicated counter has its own much-higher cap so
        # transient pressure backs off without retiring while a
        # permanently broken host still eventually surfaces
        # "max_preflight_refusals".
        record_preflight_refusal(
            pr_number, launch_fingerprint, launch_head_oid, pre_run_escalation_comment_published_at
        )
        return
    lease = _acquire_launch_lease(config, pr_number)
    if lease is None:
        return
    logger.info(
        "Launching child for PR #%d at head %s",
        pr_number,
        launch_head_oid or "<unknown>",
    )
    extra = _launch_extra_instructions(config, pr_number)
    children[pr_number] = _launch_child_or_release(  # type: ignore[assignment]
        config, pr_number, lease, launch_child, extra_instructions=extra, launch_head_oid=launch_head_oid,
    )
    _record_launch_state(config, pr_number, launch_fingerprint, launch_head_oid,
                         pre_run_escalation_comment_published_at)


def _acquire_launch_lease(config: DaemonConfig, pr_number: int) -> PRWriterLease | None:
    """The PR writer lease for the child; ``None`` (logged) when another agent holds it."""
    try:
        return _seam().acquire_lease(
            repo_root=config.repo_root,
            pr_number=pr_number,
            owner=resolve_daemon_agent(config.repo_root, default="codex"),
            engine=config.engine,
            holder_kind="codex-own-pr-daemon",
            ttl_seconds=int(
                os.environ.get(
                    "HSTACK_PR_WRITER_LEASE_TTL_SECONDS",
                    str(DEFAULT_TTL_SECONDS),
                )
            ),
            command="codex-own-pr-daemon launch_child",
            # Daemon process is itself long-lived; pass explicitly so a
            # future refactor that forks before this call records the
            # parent's PID rather than the ephemeral child's.
            owner_pid=os.getpid(),
        )
    except LeaseConflict as exc:
        logger.info(
            "Skipping PR #%d: writer lease held by another agent (%s)",
            pr_number,
            format_holder(exc.metadata),
        )
        return None
    except LeaseNotShared as exc:
        logger.warning("Skipping PR #%d until the next poll: %s", pr_number, exc)
        return None


def _launch_extra_instructions(config: DaemonConfig, pr_number: int) -> str:
    # Ultramerge per-PR detection — single source of truth is the
    # ``ultramerge`` LABEL on the PR. The daemon's ``--ultramerge``
    # flag (surfaced as ``OWN_PR_DAEMON_ULTRAMERGE=1`` in the env)
    # is the auto-labeler convenience: when set, the daemon labels
    # the PR before driving so subsequent cycles AND other daemons
    # see the same per-PR signal. The actual prompt-token injection
    # then keys on the label, not on the env var, so per-PR opt-in
    # via ``gh pr edit <pr> --add-label ultramerge`` works without
    # the daemon flag too.
    _extra = config.extra_instructions or ""
    _ultramerge_active = _seam()._pr_has_ultramerge_label(
        pr_number=pr_number, repo_root=config.repo_root
    )
    if (
        os.environ.get("OWN_PR_DAEMON_ULTRAMERGE") == "1"
        and not _ultramerge_active
    ):
        # Auto-label: best-effort, non-fatal. The prompt token is
        # appended ONLY when the durable PR label can be confirmed.
        _ultramerge_active = _apply_ultramerge_label(
            pr_number=pr_number, repo_root=config.repo_root
        )
    if _ultramerge_active:
        _extra = (_extra + " ultramerge").strip()
    return _extra


def _launch_child_or_release(
    config: DaemonConfig, pr_number: int, lease: PRWriterLease, launch_child: Callable[..., object], *,
    extra_instructions: str, launch_head_oid: str,
) -> object:
    """Spawn the child under ``lease``; on a launch failure release the lease, then re-raise."""
    try:
        return launch_child(
            pr_number=pr_number,
            repo_root=config.repo_root,
            state_dir=config.state_dir,
            extra_instructions=extra_instructions,
            codex_model=config.codex_model,
            launch_head_oid=launch_head_oid,
            engine=config.engine,
            writer_lease_token=lease.token if lease is not None else "",
        )
    except Exception:
        try:
            _seam().release_lease(
                repo_root=config.repo_root,
                pr_number=pr_number,
                token=lease.token,
            )
        except Exception as release_exc:
            logger.exception(
                "Failed to release PR #%d writer lease after child launch failure: %s",
                pr_number,
                release_exc,
            )
        raise


def _record_launch_state(
    config: DaemonConfig, pr_number: int, launch_fingerprint: str, launch_head_oid: str,
    pre_run_escalation_comment_published_at: str,
) -> None:
    # Persist the attempted fingerprint and pre-run escalation marker.
    # Successful preflight + spawn → reset ``preflight_refusal_count``:
    # the host is healthy enough to actually launch a child, so any
    # prior accumulation against the per-PR cap was transient. Without
    # this reset a slow drip of preflight refusals interleaved with
    # successes would eventually hit the cap and retire the PR despite
    # the host having recovered. hstack#338.
    state = read_pr_state(config.state_dir, pr_number)
    preserve_synthetic_anchor = _preserve_synthetic_anchor_for_launch_head(
        state, launch_head_oid
    )
    state.last_attempt_fingerprint = launch_fingerprint
    state.blocked_head_oid = launch_head_oid
    # Preserve only same-head synthetic anchors; a head change needs a
    # fresh reply window so stale replies cannot unblock the new block.
    if not preserve_synthetic_anchor:
        state.blocked_comment_published_at = pre_run_escalation_comment_published_at
        state.blocked_comment_floor_published_at = pre_run_escalation_comment_published_at
        state.blocked_comment_anchor_is_synthetic = False
    else:
        _advance_floor_to_pre_run_escalation(
            state, pre_run_escalation_comment_published_at
        )
    state.daemon_block_reason = ""
    state.preflight_refusal_count = 0
    write_pr_state(config.state_dir, pr_number, state)
