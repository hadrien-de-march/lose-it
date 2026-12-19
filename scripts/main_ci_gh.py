#!/usr/bin/env python3
"""Every ``gh`` call the Main CI slot makes is BOUNDED.

``gh`` has no timeout of its own, so one stalled API request would hang any
"bounded" wait built on it — a survey, the post-dispatch wait — indefinitely.
Two bounds apply to every call:

  * :data:`GH_CALL_TIMEOUT_SEC` — no single call runs longer, budget or not;
  * a caller's :func:`time_budget` — a call STARTS only with time left in it,
    and runs for at most that time. Budgets nest, and the tighter one wins.

A call that runs out of time is KILLED together with its whole process group
(``gh`` may spawn helpers of its own), and the caller gets a
:class:`ProbeError` naming the command and the bound — never an empty answer,
which would read as "nothing is there".

Split out of ``main_ci_slot.py`` so that every reader in the porting program
(the slot now, the batch ledger and converger in later prompts) calls ``gh``
through the same bound. Ported with the porting program's donor slot reader by
Prompt 13 of ``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_gh.py
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import signal
import subprocess
import time
from collections.abc import Iterator, Sequence

#: The longest any single ``gh`` call may run. Minutes, not seconds: a paged
#: run listing can legitimately take a while — but never forever.
GH_CALL_TIMEOUT_SEC = 120.0

#: How long the cleanup after a kill may spend draining the pipes, and then
#: reaping the process. Bounded because a helper that escaped the killed group
#: can hold the pipes open for as long as it lives.
CLEANUP_DRAIN_SEC = 5.0

_BUDGET_ENDS: contextvars.ContextVar[float | None] = contextvars.ContextVar("main_ci_gh_budget_ends", default=None)


class ProbeError(RuntimeError):
    """A ``gh`` call or its payload could not be resolved — fail loud."""


@contextlib.contextmanager
def time_budget(seconds: float) -> Iterator[None]:
    """Every ``gh`` call inside the block starts only with time left, and ends by the budget."""
    ends = time.monotonic() + max(seconds, 0.0)
    outer = _BUDGET_ENDS.get()
    token = _BUDGET_ENDS.set(ends if outer is None else min(outer, ends))
    try:
        yield
    finally:
        _BUDGET_ENDS.reset(token)


def call_timeout(args: Sequence[str]) -> float:
    """The time this call may take: the per-call cap, or less when a budget is running out."""
    ends = _BUDGET_ENDS.get()
    if ends is None:
        return GH_CALL_TIMEOUT_SEC
    remaining = ends - time.monotonic()
    if remaining <= 0:
        raise ProbeError(f"`gh {' '.join(args)}` was not started: no time was left before the caller's deadline.")
    return min(GH_CALL_TIMEOUT_SEC, remaining)


def gh(args: Sequence[str]) -> str:
    """``gh <args>``'s stdout, bounded; :class:`ProbeError` on a non-zero exit or on running out of time."""
    timeout = call_timeout(args)
    try:
        returncode, out, err = _run_killable(["gh", *args], timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(
            f"`gh {' '.join(args)}` did not answer within {timeout:.1f}s and was killed with its process "
            f"group; nothing it would have returned was read."
        ) from exc
    if returncode != 0:
        raise ProbeError(f"`gh {' '.join(args)}` exited {returncode}: {err.strip() or '<no stderr>'}")
    return out


def _run_killable(argv: list[str], timeout: float) -> tuple[int, str, str]:
    """Run ``argv`` in its own process group; on ANY interruption, kill the whole group.

    Its own group because the child is then shielded from the terminal's
    signals, so an interrupted caller must end it explicitly or leave it running.
    """
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        _kill_group(proc.pid)
        _reap_after_kill(proc)
        raise
    return proc.returncode, out, err


def _reap_after_kill(proc: subprocess.Popen[str]) -> None:
    """Drain and reap a group-killed ``proc``, each step bounded by :data:`CLEANUP_DRAIN_SEC`.

    Killing the group does not close the pipes: a helper that left the group
    (``setsid``) keeps its inherited stdout/stderr open, and an unbounded drain
    would wait on IT — defeating the very timeout that triggered the kill. Its
    output is abandoned instead; ``proc`` itself led the group, so it is dead
    and the reap returns at once.
    """
    try:
        proc.communicate(timeout=CLEANUP_DRAIN_SEC)
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        proc.wait(timeout=CLEANUP_DRAIN_SEC)


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        # The group exited between the timeout and the kill: nothing is left
        # running, which is what the kill was for.
        return
