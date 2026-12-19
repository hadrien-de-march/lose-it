"""Split out of cli to keep both under the size cap (#1489); cli re-exports these names."""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from types import ModuleType

from codex_own_pr import _cli_worktree as _worktree_module
from codex_own_pr._cli_args import (
    _collect_valid_pr_refs,
)
from codex_own_pr._cli_worktree import (
    _compat_script_path as _compat_script_path_impl,
)
from codex_own_pr._cli_worktree import (
    _is_python_delegate_wrapper,
    _legacy_script_path,
)
from codex_own_pr._cli_worktree import (
    _resolve_active_state_dir as _resolve_active_state_dir_impl,
)
from codex_own_pr.child import (
    ChildRuntimeIntegrityError,
)
from codex_own_pr.daemon import (
    refuse_daemon_start_if_disabled,
)
from codex_own_pr.state import (
    repo_lock_sibling_glob,
)

logger = logging.getLogger("codex_own_pr.cli")


def _seam() -> ModuleType:
    """``codex_own_pr.cli``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.cli")


def _in_agent_scoped_daemon_context() -> bool:
    """Return True inside a supervisor-owned single-agent child."""
    return os.environ.get("OWN_PR_DAEMON_SUPERVISED") == "1"


def _compat_script_path(repo_root: str, script_name: str, module_args: str) -> str:
    """Resolve legacy wrapper paths through CLI-module monkeypatch seams."""
    original_legacy_script_path = _worktree_module._legacy_script_path
    original_is_python_delegate_wrapper = (
        _worktree_module._is_python_delegate_wrapper
    )
    try:
        _worktree_module._legacy_script_path = _legacy_script_path
        _worktree_module._is_python_delegate_wrapper = (
            _is_python_delegate_wrapper
        )
        return _compat_script_path_impl(repo_root, script_name, module_args)
    finally:
        _worktree_module._legacy_script_path = original_legacy_script_path
        _worktree_module._is_python_delegate_wrapper = (
            original_is_python_delegate_wrapper
        )


def _resolve_active_state_dir(repo_root: str) -> str:
    """Resolve the repo-wide daemon state dir using cli-module seams."""
    original_compute_state_dir = _worktree_module.compute_state_dir
    original_compute_repo_lock_path = _worktree_module.compute_repo_lock_path
    original_read_repo_lock_metadata = _worktree_module.read_repo_lock_metadata
    original_release_repo_lock = _worktree_module.release_repo_lock
    original_pid_is_running = _worktree_module._pid_is_running
    original_repo_lock_sibling_glob = _worktree_module.repo_lock_sibling_glob
    try:
        _worktree_module.compute_state_dir = _seam().compute_state_dir
        _worktree_module.compute_repo_lock_path = _seam().compute_repo_lock_path
        _worktree_module.read_repo_lock_metadata = _seam().read_repo_lock_metadata
        _worktree_module.release_repo_lock = _seam().release_repo_lock
        _worktree_module._pid_is_running = _seam()._pid_is_running
        _worktree_module.repo_lock_sibling_glob = repo_lock_sibling_glob
        return _resolve_active_state_dir_impl(repo_root)
    finally:
        _worktree_module.compute_state_dir = original_compute_state_dir
        _worktree_module.compute_repo_lock_path = original_compute_repo_lock_path
        _worktree_module.read_repo_lock_metadata = original_read_repo_lock_metadata
        _worktree_module.release_repo_lock = original_release_repo_lock
        _worktree_module._pid_is_running = original_pid_is_running
        _worktree_module.repo_lock_sibling_glob = original_repo_lock_sibling_glob


def _require_running_daemon_state_dir(repo_root: str) -> str:
    """Resolve the active daemon state dir and fail unless the daemon is live.

    The impl performs a final ``_pid_is_running`` liveness check AFTER
    ``_resolve_active_state_dir`` returns. The inner wrapper restores
    ``_worktree_module._pid_is_running`` to the original ``_cli_worktree``
    binding before returning, so a test patching ``cli_module._pid_is_running``
    must have its patch propagate to ``_worktree_module._pid_is_running``
    here too — otherwise the impl's final liveness check hits the real
    process probe and reports ``No running daemon found`` (#416 review
    MEDIUM).
    """
    original_resolve_active_state_dir = _worktree_module._resolve_active_state_dir
    original_running_daemon_pid = _worktree_module._running_daemon_pid_for_state_dir
    original_pid_is_running = _worktree_module._pid_is_running
    try:
        _worktree_module._resolve_active_state_dir = _seam()._resolve_active_state_dir
        _worktree_module._running_daemon_pid_for_state_dir = _seam()._running_daemon_pid_for_state_dir
        _worktree_module._pid_is_running = _seam()._pid_is_running
        return _seam()._require_running_daemon_state_dir_impl(repo_root)
    finally:
        _worktree_module._resolve_active_state_dir = original_resolve_active_state_dir
        _worktree_module._running_daemon_pid_for_state_dir = original_running_daemon_pid
        _worktree_module._pid_is_running = original_pid_is_running


def _cmd_daemon_stop(args: argparse.Namespace) -> None:
    """Stop the running daemon through cli-module seams.

    hstack#421: when ``--multi-agent`` is set the stop path delegates
    to the supervisor module, which stops every tracked child daemon.
    """
    if getattr(args, "multi_agent", False):
        from codex_own_pr._supervisor import cmd_supervisor_stop
        cmd_supervisor_stop(args)
        return
    repo_root = _seam()._detect_repo_root()
    from codex_own_pr._supervisor import (
        cmd_supervisor_stop,
        running_supervisor_state,
    )
    if (
        not _in_agent_scoped_daemon_context()
        and running_supervisor_state(repo_root) is not None
    ):
        cmd_supervisor_stop(args)
        return
    state_dir = _seam()._resolve_active_state_dir(repo_root)
    pid = _seam()._running_daemon_pid_for_state_dir(state_dir)
    if pid is None:
        print("No daemon PID file found", file=sys.stderr)
        sys.exit(1)
    _stop_daemon_child_runtimes(state_dir)
    _terminate_daemon_and_wait(pid)


def _stop_daemon_child_runtimes(state_dir: str) -> None:
    """Stop every per-PR child runtime, then the legacy one; an integrity failure exits 1."""
    try:
        for ref in _seam().list_child_runtime_prs(state_dir):
            _seam().stop_child_runtime_for_pr(state_dir, ref)
    except ChildRuntimeIntegrityError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    _seam().stop_legacy_child_runtime(state_dir)


def _terminate_daemon_and_wait(pid: int) -> None:
    """SIGTERM the daemon and wait up to 5s (50 x 0.1s) for it to exit."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"Daemon pid={pid} not running")
        return
    except PermissionError:
        print(f"Permission denied sending signal to pid={pid}", file=sys.stderr)
        sys.exit(1)

    waited = 0
    while _seam()._pid_exists(pid):
        if waited >= 50:
            print(
                f"Timed out waiting for daemon PID {pid} to stop.",
                file=sys.stderr,
            )
            sys.exit(1)
        time.sleep(0.1)
        waited += 1

    print(f"Stopped daemon PID {pid}")


# Cadence for the supervisor's mid-run kill-switch re-check. Matches the persistent
# supervisor loop's 1-second signal-processing tick, so a sentinel created after the
# supervisor started halts it within ~1s rather than after the minute-long overflow
# dispatch cadence.
_SUPERVISOR_KILLSWITCH_POLL_SECONDS = 1.0


# hstack#1471 round-6 HIGH: the watcher thread is started BEFORE the delegated
# supervisor loop installs its SIGTERM handler. A sentinel seen in that bootstrap
# window must not deliver SIGTERM to the DEFAULT action (terminate) — wait up to this
# long for the real handler to appear so the signal always lands on clean shutdown.
_SUPERVISOR_KILLSWITCH_HANDLER_WAIT_SECONDS = 10.0


def _supervisor_killswitch_watch(
    *,
    stop_event: threading.Event,
    poll_seconds: float,
    on_engaged: Callable[[str], None],
) -> None:
    """Re-evaluate the operator disable sentinel on a cadence until stopped.

    The entry gate (``refuse_daemon_start_if_disabled``) only stops a supervisor
    forked WHILE the switch was already engaged; once the persistent supervisor loop
    is running it keeps doing periodic GitHub / overflow-dispatch work the entry gate
    can no longer reach. Each spawned ``PRDaemon`` child self-terminates via its own
    per-poll ``_killswitch_engaged``, but the supervisor PROCESS would otherwise
    survive — bypassing the promised running-daemon self-termination (hstack#1471,
    HIGH). This runs on a background thread for the loop's lifetime and RE-CHECKS the
    SAME fail-closed sentinel helper the entry gate uses —
    ``daemon._engaged_disable_sentinel`` (reused, never a forked second definition,
    and covering the SHARED sentinel as well as the codex-own one) — invoking
    ``on_engaged`` with the engaged file the instant it engages so the caller can tear the
    supervisor down cleanly. The check is at the TOP of each iteration (before the
    inter-poll wait) so a sentinel already present is acted on immediately.
    """
    from codex_own_pr.daemon import _engaged_disable_sentinel

    while True:
        # ``_engaged_disable_sentinel`` rather than the boolean + a re-resolve of
        # ONE path: the switch now has TWO sentinels (the SHARED
        # ``~/.hstack/own-pr.disabled`` and the codex-own one), so re-deriving a
        # path after a boolean would hand the operator the name of a file that
        # may not be the one that engaged (round-9 review of hstack#1633).
        engaged = _engaged_disable_sentinel()
        if engaged is not None:
            on_engaged(engaged[1])
            return
        if stop_event.wait(poll_seconds):
            return


def _supervisor_killswitch_self_terminate(
    sentinel_path: str,
    *,
    supervisor_pid: int,
    handler_wait_seconds: float = _SUPERVISOR_KILLSWITCH_HANDLER_WAIT_SECONDS,
) -> None:
    """Signal the running supervisor to shut down when the kill-switch engages.

    Sends ``SIGTERM`` to the supervisor's own pid; the persistent supervisor loop's
    existing ``SIGTERM`` handler turns that into a clean shutdown — tearing down every
    child daemon, then exiting — which is exactly the running-daemon self-termination
    the entry gate alone cannot deliver, and matches how the entry gate signals
    disabled (a clean, non-error stop). Factored out (not inlined in the watcher
    closure) so the self-terminate action is unit-testable without sending a real
    signal to the test runner.

    Bootstrap-window guard (hstack#1471 round-6 HIGH): the watcher thread is started
    BEFORE the delegated supervisor loop installs its ``SIGTERM`` handler. If the
    sentinel appears in that window, a bare ``SIGTERM`` would take its DEFAULT action
    (terminate), killing the supervisor without the clean child-teardown the
    kill-switch guarantees. Wait (bounded by ``handler_wait_seconds``) for a real
    Python handler to be installed before signalling. ``signal.getsignal`` reads the
    process-global handler from this daemon thread; ``SIG_DFL``/``SIG_IGN`` are not
    callable, an installed handler is. If none appears within the budget (a stuck
    bootstrap that never reached the loop which installs the handler and spawns
    children), signal anyway — no worse than the default, with nothing yet spawned to
    strand. ``handler_wait_seconds=0`` signals immediately (used by the unit test)."""
    logger.warning(
        "Operator kill-switch engaged mid-run (sentinel %s present or inaccessible) "
        "— signalling the supervisor (pid %d) to shut down every child daemon and "
        "self-terminate. Re-enable with: rm -f %s",
        sentinel_path,
        supervisor_pid,
        sentinel_path,
    )
    _await_sigterm_handler(supervisor_pid, handler_wait_seconds)
    try:
        os.kill(supervisor_pid, signal.SIGTERM)
    except OSError as exc:
        logger.error(
            "Failed to signal the supervisor (pid %d) after the kill-switch engaged "
            "mid-run: %s",
            supervisor_pid,
            exc,
        )


def _await_sigterm_handler(supervisor_pid: int, handler_wait_seconds: float) -> None:
    """Wait (bounded) until a real Python SIGTERM handler is installed; past the budget, warn and return."""
    handler_deadline = time.monotonic() + max(0.0, handler_wait_seconds)
    while not callable(signal.getsignal(signal.SIGTERM)):
        if time.monotonic() >= handler_deadline:
            logger.warning(
                "Supervisor (pid %d) SIGTERM handler not installed within %.1fs of "
                "the kill-switch engaging mid-run; signalling anyway. Nothing can be "
                "stranded before the loop that installs the handler and spawns "
                "children.",
                supervisor_pid,
                handler_wait_seconds,
            )
            break
        time.sleep(0.05)


def _start_supervisor_killswitch_watch() -> Callable[[], None]:
    """Start the mid-run kill-switch watcher for the running supervisor.

    Returns a callback that stops the watcher and joins its thread. The watcher runs
    on a DAEMON THREAD because the persistent supervisor loop must stay on the MAIN
    thread — it installs ``SIGTERM``/``SIGINT`` handlers via ``signal.signal``, which
    is main-thread-only — so the recheck cannot live inside that blocking loop from
    here; a concurrent watcher that signals the main thread is the in-``cli`` way to
    make the running supervisor self-terminate."""
    stop_event = threading.Event()
    supervisor_pid = os.getpid()

    def _on_engaged(sentinel_path: str) -> None:
        _supervisor_killswitch_self_terminate(
            sentinel_path, supervisor_pid=supervisor_pid
        )

    thread = threading.Thread(
        target=_supervisor_killswitch_watch,
        kwargs={
            "stop_event": stop_event,
            "poll_seconds": _SUPERVISOR_KILLSWITCH_POLL_SECONDS,
            "on_engaged": _on_engaged,
        },
        name="supervisor-killswitch-watch",
        daemon=True,
    )
    thread.start()

    def _stop() -> None:
        stop_event.set()
        thread.join(timeout=_SUPERVISOR_KILLSWITCH_POLL_SECONDS + 5.0)

    return _stop


def _cmd_supervisor_loop(args: argparse.Namespace) -> None:
    """Internal: runs the background supervisor signal loop.

    Operator kill-switch (hstack#1471): refuse as the FIRST action, before the
    supervisor loads its bootstrap, writes its ready marker, or spawns ANY child
    daemon. This is the forked-supervisor entry variant
    (``supervisor_loop_parser.set_defaults(func=_cmd_supervisor_loop)``);
    ``_cmd_daemon_start`` already refuses the ``--multi-agent`` start before the
    supervisor is forked, and each spawned child independently refuses via
    ``_cmd_daemon_loop``, but gating HERE too means a supervisor forked in the
    window the switch was engaged does no bootstrap/spawn work before refusing.
    Same shared helper as every other daemon-start gate so they cannot diverge.

    MID-RUN kill-switch (hstack#1471, HIGH): the entry gate above only stops a
    supervisor forked WHILE the switch was engaged. Once the persistent supervisor
    loop is running it keeps doing periodic GitHub / overflow-dispatch work the
    entry gate cannot reach, and the loop (in ``_supervisor``) never rechecks the
    sentinel. Wrap the delegated loop in a background watcher that re-checks the SAME
    disable sentinel every tick and SIGTERMs the supervisor the instant it engages,
    so the loop's own SIGTERM handler tears down every child and self-terminates
    cleanly. The watcher is always stopped on the way out."""
    refuse_daemon_start_if_disabled()
    from codex_own_pr._supervisor import cmd_supervisor_loop

    stop_killswitch_watch = _seam()._start_supervisor_killswitch_watch()
    try:
        cmd_supervisor_loop(args)
    finally:
        stop_killswitch_watch()


def _cmd_watch_add(args: argparse.Namespace) -> None:
    """Add PR refs to the watch set."""
    repo_root = _seam()._detect_repo_root()
    state_dir = _seam()._require_running_daemon_state_dir(repo_root)
    os.makedirs(state_dir, exist_ok=True)
    refs = _collect_valid_pr_refs(list(args.refs), source="")
    if not refs:
        print("No valid PR refs provided", file=sys.stderr)
        sys.exit(2)
    _seam().add_manual_watch_override_refs(state_dir, refs)
    print(f"Added {refs} to watch set with agent-prefix override")
