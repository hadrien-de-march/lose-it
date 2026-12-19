"""Phase 3d. Pre-launch INFRA-class CI-failure detection for the codex
own-pr daemon.

When ``try_launch_pr`` would otherwise spawn a codex child on a PR
whose pre-review CI failed for an infra cause (ENOSPC, runner offline,
queue eviction, pre-test setup-step failure), this module's
``try_infra_rerun`` re-runs the failed jobs via ``gh run rerun
--failed`` and tells the caller to SKIP the launch this cycle. CODE-
class and UNCERTAIN classifications return False — the caller falls
through to today's launch path (the /own-pr prompt then diagnoses the
real code-level failure).

A per-PR infra-retry counter on ``PRState.ci_infra_retry_count``
caps auto-rerun attempts at ``$HSTACK_DAEMON_INFRA_RETRY_CAP``
(default 5). At cap, the daemon posts ``USER DECISION REQUIRED`` on
the PR thread and stops auto-rerunning until the operator either
repairs the runner or signals the failure isn't actually infra. The
counter resets to 0 whenever the snapshot's pre-review checks no
longer show failures (CI made progress past the gate) or the
classifier comes back ``code`` / ``uncertain`` (the failure shape
changed). ``PRState.ci_infra_reran_run_id`` and
``PRState.ci_infra_reran_run_attempt`` remember the run/attempt most
recently submitted to GitHub so the next poll does not re-rerun the
same in-flight attempt.

This module is the codex counterpart to the bash daemon's
``_drive_pr_ci_failed_infra`` in ``claude-own-pr-daemon.sh``. Both
share the classification engine at
``hstack.registry.ci_failure_classifier.classify``.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from typing import TYPE_CHECKING

from codex_own_pr._ci_infra_cap import _classify_failed_run as _classify_failed_run
from codex_own_pr._ci_infra_cap import _effective_repo_slug as _effective_repo_slug
from codex_own_pr._ci_infra_cap import _emit_ci_classification_event as _emit_ci_classification_event
from codex_own_pr._ci_infra_cap import _format_cap_escalation_body as _format_cap_escalation_body
from codex_own_pr._ci_infra_cap import _handle_infra_cap as _handle_infra_cap
from codex_own_pr._ci_infra_cap import _InfraRerun as _InfraRerun
from codex_own_pr._ci_infra_cap import _rerun_infra_failure as _rerun_infra_failure
from codex_own_pr._ci_infra_cap import _slug_unresolvable_outcome as _slug_unresolvable_outcome
from codex_own_pr._ci_rerun_probe import _gh_run_view_payload as _gh_run_view_payload
from codex_own_pr._ci_rerun_probe import _run_gh_rerun as _run_gh_rerun
from codex_own_pr._ci_rerun_probe import _same_run_rerun_still_pending as _same_run_rerun_still_pending
from codex_own_pr._ci_retry_state import _CANCEL_RERUN_SIGNAL as _CANCEL_RERUN_SIGNAL
from codex_own_pr._ci_retry_state import _DEFAULT_CANCEL_RERUN_CAP as _DEFAULT_CANCEL_RERUN_CAP
from codex_own_pr._ci_retry_state import _DEFAULT_INFRA_RETRY_CAP as _DEFAULT_INFRA_RETRY_CAP
from codex_own_pr._ci_retry_state import RegistryEmitCallable as RegistryEmitCallable
from codex_own_pr._ci_retry_state import _bump_retry_count as _bump_retry_count
from codex_own_pr._ci_retry_state import _clear_ci_infra_retry_state as _clear_ci_infra_retry_state
from codex_own_pr._ci_retry_state import _effective_retry_cap as _effective_retry_cap
from codex_own_pr._ci_retry_state import _extract_failed_run_id as _extract_failed_run_id
from codex_own_pr._ci_retry_state import _retry_count as _retry_count
from codex_own_pr._ci_retry_state import _utc_now_iso as _utc_now_iso
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.snapshots import (
    PRSnapshot,
)

# Seams: tests monkeypatch these names on this module; moved code looks them up here (#1489).
from codex_own_pr.snapshots import has_external_response_after as has_external_response_after
from codex_own_pr.state import DaemonConfig, PRState

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.

if TYPE_CHECKING:
    from hstack.registry.ci_failure_classifier import (
        GhRunner,
    )

logger = logging.getLogger("codex_own_pr.daemon")


def _gh_run_view_state(
    *, run_id: int, repo_root: str, repo_slug: str
) -> tuple[str, str, int] | None:
    """Return ``(status, conclusion, attempt)`` for a workflow run.

    ``None`` means the run state is not visible. Callers fail closed on
    duplicate reruns: if we cannot prove the last rerun attempt has
    completed and failed again, we do not submit another rerun for the
    same run id.
    """
    payload = _gh_run_view_payload(run_id=run_id, repo_root=repo_root, repo_slug=repo_slug)
    if payload is None:
        return None
    attempt_raw = payload.get("attempt") or 0
    try:
        attempt = int(attempt_raw)
    except (TypeError, ValueError):
        attempt = 0
    return (
        str(payload.get("status") or "").lower(),
        str(payload.get("conclusion") or "").lower(),
        attempt,
    )


def _gh_run_rerun_failed(
    *, run_id: int, repo_root: str, repo_slug: str
) -> bool:
    """Re-run only the FAILED jobs of a run (``gh run rerun <id> --failed``).
    Used for infra signals whose failure is a specific failed step."""
    return _run_gh_rerun(
        run_id=run_id, repo_root=repo_root, repo_slug=repo_slug, only_failed=True
    )


def _gh_run_rerun_all(
    *, run_id: int, repo_root: str, repo_slug: str
) -> bool:
    """Re-run ALL jobs of a run (``gh run rerun <id>``, no ``--failed``).

    Used for a ``cancelled_no_failure`` run (hstack#1251 OPTION A): a concurrency
    supersede cancelled EVERY job, so there are no FAILED jobs for ``--failed`` to
    target — re-running the whole run is what actually starts the replacement run."""
    return _run_gh_rerun(
        run_id=run_id, repo_root=repo_root, repo_slug=repo_slug, only_failed=False
    )


def _gh_post_pr_comment(
    *, pr_number: int, repo_root: str, repo_slug: str, body: str
) -> tuple[bool, str]:
    """Post a top-level PR comment.

    Returns ``(True, created_at_iso)`` on success and ``(False, "")``
    on failure. ``created_at_iso`` is the GitHub-side timestamp the
    comment was actually created at — NOT a locally-captured anchor
    around the call.

    hstack#939: posting via ``gh api repos/<owner>/<repo>/issues/<pr>/
    comments`` (instead of ``gh pr comment``) gives us the created
    comment JSON, including ``created_at``. Using that timestamp as
    the "blocked since" anchor eliminates a race where a collaborator
    comment posted DURING the network window (after the local clock
    snapshot but before GitHub records the escalation) would be
    misclassified as a reply to the escalation and silently clear
    ``blocked_on_user_decision``.

    Failures are logged at WARNING; the caller treats failure as
    "will retry next poll" — the counter is NOT incremented past cap
    on failure, so the escalation comment will be retried on
    subsequent polls until it succeeds.
    """
    if "/" not in repo_slug:
        logger.warning("gh api pr comment for PR #%s: repo_slug %r is not an owner/name form", pr_number, repo_slug)
        return (False, "")
    try:
        proc = subprocess.run(
            [gh_executable(), "api", "-X", "POST", f"repos/{repo_slug}/issues/{pr_number}/comments",
             "-f", f"body={body}"],
            capture_output=True, text=True, check=False,
            cwd=repo_root, timeout=30.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            "gh api pr comment for PR #%s failed (%s): %s",
            pr_number, type(exc).__name__, exc,
        )
        return (False, "")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:200]
        logger.warning(
            "gh api pr comment for PR #%s rc=%s: %s",
            pr_number, proc.returncode, detail,
        )
        return (False, "")
    return (True, _posted_comment_created_at(pr_number, proc.stdout))


def _posted_comment_created_at(pr_number: int, stdout: str | None) -> str:
    # Parse the returned comment JSON to get the GitHub-side created_at.
    # Fall back to "" (caller will treat as "no timestamp yet" and the
    # next poll will recompute) rather than synthesizing one.
    try:
        comment = json.loads(stdout or "{}")
    except (TypeError, ValueError) as exc:
        logger.warning(
            "gh api pr comment for PR #%s returned non-JSON stdout: %s",
            pr_number, exc,
        )
        return ""
    created_at = str(comment.get("created_at") or "").strip()
    if not created_at:
        logger.warning(
            "gh api pr comment for PR #%s succeeded but response had no "
            "created_at field; falling back to no anchor (next poll will "
            "compute from a current-SHA verdict-aware probe). hstack#939.",
            pr_number,
        )
    return created_at


def try_infra_rerun(
    *, pr_number: int, snapshot: PRSnapshot, state: PRState, config: DaemonConfig,
    repo_slug: str | None = None, repo_slug_resolver: Callable[[], str] | None = None,
    registry_emit: RegistryEmitCallable | None = None, classifier_runner: GhRunner | None = None,
    cap: int | None = None,
) -> bool:
    """Phase 3d. Returns True iff the caller should SKIP the normal
    launch path because we already handled the PR via auto-rerun /
    escalation.

    On True-return one of these happens:

    * ``state.ci_infra_retry_count`` is incremented and ``gh run rerun
      --failed`` is invoked (under cap, normal mode).
    * ``state.ci_infra_retry_count`` is incremented and ``gh run rerun
      --failed`` is SKIPPED (under cap, ``HSTACK_DAEMON_INFRA_RERUN_DISABLED=1``).
    * A USER DECISION REQUIRED comment is posted on the PR (at cap).

    A ``ci_classification`` registry event is emitted via
    ``registry_emit`` (when provided) in all three cases so the
    dashboard can surface rerun patterns.

    On False-return: ``ci_infra_retry_count`` is reset to 0 (the PR
    is no longer in an infra-failure state) and the caller proceeds
    with the normal launch path.

    The state mutations apply directly to the passed ``state``
    object; the CALLER persists via ``write_pr_state`` to keep this
    helper's filesystem footprint zero (matches the rest of
    ``_daemon_try_launch``'s in-place state-mutation pattern).
    """
    failed_run_id = _extract_failed_run_id(snapshot)
    if failed_run_id is None:
        # No failing pre-review check → CI made it past the gate.
        # Reset infra counter for a fresh budget on the next blip.
        _clear_ci_infra_retry_state(state)
        return False

    # Resolve the slug lazily — only after we know there's actually a
    # failing check to classify, so PRs with passing CI never spend a
    # ``gh repo view`` round-trip just to check.
    effective_slug = _effective_repo_slug(repo_slug, repo_slug_resolver)
    if not effective_slug:
        # Slug unresolvable → can't classify, can't rerun. If an infra-cap
        # escalation is already blocking the PR, preserve it across this
        # transient repo/auth failure; otherwise the daemon could launch
        # normal CI_FAILED handling before an operator replied.
        return _slug_unresolvable_outcome(pr_number, snapshot, state, config)

    classification = _classify_failed_run(pr_number, failed_run_id, effective_slug, classifier_runner)
    if classification is None:
        return False
    if classification.category != "infra":
        # CODE or UNCERTAIN: the current failure is not infra. Reset
        # the infra counter so a future infra blip on this same PR
        # gets a fresh cap budget.
        _clear_ci_infra_retry_state(state)
        return False

    effective_cap = _effective_retry_cap(classification.matched_signal, cap)
    # hstack#1251 OPTION A: a ``cancelled_no_failure`` run counts against the
    # DEDICATED ``ci_cancel_rerun_count`` budget (tight cap), keeping it separate
    # from the 5x ``ci_infra_retry_count`` budget for other infra signals.
    is_cancel = classification.matched_signal == _CANCEL_RERUN_SIGNAL
    rerun = _InfraRerun(pr_number, failed_run_id, effective_slug, effective_cap, is_cancel, classification)
    return _act_on_infra_failure(rerun, snapshot, state, config, registry_emit)


def _act_on_infra_failure(
    rerun: _InfraRerun, snapshot: PRSnapshot, state: PRState, config: DaemonConfig,
    registry_emit: RegistryEmitCallable | None,
) -> bool:
    """Skip a still-pending rerun, escalate at the cap, otherwise count and re-run; True = skip launch."""
    if _same_run_rerun_still_pending(
        pr_number=rerun.pr_number, run_id=rerun.run_id, state=state, repo_root=config.repo_root,
        repo_slug=rerun.repo_slug,
    ):
        return True
    if _retry_count(state, rerun.is_cancel) >= rerun.cap:
        return _handle_infra_cap(rerun, snapshot, state, config, registry_emit)
    _bump_retry_count(state, rerun.is_cancel)
    _rerun_infra_failure(rerun, state, config)
    _emit_ci_classification_event(
        registry_emit=registry_emit, pr_number=rerun.pr_number, run_id=rerun.run_id, action="rerun_infra",
        classification=rerun.classification,
    )
    return True


