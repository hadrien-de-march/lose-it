"""One pass of the audit: what it reads and collects."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property

import launchd_jobs
import session_review_audit_state as states
from session_review_audit_state import State
from session_review_audit_versions import Versions
from session_review_kept import drop_copies, kept_pages
from session_review_records import Api, Records, day_anchor, read_records
from session_review_standing import DAY

JOB = "session-review-audit"
INTERVAL_SECONDS = launchd_jobs.find(JOB).interval
#: Days of records a pass reads: a consequence lasts a week and may rest on a start that was judged days later.
RECORD_DAYS = 15


@dataclass
class Pass:
    """What one pass reads and collects. ``trouble``: what failed, one line each. ``failed``: the runs it could not
    compare. ``unread``: every reviewer's log that cannot be read, and when it last changed. ``read``: ``known`` holds
    what GitHub has, and is not empty for want of a reading."""

    api: Api
    repo: str
    now: float
    state: State
    dry: bool
    versions: Callable[[Api, str], Versions] = Versions
    known: Records = field(default_factory=Records)
    tags: Mapping[str, str] = field(default_factory=dict)
    trouble: list[str] = field(default_factory=list)
    failed: set[str] = field(default_factory=set)
    unread: dict[str, float] = field(default_factory=dict)
    read: bool = False

    @cached_property
    def anchor(self) -> str:
        """The commit that takes today's records."""
        today = datetime.fromtimestamp(self.now, timezone.utc).date()  # noqa: UP017 -- the shared modules' oldest Python
        return day_anchor(self.api, self.repo, today)

    def save(self) -> None:
        """Keep the state, unless nothing may be written."""
        if not self.dry:
            states.save(states.path_of(self.repo), self.state)


def read_known(one: Pass) -> Records:
    """Every record of the window, the older ones from this machine's copy. A session can write to that copy, and one
    without its start would never be judged: once a day the copy is dropped and GitHub alone is read. So does a dry
    run, which writes no copy."""
    if one.dry:
        return read_records(one.api, one.repo, one.now, RECORD_DAYS)
    whole = one.now - one.state.read_whole >= DAY
    if whole:
        drop_copies(one.repo)
    known = read_records(one.api, one.repo, one.now, RECORD_DAYS, read=kept_pages)
    one.state.read_whole = one.now if whole else one.state.read_whole
    return known


def say(text: str) -> None:
    """One line of the job's log."""
    print(f"session-review-audit: {text}", flush=True)
