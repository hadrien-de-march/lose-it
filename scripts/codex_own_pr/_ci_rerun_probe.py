"""Whether a requested CI rerun is still pending, and the gh rerun call (split out of
_ci_failure_classify, which re-exports these names; #1489).
"""

from __future__ import annotations

import importlib
import json
import logging
import subprocess
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr._ci_retry_state import (
    _FAILURE_TERMINALS,
    _clear_ci_infra_retry_state,
)
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.state import PRState

if TYPE_CHECKING:
    pass

logger = logging.getLogger("codex_own_pr.daemon")


def _seam() -> ModuleType:
    """``codex_own_pr._ci_failure_classify``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._ci_failure_classify")


def _gh_run_view_payload(*, run_id: int, repo_root: str, repo_slug: str) -> dict[str, Any] | None:
    """``gh run view --json status,conclusion,attempt`` parsed; ``None`` (logged) when unavailable."""
    try:
        proc = subprocess.run(
            [gh_executable(), "run", "view", str(run_id), "--repo", repo_slug, "--json", "status,conclusion,attempt"],
            capture_output=True, text=True, check=False,
            cwd=repo_root, timeout=30.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            "gh run view for run %s failed (%s): %s",
            run_id, type(exc).__name__, exc,
        )
        return None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        logger.warning(
            "gh run view for run %s rc=%s: %s",
            run_id, proc.returncode, detail,
        )
        return None
    try:
        payload: dict[str, Any] = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        logger.warning("gh run view for run %s returned invalid JSON: %s", run_id, exc)
        return None
    return payload


def _same_run_rerun_still_pending(
    *,
    pr_number: int,
    run_id: int,
    state: PRState,
    repo_root: str,
    repo_slug: str,
) -> bool:
    if state.ci_infra_reran_run_id != run_id:
        return False

    view_state = _seam()._gh_run_view_state(
        run_id=run_id,
        repo_root=repo_root,
        repo_slug=repo_slug,
    )
    if view_state is None:
        logger.info(
            "PR #%d CI_FAILED_INFRA: already reran run %s but live run "
            "state is unavailable; skipping duplicate rerun this poll",
            pr_number, run_id,
        )
        return True
    if state.ci_infra_reran_run_attempt <= 0:
        return _unknown_attempt_rerun_pending(pr_number, run_id, state, view_state)
    return _known_attempt_rerun_pending(pr_number, run_id, state, view_state)


def _unknown_attempt_rerun_pending(
    pr_number: int, run_id: int, state: PRState, view_state: tuple[str, str, int]
) -> bool:
    status, conclusion, attempt = view_state
    # ``previous_attempt <= 0`` is the unknown-attempt sentinel
    # cached by the writer at ``try_infra_rerun`` whenever the
    # PRE-rerun ``_gh_run_view_state`` probe was unavailable
    # (the rerun was still issued, but we couldn't capture the
    # attempt the live run was at). The legacy
    # ``return True`` here skipped duplicate reruns forever — the
    # retry counter never advanced toward the cap, an infra run
    # that re-failed was never retried, and the daemon silently
    # stalled (no cap escalation comment because that path is
    # only reached via the rerun flow).
    #
    # Recover by deferring to the live state: skip while the
    # rerun is still in flight, clear retry state on success,
    # and return False on a re-failure so the outer caller can
    # issue another rerun (which this time will likely capture
    # a real attempt number via the now-recovered probe).
    if status != "completed":
        logger.info(
            "PR #%d CI_FAILED_INFRA: rerun cached with unknown "
            "attempt for run %s; live attempt=%s status=%s — "
            "skipping duplicate rerun this poll",
            pr_number, run_id, attempt, status or "unknown",
        )
        return True
    if conclusion not in _FAILURE_TERMINALS:
        _clear_ci_infra_retry_state(state)
        logger.info(
            "PR #%d CI_FAILED_INFRA: rerun cached with unknown "
            "attempt for run %s completed with conclusion=%s; "
            "cleared infra retry state",
            pr_number, run_id, conclusion or "unknown",
        )
        return True
    logger.info(
        "PR #%d CI_FAILED_INFRA: rerun cached with unknown attempt "
        "for run %s completed with conclusion=%s — allowing another "
        "rerun (next attempt will be captured by the live probe)",
        pr_number, run_id, conclusion or "unknown",
    )
    return False


def _known_attempt_rerun_pending(
    pr_number: int, run_id: int, state: PRState, view_state: tuple[str, str, int]
) -> bool:
    status, conclusion, attempt = view_state
    previous_attempt = state.ci_infra_reran_run_attempt
    if attempt <= previous_attempt:
        logger.info(
            "PR #%d CI_FAILED_INFRA: run %s rerun already submitted at "
            "attempt %s; live attempt=%s status=%s conclusion=%s; skipping "
            "duplicate rerun",
            pr_number, run_id, previous_attempt, attempt, status, conclusion,
        )
        return True
    if status != "completed":
        logger.info(
            "PR #%d CI_FAILED_INFRA: run %s rerun attempt %s is %s; "
            "skipping duplicate rerun",
            pr_number, run_id, attempt, status or "unknown",
        )
        return True
    if conclusion not in _FAILURE_TERMINALS:
        _clear_ci_infra_retry_state(state)
        logger.info(
            "PR #%d CI_FAILED_INFRA: run %s rerun attempt %s completed "
            "with conclusion=%s; cleared infra retry state",
            pr_number, run_id, attempt, conclusion or "unknown",
        )
        return True
    return False


def _run_gh_rerun(
    *, run_id: int, repo_root: str, repo_slug: str, only_failed: bool
) -> bool:
    """Invoke ``gh run rerun <id> [--failed] --repo <slug>``.

    Returns True iff the rerun command succeeded; failures are logged
    at WARNING and the caller treats them as a transient blip (the
    next poll cycle re-classifies and re-attempts).
    """
    args = [gh_executable(), "run", "rerun", str(run_id)]
    if only_failed:
        args.append("--failed")
    args += ["--repo", repo_slug]
    label = "gh run rerun --failed" if only_failed else "gh run rerun (all jobs)"
    try:
        proc = subprocess.run(
            args, capture_output=True, text=True, check=False,
            cwd=repo_root, timeout=30.0,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            "%s for run %s failed (%s): %s",
            label, run_id, type(exc).__name__, exc,
        )
        return False
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        logger.warning("%s for run %s rc=%s: %s", label, run_id, proc.returncode, detail)
        return False
    return True
