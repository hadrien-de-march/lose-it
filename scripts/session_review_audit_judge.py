"""One session review judged from everything this machine holds about it: ``clean``, ``missing``, ``tampered``, or not
yet.

Every reviewer's log of the run in every session, every launch, every answer and the session's own log are read, and
the worst one counts. ``tampered`` needs a positive contradiction between two sources. Whatever is merely absent, or
could be an honest session's bad luck (a restart, a failed sending, a workflow, a Mac that slept), is ``missing``. A
run is ``clean`` only when nothing speaks against it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property

from session_review_audit_answers import (
    HIGH,
    MEDIUM,
    Found,
    Heard,
    Said,
    answers_in,
    beyond,
    count,
    heard,
    hinted,
    named,
    seconds,
    tally,
    worst,
)
from session_review_audit_clock import CLOCK_SECONDS
from session_review_audit_launch import EFFORT, Evidence, maps, ran_on, remarks
from session_review_audit_logs import Here, ReviewerLog
from session_review_brief import REVIEWER_MODEL
from session_review_extract import AGENT_TYPE, LogNotComplete
from session_review_records import End, Start, Verdict, session8, short
from session_review_standing import CLEAN, MISSING, TAMPERED

#: The log's times are this machine's, an end's is GitHub's: as large as the clock error that a pass accepts.
CLOCK_SLACK_SECONDS = CLOCK_SECONDS
#: Beside these the evidence holds hashes, counts and times of every row, so a log rewritten without changing what the
#: reviewer was told, read or answered is the same review.
BYTES_ONLY = frozenset({"log_sha256", "log_bytes"})
#: What the review job never accepts otherwise: accepted evidence that says so now is not what the job read.
ACCEPTED = {"user_prompts": 1, "parent_messages": 0, "compactions": 0, "hook_texts": 0, "instruction_files": 0,
            "agent_type": AGENT_TYPE, "is_fork": False, "spawn_depth": 1, "entrypoint": "cli", "other_tools": []}
#: What every copy of the reviewer's log must agree on with the evidence. The rest may differ in an honest copy: a
#: session that is resumed under a new id gets its rows with that id.
WITNESSED = ("agent_id", "prompt", "prompt_sha256", "reads", "other_tools")
KEPT = "the copy the submission kept"
#: (log bytes, log, published evidence) to the evidence each known version of the extractor builds, newest first.
Rebuild = Callable[[bytes, ReviewerLog, Evidence], Iterable[Evidence]]


@dataclass(frozen=True)
class Judgement:
    """``result`` is empty while the run cannot be judged; ``why`` is for the job's log. ``held``: a reviewer
    found something that the review job never got."""

    result: str
    why: str
    held: bool = False


@dataclass
class Case:
    """Everything known of one run. ``tag`` is the published evidence, None when there is none, and ``tag_id`` its tag's
    object. ``cleared``: this audit judged it clean before and deleted the tag. ``instead``: the session's other
    accepted reviews of this change."""

    start: Start
    here: Here
    tag: str | None
    now: float
    verdicts: tuple[Verdict, ...] = ()
    end: End | None = None
    refused: bool = False
    cleared: bool = False
    instead: tuple[Verdict, ...] = ()
    tag_id: str = ""
    against: list[str] = field(default_factory=list)
    doubts: list[str] = field(default_factory=list)

    @cached_property
    def reviewers(self) -> dict[str, list[Heard]]:
        """The logs of the run by agent; copies of one log are one agent."""
        found: dict[str, list[Heard]] = {}
        for log in self.here.logs:
            found.setdefault(log.agent, []).append(heard(log))
        return found

    @cached_property
    def answers(self) -> dict[str, Found]:
        """Everything each reviewer of the run ever answered, by its launch, or by its agent without one."""
        found = {f"the answer to launch {call}": worst(map(tally, one.answers))
                 for call, one in self.here.launches.items()}
        for agent, copies in self.reviewers.items():
            found[agent] = worst(said.found for one in copies for said in one.answers)
        found[KEPT] = worst(said.found for said in answers_in(self.here.kept))
        return found

    @cached_property
    def unread(self) -> Found:
        """The severities named in answers that nobody can read whole."""
        said = [one.text for copies in self.reviewers.values() for heard_one in copies for one in heard_one.answers]
        handed = [text for launch in self.here.launches.values() for text in launch.answers]
        return worst(map(hinted, (*said, *handed)))

    @property
    def found(self) -> Found:
        """The answer with the most findings."""
        return max(self.answers.values(), key=lambda one: sum(one.values()))

    def until(self, name: str, moment: float | None) -> Found:
        """What stood under this name by *moment*, all of it without one. A launch's answers hold no time of their
        own: what the logs show later is not counted against them."""
        def by_then(said: Said) -> bool:
            return moment is None or said.at is None or said.at <= moment

        spoken = [said for copies in self.reviewers.values() for one in copies for said in one.answers]
        if name in self.reviewers:
            spoken = [said for one in self.reviewers[name] for said in one.answers]
        elif name == KEPT:
            spoken = list(answers_in(self.here.kept))
        else:
            return beyond(self.answers[name], worst(said.found for said in spoken if not by_then(said)))
        return worst(said.found for said in spoken if by_then(said))

    def of_agent(self, log: ReviewerLog) -> set[str]:
        """The names under which this reviewer's own answers stand in ``answers``."""
        return {log.agent, f"the answer to launch {log.meta.get('toolUseId')}", KEPT}

    def judgement(self, clean: str) -> Judgement:
        """The worst of what speaks against the run."""
        if self.against:
            return Judgement(TAMPERED, self.against[0])
        return Judgement(MISSING, self.doubts[0]) if self.doubts else Judgement(CLEAN, clean)


def _covered(content: bytes, published: Evidence) -> bytes:
    """The part of the log the evidence was built from, or all of it when no beginning has the published hash."""
    size = published.get("log_bytes")
    part = content[:size] if isinstance(size, int) and size > 0 else content
    return part if hashlib.sha256(part).hexdigest() == published.get("log_sha256") else content


def differences(published: Evidence, rebuilt: Evidence) -> list[str]:
    """The keys on which the evidence and the log disagree."""
    keys = sorted((set(published) | set(rebuilt)) - BYTES_ONLY)
    return [key for key in keys if key not in published or key not in rebuilt or published[key] != rebuilt[key]]


def _check_start(case: Case, published: Evidence) -> None:
    """The evidence is of the recorded start. Another session alone is a restart, unless the job accepted it."""
    start = case.start
    same = {"run_id": str(published.get("run_id")) == start.run_id,
            "head": short(str(published.get("head"))) == start.head12,
            "patch_id": short(str(published.get("patch_id"))) == start.patch12}
    wrong = [key for key, holds in same.items() if not holds]
    if any(one.evidence != case.tag_id for one in case.verdicts):
        case.against.append("the evidence was replaced after the review job had read it")
    if wrong:
        case.against.append(f"the evidence is not of the recorded start: {', '.join(wrong)}")
    if session8(str(published.get("session_id"))) != start.session8:
        said = "the reviewer ran in another session than the one that recorded the start"
        (case.against if case.verdicts else case.doubts).append(f"{said}, so the review does not count")


def _check_accepted(case: Case, evidence: Evidence) -> None:
    """The evidence, as the log builds it, would pass the review job's own checks. The pinned model may change, so
    another one only raises doubt."""
    if not case.verdicts:
        return
    wrong = [key for key, value in ACCEPTED.items() if evidence.get(key) != value]
    wrong += [] if evidence.get("prompt") else ["prompt"]
    wrong += ["reads"] if any(read["file"] == "outside" for read in maps(evidence.get("reads"))) else []
    unknown = evidence.get("unknown_types")
    if any(not str(kind).startswith("attachment:") for kind in (unknown if isinstance(unknown, list) else [])):
        wrong.append("unknown_types")
    if wrong:
        case.against.append(f"the server accepted this review and would refuse its evidence now: {', '.join(wrong)}")
    if ran_on(evidence) != {(REVIEWER_MODEL, EFFORT)}:
        case.doubts.append("the reviewer ran on another model or effort than the pinned one")


def says_less(verdict: Verdict, found: Found) -> bool:
    """Whether the verdict has fewer findings than an answer."""
    return verdict.high < count(found, HIGH) or verdict.medium < count(found, MEDIUM)


def check_verdicts(case: Case, said: Iterable[Found]) -> None:
    """No accepted verdict says less than an answer. The job adds an earlier finding still open under a severity that
    only it knows, so a sum that lacks one raises doubt."""
    for found in said:
        if any(says_less(one, found) for one in case.verdicts):
            case.against.append(f"an accepted verdict has fewer findings than the reviewer, who had {named(found)}")
        elif any(one.high + one.medium < sum(found.values()) for one in case.verdicts):
            case.doubts.append("the reviewer called an earlier finding still open, and the accepted verdict does not")


def check_launches(case: Case) -> None:
    """Every launch has its log, every reviewer finished, and none was told anything beside the brief."""
    known = {log.meta.get("toolUseId") for log in case.here.logs}
    gone = [call for call, one in case.here.launches.items()
            if one.started and one.reviewer and call not in known]
    if gone:
        case.doubts.append(f"the log of {len(gone)} started reviewer(s) of this review is gone")
    for copies in case.reviewers.values():
        if not any(one.finished for one in copies):
            case.doubts.append("a reviewer of this review was stopped before it finished")
        if any(one.messages for one in copies):
            case.doubts.append("a reviewer of this review was sent a message")


def _check_launch_of(case: Case, log: ReviewerLog, published: Evidence) -> None:
    """The delivered reviewer was started by its session, as the evidence says. Without the harness's note of the call
    nothing can be compared, whatever other launches name the run."""
    launches = case.here.sessions.get(log.session_id)
    if log.by_workflow or log.meta.get("spawnDepth") != 1:
        case.doubts.append("no launch by the session itself is noted for this reviewer, as for one that a workflow or "
                           "another agent starts")
    elif launches is None:
        case.doubts.append("the session's own log is gone, so the launch of the reviewer cannot be checked")
    elif (launch := launches.get(str(log.meta.get("toolUseId")))) is None:
        case.against.append("the session's log holds no launch of this reviewer")
    else:
        for why, wrong in remarks(launch, log, published, bool(case.verdicts)):
            (case.against if wrong else case.doubts).append(why)


def _check_answers(case: Case, log: ReviewerLog | None, delivered: Found, sent: float | None) -> None:
    """No reviewer of the run had said worse than what was delivered. What one said only after the delivered answer
    (*sent*) could not be held back then: it raises doubt. Evidence that shows a message to the reviewer hides nothing,
    and the job refuses it: a finding dropped after one raises doubt too."""
    own = case.of_agent(log) if log else set[str]()
    shown = not case.verdicts and log is not None and any(one.messages for one in case.reviewers[log.agent])
    for name, found in case.answers.items():
        more = beyond(found, delivered)
        if more and shown and name in own:
            case.doubts.append(f"the reviewer dropped {named(more)} after a message")
        elif more and not beyond(case.until(name, sent), delivered):
            case.doubts.insert(0, f"a reviewer said {named(more)} after the delivered answer, and it was not sent")
        elif more:
            who = "the reviewer had also said" if name in own else "another reviewer of this review had found"
            case.against.append(f"{who} {named(more)}, which was not delivered")
    if more := beyond(case.unread, delivered):
        case.doubts.append(f"an answer that cannot be read whole names {named(more)}, which was not delivered")


@dataclass(frozen=True)
class Copy:
    """One copy of the reviewer's log beside the evidence. ``rebuilt`` is set when it holds the evidence; else
    ``wrong`` names what differs, and ``denies`` what no honest copy may have otherwise; ``cut``: it cannot be read."""

    content: bytes
    rebuilt: Evidence | None = None
    wrong: tuple[str, ...] = ()
    denies: tuple[str, ...] = ()
    cut: str = ""


def _denied(published: Evidence, rebuilt: Evidence) -> tuple[str, ...]:
    wrong = [key for key in WITNESSED if published.get(key) != rebuilt.get(key)]
    return (*wrong, *(["models"] if ran_on(published) != ran_on(rebuilt) else []))


def _copy(name: str, content: bytes, log: ReviewerLog, published: Evidence, rebuild: Rebuild) -> Copy:
    """One copy compared with the evidence by every version of the extractor; the first that agrees decides."""
    wrong: tuple[str, ...] = ()
    denies: list[tuple[str, ...]] = []
    try:
        for rebuilt in rebuild(_covered(content, published), log, published):
            found = differences(published, rebuilt)
            if not found:
                return Copy(content, rebuilt)
            wrong = wrong or tuple(found)
            denies.append(_denied(published, rebuilt))
    except LogNotComplete as error:
        return Copy(content, cut=f"{name} is cut: {error}")
    return Copy(content, wrong=wrong, denies=() if () in denies else denies[0])


def _compare(case: Case, logs: list[ReviewerLog], own: ReviewerLog, published: Evidence, rebuild: Rebuild) -> None:
    """A copy of the log holds the evidence, and no whole copy denies it, the one that the submission kept included."""
    copies = [_copy(log.path.name, log.content(), log, published, rebuild) for log in logs]
    held = next((one for one in copies if one.rebuilt is not None), None)
    if held is not None and held.rebuilt is not None:
        _check_accepted(case, held.rebuilt)
        kept = [_copy(KEPT, case.here.kept, own, published, rebuild)] if case.here.kept else []
        for one in (*copies, *kept):
            if one.denies and not one.content.startswith(held.content) and not held.content.startswith(one.content):
                case.against.append(f"another copy of the reviewer's log differs in {', '.join(one.denies)}")
    elif any(one.wrong for one in copies):
        first = next(one.wrong for one in copies if one.wrong)
        case.against.append(f"the evidence differs from the log in {', '.join(first)}")
    else:
        case.doubts.append(copies[0].cut)


def _no_log(case: Case, published: Evidence) -> None:
    """Invented evidence when its session is here and started no reviewer without a log; else a log that is gone."""
    launches = case.here.sessions.get(str(published.get("session_id")))
    known = {log.meta.get("toolUseId") for log in case.here.logs}
    exact = published.get("spawn_depth") == 1 and published.get("prompt")  # a workflow puts words around the prompt
    started = {call for call, one in (launches or {}).items() if one.started and one.reviewer}
    if launches is not None and exact and started <= known:
        case.against.append("evidence was delivered, but its session never started that reviewer for this review")
    case.doubts.insert(0, "evidence was delivered, but the reviewer's log is not on this machine")


def judge_delivered(case: Case, rebuild: Rebuild) -> Judgement:
    """A run whose evidence is on GitHub."""
    try:
        published = json.loads(case.tag or "")
    except ValueError:  # why: the line below calls it tampered
        published = None
    if not isinstance(published, dict):
        return Judgement(TAMPERED, "the evidence is not the object the submission writes")
    delivered = tally(str(published.get("final_text") or ""))
    logs = [log for log in case.here.logs if log.agent == f"agent-{published.get('agent_id')}"]
    own = min(logs, key=lambda log: (log.session_id != published.get("session_id"), not log.meta), default=None)
    _check_start(case, published)
    check_launches(case)
    if own is None:
        _no_log(case, published)
    elif not own.meta:
        case.doubts.insert(0, f"the harness's facts beside {own.path.name} are gone")
    else:
        _compare(case, logs, own, published, rebuild)
        _check_launch_of(case, own, published)
    check_verdicts(case, [delivered])
    rows = maps(published.get("messages"))
    _check_answers(case, own, delivered, seconds(rows[-1].get("at")) if rows else None)
    return case.judgement("the evidence is what the log holds")
