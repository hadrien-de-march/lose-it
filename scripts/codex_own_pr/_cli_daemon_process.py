"""Extracted process helpers for daemon lifecycle orchestration.

``cmd_daemon_start`` and ``cmd_daemon_stop`` are looked up through the
``cli`` module namespace for test patches (``monkeypatch.setattr(
cli_module, "_detect_repo_root", …)`` and similar) — keep the
indirection so existing test fixtures keep working unchanged.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import IO


def _refresh_autoclaim_holder_pid(repo_root: str, daemon_pid: int) -> None:
    """Point the auto-claimed worktree marker at the long-lived daemon PID.

    ``worktree-claim.sh`` writes the caller's PID before this start path
    forks ``_daemon-loop``. Once the starter exits, that PID is dead while the
    daemon still legitimately owns the worktree. Refreshing the marker keeps
    ``hstack worktree gc --commit`` from reclaiming a live daemon startup
    worktree as ``DEAD_CLAIM``.

    Raises ``OSError`` when the marker cannot be rewritten. The caller MUST
    treat that as a fatal startup error and clean up: a daemon left running
    with the holder marker still on the dead starter PID is exactly the
    ``DEAD_CLAIM`` reclamation this refresh exists to prevent.
    """
    if os.environ.get("OWN_PR_DAEMON_AUTOCLAIMED") != "1":
        return
    root = Path(repo_root)
    token_path = root / ".hstack-session-token"
    pid_path = root / ".hstack-claim-pid"
    if not token_path.is_file():
        return
    tmp_path = root / f".hstack-claim-pid.tmp-{os.getpid()}"
    try:
        tmp_path.write_text(f"{daemon_pid}\n", encoding="utf-8")
        os.replace(tmp_path, pid_path)
    except OSError:
        # Re-raise so ``cmd_daemon_start`` aborts startup and cleans up.
        # Swallowing the error here would leave the holder marker on the
        # dead starter PID while the daemon keeps running — exactly the
        # live-slot ``DEAD_CLAIM`` reclamation this refresh prevents
        # (hstack#1040 MEDIUM follow-up).
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _abort_start(cli: ModuleType, repo_root: str, pending_path: str, lock_path: str) -> None:
    """Undo a failed start: drop the pending marker, the repo lock and any auto-claimed worktree."""
    with contextlib.suppress(FileNotFoundError):
        os.remove(pending_path)
    cli.release_repo_lock(lock_path)
    cli._release_autoclaimed_worktree(repo_root)


def _start_daemon_loop(cli: ModuleType, repo_root: str, state_dir: str, lock_path: str) -> None:
    """Take the repo lock, fork ``_daemon-loop``, and wait for it to report ready (exit 1 on failure)."""
    if not cli.acquire_repo_lock(lock_path, os.getpid(), state_dir, repo_root):
        print(
            f"Failed to acquire repo-wide daemon lock at {lock_path}",
            file=sys.stderr,
        )
        sys.exit(1)

    # Remove stale ready file
    ready_path = os.path.join(state_dir, "startup.ready")
    pending_path = cli._startup_pending_path(state_dir)
    with contextlib.suppress(FileNotFoundError):
        os.remove(ready_path)
    with open(pending_path, "w", encoding="utf-8") as f:
        f.write(f"{os.getpid()}\n")
    diag_log_path = os.path.join(state_dir, "daemon_stderr.log")
    proc = _fork_daemon_loop(cli, repo_root, state_dir, lock_path, pending_path, diag_log_path)
    pid_path = os.path.join(state_dir, "daemon.pid")
    with open(pid_path, "w") as f:
        f.write(str(proc.pid))
    cli.write_repo_lock_metadata(lock_path, proc.pid, state_dir, repo_root)
    _await_daemon_ready(cli, proc, repo_root, ready_path, pending_path, lock_path, diag_log_path)
    with contextlib.suppress(FileNotFoundError):
        os.remove(pending_path)
    print(f"Daemon started  pid={proc.pid}  state_dir={state_dir}")


def _fork_daemon_loop(
    cli: ModuleType, repo_root: str, state_dir: str, lock_path: str, pending_path: str, diag_log_path: str
) -> subprocess.Popen[bytes]:
    # Fork background process. Capture stdout+stderr to
    # ``daemon_stderr.log`` in the state dir so any uncaught exception
    # in the daemon loop (ImportError, AttributeError, OSError, …) is
    # recoverable instead of being swallowed by ``DEVNULL``. Truncated
    # on each (re)start so a long-running daemon does not grow it
    # unbounded. ``run_loop`` already logs structured events to
    # ``daemon.log`` via the logger; this companion file captures only
    # the raw fd-1/fd-2 stream — useful exactly when the logger never
    # got a chance to fire (hstack#634 defect 2).
    try:
        diag_log = open(diag_log_path, "wb")  # noqa: SIM115 — kept open for child process lifetime
    except OSError:
        _abort_start(cli, repo_root, pending_path, lock_path)
        raise
    try:
        proc = _spawn_daemon_loop(repo_root, state_dir, diag_log)
    except BaseException:
        diag_log.close()
        _abort_start(cli, repo_root, pending_path, lock_path)
        raise
    _refresh_holder_or_abort(cli, proc, diag_log, repo_root, pending_path, lock_path)
    # Parent process no longer needs its own handle on the file —
    # the child inherits the open fd via Popen and keeps writing
    # after we close ours. Closing here avoids leaking the fd into
    # the rest of the CLI start path.
    diag_log.close()
    return proc


def _spawn_daemon_loop(repo_root: str, state_dir: str, diag_log: IO[bytes]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-m", "codex_own_pr", "_daemon-loop", "--state-dir", state_dir],
        start_new_session=True,
        stdout=diag_log,
        stderr=subprocess.STDOUT,
        cwd=repo_root,
    )


def _refresh_holder_or_abort(
    cli: ModuleType, proc: subprocess.Popen[bytes], diag_log: IO[bytes], repo_root: str, pending_path: str,
    lock_path: str,
) -> None:
    from codex_own_pr import _cli_daemon_lifecycle as lifecycle

    try:
        lifecycle._refresh_autoclaim_holder_pid(repo_root, proc.pid)
    except OSError as exc:
        # The auto-claimed worktree's holder marker still points at the
        # short-lived starter PID; leaving the freshly-forked daemon
        # running would let ``hstack worktree gc --commit`` reclaim the
        # live slot as DEAD_CLAIM (hstack#1040 MEDIUM follow-up). Abort
        # the startup and clean up rather than run unprotected.
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(proc.pid, signal.SIGTERM)
        diag_log.close()
        _abort_start(cli, repo_root, pending_path, lock_path)
        print(
            "Daemon startup aborted: could not refresh the auto-claim "
            f"holder PID marker ({exc}). Refusing to run unprotected — "
            "worktree GC would otherwise reclaim this live slot as "
            "DEAD_CLAIM (hstack#1040).",
            file=sys.stderr,
        )
        sys.exit(1)


def _await_daemon_ready(
    cli: ModuleType, proc: subprocess.Popen[bytes], repo_root: str, ready_path: str, pending_path: str,
    lock_path: str, diag_log_path: str,
) -> None:
    # Wait for ready signal using the legacy configurable window.
    ready_wait_seconds = float(
        os.environ.get("OWN_PR_DAEMON_READY_WAIT_SECONDS", "30")
    )
    deadline = time.time() + ready_wait_seconds
    while time.time() < deadline:
        if os.path.exists(ready_path):
            break
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    if proc.poll() is None and os.path.exists(ready_path):
        return
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(proc.pid, signal.SIGTERM)
    _abort_start(cli, repo_root, pending_path, lock_path)
    print(
        "Daemon failed to initialize. Inspect the raw daemon stdout/stderr "
        f"capture at {diag_log_path} for any uncaught traceback "
        "(ImportError, OSError, …) — hstack#634 defect 2.",
        file=sys.stderr,
    )
    sys.exit(1)
