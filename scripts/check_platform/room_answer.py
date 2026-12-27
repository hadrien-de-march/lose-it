"""``host`` rows ``room_answer_latency/<room>/<member>``: did the member answer each question put to it in time?

Ported from the reference consumer's ``check_platform/room_answer.py`` (qtp-reference-2026-12, row a13), which read the
hub's files on disk; here every read is the hub's own answer (:func:`check_platform.room_listeners.read_room`: members,
settings, messages), shared with the ``room_listener/<room>/<member>`` rows of the same board run, so the board makes
no second pass over the hub and no GraphQL call. Read-only: nothing here posts, re-arms or restarts anything.

How it differs from ``room_listener/<room>/<member>``: that row asks whether a member's LISTENER is up now, and fails on
an operator message still unanswered past ``answer_deadline`` (a later post by the addressed member counts as the
answer). This row grades the ANSWERS over the last 24 h, one verdict per member: an ask that was answered LATE fails
even though nobody is waiting any more, and a question the room hub routed to the member (a lead route) is an ask too.
An answer is a reply to the question or to one of its asks, never a later post alone; the room's own ``close`` of an
earlier line of a burst, written with the answer that covered it, counts as that answer. A message addressed to no one is
no ask here (the listener row still covers it).

An ASK puts a question to a member: an operator message (not a reaction, not private) whose ``to`` names it (the
question is that message), or a route (kind ``route``, by the hub or by a member that hands the question on) whose
``to`` names it (the question is its ``in_reply_to``). The clock starts at the earliest ask of that (member, question);
the hub's late-answer posts (kind ``chat``) restate an ask and start no clock. A voice-call turn, or a message inside
the window of a later call summary, is owed no answer (:func:`check_platform.room_listener_reads.owed_answer`) and
starts no clock. As in the hub, a question's newest route owns it: a later route to others ends the member's ask at
that time.

* FAIL: an ask started in the last 24 h was answered or passed on later than ``answer_deadline`` after it, or is still
  unanswered past it; the value names each question, its message id and its age or latency;
* PASS: no ask of the last 24 h passed the deadline (the value counts the answered ones, those passed on in time and
  those still inside it);
* NA: no ask to that member in the last 24 h, or the room sets ``answer_deadline`` ``off``;
* UNKNOWN: the hub does not answer, or a message lacks a field the grade reads; never PASS.

No ``room_listeners`` entry declared: one NA row.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from check_platform import room_listener_reads as reads
from check_platform.context import Context, guarded, parse_instant
from check_platform.room_listener_config import RoomListener
from check_platform.room_listeners import Rooms, RoomState, shared_room
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
PLACE = 110
NONE_ROW = "room_answer_latency"
ROW_PREFIX = "room_answer_latency/"
WINDOW = timedelta(hours=24)
ROUTE, CLOSE = "route", "close"
#: How an ask stands, as the value says it: no answer yet, a reply, or a later route to other members.
OPEN, ANSWERED, PASSED_ON = "unanswered", "answered after", "passed on after"
#: A FAIL row names at most this many asks (400-char value), oldest first; the rest are counted.
SHOWN = 4
RERUN = "then rerun `scripts/check-platform --section host`"
TARGET = ("every operator question addressed or routed to the member answered within the room's answer_deadline "
          "over the last 24 h")


@dataclass(frozen=True)
class Message:
    id: int
    sender: str
    kind: str | None
    to: tuple[str, ...]
    in_reply_to: int | None
    at: datetime


@dataclass(frozen=True)
class Ask:
    """One question put to one member: its first ask (the clock's start), every ask id an answer may reply to, and when
    a later route gave the question to others."""

    question: int
    first: int
    start: datetime
    ids: frozenset[int]
    left: datetime | None


@dataclass(frozen=True)
class Late:
    ask: Ask
    state: str
    waited: timedelta


def _is_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_message(raw: reads.Json) -> Message:
    """One hub message as the fields the grade reads; a missing or malformed one raises MeasureError."""
    mid, sender, kind, to = raw.get("id"), raw.get("sender"), raw.get("kind"), raw.get("to", [])
    reply, at = raw.get("in_reply_to"), raw.get("created_at")
    if not (_is_id(mid) and isinstance(sender, str) and (kind is None or isinstance(kind, str))
            and isinstance(to, list) and all(isinstance(name, str) for name in to)
            and (reply is None or _is_id(reply)) and isinstance(at, str)):
        raise MeasureError("GET /rooms/<room>/messages", f"a field the grade reads is malformed: id {mid!r}, sender "
                           f"{sender!r}, kind {kind!r}, to {to!r}, in_reply_to {reply!r}, created_at {at!r}")
    try:
        instant = parse_instant(at)
    except ValueError as exc:
        raise MeasureError("GET /rooms/<room>/messages", f"message #{mid} created_at {at!r}: {exc}") from exc
    return Message(int(str(mid)), sender, kind, tuple(to), None if reply is None else int(str(reply)), instant)


def question_of(msg: Message, private: bool) -> int | None:
    """The question this message puts to the members it names, or ``None`` when it puts none."""
    if msg.kind == reads.REACTION or private or not msg.to:
        return None
    if msg.sender == reads.OPERATOR:
        return msg.id
    return msg.in_reply_to if msg.kind == ROUTE else None


def passed_on(member: str, question: int, last_ask: int, parsed: Sequence[Message]) -> datetime | None:
    """When the first route after the member's *last_ask* gave *question* to others, or ``None``."""
    return min((msg.at for msg in parsed if msg.kind == ROUTE and msg.in_reply_to == question
                and msg.id > last_ask and msg.to and member not in msg.to), default=None)


def not_owed(raws: Sequence[reads.Json]) -> frozenset[int]:
    """Operator messages the hub's call rules say are owed no answer (voice-call turns and call windows)."""
    return frozenset(int(str(raw["id"])) for number, raw in enumerate(raws)
                     if raw.get("sender") == reads.OPERATOR and not reads.owed_answer(raw, raws[number:]))


def asks_to(member: str, raws: Sequence[reads.Json], since: datetime) -> list[Ask]:
    """Every question put to ``member`` whose first ask is at or after ``since``, oldest first."""
    parsed = [parse_message(raw) for raw in raws]
    skipped = not_owed(raws)
    seen: dict[int, list[Message]] = {}
    for raw, msg in zip(raws, parsed, strict=True):
        question = question_of(msg, bool(raw.get("private")))
        if question is not None and question not in skipped and member in msg.to:
            seen.setdefault(question, []).append(msg)
    out = []
    for question, by in seen.items():
        first = min(by, key=lambda msg: (msg.at, msg.id))
        if first.at >= since:
            left = passed_on(member, question, max(msg.id for msg in by), parsed)
            out.append(Ask(question, first.id, first.at, frozenset({question} | {msg.id for msg in by}), left))
    return sorted(out, key=lambda ask: (ask.start, ask.first))


def answer_times(member: str, raws: Sequence[reads.Json]) -> dict[int, datetime]:
    """The id each of the member's replies answers -> its earliest reply. A reaction is no answer, nor is a route: the
    member hands the question on with it. A ``close`` the room wrote naming the member as its ``lead`` is the member's:
    its answer to a later line covered that one, at that time."""
    out: dict[int, datetime] = {}
    for raw in raws:
        msg = parse_message(raw)
        covered = msg.sender == reads.SYSTEM and msg.kind == CLOSE and raw.get("lead") == member
        said = msg.sender == member and msg.kind not in (reads.REACTION, ROUTE)
        if (said or covered) and msg.in_reply_to is not None:
            out[msg.in_reply_to] = min(out.get(msg.in_reply_to, msg.at), msg.at)
    return out


def lateness(ask: Ask, answers: dict[int, datetime], now: datetime) -> Late:
    ends = [(answers[number], ANSWERED) for number in ask.ids if number in answers]
    if ask.left is not None:
        ends.append((ask.left, PASSED_ON))
    ended, state = min(ends, default=(now, OPEN))
    return Late(ask, state, ended - ask.start)


def _minutes(span: timedelta) -> str:
    """One decimal, so a wait just past the deadline never prints as the deadline; hours past 2 h."""
    mins = span.total_seconds() / 60
    return f"{mins:.1f} min" if mins < 120 else f"{mins / 60:.1f} h"


def _late_text(late: Late, ctx: Context) -> str:
    ask = late.ask
    via = "" if ask.first == ask.question else f" (route #{ask.first})"
    return f"#{ask.question}{via} {late.state} {_minutes(late.waited)}, asked {ctx.when(ask.start)}"


def _row_id(item: RoomListener) -> str:
    return f"{ROW_PREFIX}{item.room}/{item.member}"


def _evidence(item: RoomListener) -> tuple[str, ...]:
    return (reads.room_url(item.hub, item.room, "messages"),)


def _unanswered(questions: Sequence[str]) -> str:
    return f" (still unanswered: {', '.join(questions)})" if questions else ""


def _fail_action(item: RoomListener, late: Sequence[Late], driver: str | None) -> str:
    """What to do about the late asks, by how the member is driven: only a ``channel`` member has a listener."""
    open_ = [f"#{entry.ask.question}" for entry in late if entry.state == OPEN]
    if driver is None:
        return (f"{item.member} is not a member of {item.room} on {item.hub}: add it, or correct "
                f"`check_platform.room_listeners`{_unanswered(open_)}; {RERUN}")
    if driver != "channel":
        return (f"{item.member} is a {driver!r} member, it has no listener: read the log of {item.room}'s "
                f"`hstack room run-drivers` service for why it let {len(late)} question(s) pass the deadline"
                f"{_unanswered(open_)}; {RERUN}")
    answer = (f"{item.member}: post the answer to {', '.join(open_)} in {item.room} now (one message replying to each "
              "question); then " if open_ else f"{item.member}: ")
    return (f"{answer}re-arm {item.member}'s room listener as a streaming listener that stays on across messages: it "
            f"let {len(late)} question(s) pass the room's answer deadline in 24 h; {RERUN}")


def grade(item: RoomListener, state: RoomState, ctx: Context) -> Row:
    """The row for one member from the room's messages and ``answer_deadline`` (``off``: NA)."""
    if state.deadline is None:
        return Row(_row_id(item), SECTION, Status.NA, f"room {item.room} sets answer_deadline off", TARGET,
                   _evidence(item))
    answers = answer_times(item.member, state.messages)
    graded = [lateness(ask, answers, ctx.now) for ask in asks_to(item.member, state.messages, ctx.now - WINDOW)]
    deadline = f"{int(state.deadline.total_seconds() // 60)} min"
    if not graded:
        return Row(_row_id(item), SECTION, Status.NA, f"no question put to {item.member} in the last 24 h", TARGET,
                   _evidence(item))
    late = [entry for entry in graded if entry.waited > state.deadline]
    if not late:
        count = Counter(entry.state for entry in graded)
        moved = f"{count[PASSED_ON]} passed on in time, " if count[PASSED_ON] else ""
        return Row(_row_id(item), SECTION, Status.PASS, f"{len(graded)} question(s) in 24 h: {count[ANSWERED]} "
                   f"answered within {deadline}, {moved}{count[OPEN]} still inside it (read {ctx.when(ctx.now)})",
                   TARGET, _evidence(item))
    shown = "; ".join(_late_text(entry, ctx) for entry in late[:SHOWN])
    more = f" (oldest {SHOWN} shown)" if len(late) > SHOWN else ""
    value = f"{len(late)} of {len(graded)} question(s) past {deadline}{more}: {shown}"
    return Row(_row_id(item), SECTION, Status.FAIL, value[:VALUE_CHARS], TARGET, _evidence(item),
               _fail_action(item, late, state.drivers.get(item.member)))


def _unknown(item: RoomListener, detail: str) -> Row:
    value = f"room {item.room} on {item.hub} unreadable: {detail}"
    return Row(_row_id(item), SECTION, Status.UNKNOWN, value[:VALUE_CHARS], TARGET, (item.hub,),
               action=f"make the room hub on {item.hub} answer (see the room_listener row), a room nobody can read "
                      f"proves no answer; {RERUN}")


def _row(ctx: Context, item: RoomListener, rooms: Rooms) -> Row:
    try:
        state = shared_room(item, rooms)
    except (reads.HubUnreachable, reads.HubRefused) as exc:
        return _unknown(item, str(exc))
    return grade(item, state, ctx)


def collect(ctx: Context) -> list[Row]:
    """One row per ``room_listeners`` entry; ``ctx.rooms`` holds the hub reads already made this run, the failed
    ones included."""
    if not ctx.board.room_listeners:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room declared (check_platform.room_listeners)", "no target")]
    return [row for item in ctx.board.room_listeners
            for row in guarded(_row_id(item), SECTION, TARGET, lambda item=item: _row(ctx, item, ctx.rooms))]
