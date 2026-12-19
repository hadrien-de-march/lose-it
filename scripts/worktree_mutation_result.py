"""How a supervised mutation ENDS: its completion record, and the waits that
establish it.

Completion records keep launch errors and signals distinct from exit codes;
`classify_completion` decides WHICH of several simultaneous endings a run
reports, and `communicate_while_supervised` waits for one to become readable
without letting a pipe outlive the supervisor that was meant to close it.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from typing import BinaryIO, NamedTuple

# How often the supervisor's liveness is re-checked while reading its output,
# and how long a normal exit is given to flush once it is gone.
PIPE_POLL_SECONDS = 0.5
ORPHAN_PIPE_GRACE_SECONDS = 5.0


class IncompleteCapture(subprocess.SubprocessError):
    """The output pipes were abandoned before EOF, so the capture is PARTIAL.

    `communicate_while_supervised` gives up on a pipe that a surviving
    descendant still holds, and it used to report that as an ordinary return.
    An exit-zero command then looked like one that printed only what had been
    read so far -- `_prune_one_repo` counted zero pruned entries and reported
    OK (agent-review MEDIUM on hstack#1802, hstack#1816). Carrying the partial
    output in an exception keeps what was read AND makes the gap a failure.
    `cmd`/`returncode` are filled in by `completed_result` once the record
    says how the command ended.
    """

    def __init__(self, reason: str, stdout: str, stderr: str) -> None:
        super().__init__(reason)
        self.reason, self.stdout, self.stderr = reason, stdout, stderr
        self.cmd: list[str] = []
        self.returncode: int | None = None

    def __str__(self) -> str:
        return (f"command {self.cmd!r} exited {self.returncode} but its output capture is incomplete: "
                f"{self.reason}; partial stdout={self.stdout!r}; partial stderr={self.stderr!r}")


class MutationResult(NamedTuple):
    code: int
    kind: str = "exit"
    error_number: int = 0
    detail: str = ""


def write_launch_error(fd: int, error: OSError) -> None:
    # The supervisor waits before reading; keep the single pipe write bounded.
    os.write(fd, f"E{error.errno or 0}\n{error}".encode()[:2048])


def read_launch_error(fd: int, prefix: bytes = b"") -> MutationResult | None:
    data = prefix + os.read(fd, 4096)
    if not data:
        return None  # CLOEXEC closed the launch channel after a successful exec.
    number, detail = data[1:].split(b"\n", 1)
    if not data.startswith(b"E") or not number.isdigit():
        raise RuntimeError("mutation child returned an invalid launch-error record")
    return MutationResult(127, "launch", int(number), detail.decode(errors="replace"))


def write_result(fd: int, result: MutationResult) -> None:
    os.write(fd, json.dumps(result).encode())


def read_result(stream: BinaryIO, returncode: int, stderr: str) -> MutationResult:
    stream.seek(0)
    try:
        record: object = json.load(stream)
        if not isinstance(record, list) or len(record) != 4:
            raise ValueError("expected a four-field completion record")
        code, kind, number, detail = record
        if (type(code) is not int or not isinstance(kind, str) or type(number) is not int
                or not isinstance(detail, str) or kind not in {"exit", "signal", "timeout", "launch"}
                or code != returncode):
            raise ValueError("invalid completion fields or supervisor exit mismatch")
        return MutationResult(code, kind, number, detail)
    except (ValueError, OSError) as exc:
        raise subprocess.SubprocessError(f"mutation supervisor completion unavailable: {exc}; {stderr}") from exc


def completed_result(result: MutationResult, argv: list[str], timeout: float, stdout: str, stderr: str,
                     incomplete: IncompleteCapture | None) -> subprocess.CompletedProcess[str]:
    """The caller-facing outcome. The RECORD's kind is authoritative, so a
    cancellation, timeout or launch failure is reported as itself even when
    the capture was also cut short; only an ordinary exit becomes a capture
    failure (hstack#1816)."""
    if result.kind == "signal":
        try:
            os.write(2, f"worktree-mutation: command {argv!r} killed/cancelled by signal "
                     f"{result.code - 128}; aborting GC transaction\n".encode())
        except OSError:
            pass  # Diagnostics cannot replace the authoritative cancellation.
        raise SystemExit(result.code)
    if result.kind == "timeout":
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr)
    if result.kind == "launch":
        raise OSError(result.error_number, result.detail, argv[0])
    if incomplete is not None:
        incomplete.cmd, incomplete.returncode = argv, result.code
        raise incomplete
    return subprocess.CompletedProcess(argv, result.code, stdout, stderr)


def classify_completion(received: int, cancelled: int, result: int, group: int,
                        timeout: float | None, diagnose: Callable[[str], None],
                        timeout_signals: set[int]) -> MutationResult:
    """Which event the supervised run should REPORT, when several happened.

    Draining can receive a cancellation, or expire the timer after the leader
    exits, and it can receive BOTH -- the timer first and the operator's
    interrupt during the drain. Only the first signal to arrive is recorded as
    `received`, so before hstack#1802 that pair was reported as a plain timeout;
    `_remove_slot` treats a timeout as one slot's ordinary failure and goes on
    to delete later slots, which is the opposite of what the interrupt asked
    for. Cancellation therefore takes precedence over the timer here
    (agent-review HIGH on hstack#1802).

    ``timeout_signals`` is what the drain ACTUALLY sent, and it is deliberately
    REQUIRED rather than defaulted. An omitted set reads as "the drain sent
    nothing", which turns every ordinary timeout-kill into a reported
    cancellation and aborts the sweep -- the exact defect this parameter exists
    to fix, reintroduced through a default. There is one caller and it always
    knows, so a missing argument should be a loud TypeError, not a silently
    inverted verdict.
    """
    if received == signal.SIGALRM and result < 0 and -result not in timeout_signals:
        # A tty Ctrl-C goes to the FOREGROUND group, which `_give_terminal` has
        # made the child's -- so the supervisor's handler never runs and
        # `cancelled` stays zero. The command's death signal is then the only
        # record that it happened, and a signal this drain never sent cannot
        # have come from the drain (agent-review HIGH on hstack#1802, round 3).
        cancelled = cancelled or -result
    if cancelled:
        if received == signal.SIGALRM:
            diagnose(f"worktree-mutation: group {group} exceeded {timeout}s and was then cancelled by "
                        f"signal {cancelled} while draining; reporting the cancellation, so the caller "
                        "aborts instead of treating this as one slot's timeout")
        return MutationResult(128 + cancelled, "signal")
    if received == signal.SIGALRM:
        diagnose(f"worktree-mutation: group {group} exceeded {timeout}s; stopped before return")
        return MutationResult(124, "timeout")
    outcome = 128 + received if received else result if result >= 0 else 128 - result
    return MutationResult(outcome, "signal" if received or result < 0 else "exit")


def close_capture(child: subprocess.Popen[str]) -> None:
    for stream in (child.stdout, child.stderr):
        if stream is not None:
            stream.close()


def _partial_text(value: object) -> str:
    """What ``TimeoutExpired`` carries, as text.

    `subprocess.TimeoutExpired.stdout` is BYTES even when the `Popen` was
    opened in text mode (measured on CPython 3.14), so a caller that trusts the
    declared mode logs a `b'...'` repr instead of the message. Undecodable
    bytes are replaced rather than raising: this runs on the path that reports
    why a mutation could not be proven stopped, and it must not fail there.
    """
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _stop_capture(child: subprocess.Popen[str], diagnose: Callable[[str], None], reason: str,
                  captured: tuple[str, str] = ("", "")) -> tuple[str, str]:
    """Abandon the pipes, but NOT what was already read off them.

    This returned `"", ""`. The caller replays the supervisor's own account of
    the failure with `if stderr:`, so on the one path that most needs it --
    an unprovable drain, where the message says WHY, `/bin/ps` not answering or
    the fork cap -- an empty capture silently suppressed it. Everything read
    before the descendant wedged the pipe is real output that was already in
    hand (agent-review MEDIUM on hstack#1802).
    """
    close_capture(child)
    diagnose(f"worktree-mutation: supervisor {child.pid} {reason}")
    return captured


def communicate_while_supervised(child: subprocess.Popen[str],
                                 diagnose: Callable[[str], None]) -> tuple[str, str]:
    """``communicate()``, bounded by the SUPERVISOR rather than by pipe EOF.

    `communicate()` returns when the pipes close, which is not the same event
    as the supervisor exiting: a remover that outlives its supervisor's SIGKILL
    still holds the inherited stdout and stderr, so EOF never arrives and the
    caller waits on a process nothing is going to stop. The timeout mechanism
    died with the supervisor, so nothing else bounds that wait either
    (agent-review HIGH on hstack#1802).

    While the supervisor is alive its own timer is the bound and this simply
    keeps reading. Once it is gone, a short grace lets a normal exit flush, and
    then the descriptors are closed and whatever a survivor still holds is
    abandoned -- LOUDLY, because the caller uses the supervisor's exit status to
    decide whether to abort GC without unlocking, and that decision must not be
    hostage to a pipe. That abandonment RAISES `IncompleteCapture` carrying what
    was read, so a partial capture can never pass for a complete one.
    """
    orphan_deadline: float | None = None
    # REPLACED, never appended: the buffer `TimeoutExpired` reports is
    # CUMULATIVE -- successive timeouts on one `Popen` each carry everything
    # read so far (measured), so appending would repeat every earlier chunk.
    seen: tuple[str, str] = ("", "")
    while True:
        code = child.poll()
        if code is not None and code < 0:
            return _stop_capture(child, diagnose, f"killed by signal {-code}; aborting capture; "
                                 "surviving descendants retain inherited mutex ownership", seen)
        try:
            return child.communicate(timeout=PIPE_POLL_SECONDS)
        except subprocess.TimeoutExpired as expired:
            seen = (_partial_text(expired.stdout), _partial_text(expired.stderr))
            if child.poll() is None:
                orphan_deadline = None  # Supervisor alive: its timer bounds this.
                continue
            if orphan_deadline is None:
                orphan_deadline = time.monotonic() + ORPHAN_PIPE_GRACE_SECONDS
            elif time.monotonic() >= orphan_deadline:
                reason = (f"exited but its output pipes stayed open for {ORPHAN_PIPE_GRACE_SECONDS}s; a "
                          "descendant still holds them. Abandoning unread output so the caller can act on "
                          "the exit status")
                raise IncompleteCapture(reason, *_stop_capture(child, diagnose, reason, seen))
