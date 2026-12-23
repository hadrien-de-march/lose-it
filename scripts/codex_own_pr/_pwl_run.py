"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import importlib
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from types import FrameType, ModuleType

from codex_own_pr._gh_backoff_sibling import gh_backoff
from codex_own_pr._pwl_acquire import (
    acquire_lease,
)
from codex_own_pr._pwl_config import (
    DEFAULT_TTL_SECONDS,
    PRResolutionError,
    PRWriterLease,
)
from codex_own_pr._pwl_release import (
    _lease_env_values,
    _LeaseHeartbeat,
    _signal_group,
    _Supervised,
    _TerminalHandoff,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def run_under_lease(
    *,
    repo_root: str,
    pr_number: int,
    argv: list[str],
    owner: str = "",
    engine: str = "",
    holder_kind: str = "",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> int:
    """Hold the PR writer lease for exactly the lifetime of ``argv`` (hstack#1857).

    The misuse-proof alternative to the ``eval "$(acquire ...)"`` recipe: the
    token never leaves this process, so there is no substitution that can come
    back empty and no fresh shell that must re-authenticate. ``argv`` never runs
    unless acquisition succeeded, and the release happens in ``finally`` with
    the in-memory token. The recorded owner is THIS process, which is alive for
    exactly as long as ``argv`` runs, so the pre-push ``guard-push`` sees a live
    owner, never the dead ``acquire`` subprocess of hstack#1820. SIGTERM, SIGINT
    and SIGHUP sent to this process are relayed to ``argv`` and this process
    keeps waiting, so the owner never dies (and the lease is never released)
    while the command it vouches for can still write. ``argv`` runs in its own
    process group and the lease is held until that WHOLE group has exited, so a
    writer spawned by a shell ``argv`` is covered too. Only an uncatchable
    SIGKILL can orphan ``argv``.
    Returns ``argv``'s exit code (128+N when it died of signal N), or 1 when the
    command succeeded but the lease vanished under it or a heartbeat failed -
    lost or unproven ownership is an integrity failure, not a success. When the
    supervision itself fails after the spawn, the command's group is terminated
    (SIGTERM, then SIGKILL) and waited out BEFORE the error propagates and the
    lease is released; any recorded supervision failure makes the result non-zero.
    """
    if not argv:
        raise ValueError(f"run_under_lease for PR #{pr_number} needs a command to run")
    lease = acquire_lease(
        repo_root=repo_root, pr_number=pr_number, owner=owner, engine=engine,
        holder_kind=holder_kind or "manual-run", ttl_seconds=ttl_seconds, command=shlex.join(argv),
        owner_pid=os.getpid(),
    )
    beats = _LeaseHeartbeat(lease, pr_number, ttl_seconds)
    # _run_relaying_signals returns or raises only once the command's process
    # group is provably empty, so releasing on either path never frees the PR
    # under a live writer.
    try:
        with beats:
            supervised = _run_relaying_signals(argv, env={**os.environ, **_lease_env_values(lease)})
    finally:
        released = _seam().release_lease(repo_root=lease.repo_root, pr_number=pr_number, token=lease.token)
    return _run_outcome(supervised.returncode, released=released,
                        failures=supervised.failures + beats.failures, lease=lease)


def _run_outcome(returncode: int, *, released: bool, failures: list[str], lease: PRWriterLease) -> int:
    """``run``'s exit code: the command's, unless supervising it failed.

    A lease that vanished under the command, a heartbeat that failed while it
    ran, or any other recorded supervision failure (a signal that could not be
    relayed, a group that could only be observed through the ``ps`` fallback)
    means the command may not have run under an exclusive, fully supervised
    lease - an integrity failure, never a success.
    """
    problems = list(failures)
    if not released:
        problems.append(
            f"the writer lease at {lease.path} was already gone when the command finished; "
            "something removed a lease whose owner was alive"
        )
    for problem in problems:
        print(f"hstack/pr-writer-lease: ERROR - PR #{lease.pr_number}: {problem}, so the command "
              "did NOT provably run under an exclusive lease.", file=sys.stderr)
    return (returncode or 1) if problems else returncode


_RELAYED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def _run_relaying_signals(argv: list[str], *, env: dict[str, str]) -> _Supervised:
    """Run ``argv`` in its OWN process group until every member has exited.

    Termination signals sent to this process are relayed to the whole group,
    not just the immediate child: a shell ``argv`` that spawned the actual
    writer must not let the lease be released while that writer is alive
    (hstack#1857 review). After the child exits this keeps waiting until the
    group is empty, so a descendant that winds down slowly still runs under the
    lease. The relay handlers are installed BEFORE the child starts; a signal
    that lands in between is queued and delivered the moment the group exists,
    and they are restored whatever the supervision raises.
    Returns the child's exit code (death-by-signal-N mapped to 128+N) together
    with every supervision failure recorded on the way, which the caller turns
    into a non-zero result.
    """
    supervisor = _GroupSupervisor()
    on_main_thread = threading.current_thread() is threading.main_thread()
    previous = [(sig, signal.signal(sig, supervisor.relay)) for sig in _RELAYED_SIGNALS] if on_main_thread else []
    try:
        returncode = supervisor.run(argv, env=env, terminal=_TerminalHandoff.open() if on_main_thread else None)
    finally:
        for sig, handler in previous:
            signal.signal(sig, handler)
    return _Supervised(returncode=returncode, failures=supervisor.failures)


# How long a terminated group gets to exit on SIGTERM before it is SIGKILLed.
GROUP_TERM_GRACE_SECONDS = 10.0


class _GroupSupervisor:
    """Owns one command's process group from spawn until it is provably empty.

    The invariant every path keeps: once the group exists, this process does
    not return or raise while a member may still be alive, so its caller never
    releases the lease under a live writer and the lease's recorded owner (this
    process) stays alive - hence the lease stays live - for exactly as long as
    the group does. A failure after the spawn (terminal handoff, the wait)
    terminates the group: SIGTERM, then SIGKILL after
    ``GROUP_TERM_GRACE_SECONDS``, then a wait until it is empty. An observation
    that cannot be made counts as "still alive" (see :func:`_group_alive`), so
    no path ends on a guess. Every anomaly is recorded in :attr:`failures`.
    """

    def __init__(self) -> None:
        self.pgid: int | None = None
        self.pending: list[int] = []
        self.failures: list[str] = []
        self._drained = False

    def relay(self, signum: int, _frame: FrameType | None) -> None:
        # Runs as a signal handler: raising here would surface inside whatever
        # the main code was doing, so a failed relay is recorded, not raised.
        if self.pgid is None:
            self.pending.append(signum)
            return
        self._signal(signum)

    def run(self, argv: list[str], *, env: dict[str, str], terminal: _TerminalHandoff | None) -> int:
        try:
            child = subprocess.Popen(argv, env=env, process_group=0)
        except BaseException:
            if terminal is not None:
                terminal.close()
            raise
        self.pgid = child.pid
        try:
            returncode = self._supervise(child, terminal)
        except BaseException as exc:
            self._terminate_and_drain(child, exc)
            raise
        return returncode if returncode >= 0 else 128 - returncode

    def _supervise(self, child: subprocess.Popen[bytes], terminal: _TerminalHandoff | None) -> int:
        try:
            if terminal is not None:
                terminal.give_to(child.pid)
            for signum in self.pending:
                self.relay(signum, None)
            returncode = child.wait()
            _wait_for_group_exit(child.pid, self.failures)
            self._drained = True
        finally:
            if terminal is not None:
                terminal.take_back()
        return returncode

    def _terminate_and_drain(self, child: subprocess.Popen[bytes], cause: BaseException) -> None:
        if self._drained:
            return
        _seam()._diagnose(f"hstack/pr-writer-lease: run: supervising the command failed ({type(cause).__name__}: "
                  f"{cause}); terminating its process group {child.pid} and waiting for it to exit before "
                  "the lease is released.")
        self._signal(signal.SIGTERM)
        deadline = time.monotonic() + _seam().GROUP_TERM_GRACE_SECONDS
        if not self._reap(child, _seam().GROUP_TERM_GRACE_SECONDS) or not _wait_for_group_exit(
            child.pid, self.failures, until=deadline
        ):
            _seam()._diagnose(f"hstack/pr-writer-lease: run: process group {child.pid} outlived SIGTERM by "
                      f"{_seam().GROUP_TERM_GRACE_SECONDS:.0f}s; sending SIGKILL.")
            self._signal(signal.SIGKILL)
            self._reap(child, None)
            _wait_for_group_exit(child.pid, self.failures)
        self._drained = True

    def _reap(self, child: subprocess.Popen[bytes], timeout: float | None) -> bool:
        # An unreaped child is a zombie that keeps the group probe answering
        # "alive" on Linux, so the child is always waited for, never skipped.
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        except OSError as exc:
            _record(self.failures, f"reaping the command (pid {child.pid}) failed: {exc}")
        return True

    def _signal(self, signum: int) -> None:
        assert self.pgid is not None
        try:
            _signal_group(self.pgid, signum)
        except OSError as exc:
            _record(self.failures, f"sending signal {signum} to process group {self.pgid} failed: {exc}")


def _record(failures: list[str], failure: str) -> None:
    """Keep a supervision failure for the exit code AND report it now.

    Reported at the moment it happens, not only in ``run``'s final summary: a
    failed relay leaves a long-running command in ``child.wait()``, and the
    operator whose SIGTERM did nothing must see why while it is still running.
    A repeating observation failure is one failure, not one per poll.
    """
    if failure not in failures:
        failures.append(failure)
        _seam()._diagnose(f"hstack/pr-writer-lease: run: supervision failure: {failure}")


def _group_has_members(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


# How long a command's leftovers may linger silently before ``run`` says why it
# is still holding the lease, and how often it repeats that afterwards.
GROUP_WAIT_FIRST_REPORT_SECONDS = 5.0


GROUP_WAIT_REPORT_EVERY_SECONDS = 30.0


def _wait_for_group_exit(pgid: int, failures: list[str], *, until: float | None = None) -> bool:
    """Block until process group ``pgid`` is empty, naming its survivors.

    Returns True once the group is empty, or False when the ``until`` monotonic
    deadline (used only by the SIGTERM grace) passes first.

    No deadline on purpose: releasing while a descendant can still write is
    what the lease exists to prevent. The wait is never silent, though - a
    lingering member (a backgrounded job, an ``ssh`` ControlPersist master) is
    reported on stderr with its pid and command, first after
    ``GROUP_WAIT_FIRST_REPORT_SECONDS`` and then every
    ``GROUP_WAIT_REPORT_EVERY_SECONDS``, so an operator can tell alive-and-holding
    from wedged and knows what to signal.
    """
    started = time.monotonic()
    next_report = started + _seam().GROUP_WAIT_FIRST_REPORT_SECONDS
    while _group_alive(pgid, failures):
        now = time.monotonic()
        if until is not None and now >= until:
            return False
        if now >= next_report:
            _seam()._diagnose(_group_wait_report(pgid, now - started))
            next_report = now + _seam().GROUP_WAIT_REPORT_EVERY_SECONDS
        time.sleep(0.1)
    return True


def _group_alive(pgid: int, failures: list[str]) -> bool:
    """Whether group ``pgid`` may still have a member, never guessing "empty".

    ``killpg(pgid, 0)`` is the primary probe; when it fails in any other way
    than ESRCH/EPERM, ``ps`` is asked instead, and when that fails too the group
    counts as ALIVE - an unobservable group must keep the lease held, not free
    it. Each fallback is recorded as a supervision failure.
    """
    try:
        return _seam()._group_has_members(pgid)
    except OSError as exc:
        _record(failures, f"probing process group {pgid} with killpg failed ({exc}); fell back to ps")
    try:
        return bool(_seam()._group_members_by_ps(pgid))
    except OSError as exc:
        _record(failures, f"listing process group {pgid} with ps failed ({exc}); treating it as still alive")
        return True


def _group_wait_report(pgid: int, waited: float) -> str:
    return (
        f"hstack/pr-writer-lease: run: the command exited {waited:.0f}s ago but its process group "
        f"{pgid} still has live members, so the PR writer lease stays HELD until they exit: "
        f"{_describe_group_members(pgid)}. Signal this run process (pid {os.getpid()}) to relay "
        "SIGTERM to them."
    )


def _describe_group_members(pgid: int) -> str:
    try:
        members = _seam()._group_members_by_ps(pgid)
    except OSError as exc:
        return f"(could not list them: {exc})"
    return "; ".join(members) or "(ps lists none: zombies not yet reaped)"


def _group_members_by_ps(pgid: int) -> list[str]:
    """``pid N (command)`` for each process ``ps`` lists in group ``pgid``.

    Raises OSError when ``ps`` cannot be run or fails, so no caller can mistake
    a failed listing for an empty group.
    """
    try:
        listing = subprocess.run(
            ["ps", "-ww", "-A", "-o", "pid=,pgid=,command="], capture_output=True, text=True, timeout=10, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"ps timed out after {exc.timeout}s") from exc
    if listing.returncode != 0:
        raise OSError(f"ps exited {listing.returncode}: {listing.stderr.strip()}")
    members: list[str] = []
    for line in listing.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[1] == str(pgid):
            members.append(f"pid {fields[0]} ({fields[2] if len(fields) == 3 else '?'})")
    return members


#: Seconds one GitHub lookup may take: 35-43 s measured on 2026-12-22 on a host at load 440-570, where the former
#: 15 s refused four pushes. Still a limit: past it the lookup is refused, never read as "no PR".
_GH_LOOKUP_TIMEOUT_SECONDS = 90


def _gh_open_pr_for_branch(
    repo_root: str, branch: str, timeout: float = _GH_LOOKUP_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    try:
        argv = ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number",
                "--jq", ".[0].number // empty"]
        # GitHub's secondary rate limit answers with the primary limit's words: bounded backoff, then a refusal that
        # says so (hstack#6433). A timeout stays this function's own PRResolutionError below.
        return gh_backoff().run_with_backoff(
            lambda: _seam()._SUBPROCESS_RUN(
                argv, cwd=repo_root, check=False, capture_output=True, text=True, timeout=timeout
            ),
            f"gh pr list --head {branch}",
            transient=False,
        )
    except OSError as exc:
        raise PRResolutionError(
            f"could not run gh to resolve branch {branch!r} in {repo_root}: {exc}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PRResolutionError(
            f"timed out resolving open PR for branch {branch!r} in {repo_root}: "
            f"no answer in {timeout:g} s"
        ) from exc
