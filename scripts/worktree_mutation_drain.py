"""Draining a supervised process group, and the diagnostics that outlive it.

A cancelled mutation is only finished once every member of the child's process
group is provably gone: until then the kernel mutex must be retained, because a
survivor still holds the worktree the lock protects. `drain_group` signals the
group and waits for that proof; `hold_unproven_group` is what happens when the
proof cannot be obtained at all.

`diagnostic` lives here rather than with the lock because the caller that owned
stderr can depart while this draining is still mandatory.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable

CANCEL_GRACE_SECONDS = 5.0

# How long a group may stay UNPROVABLE before the drain gives up and says so.
#
# The wait used to be unbounded, on the reasoning that releasing the mutex while
# a survivor might still hold the worktree is worse than waiting. Two things
# make that the wrong trade. First, `/bin/ps` is the only observation this
# module has, and EVERY way it fails -- a 10s timeout on a host with thousands
# of processes, a non-zero status, `BlockingIOError` when the host is out of
# forks -- arrives here; those are exactly the conditions of a busy CI host, not
# exotic ones. Second, waiting forever does not keep the promise it appears to:
# the process never exits, so the mutex is never released, and every LATER
# mutation blocks on it too. A rare uncertainty becomes a certain, permanent
# outage of the whole mechanism.
#
# So the wait is bounded and the failure is LOUD. The child inherits the mutex
# descriptor (`os.set_inheritable(fd, True)` in the lock module), so a survivor
# that still holds the worktree normally still holds the lock after this process
# leaves -- the descriptor, not this loop, is what retains it. The residual case
# the diagnostic must name is the one where it does not: a descendant that
# closed the descriptor and is still running.
UNPROVEN_HOLD_SECONDS = 120.0

# The status a supervisor exits with when a drained group could not be proven
# gone. It is DISTINCT from 1 because the caller must be able to tell this apart
# from an ordinary failure: an ordinary failure lets the transaction finish and
# UNLOCK, and unlocking is exactly what must not happen here -- an explicit
# LOCK_UN releases the mutex for the surviving descendants too, since fork
# SHARES the open file description the lock lives on. Merely CLOSING the
# descriptor leaves the survivor holding it, which is the outcome this status
# is routed to. (Measured both ways; see the round-8 note in the PR.)
UNPROVABLE_DRAIN_EXIT = 125

_DRAINING: set[int] = set()


class GroupNotProvablyStopped(RuntimeError):
    """A drained group could not be observed to exit within the bound."""


def _name_the_trigger(cause: BaseException) -> str:
    """Which of the known host states produced this observation failure.

    The two documented ones need OPPOSITE responses -- a `ps` that timed out
    says the process table is too large to enumerate, a fork failure says the
    per-UID cap is already reached -- and an exception repr buries that.
    """
    if isinstance(cause, subprocess.TimeoutExpired):
        return ("/bin/ps did not answer within its timeout, which is the process-table-too-large "
                "state; count the table and look for a leaked wrapper family")
    if isinstance(cause, BlockingIOError):
        return ("the host could not fork, so the per-UID process cap is already reached; "
                "compare the process count against kern.maxprocperuid")
    if isinstance(cause, subprocess.CalledProcessError):
        return f"/bin/ps exited {cause.returncode}, so the inventory itself is broken here"
    return "an observation failure outside the two states seen on this fleet"


def _await_group_exit(group: int, deadline: float) -> tuple[bool, BaseException | None]:
    """`(stopped, last observation failure)` -- False once `deadline` passes.

    An observation FAILURE is not a group that is still alive; it is no
    observation at all. It is retried until the bound, and the LAST one is
    handed back rather than swallowed, because it is the only thing that can
    say WHICH host state stopped the drain.
    """
    last: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            if group_stopped(group):
                return True, None
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            last = exc
            diagnostic(f"worktree-mutation: cannot observe group {group}: {exc}; retrying until the bound")
        time.sleep(0.05)
    return False, last


def _unprovable_message(group: int, cause: BaseException | None, waited: float) -> str:
    """One text for both refusal sites, so they cannot drift apart."""
    observed = f"Observed: {cause!r} -- {_name_the_trigger(cause)}. " if cause is not None else ""
    return (f"group {group} could not be observed to exit within {waited:.0f}s. {observed}"
            f"The mutex descriptor is inherited, and fork SHARES the open file description a "
            f"flock lives on -- so a survivor retains the lock only while nothing UNLOCKS it "
            f"explicitly; this refusal is routed to abort without unlocking. A descendant that "
            f"CLOSED that descriptor and is still running holds nothing, and cannot be ruled "
            f"out from here. Inspect group {group}.")


def diagnostic(message: str) -> None:
    # A departed caller can close stderr while descendants still need draining.
    # Diagnostics must never interrupt that mandatory lifecycle work.
    try:
        os.write(2, (message + "\n").encode())
    except OSError:
        return


def group_stopped(group: int) -> bool:
    # Own session: once the supervisor holds the terminal again, a tty Ctrl-C
    # reaches every member of the foreground group, and a probe killed mid-drain
    # would strand the drain in `hold_unproven_group` instead of finishing it.
    observed = subprocess.run(["/bin/ps", "-ax", "-o", "pid=,pgid=,stat="], check=True,
                              capture_output=True, text=True, timeout=10, start_new_session=True)
    rows = [line.split() for line in observed.stdout.splitlines()]
    if any(len(row) != 3 for row in rows):
        raise RuntimeError(f"cannot parse process-group membership for {group}")
    members = [row for row in rows if int(row[1]) == group]
    return all(row[2].startswith("Z") for row in members)


def _gone_after_esrch(group: int) -> bool:
    """ESRCH from killpg says no member exists; ONE inventory confirms it (hstack#2405).

    Only a successful inventory proves the group gone: an inventory failure, or
    a member still listed, keeps the fail-closed hold below.
    """
    try:
        return group_stopped(group)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        # Named, never swallowed (hstack#2432): the hold that follows is explained by THIS failure.
        diagnostic(f"worktree-mutation: killpg found no member of group {group} (ESRCH), but the process "
                   f"inventory that would confirm it failed: {exc!r}; falling back to the fail-closed hold")
        return False


def hold_unproven_group(group: int, cause: BaseException) -> None:
    """Wait, BOUNDED, for proof that an unobservable group is gone.

    Raises `GroupNotProvablyStopped` when the bound passes, because the only
    honest report at that point is that we do not know -- and a caller that is
    told cannot-observe can fail a run, while a caller left in a loop cannot do
    anything at all. See `UNPROVEN_HOLD_SECONDS` for why this is not the unsafe
    direction.
    """
    if isinstance(cause, ProcessLookupError) and _gone_after_esrch(group):
        return
    diagnostic(f"worktree-mutation: cannot prove group {group} stopped: {cause}; retaining kernel mutex")
    stopped, later = _await_group_exit(group, time.monotonic() + UNPROVEN_HOLD_SECONDS)
    if stopped:
        return
    raise GroupNotProvablyStopped(_unprovable_message(group, later or cause, UNPROVEN_HOLD_SECONDS))


def send_group_signal(group: int, signum: int, sent_signals: set[int] | None) -> None:
    os.killpg(group, signum)
    if sent_signals is not None:
        sent_signals.add(signum)


def drain_group(group: int, signum: int, sent_signals: set[int] | None = None,
                *, after_signal: Callable[[], None] | None = None) -> None:
    """Signal the group, then WAIT for proof that every member is gone.

    ``after_signal`` runs between those two, and the ordering is the contract,
    not a detail. Its caller uses it to take the terminal back from the group
    (`_reclaim_and_drain`), and doing that BEFORE the signal turns a child still
    reading the terminal into a background reader: SIGTTIN stops it, and a
    stopped process never runs the handler for the signal about to arrive. The
    interrupt this exists to catch is typed during the WAIT, so the signal goes
    out while the group can still act on it and the terminal comes back before
    the waiting starts. It runs even when the signal could not be sent, because
    the unprovable-group hold below waits too -- and its OWN failure is reported
    and stepped over, never propagated: see the handler.
    """
    if group in _DRAINING:
        return
    _DRAINING.add(group)
    try:
        try:
            send_group_signal(group, signum, sent_signals)
        finally:
            if after_signal is not None:
                try:
                    after_signal()
                except OSError as exc:
                    # HOUSEKEEPING, never a reason to abandon the drain. The
                    # hold below waits forever by design, so letting this reach
                    # it skips the grace and the SIGKILL escalation entirely,
                    # and a descendant that ignores SIGTERM keeps the global
                    # mutex for good. If the terminal has gone (ENOTTY when it
                    # closed during cancellation) then the interrupt this
                    # reclaim exists to expose cannot be typed anyway -- while
                    # the group still holds the mutex and still has to die
                    # (agent-review HIGH on hstack#1802 round 6, on round 5's
                    # own change).
                    diagnostic(f"worktree-mutation: cannot hand the terminal back before draining group "
                               f"{group}: {exc}; the drain continues, but an interrupt typed from here "
                               f"on is delivered to that group and this run will not observe it")
        # THE ESCALATION DOES NOT DEPEND ON BEING ABLE TO OBSERVE. Round 7 ran
        # the grace through a bare `group_stopped`, so a `/bin/ps` that failed
        # threw straight past the SIGKILL: a TERM-resistant child was then never
        # killed at all, and the supervisor left it alive holding the mutex --
        # strictly worse than the unbounded wait it replaced (agent-review HIGH
        # on hstack#1802 round 7, on round 7's own change). `_await_group_exit`
        # reports an observation failure and keeps waiting until ITS deadline,
        # so the grace still elapses and the kill still goes out when the
        # inventory is broken.
        stopped, _ = _await_group_exit(group, time.monotonic() + CANCEL_GRACE_SECONDS)
        if not stopped:
            diagnostic(f"worktree-mutation: group {group} survived cancellation; sending SIGKILL, mutex retained")
            send_group_signal(group, signal.SIGKILL, sent_signals)
        # SIGKILL cannot be caught, so this normally settles at once -- but the
        # OBSERVATION can still fail, and an unbounded wait on it is the trap
        # this round's bound exists to close.
        stopped, cause = _await_group_exit(group, time.monotonic() + UNPROVEN_HOLD_SECONDS)
        if not stopped:
            raise GroupNotProvablyStopped(_unprovable_message(group, cause, UNPROVEN_HOLD_SECONDS))
    except GroupNotProvablyStopped:
        # Already the refusal, already carrying the observation that produced
        # it. Re-catching it here wrapped it in a SECOND one whose "cause" was
        # the first refusal rather than the `/bin/ps` failure that happened, so
        # the trigger naming reported the generic branch.
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        # Darwin can deny killpg for zombies; only a successful inventory proves that.
        hold_unproven_group(group, exc)
    finally:
        _DRAINING.remove(group)
