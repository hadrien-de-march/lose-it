"""Runtime helpers for the codex own-pr daemon's main loop.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._setup_logging`` is a thin wrapper over ``setup_logging``,
and ``run_loop`` calls ``run_cleanup_steps`` for the shutdown cleanup
sequence.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence

logger = logging.getLogger("codex_own_pr.daemon")


def setup_logging(state_dir: str) -> None:
    """Wire up file + stderr handlers for the daemon log."""
    log_path = os.path.join(state_dir, "daemon.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    handler = logging.FileHandler(log_path)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    # Also log to stderr for foreground runs.
    if not any(
        isinstance(h, logging.StreamHandler)
        and h.stream is not None
        and getattr(h.stream, "name", "") == "<stderr>"
        for h in logger.handlers
    ):
        stderr_handler = logging.StreamHandler()
        stderr_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
        logger.addHandler(stderr_handler)


def run_cleanup_steps(
    steps: Sequence[tuple[str, Callable[[], None]]],
) -> BaseException | None:
    """Run each shutdown cleanup step in its own try/except so a
    failure in one step doesn't short-circuit the rest of shutdown.

    Returns the first exception encountered (or ``None`` if every
    step succeeded). Caller is expected to re-raise that exception
    AFTER restoring signal handlers etc., so the operator sees the
    root cause AND the process exits non-zero. Previously a
    RuntimeError from ``_release_startup_claim`` (failed
    worktree-claim subprocess) would propagate out of the
    ``finally`` block, skipping ``release_repo_lock_if_owned`` and
    leaving the repo lock claimed — the next daemon start would
    block on the stale lock.
    """
    cleanup_error: BaseException | None = None
    for step_name, step in steps:
        try:
            step()
        except BaseException as exc:  # noqa: BLE001 — intentional
            logger.exception(
                "Daemon shutdown step %s failed; continuing with "
                "remaining cleanup steps so nothing leaks",
                step_name,
            )
            if cleanup_error is None:
                cleanup_error = exc
    return cleanup_error
