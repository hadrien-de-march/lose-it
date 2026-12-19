"""Infra-failure rerun, retry-cap escalation and classification events (split out of
_ci_failure_classify, which re-exports these names; #1489).
"""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._ci_retry_state import (
    _INFRA_CAP_HEADLINE,
    RegistryEmitCallable,
    _clear_ci_infra_retry_state,
    _retry_count,
    _utc_now_iso,
)
from codex_own_pr.snapshots import (
    PRSnapshot,
    has_decided_sentinel_after,
)
from codex_own_pr.state import DaemonConfig, PRState

if TYPE_CHECKING:
    from hstack.registry.ci_failure_classifier import (
        FailureClassification,
        GhRunner,
    )

logger = logging.getLogger("codex_own_pr.daemon")


def _seam() -> ModuleType:
    """``codex_own_pr._ci_failure_classify``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._ci_failure_classify")


@dataclass(frozen=True)
class _InfraRerun:
    """The one infra-classified failed run ``try_infra_rerun`` is acting on."""

    pr_number: int
    run_id: int
    repo_slug: str
    cap: int
    is_cancel: bool
    classification: FailureClassification


def _effective_repo_slug(repo_slug: str | None, repo_slug_resolver: Callable[[], str] | None) -> str:
    if repo_slug is not None and repo_slug:
        return repo_slug
    if repo_slug_resolver is not None:
        return repo_slug_resolver()
    return ""


def _slug_unresolvable_outcome(pr_number: int, snapshot: PRSnapshot, state: PRState, config: DaemonConfig) -> bool:
    """Keep an unanswered infra-cap escalation blocking; otherwise fall back to normal CI_FAILED handling."""
    if not (
        state.ci_infra_cap_comment_posted
        and state.blocked_on_user_decision
        and _INFRA_CAP_HEADLINE in state.blocked_comment_summary
    ):
        _clear_ci_infra_retry_state(state, clear_user_decision_block=False)
        return False
        # hstack#943: declarative ``DECIDED:`` sentinel takes
        # precedence over the existing reply heuristic — both
        # consumers (the codex daemon classifier here and the
        # SessionStart hook) read the same explicit signal so
        # their definitions of "settled" cannot drift.
    if (
        state.blocked_comment_published_at
        and has_decided_sentinel_after(
            snapshot,
            state.blocked_comment_published_at,
        )
    ):
        _clear_ci_infra_retry_state(state)
        logger.info(
            "PR #%d CI_FAILED_INFRA cap escalation cleared by a "
            "DECIDED: sentinel (slug-unresolvable path); "
            "letting standard CI_FAILED handling proceed",
            pr_number,
        )
        return False
    if _cap_escalation_has_reply(snapshot, state, config):
        _clear_ci_infra_retry_state(state)
        return False
    return True


def _cap_escalation_has_reply(snapshot: PRSnapshot, state: PRState, config: DaemonConfig) -> bool:
    return bool(
        state.blocked_comment_published_at
        and config.owner_login
        and _seam().has_external_response_after(
            snapshot,
            state.blocked_comment_published_at,
            owner_login=config.owner_login,
        )
    )


def _classify_failed_run(
    pr_number: int, failed_run_id: int, repo_slug: str, classifier_runner: GhRunner | None
) -> FailureClassification | None:
    """The classifier's verdict on the failed run; ``None`` (logged) when the classifier is not installed."""
    # Lazy import so the codex daemon's top-level ``import
    # codex_own_pr`` chain doesn't drag in ``hstack.registry`` until
    # we actually need to classify. Lets the codex daemon load
    # cleanly even when the runtime hstack package is older than the
    # release that introduced ``ci_failure_classifier`` — the import
    # fires only after we've already proven there's a failing check
    # to classify, so a missing classifier degrades to "no rerun"
    # via the ImportError fallback below rather than blowing up the
    # whole daemon at startup.
    try:
        from hstack.registry.ci_failure_classifier import classify
    except ImportError as exc:
        logger.warning(
            "PR #%d CI failure classifier unavailable (%s) — falling "
            "back to legacy CI_FAILED behavior. Install/upgrade hstack "
            "to enable Phase 3d infra-class rerun.",
            pr_number, exc,
        )
        return None
    return classify(
        run_id=failed_run_id,
        repo=repo_slug,
        runner=classifier_runner,
    )


def _handle_infra_cap(
    rerun: _InfraRerun, snapshot: PRSnapshot, state: PRState, config: DaemonConfig,
    registry_emit: RegistryEmitCallable | None,
) -> bool:
    # Cap reached. Escalate via PR comment ONCE; do NOT rerun.
    # ``ci_infra_cap_comment_posted`` dedups the USER DECISION
    # REQUIRED comment so we don't re-post it on every subsequent
    # poll while the runner stays broken (the codex counterpart to
    # the bash daemon's ``ci-infra-cap-comment-<pr>`` marker file).
    # The registry event is likewise emitted only on the one
    # successful post. On post failure the flag stays False so the
    # next poll retries; the caller still SKIPs the launch (return
    # True) because we are at cap regardless.
    pr_number = rerun.pr_number
    escalation_open = state.ci_infra_cap_comment_posted and state.blocked_on_user_decision
    if (
        escalation_open
        and state.blocked_comment_published_at
        and has_decided_sentinel_after(snapshot, state.blocked_comment_published_at)
    ):
        # hstack#943: declarative ``DECIDED:`` sentinel resolves
        # the cap escalation ahead of the legacy reply heuristic
        # so both consumers (this classifier + the SessionStart
        # hook) agree on "settled".
        _clear_ci_infra_retry_state(state)
        logger.info("PR #%d CI_FAILED_INFRA cap escalation cleared by a DECIDED: sentinel; "
                    "letting standard CI_FAILED handling proceed", pr_number)
        return False
    if escalation_open and _cap_escalation_has_reply(snapshot, state, config):
        _clear_ci_infra_retry_state(state)
        logger.info("PR #%d CI_FAILED_INFRA cap escalation has an operator reply; "
                    "letting standard CI_FAILED handling proceed", pr_number)
        return False
    if not state.ci_infra_cap_comment_posted:
        _post_infra_cap_escalation(rerun, snapshot, state, config, registry_emit)
    return True


def _post_infra_cap_escalation(
    rerun: _InfraRerun, snapshot: PRSnapshot, state: PRState, config: DaemonConfig,
    registry_emit: RegistryEmitCallable | None,
) -> None:
    body = _format_cap_escalation_body(
        pr_number=rerun.pr_number, run_id=rerun.run_id, classification=rerun.classification, cap=rerun.cap,
        repo_slug=rerun.repo_slug, is_cancel=rerun.is_cancel,
    )
    # hstack#939: use the GitHub-side ``created_at`` returned
    # from the post as the "blocked since" anchor. Capturing
    # a local clock anchor BEFORE the network call (the old
    # pattern) left a window in which a collaborator comment
    # posted during the post-window would be misclassified
    # as a reply and silently clear ``blocked_on_user_decision``.
    posted, posted_at = _seam()._gh_post_pr_comment(
        pr_number=rerun.pr_number, repo_root=config.repo_root, repo_slug=rerun.repo_slug, body=body
    )
    if not posted:
        logger.warning("PR #%d CI_FAILED_INFRA at cap (%d/%d) but escalation post failed; will retry next poll. "
                       "run=%s", rerun.pr_number, _retry_count(state, rerun.is_cancel), rerun.cap, rerun.run_id)
        return
    # Fall back to local clock ONLY when the API response
    # omitted ``created_at`` (already logged in
    # ``_gh_post_pr_comment``). The fallback re-introduces
    # the hstack#939 race for that one comment, but only
    # if GitHub's response format changes — preferable to
    # leaving the anchor empty and letting a stale-from-
    # the-past comment satisfy ``has_external_response_after``.
    _record_cap_escalation(state, snapshot, body=body, anchor=posted_at or _utc_now_iso(), synthetic=not posted_at)
    logger.warning(
        "PR #%d CI_FAILED_INFRA cap reached (%d/%d) — "
        "escalated; signal=%s run=%s",
        rerun.pr_number, _retry_count(state, rerun.is_cancel), rerun.cap,
        rerun.classification.matched_signal, rerun.run_id,
    )
    _emit_ci_classification_event(
        registry_emit=registry_emit, pr_number=rerun.pr_number, run_id=rerun.run_id,
        action="escalate_infra_cap", classification=rerun.classification,
    )


def _record_cap_escalation(state: PRState, snapshot: PRSnapshot, *, body: str, anchor: str, synthetic: bool) -> None:
    state.ci_infra_cap_comment_posted = True
    state.blocked_on_user_decision = True
    state.blocked_comment_published_at = anchor
    state.blocked_comment_floor_published_at = anchor
    state.blocked_comment_anchor_is_synthetic = synthetic
    state.blocked_comment_summary = body
    state.blocked_head_oid = snapshot.head_oid


def _count_without_rerun(rerun: _InfraRerun, state: PRState) -> None:
    # Paranoid mode: we DID classify (above) and counted this
    # attempt, but we do NOT invoke ``gh run rerun``. Matches the
    # bash daemon's ``_drive_pr_ci_failed_infra`` RERUN_DISABLED
    # branch and the documented "classify but never rerun"
    # contract: the operator gets infra-classification logging as a
    # diagnostic aid without auto-rerun. We still return True so the
    # caller skips the LLM launch — the failure is a known infra
    # blip, not a code break to diagnose.
    state.ci_infra_reran_run_id = 0
    state.ci_infra_reran_run_attempt = 0
    state.ci_infra_reran_at = ""
    logger.info(
        "PR #%d CI_FAILED_INFRA: HSTACK_DAEMON_INFRA_RERUN_DISABLED=1 — "
        "classified as infra (signal=%s, run=%s) but NOT invoking gh run "
        "rerun; infra-count=%d/%d",
        rerun.pr_number, rerun.classification.matched_signal, rerun.run_id,
        _retry_count(state, rerun.is_cancel), rerun.cap,
    )


def _rerun_infra_failure(rerun: _InfraRerun, state: PRState, config: DaemonConfig) -> None:
    """Re-run the failed run (or, with HSTACK_DAEMON_INFRA_RERUN_DISABLED=1, only count it)."""
    if os.environ.get("HSTACK_DAEMON_INFRA_RERUN_DISABLED", "0") == "1":
        _count_without_rerun(rerun, state)
        return
    view_state = _seam()._gh_run_view_state(run_id=rerun.run_id, repo_root=config.repo_root, repo_slug=rerun.repo_slug)
    rerun_attempt = view_state[2] if view_state is not None else 0
    # A cancelled_no_failure run has NO failed jobs for ``--failed`` to
    # target (the supersede cancelled them all), so re-run the whole run;
    # every other infra signal re-runs only its failed jobs (#1251 OPTION A).
    rerun_fn = _seam()._gh_run_rerun_all if rerun.is_cancel else _seam()._gh_run_rerun_failed
    if not rerun_fn(run_id=rerun.run_id, repo_root=config.repo_root, repo_slug=rerun.repo_slug):
        logger.warning(
            "PR #%d CI_FAILED_INFRA: gh run rerun failed for run %s "
            "(signal=%s); will retry next cycle",
            rerun.pr_number, rerun.run_id, rerun.classification.matched_signal,
        )
        return
    state.ci_infra_reran_run_id = rerun.run_id
    state.ci_infra_reran_run_attempt = rerun_attempt
    state.ci_infra_reran_at = _utc_now_iso()
    logger.info(
        "PR #%d CI_FAILED_INFRA: re-ran failed jobs of run %s "
        "(signal=%s); infra-count=%d/%d",
        rerun.pr_number, rerun.run_id, rerun.classification.matched_signal,
        _retry_count(state, rerun.is_cancel), rerun.cap,
    )


def _emit_ci_classification_event(
    *,
    registry_emit: RegistryEmitCallable | None,
    pr_number: int,
    run_id: int,
    action: str,
    classification: FailureClassification,
) -> None:
    if registry_emit is None:
        return
    try:
        registry_emit(
            pr_number=pr_number,
            run_id=run_id,
            category=classification.category,
            action=action,
            matched_signal=classification.matched_signal,
            evidence_excerpt=classification.evidence_excerpt,
        )
    except Exception as exc:
        # Registry visibility is best-effort; don't let a DB hiccup
        # propagate up into the daemon's launch path.
        logger.warning(
            "registry ci_classification emit failed for PR #%s: %s",
            pr_number, exc,
        )


def _format_cap_escalation_body(
    *,
    pr_number: int,
    run_id: int,
    classification: FailureClassification,
    cap: int,
    repo_slug: str,
    is_cancel: bool = False,
) -> str:
    signal = classification.matched_signal or "unknown"
    run_url = f"https://github.com/{repo_slug}/actions/runs/{run_id}"
    if is_cancel:
        diagnosis, action2, cap_knob = _cancel_cap_parts(cap=cap, signal=signal, run_id=run_id)
    else:
        diagnosis, action2, cap_knob = _infra_cap_parts(cap=cap, signal=signal, run_id=run_id, repo_slug=repo_slug)
    return (
        f"USER DECISION REQUIRED: PR #{pr_number} {_INFRA_CAP_HEADLINE}\n\n"
        f"{diagnosis}\n\n"
        f"Recommended action:\n"
        f"1. Inspect the failing run at {run_url}.\n"
        f"{action2}"
        f"3. If the failures are NOT actually re-runnable (classifier false "
        f"positive), reply on this PR and the daemon will route the next failure "
        f"through the standard LLM-driven CI_FAILED path on the next poll.\n\n"
        f"Cap is configurable via `{cap_knob}`; set "
        f"`HSTACK_DAEMON_INFRA_RERUN_DISABLED=1` to disable auto-rerun entirely."
    )


def _cancel_cap_parts(*, cap: int, signal: str, run_id: int) -> tuple[str, str, str]:
    # hstack#1251 OPTION A: a recurring cancelled_no_failure is most likely a
    # genuine workflow TIMEOUT (a hung/slow test), not a transient supersede.
    # Name the DEDICATED cancel cap env var, not the infra one.
    diagnosis = (
        f"The codex daemon has re-run this cancelled run {cap} consecutive "
        f"time(s) and it keeps coming back **cancelled with no genuine "
        f"failure** (signal: `{signal}`, run-id: {run_id}). A run that was "
        f"cancelled by a one-off concurrency supersede passes on the first "
        f"re-run, so a persistent cancel is most likely a real workflow "
        f"**timeout** (a hung / too-slow test) rather than a supersede."
    )
    action2 = (
        "2. Inspect the run for a hung or timed-out job; fix the slow/hung "
        "test (or raise the job ``timeout-minutes``), then push.\n"
    )
    return diagnosis, action2, "HSTACK_DAEMON_CANCEL_RERUN_CAP"


def _infra_cap_parts(*, cap: int, signal: str, run_id: int, repo_slug: str) -> tuple[str, str, str]:
    diagnosis = (
        f"The codex daemon has auto-re-run failed CI jobs {cap} consecutive "
        f"time(s) and the latest failure is still classified as "
        f"**infra-cause** (signal: `{signal}`, run-id: {run_id}). This "
        f"pattern suggests a persistently broken runner / host environment "
        f"rather than a transient blip."
    )
    action2 = (
        f"2. If a self-hosted runner is offline / out of disk / out of "
        f"memory, repair it and then `gh run rerun --failed {run_id} --repo "
        f"{repo_slug}` once manually so the daemon clears the counter.\n"
    )
    return diagnosis, action2, "HSTACK_DAEMON_INFRA_RETRY_CAP"
