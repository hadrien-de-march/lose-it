"""One pass of the audit: what it reads and collects, and how a result is counted and recorded."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property

import launchd_jobs
import session_review_audit_state as states
from session_review_audit_clock import CLOCK_SECONDS
from session_review_audit_lent_logs import SessionLogs
from session_review_audit_state import RunState, State
from session_review_audit_versions import Versions
from session_review_kept import drop_copies, kept_pages
from session_review_records import Api, Audit, Records, audit_text, day_anchor, post_status, read_records
from session_review_standing import CLEAN, DAY, MISSING, TAMPERED

JOB = "session-review-audit"
INTERVAL_SECONDS = launchd_jobs.find(JOB).interval
#: Days of records a pass reads: a consequence lasts a week and may rest on a start that was judged days later.
RECORD_DAYS = 15
#: UNVALIDATED: judgements. Passes must agree so that one bad read of a busy disk accuses nobody.
PASSES = {CLEAN: 1, TAMPERED: 2, MISSING: 4}
#: Two looks nearer to each other than this are one: a pass started by hand right after another agrees with nothing.
APART_SECONDS = INTERVAL_SECONDS / 2
#: A log that is gone may come back, so a missing run is compared again, but not in every pass.
AGAIN_SECONDS = 6 * 3600.0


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
    session_logs: SessionLogs = field(default_factory=SessionLogs)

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


def first_seen(one: Pass, run_id: str) -> RunState:
    """A run or a push without a state. The audits from before this state began were this job's, as far as it can know;
    GitHub's clock may be a little ahead."""
    until = one.state.began + CLOCK_SECONDS
    earlier = [item.result for item in one.known.audits if item.run_id == run_id and item.at <= until]
    posted = TAMPERED if TAMPERED in earlier else earlier[-1] if earlier else ""
    return RunState(wrote=earlier, posted=posted)


def count(one: Pass, kept: RunState, result: str, key: str) -> None:
    """Remember the judgement, and how many passes in a row agreed on it."""
    if (result, key) != (kept.result, kept.key):
        kept.result, kept.key, kept.passes, kept.looked = result, key, 1, one.now
    elif one.now - kept.looked >= APART_SECONDS:
        kept.passes, kept.looked = kept.passes + 1, one.now


def record(one: Pass, run_id: str, kept: RunState, why: str, what: str = "run") -> None:
    """Write the result on GitHub. The state goes first: a pass stopped in between must not accuse itself later."""
    say(f"{what} {run_id}: {kept.result} ({why}){', not recorded: dry run' if one.dry else ''}")
    if one.dry:
        return
    kept.wrote.append(kept.result)  # also for a post repeated because its answer was lost: it may be on record
    one.save()
    post_status(one.api, one.repo, one.anchor, audit_text(run_id, kept.result))
    kept.posted = kept.result
    one.known = replace(one.known, audits=(*one.known.audits, Audit(run_id, kept.result, one.now)))
    one.save()
