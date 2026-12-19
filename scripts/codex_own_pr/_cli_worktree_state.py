"""Original CLI worktree state operations behind the compatibility module."""

from __future__ import annotations

from codex_own_pr import _cli_worktree as runtime


def _process_command(pid: int) -> str:
    """Return the process command line for *pid* or an empty string."""
    try:
        result = runtime.subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            check=True,
        )
    except (runtime.subprocess.CalledProcessError, FileNotFoundError):
        return ""
    return result.stdout.strip()


def _pid_is_running(pid: int, expected_state_dir: str | None = None) -> bool:
    """Return True when *pid* is the expected own-pr daemon process."""
    try:
        runtime.os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    if runtime.os.environ.get("OWN_PR_DAEMON_SKIP_PID_COMMAND_CHECK", "0") == "1":
        return True

    process_command = runtime._process_command(pid)
    if not process_command:
        return False

    expected_markers = (
        "codex-own-pr-daemon.sh _run-loop",
        "codex_own_pr _daemon-loop",
    )
    if not any(marker in process_command for marker in expected_markers):
        return False

    if expected_state_dir is None:
        return True

    expected_real = runtime.os.path.realpath(expected_state_dir)
    return expected_state_dir in process_command or expected_real in process_command


def _running_daemon_pid_for_state_dir(state_dir: str) -> int | None:
    """Return the validated daemon pid for *state_dir*, if one exists."""
    pid_path = runtime.os.path.join(state_dir, "daemon.pid")
    try:
        with open(pid_path) as f:
            pid = int(f.read().strip())
    except (FileNotFoundError, ValueError):
        return None
    if runtime._pid_is_running(pid, state_dir):
        return pid
    return None


def _pid_exists(pid: int) -> bool:
    """Return True when *pid* currently exists, regardless of command line.

    POSIX ``kill(pid, 0)`` semantics:
      * ``ESRCH`` (ProcessLookupError) — no such process → return False.
      * ``EPERM`` (PermissionError) — the process exists but the current
        user can't signal it. The process IS live, so return True.
        Treating EPERM as "not alive" (pre-hstack#94b behaviour) caused
        the daemon to reap still-running children whose PID had dropped
        into a different UID namespace — the exact misread KLLM's test
        suite was guarding against.
    """
    try:
        runtime.os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _startup_pending_path(state_dir: str) -> str:
    """Return the in-progress daemon startup marker path for *state_dir*."""
    return runtime.os.path.join(state_dir, "startup.pending")


def _resolve_active_state_dir(repo_root: str) -> str:
    """Resolve the repo-wide daemon state dir, following the shared lock.

    hstack#1049: a daemon launched agent-scoped (``OWN_PR_DAEMON_AGENT_SCOPED=1``,
    hstack#421) records its repo lock under an ``-<agent>``-suffixed digest. A
    plain operator ``status``/``stop`` shell does NOT carry that env, so the
    env-derived ``compute_repo_lock_path`` resolves ONLY the unscoped lock and
    reports the live agent-scoped daemon as absent (``daemon_pid: none``),
    prompting the operator to launch a duplicate. When the env-derived lock has
    no live owner, discover any agent-scoped sibling lock and follow the first
    live one to the state dir it recorded.

    hstack#1052 review HIGH: sibling discovery runs ONLY for an UNSCOPED caller
    (the plain operator shell — ``_agent_scope_suffix()`` empty). A caller that
    is ITSELF agent-scoped (e.g. ``OWN_PR_DAEMON_AGENT_SCOPED=1
    OWN_PR_DAEMON_AGENT=aelita``) has already computed the correct
    ``aelita``-scoped lock above; if no live ``aelita`` daemon exists it must
    report none — NOT cross over and resolve a live ``morpheus`` sibling, which
    would let ``daemon stop`` terminate the WRONG agent's daemon.
    """
    state_dir = runtime.compute_state_dir(repo_root)
    lock_path = runtime.compute_repo_lock_path(repo_root)
    lock_metadata = runtime.read_repo_lock_metadata(lock_path)
    if lock_metadata is not None:
        running_pid = int(lock_metadata.get("pid", -1))
        locked_state_dir = str(lock_metadata.get("state_dir") or state_dir)
        if running_pid > 0 and runtime._pid_is_running(running_pid, locked_state_dir):
            return locked_state_dir
        # Env-derived lock points at a dead daemon: release it, then (for an
        # unscoped caller) fall through to sibling discovery — a live
        # agent-scoped daemon may still own this repo under a suffixed digest.
        runtime.release_repo_lock(lock_path)

    # Only an UNSCOPED caller may follow a foreign agent's sibling lock; a
    # scoped caller's env-derived path is authoritative for ITS agent
    # (hstack#1052 review HIGH).
    if not runtime._agent_scope_suffix():
        discovered = runtime._discover_live_scoped_state_dir(repo_root, exclude_lock_path=lock_path)
        if discovered is not None:
            return discovered
    return state_dir


def _discover_live_scoped_state_dir(repo_root: str, *, exclude_lock_path: str = "") -> str | None:
    """Discover a live agent-scoped daemon's state dir via sibling repo locks.

    hstack#1049: globs the repo-lock dir for the unscoped digest and every
    ``-<agent>``-suffixed sibling, reads each lock's metadata, and returns the
    state dir recorded by the first live daemon found (sorted for
    determinism). ``exclude_lock_path`` skips the env-derived lock the caller
    already inspected. Returns ``None`` when no live sibling exists.

    The lock metadata carries the daemon's own ``state_dir`` verbatim, so the
    returned path is exact — no need to recompute the (env-dependent) state
    digest in the operator's unscoped shell.
    """
    pattern = runtime.repo_lock_sibling_glob(repo_root)
    exclude_real = runtime.os.path.realpath(exclude_lock_path) if exclude_lock_path else ""
    live: list[tuple[str, str]] = []
    for sibling in sorted(runtime.glob.glob(pattern)):
        if exclude_real and runtime.os.path.realpath(sibling) == exclude_real:
            continue
        locked_state_dir = _live_sibling_state_dir(sibling)
        if locked_state_dir is not None:
            live.append((sibling, locked_state_dir))
    if not live:
        return None
    if len(live) > 1:
        # More than one live agent-scoped daemon in the same repo without a
        # supervisor is itself a misconfiguration worth surfacing; report the
        # first deterministically rather than silently picking one.
        runtime.logger.warning(
            "daemon status/stop: %d live agent-scoped daemons found for this "
            "repo; reporting the first (%s). Inspect each via its own "
            "OWN_PR_DAEMON_AGENT env or 'daemon status --multi-agent'. "
            "hstack#1049.",
            len(live),
            ", ".join(locked_state_dir for _lock, locked_state_dir in live),
        )
    return live[0][1]


def _require_running_daemon_state_dir(repo_root: str) -> str:
    """Resolve the active daemon state dir and fail unless the daemon is live."""
    state_dir = runtime._resolve_active_state_dir(repo_root)
    if runtime._running_daemon_pid_for_state_dir(state_dir) is None:
        print("No running daemon found", file=runtime.sys.stderr)
        runtime.sys.exit(1)
    return state_dir


def _live_sibling_state_dir(sibling: str) -> str | None:
    metadata = runtime.read_repo_lock_metadata(sibling)
    if metadata is None:
        return None
    raw_pid = metadata.get("pid", -1)
    try:
        running_pid = int(raw_pid)
    except (TypeError, ValueError):
        # hstack#1052 review MEDIUM: a corrupt/non-numeric pid is an
        # on-disk lock-integrity problem, not "no daemon". Surface the
        # offending lock path + bad value so an operator can diagnose it
        # from the status/stop log instead of silently falling back to
        # the unscoped ``daemon_pid: none``.
        _warn_corrupt_sibling_pid(sibling, raw_pid)
        return None
    if running_pid <= 0:
        # Released / placeholder lock (no owning pid) — legitimately not
        # live, not malformed. Skip quietly.
        return None
    locked_state_dir = str(metadata.get("state_dir") or "")
    if not locked_state_dir:
        # hstack#1052 review MEDIUM: a live-looking pid with NO recorded
        # state_dir is another on-disk lock-integrity problem. The recorded
        # state dir is the only thing we can follow, so an empty one makes
        # the lock unusable — surface it loudly (naming the lock path +
        # pid) instead of silently falling back to the unscoped
        # ``daemon_pid: none``.
        runtime.logger.warning(
            "daemon status/stop: skipping repo-lock %s (pid=%d) with no "
            "recorded state_dir — fix or remove this lock dir. hstack#1052.",
            sibling,
            running_pid,
        )
        return None
    if runtime._pid_is_running(running_pid, locked_state_dir):
        return locked_state_dir
    return None


def _warn_corrupt_sibling_pid(sibling: str, raw_pid: object) -> None:
    runtime.logger.warning(
        "daemon status/stop: skipping repo-lock %s with "
        "corrupt non-numeric pid %r — fix or remove this lock dir. "
        "hstack#1052.",
        sibling,
        raw_pid,
    )
