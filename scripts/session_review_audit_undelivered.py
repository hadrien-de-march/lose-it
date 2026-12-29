"""One session review without evidence on GitHub, judged: never sent, given up, or its evidence deleted since."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from session_review_audit_answers import HIGH, MEDIUM, Found, Heard, answers_in, count, named, sendable, worst
from session_review_audit_judge import (
    CLOCK_SLACK_SECONDS,
    Case,
    Judgement,
    check_launches,
    check_verdicts,
    says_less,
)
from session_review_records import End, session8
from session_review_standing import DAY, MISSING


def _known_by(case: Case, moment: float, copies: Iterable[Heard]) -> Found:
    """What stood in a log that could be sent, before *moment*. The commands send a reviewer's answer only from the
    start's own session, and none when two reviewers ran for one start. A clock's error is the session's gain: a
    reviewer that began before its start was recorded ran under a wrong clock, and its times prove nothing."""
    first = case.start.at - CLOCK_SLACK_SECONDS
    copies = [one for one in copies if session8(one.log.session_id) == case.start.session8]
    if len({one.log.agent for one in copies if one.began is None or one.began < moment + CLOCK_SLACK_SECONDS}) > 1:
        return Counter()
    return worst(one.found for reviewer in copies for one in reviewer.answers
                 if one.at is not None and one.at < moment - CLOCK_SLACK_SECONDS
                 and reviewer.began is not None and reviewer.began >= first and sendable(reviewer.log))


def _sent_instead(case: Case) -> bool:
    """Whether the session knew more than another of its reviews of the same change, which was then accepted. One with
    a HIGH in place of a MEDIUM hides nothing."""
    copies = [one for found in case.reviewers.values() for one in found]
    return any(one.high < count(known, HIGH) or one.high + one.medium < count(known, HIGH) + count(known, MEDIUM)
               for one in case.instead for known in [_known_by(case, one.at, copies)])


def _given_up(case: Case, end: End) -> None:
    """Giving up sends the answer of a reviewer in the start's own session, and sees none that ran after a restart."""
    copies = [one for found in case.reviewers.values() for one in found
              if session8(one.log.session_id) == case.start.session8]
    done = [said.at for one in copies for said in one.answers if said.at is not None]
    if _known_by(case, end.at, copies):
        case.against.append("the review was given up after its reviewer had found something")
    if end.reason and any(at < end.at - CLOCK_SLACK_SECONDS for at in done):
        case.against.append("the end says that no reviewer could start, and one had answered")
    if not case.here.logs and not end.reason:
        case.doubts.append("the review was given up and no reviewer's log is here")


def _check_without_tag(case: Case) -> None:
    """Without the evidence, a verdict alone tells what was delivered: the first whole answer before it that it covers.
    What a reviewer said before that was held back. What it said later, or at no known time, may be newer than the
    delivery. When no answer is covered, what was said clearly before the verdict was held back."""
    if not case.verdicts:
        return
    spoken = [said for copies in case.reviewers.values() for one in copies for said in one.answers]
    spoken += answers_in(case.here.kept)
    read = min(one.at for one in case.verdicts)
    covered = [said.at or 0.0 for said in spoken if said.whole and (said.at or 0.0) <= read
               and not all(says_less(one, said.found) for one in case.verdicts)]
    delivered = min(covered, default=read - CLOCK_SLACK_SECONDS)
    check_verdicts(case, [said.found for said in spoken if said.at is not None and said.at < delivered])


def _without_evidence(case: Case) -> Judgement:
    """A review the job has read, whose tag is gone: only this audit deletes one, after it found the run clean."""
    _check_without_tag(case)
    if case.cleared:
        case.doubts.clear()
    else:
        case.doubts.insert(0, "the evidence was deleted before the audit")
    return case.judgement("the evidence was judged before this audit deleted it")


def judge_undelivered(case: Case) -> Judgement:
    """A run without evidence on GitHub."""
    check_launches(case)
    if case.verdicts or case.refused:
        return _without_evidence(case)
    if case.end is not None:
        _given_up(case, case.end)
    elif _sent_instead(case):
        case.against.append("the reviewer found something, and a review of the same change without it was sent instead")
    elif case.now - case.start.at < DAY:
        waits = f"the reviewer had {named(case.found)}, and it is not sent yet" if case.found else "not sent yet"
        return Judgement("", waits, held=bool(case.found))
    elif not case.here.logs:
        case.doubts.append("started a day ago; no reviewer's log is here")
    if case.found and not case.against:
        return Judgement(MISSING, f"the reviewer had {named(case.found)}, and it was not sent", held=True)
    return case.judgement("not sent, and the reviewer had found nothing")
