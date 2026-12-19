"""Ultramerge labels and the finish-deferred-merge call for try-launch (split out of
_daemon_try_launch, which re-exports these names; #1489).
"""

from __future__ import annotations

import importlib
import json
import logging
import subprocess
from types import ModuleType

from codex_own_pr._gh_cli import gh_executable

logger = logging.getLogger("codex_own_pr.daemon")


_DO_NOT_MERGE_HELD_RC = 9


_DO_NOT_MERGE_HELD_SIGNAL = "held=do-not-merge"


def _seam() -> ModuleType:
    """``codex_own_pr._daemon_try_launch``, looked up at call time.

    Tests monkeypatch names on it, and these callers lived there before the size-cap split
    (#1489), so they must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._daemon_try_launch")


def _finish_deferred_merge_held(proc: subprocess.CompletedProcess[str]) -> bool:
    combined = "\n".join([proc.stdout or "", proc.stderr or ""])
    return proc.returncode == _DO_NOT_MERGE_HELD_RC or _DO_NOT_MERGE_HELD_SIGNAL in combined


def _pr_has_ultramerge_label(*, pr_number: int, repo_root: str) -> bool:
    """Return ``True`` iff the PR carries the ``ultramerge`` label.

    Single source of truth for whether a given PR's per-session
    prompt should include the ``ultramerge`` keyword. Network failure
    on the gh call is treated as "not ultramerge" so a transient gh
    outage cannot accidentally promote standard PRs to the velocity-
    override mode (fail-CLOSED on inspection failure — matches the
    same defensive posture the dashboard's PID guard uses).
    """
    try:
        proc = subprocess.run(
            [gh_executable(), "pr", "view", str(pr_number), "--json", "labels"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            cwd=repo_root,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            "ultramerge label check for PR #%s failed (%s): %s; "
            "treating as not-ultramerge",
            pr_number,
            type(exc).__name__,
            exc,
        )
        return False
    if proc.returncode != 0:
        logger.warning(
            "ultramerge label check for PR #%s failed (rc=%s): %s; "
            "treating as not-ultramerge",
            pr_number,
            proc.returncode,
            _output_line(proc.stderr or proc.stdout, last=True),
        )
        return False
    return _payload_has_ultramerge(pr_number, proc.stdout)


def _output_line(text: str | None, *, last: bool) -> str:
    """The first/last line of gh output (200 chars), or ``"no output"``."""
    detail = (text or "no output").strip()
    if not detail:
        return "no output"
    return (detail.splitlines()[-1] if last else detail.splitlines()[0])[:200]


def _payload_has_ultramerge(pr_number: int, stdout: str | None) -> bool:
    try:
        payload = json.loads(stdout or "{}")
    except (ValueError, TypeError) as exc:
        logger.warning(
            "ultramerge label check for PR #%s returned invalid JSON "
            "(%s): %s; treating as not-ultramerge",
            pr_number,
            type(exc).__name__,
            _output_line(stdout, last=False),
        )
        return False
    labels = payload.get("labels") or []
    if not isinstance(labels, list):
        return False
    return any(isinstance(label, dict) and label.get("name") == "ultramerge" for label in labels)


def _apply_ultramerge_label(*, pr_number: int, repo_root: str) -> bool:
    """Ensure the durable ``ultramerge`` label exists on ``pr_number``.

    Used by the daemon's auto-labeler convenience when the operator
    started with ``--ultramerge``. Returns ``True`` only when the PR
    can be confirmed to carry the label after the call. Failures are
    logged but never raise — the auto-labeler is a convenience, not a
    guarantee, and launch must fail CLOSED rather than silently adding
    the prompt token without the durable PR-label audit signal.
    """
    try:
        proc = subprocess.run(
            [gh_executable(), "pr", "edit", str(pr_number), "--add-label", "ultramerge"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            cwd=repo_root,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("ultramerge auto-label failed for PR #%s: %s: %s", pr_number, type(exc).__name__, exc)
        return False
    if _seam()._pr_has_ultramerge_label(pr_number=pr_number, repo_root=repo_root):
        return True
    if proc.returncode == 0:
        # rc=0 from `gh pr edit` but the label is absent on re-read means the
        # post-edit verification (`gh pr view`) failed — e.g. a transient network
        # error. Fail CLOSED, but surface WHY so the caller isn't left guessing.
        # Mirrors the bash twin (claude-own-pr-daemon.sh _maybe_auto_label_ultramerge).
        logger.warning(
            "ultramerge auto-label for PR #%s: gh pr edit rc=0 but post-edit verification failed",
            pr_number,
        )
        return False
    logger.warning("ultramerge auto-label failed for PR #%s: rc=%s: %s", pr_number, proc.returncode,
                   _output_line(proc.stderr or proc.stdout, last=True))
    return False


def _run_finish_deferred_merge(*, pr_number: int, repo_root: str) -> bool:
    """Invoke ``pr-finish-deferred-merge.sh`` directly. Returns True on merge.

    Used when ``detect_orchestration_mode`` returns None because of an
    EXISTING current-SHA defer comment — orchestrate_defer wasn't called
    (would create duplicate work), but the recovery script still needs
    to run to complete the merge. Without this helper, the caller fell
    through to ``launch_for_pr`` and spawned a parent LLM session on
    top of the existing defer comment. Hstack #780 round-4 HIGH.

    Returns True only when the PR transitions to ``state=MERGED`` after
    the script exits — rc=0 alone isn't sufficient (the recovery script
    exits 0 on its idempotent no-action path too).
    """
    from pathlib import Path
    finish_script = Path(repo_root) / "scripts" / "pr-finish-deferred-merge.sh"
    if not finish_script.is_file():
        logger.warning("_run_finish_deferred_merge: %s not found; cannot complete the merge", finish_script)
        return False
    try:
        proc = subprocess.run(
            ["bash", str(finish_script), str(pr_number), "--lease-repo-root", repo_root],
            capture_output=True, text=True, check=False,
            cwd=repo_root, timeout=120.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("_run_finish_deferred_merge: subprocess error: %s", exc)
        return False
    for line in proc.stdout.splitlines():
        logger.info("pr-finish-deferred-merge PR #%d: %s", pr_number, line)
    if _finish_deferred_merge_held(proc):
        logger.info(
            "PR #%d held by do-not-merge (operator hold); skipping merge, will resume if removed.",
            pr_number,
        )
        return False
    if proc.returncode != 0:
        for line in proc.stderr.splitlines():
            logger.warning("pr-finish-deferred-merge PR #%d err: %s", pr_number, line)
        return False
    # Recovery script exits 0 on both success AND no-action paths.
    # Re-check the PR state to confirm the merge actually happened.
    return _pr_state_is_merged(pr_number=pr_number, repo_root=repo_root)


def _pr_state_is_merged(*, pr_number: int, repo_root: str) -> bool:
    try:
        state_proc = subprocess.run(
            [gh_executable(), "pr", "view", str(pr_number),
             "--json", "state", "--jq", ".state"],
            capture_output=True, text=True, check=False,
            cwd=repo_root, timeout=10.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        # Round-6 MEDIUM (#790): collapsing every subprocess error into
        # a bare ``return False`` made auth/rate-limit/network failures
        # look identical to "PR not merged" in the daemon log. Surface
        # the exception type + message so post-recovery probe failures
        # stay diagnosable instead of disappearing into an indistinct
        # not-merged retry.
        logger.warning(
            "_run_finish_deferred_merge: post-recovery `gh pr view` probe "
            "for PR #%d failed: %s: %s — treating as 'not merged'; the "
            "recovery script will retry on the next poll cycle.",
            pr_number, type(exc).__name__, exc,
        )
        return False
    if state_proc.returncode != 0:
        # Round-6 MEDIUM (#790): same rationale — include rc + stderr so
        # the operator can distinguish auth/rate-limit/network errors
        # from a legitimately-not-yet-merged response.
        logger.warning(
            "_run_finish_deferred_merge: post-recovery `gh pr view` for "
            "PR #%d (repo=%s) exited rc=%d stderr=%r — treating as "
            "'not merged'.",
            pr_number, repo_root, state_proc.returncode,
            state_proc.stderr.strip()[:200],
        )
        return False
    return state_proc.stdout.strip() == "MERGED"
