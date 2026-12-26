"""Step-back interception for the codex own-pr daemon.

Mirrors the bash claude daemon's ``_step_back_classify`` +
``_handle_step_back_required`` path: when the current head SHA's
``## Agent Review`` verdict triggers a flip-flop (same fingerprint
across rounds, or a (file, line) finding contradicting itself
between cycles N and N-2), the daemon posts a ``USER DECISION
REQUIRED`` comment AND marks the PR blocked, instead of spawning
another iteration on the parent branch.

Fired from ``try_launch_pr`` BEFORE the daemon-orchestrated defer
dispatch. Step-back is the strongest signal — when a verdict is
flip-flopping, no amount of further iteration (or even deferral) is
right; the PR needs a redesign. The policy is "Step-Back Discipline"
(hstack, docs/agent-rules/step-back-discipline.md).

Side effects on signal:

* ``gh pr comment <pr> --body <rendered>`` (via the injected
  ``post_comment`` callable so tests can stub it).
* ``Registry.record_verdict`` (idempotent per SHA).
* ``Registry.mark_pr_blocked(on_user_decision=True)``.
* ``state.blocked_on_user_decision = True`` and
  ``state.blocked_head_oid = snapshot.head_oid`` — caller is expected
  to ``write_pr_state`` after we return.

Best-effort: every failure path logs + returns ``None`` so the
caller falls through to the existing FAIL → launch path. Step-back
is an optimisation, FAIL is still safe.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from typing import TYPE_CHECKING

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import PRState

if TYPE_CHECKING:
    from hstack.registry import Registry
    from hstack.registry.step_back_detector import StepBackSignal

__all__ = [
    "default_post_step_back_comment",
    "find_current_sha_verdict_body",
    "maybe_intercept_step_back",
]

logger = logging.getLogger(__name__)

_VERDICT_HEADER = "## Agent Review"


def maybe_intercept_step_back(
    *,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
    registry_daemon_id: int | None,
    registry: Registry | None = None,
    post_comment: Callable[[int, str], bool] | None = None,
) -> str | None:
    """Return ``"step_back:<trigger>:<fp>"`` if intercepted, else ``None``.

    Caller's contract on a non-None return: do NOT launch the child;
    persist ``state`` so the next poll's classifier sees the new
    blocked flags.
    """
    from hstack.registry import Registry

    if registry_daemon_id is None:
        # No registry → no history → no flip-flop signal possible.
        return None
    if registry is None:
        registry = Registry()

    signal = _record_and_detect(
        registry=registry, registry_daemon_id=registry_daemon_id, pr_number=pr_number, snapshot=snapshot
    )
    if signal is None:
        return None
    if not _post_user_decision_comment(pr_number, signal, post_comment):
        # Without the comment the operator has no visibility, so refuse
        # to mark blocked + return None. The next poll re-detects and
        # re-attempts the post. Better to loop on the gh failure than
        # to silently mark blocked while the PR thread shows nothing.
        return None
    return _escalate_step_back(
        registry, registry_daemon_id=registry_daemon_id, pr_number=pr_number,
        snapshot=snapshot, state=state, signal=signal,
    )


def _escalate_step_back(
    registry: Registry,
    *,
    registry_daemon_id: int,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
    signal: StepBackSignal,
) -> str:
    """Mark the PR blocked once the USER DECISION comment is posted; return the intercept reason."""
    reason = f"step_back:{signal.trigger}:{signal.fp}"
    _mark_blocked_best_effort(registry, registry_daemon_id=registry_daemon_id, pr_number=pr_number, reason=reason)
    state.blocked_on_user_decision = True
    state.blocked_head_oid = snapshot.head_oid
    logger.info(
        "PR #%d: STEP_BACK escalated trigger=%s fp=%s — no LLM launch",
        pr_number,
        signal.trigger,
        signal.fp,
    )
    return reason


def _record_and_detect(
    *, registry: Registry, registry_daemon_id: int, pr_number: int, snapshot: PRSnapshot
) -> StepBackSignal | None:
    """Record the current head's verdict in the registry and ask the detector for a flip-flop signal."""
    from hstack.registry.step_back_detector import detect as detect_step_back
    from hstack.registry.verdict_fingerprint import parse_verdict_body

    verdict_body = find_current_sha_verdict_body(snapshot)
    if verdict_body is None:
        return None
    parsed = parse_verdict_body(verdict_body)
    if parsed is None:
        return None

    try:
        registry.record_verdict(daemon_id=registry_daemon_id, pr_number=pr_number, parsed=parsed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("PR #%d: step_back record_verdict failed: %s: %s", pr_number, type(exc).__name__, exc)
        return None

    return detect_step_back(registry=registry, pr_number=pr_number, current_parsed=parsed)


def _post_user_decision_comment(
    pr_number: int, signal: StepBackSignal, post_comment: Callable[[int, str], bool] | None
) -> bool:
    """Post the USER DECISION REQUIRED body; False (logged) when the post raised or reported failure."""
    from hstack.registry.step_back_comment import render_user_decision_required_body

    body = render_user_decision_required_body(signal, pr_number=pr_number)
    if post_comment is None:
        post_comment = default_post_step_back_comment
    posted = False
    try:
        posted = post_comment(pr_number, body)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "PR #%d: step_back post_comment raised %s: %s",
            pr_number,
            type(exc).__name__,
            exc,
        )
    if not posted:
        logger.error(
            "PR #%d: step_back comment post failed (trigger=%s fp=%s); "
            "NOT marking blocked — returning None so the next poll "
            "re-attempts the post. Without the comment the operator has "
            "no visibility; looping on gh failure beats silently blocking.",
            pr_number,
            signal.trigger,
            signal.fp,
        )
    return posted


def _mark_blocked_best_effort(registry: Registry, *, registry_daemon_id: int, pr_number: int, reason: str) -> None:
    try:
        registry.mark_pr_blocked(
            daemon_id=registry_daemon_id,
            pr_number=pr_number,
            reason=reason,
            on_user_decision=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "PR #%d: step_back registry mark_pr_blocked failed: %s: %s",
            pr_number,
            type(exc).__name__,
            exc,
        )


def find_current_sha_verdict_body(snapshot: PRSnapshot) -> str | None:
    """Most-recent ``## Agent Review`` comment whose body embeds
    ``snapshot.head_oid``. ``None`` when no such comment exists yet
    (e.g. the workflow has fired but not posted yet — the
    REVIEW_PENDING_CURRENT_SHA case).

    Returns the BODY string, ready to feed to ``parse_verdict_body``.
    Iterates oldest-first per gh's API ordering; the final assigned
    value wins so we get the most recent match.
    """
    head_oid = snapshot.head_oid or ""
    if not head_oid:
        return None
    latest: str | None = None
    for comment in snapshot.comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        if _VERDICT_HEADER not in body:
            continue
        if head_oid not in body:
            continue
        latest = body
    return latest


def default_post_step_back_comment(pr_number: int, body: str) -> bool:
    """``gh pr comment`` wrapper used when the caller does not inject
    a custom poster. Lives here (not in ``_gh_cli``) because it carries
    step-back-specific logging + timeout that would otherwise leak
    into a general-purpose helper.
    """
    try:
        proc = subprocess.run(
            [gh_executable(), "pr", "comment", str(pr_number), "--body", body],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            "PR #%d: step_back gh pr comment raised %s: %s",
            pr_number,
            type(exc).__name__,
            exc,
        )
        return False
    return _step_back_comment_posted(pr_number, proc)


def _step_back_comment_posted(pr_number: int, proc: subprocess.CompletedProcess[str]) -> bool:
    """True when ``gh pr comment`` exited 0 AND printed the comment URL; each failure is logged."""
    if proc.returncode != 0:
        logger.warning(
            "PR #%d: step_back gh pr comment exit=%d stderr=%s",
            pr_number,
            proc.returncode,
            (proc.stderr or "").strip()[:300],
        )
        return False
    # ``gh pr comment`` prints the comment URL on success. Absence of a
    # github.com URL means something went sideways (auth banner with
    # exit 0 has bitten us before — see ``_post_defer_comment``).
    if "github.com" not in (proc.stdout or ""):
        logger.warning(
            "PR #%d: step_back gh pr comment exit 0 but stdout missing "
            "comment URL: %s",
            pr_number,
            (proc.stdout or "").strip()[:300],
        )
        return False
    return True
