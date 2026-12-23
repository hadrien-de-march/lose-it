"""Persistent host-user flock shared by shell worktree tools and Python GC.

The file is never unlinked: deleting a locked inode would split the mutex.
This coordinates canonical tools, not arbitrary same-user filesystem writes.
"""
from __future__ import annotations

import fcntl
import functools
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from types import FrameType
from typing import TYPE_CHECKING

if __package__:
    from . import worktree_mutation_holder as holder
    from . import worktree_mutation_result as completion
    from .worktree_mutation_drain import diagnostic as _diagnostic
    from .worktree_mutation_drain import UNPROVABLE_DRAIN_EXIT
    from .worktree_mutation_drain import GroupNotProvablyStopped
    from .worktree_mutation_drain import drain_group as _drain_group
    from .worktree_mutation_abort import _abort_unless_shutdown_is_proven
    from .worktree_mutation_record import _read_supervisor_record
    from .worktree_mutation_terminal import CANCEL_SIGNALS as _SIGNALS
    from .worktree_mutation_terminal import give_terminal as _give_terminal
    from .worktree_mutation_terminal import reclaim_terminal as _reclaim_terminal
    from .worktree_mutation_terminal import restore_terminal as _restore_terminal
    from .worktree_mutation_terminal import wait_child_status
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import worktree_mutation_holder as holder  # type: ignore[import-not-found,no-redef]
        import worktree_mutation_result as completion  # type: ignore[import-not-found,no-redef]
        from worktree_mutation_drain import diagnostic as _diagnostic  # type: ignore[import-not-found,no-redef]
        from worktree_mutation_drain import UNPROVABLE_DRAIN_EXIT  # type: ignore[no-redef]
        from worktree_mutation_drain import GroupNotProvablyStopped  # type: ignore[no-redef]
        from worktree_mutation_drain import drain_group as _drain_group  # type: ignore[no-redef]
        from worktree_mutation_abort import _abort_unless_shutdown_is_proven  # type: ignore[import-not-found,no-redef]
        from worktree_mutation_record import _read_supervisor_record  # type: ignore[import-not-found,no-redef]
        from worktree_mutation_terminal import CANCEL_SIGNALS as _SIGNALS  # type: ignore[import-not-found,no-redef]
        from worktree_mutation_terminal import give_terminal as _give_terminal  # type: ignore[no-redef]
        from worktree_mutation_terminal import reclaim_terminal as _reclaim_terminal  # type: ignore[no-redef]
        from worktree_mutation_terminal import restore_terminal as _restore_terminal  # type: ignore[no-redef]
        from worktree_mutation_terminal import wait_child_status  # type: ignore[no-redef]
    finally:
        sys.path.pop(0)

if TYPE_CHECKING:
    from typing import ParamSpec, TypeVar

    P = ParamSpec("P")
    R = TypeVar("R")

_FD_ENV = "HSTACK_WORKTREE_MUTATION_FD"
_PID_ENV = "HSTACK_WORKTREE_MUTATION_PID"
_CALLER_ENV = "HSTACK_WORKTREE_MUTATION_CALLER_PID"
_THREAD_LOCK = threading.RLock()
_LOCAL = threading.local()


def mutex_path() -> str:
    # Neither HOME, TMPDIR nor a repository spelling may split the namespace.
    return f"/tmp/loseit-worktree-mutation-{os.getuid()}.mutex"


def _validate_fd(fd: int) -> None:
    path = mutex_path()
    opened, named = os.fstat(fd), os.lstat(path)
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise RuntimeError(f"{path}: mutex pathname no longer names the held inode")
    if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid():
        raise RuntimeError(f"{path}: mutex must be a regular file owned by UID {os.getuid()}")
    if opened.st_nlink != 1 or stat.S_IMODE(opened.st_mode) != 0o600:
        raise RuntimeError(f"{path}: mutex must have one link and mode 0600")


def _acquire(argv: list[str] | None = None) -> int:  # the holder's command; the caller's own argv by default
    fd = os.open(mutex_path(), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        _validate_fd(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _diagnostic(f"worktree-mutation: waiting for kernel mutex {mutex_path()}")
            holder.acquire_waiting(fd, mutex_path(), _diagnostic)
        _validate_fd(fd)
        holder.record_holder(mutex_path(), sys.argv if argv is None else argv)
        return fd
    except BaseException:
        os.close(fd)
        raise


def verify_shell_owner(owner_pid: int) -> None:
    """Validate a reexec descriptor; environment strings alone grant nothing."""
    if int(os.environ.get(_PID_ENV, "0")) != owner_pid or owner_pid != os.getppid():
        raise RuntimeError("nested external worktree transaction refused; call the canonical function in-process")
    fd = int(os.environ.get(_FD_ENV, "-1"))
    _validate_fd(fd)
    # The shell retains this open description after the verifier exits.
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _exec_child(fd: int, argv: list[str], previous_mask: set[int | signal.Signals], caller: int,
                ready_fd: int, continue_fd: int) -> None:
    try:
        os.setpgid(0, 0)
        os.write(ready_fd, b"R")
        if os.read(continue_fd, 1) != b"1":
            os._exit(127)
        os.close(continue_fd)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        os.set_inheritable(fd, True)
        env = {**os.environ, _FD_ENV: str(fd), _PID_ENV: str(os.getpid()), _CALLER_ENV: str(caller)}
        os.execvpe(argv[0], argv, env)
    except OSError as exc:
        try:
            completion.write_launch_error(ready_fd, exc)
        finally:
            os._exit(127)  # A failed diagnostic write must never unwind the forked supervisor.


def _launch_child(fd: int, argv: list[str], previous_mask: set[int | signal.Signals]) -> tuple[int, int, int]:
    caller = os.getppid()
    ready_read, ready_write = os.pipe()
    continue_read, continue_write = os.pipe()
    try:
        child = os.fork()
        if not child:
            os.close(ready_read)
            os.close(continue_write)
            _exec_child(fd, argv, previous_mask, caller, ready_write, continue_read)
            os._exit(127)
        os.close(ready_write)
        ready_write = -1
        os.close(continue_read)
        continue_read = -1
        ready = os.read(ready_read, 1)
        if ready != b"R":
            error = completion.read_launch_error(ready_read, ready)
            os.waitpid(child, 0)
            raise RuntimeError(f"child {child} failed to establish its mutation process group: {error}")
        result = child, continue_write, ready_read
        continue_write = ready_read = -1
        return result
    finally:
        for descriptor in (ready_read, ready_write, continue_read, continue_write):
            if descriptor >= 0:
                os.close(descriptor)


def _reclaim_and_drain(terminal: tuple[int, int] | None, group: int, signum: int,
                       sent_signals: set[int] | None = None) -> None:
    """Drain `group` with the terminal back in the SUPERVISOR's hands.

    Reclaiming is a property of DRAINING, not of one moment in the lifecycle.
    While the child's group owns the terminal, a Ctrl-C typed during ANY drain
    is delivered to the survivors and the supervisor's handler never runs, so
    the cancellation is invisible and the run is reported as whatever else
    happened -- an ordinary failure after an exit, a plain timeout 124 after
    the timer. `_remove_slot` reads either as ONE slot's problem and carries on
    deleting later slots.

    Round 4 of this review reclaimed at the post-exit drain and round 5 found
    the identical hole at the timer-driven one. Every drain therefore goes
    through here, so a new drain cannot be added without the reclaim
    (agent-review HIGH on hstack#1802, rounds 4 and 5). The count is pinned by
    `test_every_drain_reclaims_the_terminal_first`.

    The reclaim is handed to `drain_group` rather than done here, because it
    must happen AFTER the drain's signal is sent: see that function.
    """
    _drain_group(group, signum, sent_signals,
                 after_signal=lambda: _reclaim_terminal(terminal, group))


def _wait_child(child: int, previous_mask: set[int | signal.Signals], timeout: float | None,
                drain_success: bool, terminal: tuple[int, int] | None) -> completion.MutationResult:
    received = [0]
    # Recorded APART from `received` because the timer and a cancellation are
    # different answers to "why did this stop", and only the first signal to
    # arrive lands in `received`. When the timer fires first and the operator
    # then interrupts during the drain, the cancellation is the one the caller
    # must act on: `_remove_slot` treats a timeout as one slot's failure and
    # continues deleting later slots, which is precisely what an interrupt is
    # asking it not to do (agent-review HIGH on hstack#1802).
    #
    # This records only the cancellations the SUPERVISOR receives. A tty Ctrl-C
    # goes to the foreground group, which `_give_terminal` has made the CHILD's,
    # so this handler never runs for it; that case is recovered from the child's
    # death signal in `classify_completion` (round 3 of the same review).
    cancelled = [0]
    timeout_signals: set[int] = set()

    def forward(signum: int, _frame: FrameType | None) -> None:
        if not received[0]:
            received[0] = signum
        if signum != signal.SIGALRM and not cancelled[0]:
            cancelled[0] = signum
        _reclaim_and_drain(terminal, child, signal.SIGTERM if signum == signal.SIGALRM else signum,
                           timeout_signals if signum == signal.SIGALRM else None)

    signals = (*_SIGNALS, signal.SIGALRM) if timeout is not None else _SIGNALS
    handlers = {sig: signal.signal(sig, forward) for sig in signals}
    try:
        if timeout is not None:
            signal.setitimer(signal.ITIMER_REAL, timeout)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask - {signal.SIGALRM})
        status = wait_child_status(child, terminal)
        result = os.waitstatus_to_exitcode(status)
        if (result or drain_success) and not received[0]:
            _reclaim_and_drain(terminal, child, signal.SIGTERM)
        return completion.classify_completion(received[0], cancelled[0], result, child, timeout, _diagnostic,
                                               timeout_signals)
    finally:
        if timeout is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def _supervise(fd: int, argv: list[str], timeout: float | None = None, *,
               drain_success: bool = False) -> completion.MutationResult:
    # SIGALRM too: its default action kills this supervisor, and the child runs
    # from the moment it is released, before `_wait_child` installs the handler
    # (hstack#3207). Blocked here, an early one stays pending until that unmask.
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, (*_SIGNALS, signal.SIGALRM))
    child, continue_fd, error_fd = 0, -1, -1
    terminal = None
    try:
        child, continue_fd, error_fd = _launch_child(fd, argv, previous_mask)
        terminal = _give_terminal(child)
        os.write(continue_fd, b"1")
        os.close(continue_fd)
        continue_fd = -1
        result = _wait_child(child, previous_mask, timeout, drain_success, terminal)
        launch_error = completion.read_launch_error(error_fd)
        return launch_error if launch_error is not None and result.kind == "exit" else result
    except BaseException:
        if child:
            _reclaim_and_drain(terminal, child, signal.SIGTERM)
        raise
    finally:
        for descriptor in (continue_fd, error_fd):
            if descriptor >= 0:
                os.close(descriptor)
        try:
            _restore_terminal(terminal, child)
        except OSError as exc:
            # HOUSEKEEPING IN A `finally` CANNOT BECOME THE ANSWER. ENOTTY on a
            # disconnected terminal raised here REPLACES what the body was
            # returning or raising, so a cancellation became status 1 with no
            # completion record -- recoverable, and then unlocked, against the
            # invariant at `_abort_unless_shutdown_is_proven` (round-8 HIGH).
            _diagnostic(f"worktree-mutation: cannot restore the terminal after supervising {child}: "
                        f"{exc}; the authoritative outcome is preserved")
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _hold_bound(text: str) -> float:
    """Seconds one hold may last. The clock starts once the mutex is HELD, so waiting for it is never charged."""
    bound = float(text)
    if not 0 < bound < float("inf"):
        raise ValueError(f"--exec-bounded: the hold bound must be finite and positive, got {text!r}")
    return bound


def exec_locked(argv: list[str], bound: float | None = None) -> int:
    """Supervise one command; surviving hook children cannot retain its lock.

    With `bound`, a command still holding the mutex after that many seconds is
    stopped and reported as status 124 (hstack#2970).
    """
    if not argv:
        raise ValueError("--exec requires a command")
    if _FD_ENV in os.environ or _PID_ENV in os.environ:
        raise RuntimeError("nested external worktree transaction refused; inherited mutex context is not reusable")
    fd = _acquire(argv)
    try:
        result = _supervise(fd, argv, bound)
        holder.clear_holder(mutex_path())
        fcntl.flock(fd, fcntl.LOCK_UN)
        if result.kind == "launch":
            _diagnostic(f"worktree-mutation: cannot start {argv[0]}: {result.detail}")
        return result.code
    finally:
        os.close(fd)


def _exec_inherited(argv: list[str]) -> int:
    if len(argv) < 3:
        raise ValueError("--exec-inherited requires RESULT_FD TIMEOUT COMMAND [ARGS]")
    result_fd, timeout = int(argv[0]), float(argv[1])
    if not 0 < timeout < float("inf"):
        raise ValueError("inherited command timeout must be finite and positive")
    verify_shell_owner(int(os.environ.get(_PID_ENV, "0")))
    fd = int(os.environ[_FD_ENV])
    if result_fd == fd:
        raise ValueError("completion descriptor must be separate from the mutex")
    os.set_inheritable(result_fd, False)  # Executed commands cannot write completion records.
    try:
        result = _supervise(fd, argv[2:], timeout, drain_success=True)
        completion.write_result(result_fd, result)
        return result.code
    finally:
        os.close(result_fd)
        os.close(fd)  # The Python transaction, not this child, owns LOCK_UN.


def run_mutation_subprocess(argv: list[str], *, cwd: str | None = None,
                            timeout: float = 30) -> subprocess.CompletedProcess[str]:
    """Run a GC mutation under inherited ownership and supervised timeout/drain."""
    if getattr(_LOCAL, "owner_pid", None) != os.getpid():
        raise RuntimeError("mutation subprocess requires an owned Python transaction")
    fd = int(_LOCAL.fd)
    _validate_fd(fd)
    env = {**os.environ, _FD_ENV: str(fd), _PID_ENV: str(os.getpid())}
    with tempfile.TemporaryFile() as report:
        command = [sys.executable, __file__, "--exec-inherited", str(report.fileno()), str(timeout), *argv]
        with subprocess.Popen(command, cwd=cwd, env=env, pass_fds=(fd, report.fileno()), text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            incomplete: completion.IncompleteCapture | None = None
            try:
                stdout, stderr = completion.communicate_while_supervised(child, _diagnostic)
            except completion.IncompleteCapture as partial:
                # Supervisor exited; its record still decides (hstack#1816).
                incomplete, stdout, stderr = partial, partial.stdout, partial.stderr
            except BaseException as exc:
                _abort_unless_shutdown_is_proven(child, argv, exc)
        result = _read_supervisor_record(child, report, stderr)
    return completion.completed_result(result, argv, timeout, stdout, stderr, incomplete)


def mutation_locked(function: Callable[P, R]) -> Callable[P, R]:  # noqa: UP047 — synced launcher supports Python 3.9
    """Serialize a complete Python decision/mutation, with in-process nesting."""
    @functools.wraps(function)
    def locked(*args: P.args, **kwargs: P.kwargs) -> R:
        with _THREAD_LOCK:
            if getattr(_LOCAL, "owner_pid", None) == os.getpid():
                return function(*args, **kwargs)
            if _FD_ENV in os.environ or _PID_ENV in os.environ:
                raise RuntimeError("nested external Python worktree transaction refused; inherited shell mutex present")
            fd = _acquire()
            _LOCAL.owner_pid, _LOCAL.fd = os.getpid(), fd
            try:
                result = function(*args, **kwargs)
                holder.clear_holder(mutex_path())  # before the unlock, so a successor's record is never the one cleared
                fcntl.flock(fd, fcntl.LOCK_UN)  # success only (as exec_locked): LOCK_UN would free an heir's fd too
                return result
            finally:
                holder.clear_holder(mutex_path())  # a failed mutation's record; a no-op after the success path
                del _LOCAL.owner_pid, _LOCAL.fd
                os.close(fd)  # after a failure only this: a remover that inherited fd keeps the mutex until it exits
    return locked


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 2 and argv[0] == "--verify":
            verify_shell_owner(int(argv[1]))
        elif len(argv) == 2 and argv[0] == "--note":
            return holder.note_step(mutex_path(), argv[1])
        elif argv == ["--holder"]:
            print(holder.describe(holder.read(mutex_path()), time.time())[0])
        elif argv and argv[0] == "--exec-inherited":
            return _exec_inherited(argv[1:])
        elif argv and argv[0] == "--exec":
            return exec_locked(argv[1:])
        elif len(argv) > 1 and argv[0] == "--exec-bounded":
            return exec_locked(argv[2:], _hold_bound(argv[1]))
        else:
            raise ValueError("usage: worktree_mutation_lock.py --exec COMMAND [ARGS] | "
                             "--exec-bounded SECONDS COMMAND [ARGS] | --verify SHELL_PID")
    except GroupNotProvablyStopped as exc:
        # BEFORE the RuntimeError handler it is a subclass of, and with its own
        # status: returning 1 here made this indistinguishable from an ordinary
        # failure, which the caller recovers from and then UNLOCKS -- releasing
        # the mutex for a survivor that is still running (agent-review HIGH on
        # hstack#1802 round 7).
        _diagnostic(f"worktree-mutation: {mutex_path()}: {exc}")
        return UNPROVABLE_DRAIN_EXIT
    except (OSError, RuntimeError, ValueError) as exc:
        _diagnostic(f"worktree-mutation: {mutex_path()}: {exc}")
        return holder.WAIT_EXPIRED_EXIT if isinstance(exc, holder.WaitExpired) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
