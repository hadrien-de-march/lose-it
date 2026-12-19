"""Reading a finished mutation supervisor's completion record.

Split from ``worktree_mutation_lock.py`` at the fleet's 400-line file cap, like
``worktree_mutation_drain.py`` and ``worktree_mutation_abort.py`` before it:
the step after the supervisor exits, where its RECORD -- never its exit status
-- decides between an ordinary outcome and an unrecoverable drain refusal.
"""
from __future__ import annotations

import subprocess
from typing import BinaryIO

if __package__:
    from . import worktree_mutation_result as completion
    from .worktree_mutation_drain import UNPROVABLE_DRAIN_EXIT
    from .worktree_mutation_drain import diagnostic as _diagnostic
else:
    import os
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import worktree_mutation_result as completion  # type: ignore[import-not-found,no-redef]
    from worktree_mutation_drain import UNPROVABLE_DRAIN_EXIT  # type: ignore[import-not-found,no-redef]
    from worktree_mutation_drain import diagnostic as _diagnostic  # type: ignore[no-redef]


def _read_supervisor_record(
    child: subprocess.Popen[str], report: BinaryIO, stderr: str
) -> completion.MutationResult:
    """The supervisor's recorded outcome; a signal death or an unprovable drain exits WITHOUT unlock."""
    if child.returncode < 0:
        _diagnostic(f"worktree-mutation: supervisor {child.pid} killed by signal {-child.returncode}; "
                    "aborting GC without unlock; surviving descendants retain inherited ownership")
        raise SystemExit(128 - child.returncode)
    # THE RECORD DISCRIMINATES, NOT THE STATUS. Round 8 keyed the drain
    # refusal on `returncode == UNPROVABLE_DRAIN_EXIT`, but that status
    # belongs to the WRAPPED COMMAND: a command exiting 125 of its own
    # accord writes a perfectly valid completion record and was then read
    # as a drain refusal, aborting the entire GC sweep (agent-review HIGH
    # on hstack#1802 round 8, on round 8's own change).
    #
    # The record is the authoritative outcome and it separates the two
    # exactly: the supervisor that refuses a drain dies BEFORE writing one,
    # while any ordinary exit -- 125 included -- leaves a record whose
    # `code` `read_result` checks against the status.
    try:
        result = completion.read_result(report, child.returncode, stderr)
    except subprocess.SubprocessError:
        if child.returncode != UNPROVABLE_DRAIN_EXIT:
            raise
        # The invariant at `_abort_unless_shutdown_is_proven`: a
        # descendant may still be mutating the worktree, so this exit must
        # be unrecoverable.
        #
        # The supervisor's own stderr is REPLAYED rather than summarised:
        # it names the group and which observation failed, and "could not
        # prove its group stopped" cannot tell a process-inventory timeout
        # from a fork or permission failure (agent-review MEDIUM).
        _diagnostic(f"worktree-mutation: supervisor {child.pid} could not prove its group stopped; "
                    "aborting GC without unlock; surviving descendants retain inherited ownership")
        if stderr:
            _diagnostic(f"worktree-mutation: the supervisor said: {stderr.rstrip()}")
        raise SystemExit(UNPROVABLE_DRAIN_EXIT) from None
    return result
