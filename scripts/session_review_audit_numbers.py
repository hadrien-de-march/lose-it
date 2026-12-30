"""The audit's numbers for the platform board: how often a server reviewer repeated a session's review, what came of it,
and how many such comparisons are still owed.

One file beside the audit's state, replaced by each pass that read the records. The board's row
``session_review_repeats`` reads it and asks GitHub nothing. It holds counts and times, never a session, a branch or a
path.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection
from dataclasses import asdict, dataclass
from pathlib import Path

import session_review_run
from session_review_audit_pass import RECORD_DAYS, Pass
from session_review_late import of_head, owed
from session_review_late_pass import answers
from session_review_records import Records, Verdict
from session_review_standing import DAY

SCHEMA = 1
#: How long GitHub's answer that a pull request is open or closed is believed. The second look asks again after a day
#: when it has room, so an older answer means that it has had none. That one was merged is believed for good.
BELIEVED_SECONDS = 2 * DAY


@dataclass(frozen=True)
class Numbers:
    """The session reviews that the review job accepted in *days* days. ``drawn``: they ask for a second review, a lent
    one in a server reviewer's place included. ``compared``, by result: ``agree``, ``miss`` (the server found a HIGH
    that the session missed) and ``extra`` (the reverse). ``no_need``: drawn, but the pull request is open, closed, or
    merged with another head than the reviewed one. ``owed``: the drawn ones that are left, the oldest from
    ``oldest_owed`` (0: none)."""

    at: float
    days: int
    accepted: int
    lent: int
    drawn: int
    compared: int
    agree: int
    miss: int
    extra: int
    no_need: int
    owed: int
    oldest_owed: float
    schema: int = SCHEMA


def path_of(repo: str) -> Path:
    """The file of one repository."""
    return session_review_run.root() / f"numbers.{repo.replace('/', '.')}.json"


def _no_need(one: Pass) -> set[str]:
    """The runs that need no comparison, as far as GitHub's answers say. A pull request can have one of them beside one
    that is owed: a review of the head that was merged, and one of a head before it."""
    said = answers(one)
    found: set[str] = set()
    for pr, runs in owed(one.known).items():
        if pr not in said:
            continue
        if said[pr].merged:
            found |= {run.run_id for run in runs} - {run.run_id for run in of_head(one.known, runs, said[pr].merged)}
        elif one.now - said[pr].at < BELIEVED_SECONDS:
            found |= {run.run_id for run in runs}
    return found


def count(known: Records, no_need: Collection[str], now: float) -> Numbers:
    """The numbers of these records; *no_need*: the runs that need no comparison."""
    first: dict[str, Verdict] = {}
    for one in known.verdicts:
        first.setdefault(one.run_id, one)  # a review job that ran again wrote its record again: the first is its age
    said = Counter({one.run_id: one.agree for one in known.verdicts if one.agree != "-"}.values())
    waiting = [one.run_id for runs in owed(known).values() for one in runs]
    left = [first[run_id].at for run_id in waiting if run_id not in no_need]
    return Numbers(
        now, RECORD_DAYS, len(first), sum(start.lent and start.run_id in first for start in known.starts),
        len({one.run_id for one in known.verdicts if one.sampled}), sum(said.values()), said["1"], said["miss"],
        said["extra"], len(waiting) - len(left), len(left), min(left, default=0.0))


def step(one: Pass) -> None:
    """Write the numbers of this pass. That they cannot be written fails the pass and loses nothing else of it."""
    if one.dry:
        return
    text = json.dumps(asdict(count(one.known, _no_need(one), one.now)), indent=1, sort_keys=True)
    try:
        session_review_run.write_atomic(path_of(one.repo), text.encode())
    except OSError as error:
        one.trouble.append(f"the numbers for the board were not written: {type(error).__name__}: {error}")
