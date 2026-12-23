"""The one module of the issue flow that writes to an issue: it posts the evidence, then closes the issue.

``cli`` calls it only under ``close --apply`` and ``hourly``. There is no reopen, no edit and no label call in this package. The two
calls are separate so that a throttled one is retried alone: retrying both would post the comment twice.
"""

from __future__ import annotations

import subprocess

from gh_backoff import run_gh

from .gh_read import GH_TIMEOUT_SECONDS, cause
from .masking import clip


class IssueWriteError(RuntimeError):
    """A write failed or was not confirmed; the message says what is known to be done and what to look at first."""


def _write(argv: list[str], left: str) -> None:
    named = f"`{' '.join(argv[:6])}`"  # up to the repository, never the comment's text
    try:
        done = run_gh(argv, timeout=GH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IssueWriteError(f"{named} did not run to its end: {cause(exc)}; {left}") from exc
    if done.returncode != 0:
        raise IssueWriteError(f"{named} exited {done.returncode}: {clip(done.stderr, 400)}; {left}")


def close_issue(repo: str, number: int, comment: str) -> None:
    """Post ``comment`` on the issue, then close it as completed. GitHub may have accepted a write that timed out here,
    so no failure claims to know the state it left."""
    _write(["gh", "issue", "comment", str(number), "--repo", repo, "--body", comment],
           "whether the evidence was posted is not confirmed: read the issue's last comment before trying again")
    _write(["gh", "issue", "close", str(number), "--repo", repo, "--reason", "completed"],
           "the evidence is posted, whether the issue closed is not confirmed: read its state, and close it by hand "
           "if it is still open")
