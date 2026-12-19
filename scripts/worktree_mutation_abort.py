"""Giving up on a supervised mutation, and what that is allowed to raise.

Split from ``worktree_mutation_lock.py`` at the fleet's 400-line file cap -- the
same cap that produced ``worktree_mutation_drain.py``, along the seam four
rounds of review kept landing on: cancelling the child, and deciding what an
exit which cannot PROVE the descendants are gone must raise.
"""
from __future__ import annotations

import signal
import subprocess
from typing import NoReturn

if __package__:
    from . import worktree_mutation_result as completion
    from .worktree_mutation_drain import UNPROVABLE_DRAIN_EXIT
    from .worktree_mutation_drain import diagnostic as _diagnostic
    from .worktree_mutation_terminal import CANCEL_SIGNALS as _SIGNALS
else:
    import os
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import worktree_mutation_result as completion  # type: ignore[import-not-found,no-redef]
    from worktree_mutation_drain import UNPROVABLE_DRAIN_EXIT  # type: ignore[import-not-found,no-redef]
    from worktree_mutation_drain import diagnostic as _diagnostic  # type: ignore[no-redef]
    from worktree_mutation_terminal import CANCEL_SIGNALS as _SIGNALS  # type: ignore[import-not-found,no-redef]


def _cancel_mutation_subprocess(child: subprocess.Popen[str]) -> None:
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
    try:
        try:
            child.terminate()
        except OSError as exc:
            _diagnostic(f"worktree-mutation: cannot signal supervisor {child.pid}: {exc}; waiting for drain")
        try:
            # Bounded by the supervisor, not by EOF: cancellation signals are
            # BLOCKED here, so an unbounded wait would be uninterruptible.
            # Keep consuming output while the supervisor drains descendants.
            completion.communicate_while_supervised(child, _diagnostic)
        except completion.IncompleteCapture:
            pass  # Already diagnosed; the supervisor exited and the cancellation stays authoritative.
        except BaseException as exc:
            completion.close_capture(child)
            child.wait()  # Closed readers prevent an unread-pipe deadlock if capture itself failed.
            _diagnostic(f"worktree-mutation: supervisor {child.pid} capture failed during cancellation: {exc}")
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


# ONCE THE SUPERVISOR IS LAUNCHED, ANY EXIT THAT CANNOT PROVE THE DESCENDANTS
# ARE GONE MUST BE UNRECOVERABLE -- named here because four rounds each found it
# missing at one more exit path. `_remove_slot` catches `Exception`, so anything
# narrower than `SystemExit` lets GC continue and end by explicitly unlocking,
# which releases the mutex for the survivors too: `fork` SHARES the open file
# description an `flock` lives on. A cancellation is preserved, not replaced --
# `SystemExit` and `KeyboardInterrupt` are not `Exception` and are already
# unrecoverable (agent-review HIGH on hstack#1802 round 9).
def _abort_unless_shutdown_is_proven(child: subprocess.Popen[str], argv: list[str],
                                     exc: BaseException) -> NoReturn:
    _cancel_mutation_subprocess(child)
    if not isinstance(exc, Exception):
        raise exc
    _diagnostic(f"worktree-mutation: capturing {argv!r} failed: {exc!r}; the group was drained but this "
                "run cannot prove it finished; aborting GC without unlock; surviving descendants "
                "retain inherited ownership")
    raise SystemExit(UNPROVABLE_DRAIN_EXIT) from exc
