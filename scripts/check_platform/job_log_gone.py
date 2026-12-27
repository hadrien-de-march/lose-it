"""Why a job log cannot be read any more, in words, before ``gh``'s own.

GitHub deletes a job log after the repository's retention time (HTTP 410), and answers HTTP 404 for a log it does not
have. ``gh`` prints only the status, so a row that quotes a job log read like a broken command.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

_JOB_LOG: Final = re.compile(r"/actions/jobs/\d+/logs$")
#: The status and what it means for a job log, in the order they are tried.
REASONS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"\bBlobNotFound\b"),
     "the job log is gone: its file was deleted or never uploaded; rerun the job for a new one"),
    (re.compile(r"\bHTTP 410\b"),
     "the job log has expired: it is past the repository's log retention; read a newer run"),
    (re.compile(r"\bHTTP 404\b"),
     "GitHub has no log of this job: it was deleted, never uploaded, or the job still runs"),
)


def why_gone(argv: Sequence[str], said: str) -> str:
    """``"<why>: "`` for a ``gh api`` read of a job log that failed with *said*; empty for any other call or cause."""
    if not any(_JOB_LOG.search(word) for word in argv):
        return ""
    return next((f"{why}: " for status, why in REASONS if status.search(said)), "")
