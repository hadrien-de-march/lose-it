"""The audit's part of the second look: start the workflow for one owed comparison, when nobody else needs the reviewer.

One at a time, two an hour, none while a pull request waits for a reviewer, and none for a day after a start that ended
without a comparison: ten owed reviews are not ten vain starts. The workflow makes the review and the comparison
(session_review_late.py). A repository without that workflow on its default branch starts nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import session_review_audit_state as states
import session_review_late as late
import session_review_run
from session_review_audit_pass import Pass, say
from session_review_github import Api, ApiError
from session_review_records import Verdict
from session_review_standing import DAY

WORKFLOW = "session-review-sample.yml"
HOUR = 3600.0
#: UNVALIDATED: judgements. A review machine serves pull requests first.
PER_HOUR, REST_SECONDS = 2, DAY
#: A pull request that was closed is asked about again after this long.
ASK_AGAIN_SECONDS = DAY
_TITLE = re.compile(r"Second look at session review (\d+)\b")


@dataclass(frozen=True)
class Started:
    """One earlier start of the workflow, as GitHub lists it. ``well``: it ended with a comparison, or gave way."""

    run_id: str
    at: float
    done: bool
    well: bool


@dataclass(frozen=True)
class Answer:
    """What GitHub last said about a pull request that waits, and when: whether it was open, and the head that it was
    merged with, "" while it is not. A merged head stays what it is, so nobody asks about it again."""

    at: float
    still_open: bool
    merged: str = ""


def path_of(repo: str) -> Path:
    """The file of these answers."""
    return session_review_run.root() / f"second-look.{repo.replace('/', '.')}.json"


def _parsed(text: str) -> dict[int, Answer]:
    return {int(pr): Answer(float(said["at"]), bool(said["still_open"]), str(said.get("merged", "")))
            for pr, said in json.loads(text).items()}


def answers(one: Pass) -> dict[int, Answer]:
    """The kept answers, by pull request."""
    nothing: dict[int, Answer] = {}
    return states.load_or_new(path_of(one.repo), _parsed, nothing, one.now, one.dry)


def on_main(api: Api, repo: str) -> bool:
    """Whether the default branch has the workflow."""
    try:
        api("GET", f"repos/{repo}/contents/.github/workflows/{WORKFLOW}", None)
    except ApiError as error:
        if error.status == 404:
            return False
        raise
    return True


def earlier_starts(api: Api, repo: str) -> list[Started]:
    """The newest starts of the workflow, newest first."""
    found = []
    for row in late.listed(api, f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?per_page=100", "workflow_runs"):
        named = _TITLE.match(str(row.get("display_title")))
        at = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00")).timestamp()
        found.append(Started(named[1] if named else "", at, row.get("status") == "completed",
                             row.get("conclusion") in ("success", "skipped")))
    return found


def rest(started: Sequence[Started], now: float) -> str:
    """Why nothing may be started now for the sake of the earlier starts, "" when it may."""
    if any(not one.done for one in started):
        return "another second look is still running"
    if sum(now - one.at < HOUR for one in started) >= PER_HOUR:
        return f"{PER_HOUR} were started within the hour"
    if any(not one.well and now - one.at < REST_SECONDS for one in started):
        return "one ended without a comparison less than a day ago, and nothing follows it for a day"
    return ""


def in_order(waiting: dict[int, list[Verdict]], started: Sequence[Started]) -> list[int]:
    """The pull requests, the longest waiting first. One whose own start failed comes after all others, so that a
    change nobody can review holds up nobody."""
    failed = {one.run_id: one.at for one in reversed(started) if not one.well}
    return sorted(waiting, key=lambda pr: (max(failed.get(one.run_id, 0.0) for one in waiting[pr]), waiting[pr][0].at))


def _nothing_to_ask(said: Answer, one: Pass, runs: Sequence[Verdict]) -> bool:
    if said.merged:
        return not late.of_head(one.known, runs, said.merged)
    return not said.still_open and one.now - said.at < ASK_AGAIN_SECONDS


def first_merged(one: Pass, waiting: dict[int, list[Verdict]], order: Sequence[int]) -> tuple[int, late.Merged] | None:
    """The first pull request that was merged with a head whose review is owed a comparison. What GitHub says is kept:
    one that is closed or was merged with another head does not cost a call in every pass, and the board's numbers count
    only the reviews of a merged head as owed."""
    read = answers(one)
    kept = {pr: said for pr, said in read.items() if pr in waiting}
    chosen = None
    for pr in order:
        said = kept.get(pr)
        if said and _nothing_to_ask(said, one, waiting[pr]):
            continue
        merged = late.read_merged(one.api, one.repo, one.known, pr, waiting[pr])
        kept[pr] = Answer(one.now, merged.still_open, merged.head)
        if merged.runs:
            chosen = pr, merged
            break
    if kept != read and not one.dry:
        text = json.dumps({pr: asdict(said) for pr, said in kept.items()}, sort_keys=True)
        session_review_run.write_atomic(path_of(one.repo), text.encode())
    return chosen


def look(one: Pass) -> str:
    """Start at most one second look; what was started, or why nothing was, "" when nothing is owed."""
    waiting = late.owed(one.known)
    if not waiting:
        return ""
    count = f"{sum(map(len, waiting.values()))} drawn or lent review(s) of {len(waiting)} pull request(s) not compared"
    if not on_main(one.api, one.repo):
        return f"{count}; none started: the default branch has no .github/workflows/{WORKFLOW}"
    started = earlier_starts(one.api, one.repo)
    why = rest(started, one.now) or late.no_place(one.api, one.repo)
    if why:
        return f"{count}; none started: {why}"
    chosen = first_merged(one, waiting, in_order(waiting, started))
    if chosen is None:
        return f"{count}; none started: no pull request among them was merged with the reviewed head"
    pr, run_id = chosen[0], chosen[1].runs[0].run_id
    if not one.dry:
        one.api("POST", f"repos/{one.repo}/actions/workflows/{WORKFLOW}/dispatches",
                {"ref": "main", "inputs": {"pr": str(pr), "run_id": run_id}})
    return f"{count}; {'would start' if one.dry else 'started'} the one of #{pr} (run {run_id})"


def step(one: Pass) -> None:
    """The last thing of a pass. That none can be started is no failure of the audit: it is said, and the next pass
    tries again."""
    try:
        said = look(one)
    except (ApiError, LookupError, OSError, TypeError, ValueError) as error:
        said = f"none started: {type(error).__name__}: {error}"
    if said:
        say(f"second look: {said}")
