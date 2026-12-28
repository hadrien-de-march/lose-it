"""Tell the submitting session's room member that its push did not land. The agent has ended by then: nobody else would.

* WHO (:func:`route`): the member named at submit, else the one ``push_spool.notify.sessions`` gives the session, else
  the member whose name the session carries (``ops-b044``), else the branch prefix's, else the fallback member, told
  which session the map lacks. ``also_to`` is told of every one.
* WHAT: a refusal, a failure, a request nobody can read, the first time GitHub's rate limit queued a push again, and a
  push that landed with a remark (the pre-push hook allowed it for one purpose only).
* ONCE: a post that landed leaves ``notices/<id>.<state>.<member>.json``; one that failed leaves nothing and is tried
  at the next pass (each tick makes one, and each worker when it ends). One pass at a time holds the notices' lock.

The room is the board's first declared room listener (``conflict_notify_cli.board_room``). Without one, posts are off.
"""

from __future__ import annotations

import re
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from .config import Notify
from .store import MAX_ATTEMPTS, REQUEUED, Entry, Spool, entries, local, parse_stamp, try_lock, utc_stamp, write_json

UNREADABLE: Final = "unreadable"
TOLD_STATES: Final = frozenset({"refused", "failed", REQUEUED, UNREADABLE})
#: The room refuses a line of 200 characters or more.
LINE_CHARS: Final = 180
CAUSE_LINES: Final = 3
TESTS_NAMED: Final = 4
LOG_TAIL_BYTES: Final = 262_144
_TEST: Final = re.compile(r"FAILED (\S+?\.py::\S+)")
_HEADS: Final = {"refused": "🔴 **Push refused**", "failed": "🔴 **Push failed**",
                 "pushed": "🟡 **Pushed, with a remark**", UNREADABLE: "🟠 **Push request unreadable**",
                 REQUEUED: "⏳ **Push waits for GitHub's rate limit**"}
_NEXT: Final = {"refused": "Fix it, commit and submit again.", "failed": "Read the log, then submit again.",
                UNREADABLE: "Remove or repair the file; until then its branch may wait.",
                "pushed": "Read it before the next push of this branch.",
                REQUEUED: "Nothing to do: it is pushed after that time."}

#: ``(member, text)``; raises when the post did not land.
Poster = Callable[[str, str], None]


class NoticeError(RuntimeError):
    """The settings name no usable member, or the room took no post."""


@dataclass(frozen=True)
class Room:
    post: Poster
    sender: str


@dataclass(frozen=True)
class Route:
    member: str
    #: Why no rule named a member, empty when one did.
    unmapped: str = ""


def members(settings: Notify, sender: str) -> frozenset[str]:
    """Every member the settings name: the values ``submit --notify`` accepts."""
    mapped = [member for _prefix, member in (*settings.sessions, *settings.branch_prefixes)]
    return frozenset({sender, settings.fallback_member or sender, *settings.also_to, *mapped})


def check_member(name: str, settings: Notify, sender: str) -> str:
    known = members(settings, sender)
    if name not in known:
        raise NoticeError(f"--notify {name!r} is no member push_spool.notify names ({', '.join(sorted(known))}): name "
                          "one of them, or add it there")
    return name


def route(session: str, branch: str, named: str | None, settings: Notify, sender: str) -> Route:
    known = members(settings, sender)
    if named is not None and named in known:
        return Route(named)
    for prefix, member in settings.sessions:
        if session.startswith(prefix):
            return Route(member)
    asked = session.casefold()  # a room writes its members in one case, a session its own name in another
    for member in sorted(known, key=lambda name: (-len(name), not session.startswith(name), name)):
        if asked == member.casefold() or asked.startswith(f"{member.casefold()}-"):
            return Route(member)
    for prefix, member in settings.branch_prefixes:
        if branch.startswith(prefix):
            return Route(member)
    return Route(settings.fallback_member or sender,
                 f"No rule of push_spool.notify names a member for session {session}: add it there.")


def _log_tail(log: str) -> str:
    with Path(log).open("rb") as handle:
        handle.seek(max(0, Path(log).stat().st_size - LOG_TAIL_BYTES))
        return handle.read().decode("utf-8", errors="replace")


def cause(reason: str, log: str) -> str:
    """The recorded reason, after the failing tests when the push's log names some, or after why that log gave none: a
    long reason is cut at its end (:data:`CAUSE_LINES`). A log that does not exist adds nothing here: a request refused
    before its push has none (:func:`_log_line`)."""
    try:
        tests = list(dict.fromkeys(_TEST.findall(_log_tail(log)))) if log and Path(log).exists() else []
    except OSError as exc:
        detail = f"its log could not be read for failing tests: {type(exc).__name__}: {exc}"
        print(f"push-spool notice: {log}: {detail}", file=sys.stderr)
        return f"{detail}; {reason}" if reason else detail
    if not tests:
        return reason or "no reason was recorded"
    more = f" and {len(tests) - TESTS_NAMED} more" if len(tests) > TESTS_NAMED else ""
    return f"failing tests: {', '.join(tests[:TESTS_NAMED])}{more}{f'; {reason}' if reason else ''}"


def _log_line(log: str) -> str:
    if not log:
        return ""
    return f"Log: {log}" if Path(log).exists() else f"No push log: {log} does not exist, as when no push was started."


def _wrapped(text: str) -> str:
    return "\n".join(textwrap.wrap(" ".join(text.split()), LINE_CHARS, max_lines=CAUSE_LINES, placeholder=" ..."))


def message(entry: Entry, to: Route, now: datetime, zone: str) -> str:
    """A headline, then one short paragraph per fact."""
    request, result = entry.request, entry.result
    where = request.branch if request else entry.id
    number = (result.pr if result else None) or (request.pr if request else None)
    head = f"{_HEADS[entry.state]}: {where}{f' (PR #{number})' if number else ''}"
    when = f"⏱ {local(parse_stamp(result.updated_at, entry.id) if result else now, zone)}"
    tries = f", try {result.attempts} of {MAX_ATTEMPTS}" if result and entry.state != REQUEUED else ""
    why = entry.error or (cause(result.reason, result.log) if result and entry.state != REQUEUED
                          else result.reason if result else "")
    log = _log_line(result.log) if result else ""
    parts = [head, why, f"{when}{tries}, request {entry.id}", _NEXT[entry.state], log, to.unmapped]
    return "\n\n".join(_wrapped(part) for part in parts if part)


def _told(entry: Entry) -> bool:
    """Whether somebody must hear of it: every end but a clean push and a request its own session replaced."""
    return entry.state in TOLD_STATES or (entry.state == "pushed" and bool(entry.result and entry.result.reason))


def _tell(spool: Spool, entry: Entry, settings: Notify, room: Room, now: datetime, zone: str) -> int:
    """Post one entry's notice to each member not yet told; the number of posts that failed."""
    request, failed = entry.request, 0
    to = route(request.owner_session if request else "unknown", request.branch if request else "",
               request.notify if request else None, settings, room.sender)
    for member in dict.fromkeys((to.member, *settings.also_to)):
        record = spool.folder("notices") / f"{entry.id}.{entry.state}.{member}.json"
        if record.exists():
            continue
        try:
            room.post(member, message(entry, to, now, zone))
        except Exception as exc:  # whatever stopped the post: said here, and tried at the next pass
            print(f"push-spool notice: {entry.id} {entry.state} did not reach {member}, tried again at the next "
                  f"tick: {type(exc).__name__}: {exc}", file=sys.stderr)
            failed += 1
            continue
        write_json(record, {"member": member, "at": utc_stamp(now)})
        print(f"push-spool notice: told {member} that {entry.id} is {entry.state}")
    return failed


def notify_pass(spool: Spool, settings: Notify, room: Room, now: datetime, zone: str) -> int:
    """Post every notice not yet posted; the number of posts that failed, each named on stderr."""
    spool.ensure()
    with try_lock(spool.folder("locks") / "notices.pass") as got:
        if not got:
            return 0  # the pass that holds the lock, or the next tick's, posts what is due
        return sum(_tell(spool, entry, settings, room, now, zone) for entry in entries(spool)
                   if _told(entry))


def board_room() -> Room | None:
    """The room of the board's first listener; None when the repository declares none (``submit`` says so)."""
    try:
        from conflict_notify_cli import board_room as declared  # scripts/, only for a real post

        post, sender = declared()
    except Exception as exc:  # a script missing from a partial sync, or a board config nobody can read
        raise NoticeError(f"the board's room cannot be read: {type(exc).__name__}: {exc}") from exc
    return None if post is None else Room(post, sender)
