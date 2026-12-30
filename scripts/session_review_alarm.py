"""Tells the room five things about session reviews, each once when it starts and once when it is over.

A record was changed; a record names a session that did not push; an accepted review could not be confirmed; the last
three session reviews were all refused; no pass of the audit has worked for two hours. The audit calls ``after_pass``
at the end of each pass. That the job itself is gone is told by the board (``check_platform/session_review_watch.py``):
a dead job says nothing.

What was told is kept in a file of its own beside the audit's. It is written before the first post and after each one,
so a pass that cannot remember says nothing, and a post that failed is sent again by the next pass while its event still
stands. An event that is over before the room took its message is not told: the room hears what somebody has to act on.
A changed review and an untrue record of a push stand for seven days. An unconfirmed review stands for up to seven days:
it ends sooner when its log confirms it, and becomes a changed one when its log contradicts it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, fields, replace
from importlib import import_module
from pathlib import Path

import session_review_audit_state as states
import session_review_run
from session_review_alarm_words import (
    CHANGED,
    KINDS,
    NO_LENDER,
    PUSHER,
    REFUSED,
    STOPPED,
    UNCONFIRMED,
    check_words,
    clock,
    ended,
    started,
)
from session_review_audit_lent import unknown_lender
from session_review_audit_pass import INTERVAL_SECONDS, RECORD_DAYS, Pass, say
from session_review_audit_pushes import branch_name
from session_review_records import NO_PATCH, Push, Records, Refusal
from session_review_standing import CLEAN, DAY, MISSING, TAMPERED, results

SCHEMA = 1
#: How long check 16 suspends a session, and how long an unconfirmed review stays an open event.
WEEK = 7 * DAY
REFUSED_IN_A_ROW, REFUSED_WITHIN = 3, DAY
STOPPED_SECONDS = 2 * 3600.0
#: UNVALIDATED: a judgement. Two passes further apart than this had a sleep of the machine between them.
ASLEEP_SECONDS = 2.0 * INTERVAL_SECONDS
#: UNVALIDATED: a judgement. One review that cannot be compared is its own trouble; this many, with none that could,
#: are the audit's.
FAILED_TOGETHER = 3


@dataclass(frozen=True)
class Room:
    """How to post, the member that answers for this repository, and the board's zone. ``post`` raises when the room
    did not take the message."""

    post: Callable[[str], None]
    member: str
    zone: str


@dataclass
class Told:
    """An event the room heard about; ``over`` is when it heard the end. ``name``: which change it was about."""

    name: str
    at: float
    over: float = 0.0


@dataclass
class Memory:
    """``last`` and ``worked``: the last pass, and the last one that worked. ``failing``: the seconds since then that
    this machine was awake. ``off``: session reviews were off at the last pass that worked."""

    schema: int = SCHEMA
    last: float = 0.0
    worked: float = 0.0
    failing: float = 0.0
    off: bool = False
    told: dict[str, Told] = field(default_factory=dict)


def path_of(repo: str) -> Path:
    """The file of what the room was told."""
    return session_review_run.root() / f"alarm.{repo.replace('/', '.')}.json"


def parsed(text: str) -> Memory:
    """The memory in a file's text; anything else raises."""
    document = json.loads(text)
    names = {one.name for one in fields(Memory)}
    if not isinstance(document, dict) or set(document) != names or document["schema"] != SCHEMA:
        raise ValueError(f"expected the keys {sorted(names)} of schema {SCHEMA}")
    told = {str(key): Told(str(one["name"]), float(one["at"]), float(one["over"]))
            for key, one in document["told"].items()}
    return Memory(SCHEMA, float(document["last"]), float(document["worked"]), float(document["failing"]),
                  bool(document["off"]), told)


def no_room() -> Room | None:
    """For a caller that tells nobody."""
    return None


def room() -> Room | None:
    """The first ``check_platform.room_listeners`` entry of the board, through the poster of its other watches; None
    where the repository has no board or names no room. The board is no part of the scripts group, so it is imported
    here, when there is something to say."""
    try:
        board = import_module("check_platform.config").load()
    except ModuleNotFoundError as error:
        if error.name != "check_platform":
            raise
        return None
    if not board.room_listeners:
        return None
    first = board.room_listeners[0]
    send, member = import_module("check_platform.programme_ping").room_poster(first), str(first.member)
    return Room(lambda text: send(member, text), member, str(board.timezone))


def accepted(known: Records) -> dict[str, float]:
    """The session reviews that the server accepted, and when it last did. The verdict of a review that was refused for
    want of green tests is recorded as ``sampled`` once a server reviewer decided: that accepts nothing. Neither does
    the comparison that is recorded after the merge."""
    refused: dict[str, float] = {}
    for one in known.refusals:
        refused.setdefault(one.run_id, one.at)
    found: dict[str, float] = {}
    not_compared: set[str] = set()
    for said in known.verdicts:
        second_look = said.agree != "-" and said.run_id in not_compared
        if said.agree == "-":
            not_compared.add(said.run_id)
        if not second_look and not (said.sampled and refused.get(said.run_id, said.at + 1) <= said.at):
            found[said.run_id] = said.at
    return found


def last_outcomes(known: Records) -> list[tuple[float, Refusal | None]]:
    """The newest outcome of each session review, oldest first: its refusal, or None when it was accepted. A refusal by
    row 0 names no session review: the server could not even begin to check one."""
    starts = {one.run_id for one in known.starts}
    found: list[tuple[float, int, str, Refusal | None]] = [
        (one.at, 0, one.run_id, one) for one in known.refusals if one.run_id in starts]
    found += [(at, 1, run_id, None) for run_id, at in accepted(known).items()]
    newest = {run_id: (at, refusal) for at, _late, run_id, refusal in sorted(found, key=lambda one: one[:3])}
    return sorted(newest.values(), key=lambda one: one[0])


def refused_rows(one: Pass) -> list[int]:
    """The checks that refused the last three session reviews, the newest first; empty unless all three were refused
    within a day."""
    last = last_outcomes(one.known)[-REFUSED_IN_A_ROW:]
    rows = [refusal.row for at, refusal in reversed(last) if refusal and at > one.now - REFUSED_WITHIN]
    return rows if len(rows) == REFUSED_IN_A_ROW else []


def _pulls(known: Records, patches: set[str]) -> list[int]:
    """The pull requests that the records name for these changes."""
    real = patches - {"", NO_PATCH}
    return [*(one.pr for one in known.draws if one.patch12 in real),
            *(one.pr for one in known.blocks if one.patch12 in real)]


def _branch(name: str) -> str:
    return (f"branch {re.sub(r'[^A-Za-z0-9._/-]', '_', name)[:80]}" if name
            else "a branch that this machine does not know")


def place_of_push(one: Pass, push: Push) -> str:
    """The pull request of a push, by its change or by a review of its branch; else the branch."""
    reviewed = {start.patch12 for start in one.known.starts if start.branch8 == push.branch8}
    pulls = _pulls(one.known, {push.patch12}) or _pulls(one.known, reviewed)
    return f"pull request {pulls[0]}" if pulls else _branch(branch_name(one.repo, push))


def place(known: Records, run_id: str) -> str:
    """The pull request a review is about, else its branch as this machine kept it."""
    pulls = [one.pr for one in known.verdicts if one.run_id == run_id]
    pulls += _pulls(known, {one.patch12 for one in known.starts if one.run_id == run_id})
    if pulls:
        return f"pull request {pulls[0]}"
    try:
        return _branch(session_review_run.load(run_id).branch)
    except ValueError:
        return _branch("")


def standing(one: Pass) -> dict[str, str]:
    """The reviews and pushes to tell about now: the event's key, and which change it is about."""
    known, since = one.known, one.now - WEEK
    pushed = {item.record_id: item for item in known.pushes}
    bad = [item.run_id for item in known.audits if item.result == TAMPERED and item.at > since]
    runs = [(CHANGED, run_id) for run_id in bad if run_id not in pushed]
    counted = accepted(known)
    runs += [(UNCONFIRMED, run_id) for run_id, item in results(known.audits).items()
             if item.result == MISSING and item.at > since and run_id in counted]
    said = {f"{PUSHER}:{run_id}": place_of_push(one, pushed[run_id]) for run_id in bad if run_id in pushed}
    strangers = {start.run_id for start in known.starts
                 if (UNCONFIRMED, start.run_id) in runs and unknown_lender(start)}
    return said | {f"{kind}:{run_id}": place(known, run_id) + (NO_LENDER if run_id in strangers else "")
                   for kind, run_id in runs}


def why_over(one: Pass, key: str, told: Told) -> str:
    """What ended an event, as a sentence without its full stop."""
    told = replace(told, name=told.name.replace(NO_LENDER, ""))
    kind, _, run_id = key.partition(":")
    if kind == STOPPED:
        return "session reviews were compared with their logs again" if one.read else "session reviews are switched off"
    if kind == REFUSED:
        last = last_outcomes(one.known)[-1:]
        return ("the server accepted a session review again" if last and last[0][1] is None
                else "the last 3 session reviews were no longer all refused within 24 hours")
    if kind == CHANGED:
        return f"the 7 days without session reviews because of {told.name} have passed"
    if kind == PUSHER:
        return f"the 7 days without session reviews on {told.name}, for an untrue record of a push, have passed"
    found = results(one.known.audits).get(run_id)
    if found is not None and found.result == CLEAN:
        return f"the review of {told.name} was confirmed by its log"
    if found is not None and found.result == TAMPERED:
        return f"the review of {told.name} is no longer only unconfirmed: it contradicts its log"
    return f"7 days have passed, and the review of {told.name} stays unconfirmed"


def count_time(memory: Memory, one: Pass, worked: bool) -> bool:
    """Note this pass; whether the machine was awake since the last one. Time asleep is no time without a pass."""
    gap = max(one.now - memory.last, 0.0)
    awake = gap <= ASLEEP_SECONDS
    starts = {start.run_id for start in one.known.starts}  # a push that was compared says nothing of the reviews
    compared = any(kept.looked == one.now for run, kept in one.state.runs.items() if run in starts)
    memory.last = one.now
    memory.off = memory.off and not one.read  # the records were read: session reviews are switched on
    if worked and (compared or len(one.failed) < FAILED_TOGETHER):
        memory.worked, memory.failing, memory.off = one.now, 0.0, not one.read
    elif not memory.off:
        memory.failing += gap if awake else 0.0
    return awake


def changes(memory: Memory, one: Pass, awake: bool) -> tuple[dict[str, str], dict[str, str]]:
    """What began, by key, with the change it is about; and what ended, by key, with why. Without the records nothing
    is known of the reviews, so nothing of them begins or ends."""
    now, seen = standing(one) if one.read else {}, {STOPPED} | ({*KINDS} if one.read else set())
    if one.read and refused_rows(one):
        now[REFUSED] = ""
    if memory.failing >= STOPPED_SECONDS and (awake or STOPPED in memory.told):
        now[STOPPED] = ""
    begun = {key: name for key, name in now.items() if key not in memory.told}
    over = {key: why_over(one, key, told) for key, told in memory.told.items()
            if not told.over and key not in now and key.partition(":")[0] in seen}
    return begun, over


def _text(kind: str, begun: dict[str, str], memory: Memory, one: Pass, where: Room) -> str:
    names, runs = list(begun.values()), [key.partition(":")[2] for key in begun]
    if kind == STOPPED:
        names, runs = [f"it last worked on {clock(memory.worked, where.zone)}" if memory.worked
                       else "it has never worked"], []
    elif kind == REFUSED:
        names, runs = check_words(refused_rows(one)), []
    return started(kind, names, runs, where.member, clock(one.now, where.zone))


def _post(where: Room, one: Pass, text: str) -> str:
    """Empty when the room took it, else why not. A dry run only prints it."""
    if one.dry:
        say(f"the room would be told:\n{text}")
        return ""
    try:
        where.post(text)
    except Exception as error:  # noqa: BLE001 -- any way a post fails: named; see the module text
        return f"the room did not take a message: {type(error).__name__}: {error}"
    return ""


def tell(memory: Memory, one: Pass, where: Room, awake: bool, keep: Callable[[], None]) -> Iterable[str]:
    """One message for each kind of event that began and one for all that ended; the posts that failed."""
    every, over = changes(memory, one, awake)
    for kind in KINDS:
        begun = {key: name for key, name in every.items() if key.partition(":")[0] == kind}
        if not begun:
            continue
        failed = _post(where, one, _text(kind, begun, memory, one, where))
        if failed:
            yield failed
            continue
        memory.told.update({key: Told(name, one.now) for key, name in begun.items()})
        keep()
    if not over:
        return
    failed = _post(where, one, ended(list(dict.fromkeys(over.values())), clock(one.now, where.zone)))
    if failed:
        yield failed
        return
    for key in over:
        if ":" in key:  # a review is told once, whatever is recorded of it later
            memory.told[key].over = one.now
        else:
            del memory.told[key]
    keep()


def after_pass(one: Pass, worked: bool, find: Callable[[], Room | None]) -> list[str]:
    """Tell what began and what ended with this pass; what failed. *worked*: the pass came to its end."""
    path = path_of(one.repo)
    memory = states.load_or_new(path, parsed, Memory(), one.now, one.dry)
    awake = count_time(memory, one, worked)
    memory.told = {key: told for key, told in memory.told.items()
                   if not told.over or one.now - told.over < RECORD_DAYS * DAY}

    def keep() -> None:
        if not one.dry:
            session_review_run.write_atomic(path, json.dumps(asdict(memory), indent=1, sort_keys=True).encode())

    keep()
    begun, over = changes(memory, one, awake)
    if not begun and not over:
        return []
    where = find()
    if where is None:
        say(f"no room is named to tell: {', '.join([*begun, *over])}")
        return []
    return list(tell(memory, one, where, awake, keep))
