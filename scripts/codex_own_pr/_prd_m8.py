"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import sqlite3
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._ci_failure_classify import try_infra_rerun as ci_try_infra_rerun
from codex_own_pr._daemon_completion import (
    apply_child_outcome_to_state,
    child_log_user_decision_summary,
    compute_backoff,
    compute_claim_backoff,
    log_child_log_tail,
    post_claim_exhaustion_comment,
)
from codex_own_pr._daemon_launch import (
    record_launch_failure,
    record_preflight_refusal,
)
from codex_own_pr._daemon_step_back import maybe_intercept_step_back
from codex_own_pr._daemon_try_launch import launch_for_pr, try_launch_pr
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.child import (
    ChildOutcome,
)
from codex_own_pr.snapshots import (
    PRSnapshot,
)
from codex_own_pr.state import (
    PRState,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _try_launch_pr(self: PRDaemon, pr_number: int) -> None:
    try_launch_pr(
        config=self.config,
        pr_number=pr_number,
        children=self._children,
        check_cross_agent_pr_boundary=self._check_cross_agent_pr_boundary,
        direct_finish_owner_check=self._direct_finish_owner_check,
        has_active_child_runtime=_seam().has_active_child_runtime_for_pr,
        fetch_snapshot=_seam().fetch_snapshot,
        retire_terminal_pr=self._retire_terminal_pr,
        should_launch=self._should_launch,
        latest_escalation_comment=_seam().latest_escalation_comment,
        compute_fingerprint=_seam().compute_fingerprint,
        launch_for_pr=self._launch_for_pr,
        record_launch_failure=self._record_launch_failure,
        compute_backoff=self._compute_backoff,
        try_infra_rerun=self._try_infra_rerun_for_launch,
        maybe_intercept_step_back=self._maybe_intercept_step_back,
    )


def _maybe_intercept_step_back(
    self: PRDaemon,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
) -> str | None:
    """Wrapper around ``_daemon_step_back.maybe_intercept_step_back``.

    Wires in this daemon's ``_registry_daemon_id`` and delegates
    all I/O failure handling to the helper. Returns the same
    ``"step_back:<trigger>:<fp>"`` reason string on intercept, or
    ``None`` when no signal / any failure path.
    """
    return maybe_intercept_step_back(
        pr_number=pr_number,
        snapshot=snapshot,
        state=state,
        registry_daemon_id=self._registry_daemon_id,
    )


def _try_infra_rerun_for_launch(
    self: PRDaemon, snapshot: "PRSnapshot", state: "PRState"
) -> bool:
    """Phase 3d gate. Delegates to ``_ci_failure_classify.try_infra_rerun``
    with daemon-level wiring (lazy repo-slug resolver, registry-emit
    hook). Returns True iff the caller should SKIP the LLM launch
    this poll because an infra-class rerun (or cap escalation)
    fired.

    Slug resolution is passed as a callable so we don't spend a
    ``gh repo view`` round-trip on every poll — the resolver fires
    only after ``try_infra_rerun`` has confirmed there's a failing
    check that needs classification.
    """
    return ci_try_infra_rerun(
        pr_number=snapshot.number,
        snapshot=snapshot,
        state=state,
        config=self.config,
        repo_slug_resolver=self._cached_repo_slug,
        registry_emit=self._emit_ci_classification_event,
    )


def _cached_repo_slug(self: PRDaemon) -> str:
    """Lazily resolve the consumer repo's ``owner/name`` slug via gh.

    Cached on the PRDaemon instance for the daemon's lifetime after
    a successful non-empty lookup — the slug never changes for a
    running daemon (the slug only flips if the operator points the
    daemon at a different repo, which requires a restart). Lookup
    failures are not cached so a transient gh/auth/network failure
    cannot disable Phase 3d until daemon restart.
    """
    cached = getattr(self, "_repo_slug_cached", None)
    if cached is not None:
        return cached
    slug = _lookup_repo_slug(self)
    if slug:
        self._repo_slug_cached: str = slug
    return slug


def _lookup_repo_slug(self: PRDaemon) -> str:
    """One ``gh repo view`` lookup; every failure is logged and answers ``""`` (never cached)."""
    try:
        proc = subprocess.run(
            [gh_executable(), "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
            capture_output=True, text=True, check=False, cwd=self.config.repo_root, timeout=15.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        _seam().logger.warning(
            "could not resolve gh repo slug (%s) — "
            "Phase 3d CI-failure classifier disabled for this poll: %s",
            type(exc).__name__, exc,
        )
        return ""
    if proc.returncode != 0:
        _seam().logger.warning(
            "could not resolve gh repo slug (rc=%d) — "
            "Phase 3d CI-failure classifier disabled for this poll: %s",
            proc.returncode, (proc.stderr or "").strip()[:200],
        )
        return ""
    slug = (proc.stdout or "").strip()
    if not slug:
        _seam().logger.warning(
            "could not resolve gh repo slug: gh returned empty "
            "nameWithOwner — Phase 3d CI-failure classifier "
            "disabled for this poll",
        )
    return slug


def _emit_ci_classification_event(
    self: PRDaemon,
    *,
    pr_number: int,
    run_id: int,
    category: str,
    action: str,
    matched_signal: str | None,
    evidence_excerpt: str,
) -> None:
    """Phase 3d. Record a ci_classification registry event.

    Wraps ``Registry.record_ci_classification`` with the same
    best-effort error handling as the other registry-writing
    callsites on this class. A DB hiccup must not kill the
    daemon's poll loop.
    """
    if self._registry_daemon_id is None:
        return
    try:
        from hstack.registry import Registry

        Registry().record_ci_classification(
            daemon_id=self._registry_daemon_id,
            pr_number=pr_number,
            run_id=run_id,
            category=category,
            action=action,
            matched_signal=matched_signal,
            evidence_excerpt=evidence_excerpt,
        )
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        _seam().logger.warning(
            "registry: record_ci_classification failed (PR #%d "
            "run %d): %s: %s",
            pr_number, run_id, type(exc).__name__, exc,
        )


def _check_docker_vm_health(self: PRDaemon) -> tuple[bool, str]:
    # hstack#910: pass the daemon's state dir so the standalone
    # health probe can rate-limit the cache-relief attempt across
    # poll cycles (and across daemon restarts).
    return _seam()._check_docker_vm_health(state_dir=self.config.state_dir)


def _launch_for_pr(
    self: PRDaemon,
    pr_number: int,
    launch_fingerprint: str,
    launch_head_oid: str,
    pre_run_escalation_comment_published_at: str,
) -> None:
    launch_for_pr(
        config=self.config,
        pr_number=pr_number,
        launch_fingerprint=launch_fingerprint,
        launch_head_oid=launch_head_oid,
        pre_run_escalation_comment_published_at=pre_run_escalation_comment_published_at,
        children=self._children,
        check_docker_vm_health=self._check_docker_vm_health,
        record_preflight_refusal=self._record_preflight_refusal,
        launch_child=_seam().launch_child,
    )


def _record_launch_failure(
    self: PRDaemon,
    pr_number: int,
    launch_fingerprint: str,
    launch_head_oid: str,
    pre_run_escalation_comment_published_at: str,
) -> None:
    record_launch_failure(
        self.config.state_dir,
        self.config.interval,
        pr_number,
        launch_fingerprint,
        launch_head_oid,
        pre_run_escalation_comment_published_at,
    )


def _record_preflight_refusal(
    self: PRDaemon,
    pr_number: int,
    launch_fingerprint: str,
    launch_head_oid: str,
    pre_run_escalation_comment_published_at: str,
) -> None:
    record_preflight_refusal(
        self.config.state_dir,
        self.config.interval,
        pr_number,
        launch_fingerprint,
        launch_head_oid,
        pre_run_escalation_comment_published_at,
    )


def _on_child_completed(self: PRDaemon, pr_number: int, outcome: ChildOutcome) -> None:
    """Post-child: fetch snapshot, mutate state, log + persist.
    Snapshot I/O stays inline so test monkeypatches on the
    daemon-module names flow through; pure state mutation is
    delegated to ``apply_child_outcome_to_state``."""
    _seam().logger.info(
        "Child completed for PR #%d  exit=%d  runtime=%.0fs  reason=%s  log=%s",
        pr_number, outcome.exit_code, outcome.runtime_seconds, outcome.terminated_reason,
        outcome.log_path or "<no log path>",
    )
    log_child_log_tail(pr_number, outcome)

    state = _seam().read_pr_state(self.config.state_dir, pr_number)
    previous_blocked_comment_floor = state.blocked_comment_floor_published_at
    post_snapshot, post_fingerprint = _post_run_snapshot(pr_number, state.last_attempt_fingerprint)
    latest_escalation_published_at, latest_escalation_body = _latest_escalation(post_snapshot)
    child_log_decision_summary = child_log_user_decision_summary(
        outcome.log_path
    )

    apply_child_outcome_to_state(
        state=state,
        pr_number=pr_number,
        interval=self.config.interval,
        outcome=outcome,
        post_snapshot=post_snapshot,
        post_fingerprint=post_fingerprint,
        latest_escalation_published_at=latest_escalation_published_at,
        latest_escalation_body=latest_escalation_body,
        child_log_decision_summary=child_log_decision_summary,
        previous_blocked_comment_floor=previous_blocked_comment_floor,
        utc_now_iso=_seam()._utc_now_iso,
        post_claim_exhaustion=self._post_claim_exhaustion_comment,
    )
    _seam().write_pr_state(self.config.state_dir, pr_number, state)


def _compute_backoff(self: PRDaemon, state: PRState, interval: int) -> float:
    return compute_backoff(state, interval)


def _compute_claim_backoff(self: PRDaemon, state: PRState, interval: int) -> float:
    return compute_claim_backoff(state, interval)


def _post_claim_exhaustion_comment(self: PRDaemon, pr_number: int, streak: int) -> bool:
    return post_claim_exhaustion_comment(pr_number, streak)


def _post_run_snapshot(pr_number: int, fallback_fingerprint: str) -> tuple[PRSnapshot | None, str]:
    """The post-run snapshot and its fingerprint; a failed fetch keeps the previous attempt's fingerprint."""
    try:
        post_snapshot: PRSnapshot | None = _seam().fetch_snapshot(pr_number)
        post_fingerprint = _seam().compute_fingerprint(post_snapshot)
    except Exception as exc:
        _seam().logger.warning("Failed to fetch post-run snapshot for PR #%d: %s", pr_number, exc)
        post_fingerprint = fallback_fingerprint
        post_snapshot = None
    return post_snapshot, post_fingerprint


def _latest_escalation(post_snapshot: PRSnapshot | None) -> tuple[str, str]:
    """``(published_at, body)`` of the latest escalation on the post-run snapshot, or two empty strings."""
    if post_snapshot is not None:
        escalation = _seam().latest_escalation_comment(post_snapshot)
        if escalation is not None:
            return escalation
    return "", ""
