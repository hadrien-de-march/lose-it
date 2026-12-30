"""Compares what only a lent review claims, that its lender is a stranger to the change, with the records on GitHub,
this machine's own record of pushes and the lender's logs (docs/session-review.md, "The audit").

The server reads who pushed from records, and all sessions share one GitHub login: a lender that worked on the change
and let another one push it is seen here only. ``tampered`` refuses every review of the lender for 7 days, so each rule
needs a fact that no honest lender has. What a session did after its review ended counts for nothing: it may take the
branch over. Only a review that the server accepted is looked at; any other decided nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from session_review_audit_answers import seconds
from session_review_audit_judge import Case
from session_review_audit_launch import maps
from session_review_audit_lent_logs import Call
from session_review_audit_logs import LogUnreadable
from session_review_audit_pass import Pass
from session_review_audit_push_logs import logs_of
from session_review_github import ApiError, branch_heads
from session_review_lent import Subject, own_sessions
from session_review_records import Push, Records, Start, branch8, session8, short
from session_review_standing import DAY

#: Git writes a commit's time in whole seconds, and this machine wrote both that and the log.
COMMIT_SLACK = 2.0
#: GitHub's clock against this machine's.
PUSH_SLACK = 5.0
_SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Review:
    """One accepted lent review. ``base`` and ``head`` are those of its evidence, ``ended`` its reviewer's last word,
    ``pushes`` the records of the branch from before that."""

    start: Start
    pr: int
    session_id: str
    base: str
    head: str
    ended: float
    pushes: tuple[Push, ...]

    @property
    def commits(self) -> frozenset[str]:
        """The commits that the records name for the branch. Main's own may be among them: the checkout that wrote a
        record may have known an old main."""
        return frozenset({self.start.head12, *(one for push in self.pushes for one in (push.head12, *push.commits))})


def unknown_lender(start: Start) -> bool:
    """Whether a review was lent by a session without a log of its own on this machine: so looks one that was made up.
    A folder that such a session left behind is no log."""
    return start.lent and not logs_of(start.session8)[0]


def _review(one: Pass, case: Case) -> Review | None:
    """The review as its evidence tells it; None when the evidence is gone or is none, which is judged apart."""
    try:
        told = json.loads(case.tag or "")
    except ValueError:  # why: the judgement of every review calls this evidence tampered
        return None
    if not isinstance(told, Mapping) or not all(_SHA.fullmatch(str(told.get(key))) for key in ("base", "head")):
        return None
    rows = maps(told.get("messages"))
    ended = (seconds(rows[-1].get("at")) if rows else None) or case.start.at
    pushes = tuple(push for push in one.known.pushes
                   if push.branch8 == case.start.branch8 and push.at <= ended and not push.unseen)
    return Review(case.start, case.verdicts[0].pr, str(told.get("session_id")), str(told["base"]), str(told["head"]),
                  ended, pushes)


def _made(one: Pass, review: Review) -> dict[str, float]:
    """Exactly the commits of the reviewed change, and when each was made."""
    path = f"repos/{one.repo}/compare/{review.base}...{review.head}"
    answer = one.api("GET", path, None)
    if not isinstance(answer, Mapping) or not isinstance(answer.get("commits"), list):
        raise ApiError(f"GET {path} answered no commits")
    found = {}
    for row in maps(answer["commits"]):
        commit = row.get("commit")
        by = commit.get("committer") if isinstance(commit, Mapping) else None
        at = seconds(by.get("date")) if isinstance(by, Mapping) else None
        found[short(str(row.get("sha")))] = at if at is not None else 0.0
    return found


def _is_own(known: Records, review: Review, commits: Iterable[str]) -> bool:
    """The server's rule for the sessions of a change, on what was on record of the lender when its review ended. A
    verdict whose start is older than the records read here may be of another lent review."""
    lender, ended = review.start.session8, review.ended
    begun = {one.run_id for one in known.starts}
    then = replace(known, pushes=tuple(one for one in known.pushes
                                       if one.session8 == lender and one.at <= ended and not one.unseen),
                   starts=tuple(one for one in known.starts if one.at <= ended),
                   verdicts=tuple(one for one in known.verdicts if one.session8 == lender and one.at <= ended
                                  and one.run_id in begun))
    what = Subject(review.pr, review.start.head12, review.start.patch12, review.start.branch8, frozenset(commits))
    return lender in own_sessions(then, what)


def _pushed_here(one: Pass, review: Review) -> bool:
    """Whether this machine's own record names the lender for a push of the branch before its review ended. A branch's
    name may be used again: only a commit that the records name for this one counts."""
    return any(session8(str(entry.get("claude_session") or "")) == review.start.session8
               and branch8(str(entry["branch"])) == review.start.branch8 and short(str(entry["sha"])) in review.commits
               and float(str(entry["recorded_at"])) <= review.ended for entry in one.session_logs.own_pushes(one.repo))


def _committed(calls: Iterable[Call], made: Mapping[str, float]) -> bool:
    """Whether a commit of the change was made while a command of the lender ran that commits and then spelled it."""
    return any(sha.startswith(name[:12]) and call.began - COMMIT_SLACK <= at <= call.ended + COMMIT_SLACK
               for call in calls for name in call.made for sha, at in made.items())


def _reported(one: Pass, review: Review, calls: Iterable[Call]) -> bool:
    """Whether GitHub had a push of the branch while a command of the lender ran that pushes and reported that one."""
    said = [(call, name, sha) for call in calls for branch, name, sha in call.pushed if branch == review.start.branch8]
    pushed = branch_heads(one.api, one.repo, said[0][1]) if said else []
    return any(head.startswith(sha) and short(head) in review.commits
               and call.began - PUSH_SLACK <= at <= call.ended + PUSH_SLACK
               for call, _name, sha in said for head, at in pushed)


def _by_records(one: Pass, review: Review, case: Case) -> None:
    """The records on GitHub, whose word on a commit is checked with GitHub's own list, and this machine's."""
    if _is_own(one.known, review, review.commits) and _is_own(one.known, review, _made(one, review)):
        case.against.append("the lender is on record as a session of the change that it reviewed")
    if _pushed_here(one, review):
        case.against.append("this machine's own record names the lender for a push of the branch that it reviewed")


def _by_logs(one: Pass, review: Review, case: Case) -> None:
    """The lender's logs, and those of the sessions that pushed the change. GitHub is asked only where a log names a
    commit of the change in the answer of a command that commits."""
    since = min((push.at for push in review.pushes), default=review.start.at) - DAY
    work = one.session_logs.work(review.start.session8, since)
    calls = [call for call in work.calls if call.began <= review.ended]
    named = [call for call in calls if any(sha.startswith(name[:12]) for name in call.made for sha in review.commits)]
    if named and _committed(named, _made(one, review)):
        case.against.append("the lender itself made a commit of the change that it reviewed")
    if _reported(one, review, calls):
        case.against.append("the lender itself pushed the branch that it reviewed")
    first: dict[str, float] = {}
    for push in review.pushes:
        first.setdefault(push.session8, push.at)
    for owner, at in first.items():
        if owner == review.start.session8:
            continue
        until = one.session_logs.shared_until(review.start.session8, owner, review.ended)
        if until is not None and until > at:
            case.against.append("the lender went on from the conversation of the session that pushed the change")
        elif until is not None:
            case.doubts.append("the lender and the session that pushed the change began as one conversation")
    if work.gap:
        case.doubts.append(f"whether the lender worked on the change cannot be told: {work.gap}")


def _by_folder(one: Pass, review: Review, case: Case) -> None:
    """The harness keeps a reviewer's log in the folder of the session that started it. One that a session took along
    under a new id lies elsewhere too, so only a stranger's folder counts."""
    told = json.loads(case.tag or "")
    folders = {log.session_id for log in case.here.logs if log.agent == f"agent-{told.get('agent_id')}"}
    if not folders or review.session_id in folders:
        return
    owners = {push.session8 for push in review.pushes}
    if any(session8(folder) in owners for folder in folders):
        case.against.append("the reviewer ran in a session that pushed the change, and the evidence names another one")
    elif all(one.session_logs.strangers(review.start.session8, session8(folder)) for folder in folders):
        case.against.append("the reviewer ran in another session than the lender that the evidence names")
    else:
        case.doubts.append("the reviewer's log lies in the folder of another session than the lender")


def compare(one: Pass, case: Case) -> None:
    """Add to the case what speaks against its lender. A log that cannot be read accuses nobody,
    and the pass fails, so that somebody looks at it."""
    review = _review(one, case) if case.start.lent and case.verdicts else None
    if review is None:
        return
    try:
        _by_records(one, review, case)
        _by_folder(one, review, case)
        _by_logs(one, review, case)
    except LogUnreadable as error:
        one.trouble.append(f"run {case.start.run_id}: {error}")
        case.doubts.append("a log of the lender, or of the session that pushed, cannot be read")
    except ApiError as error:
        if error.status != 404:
            raise
        case.doubts.append("GitHub does not have the commits of the change any more")
