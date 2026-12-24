"""``host`` row ``room_ask/sessions``: does each room member still point at the session that answers for it?

A session's question reaches the room only when a member's registration carries that session's ``session_id``
(``hstack.agent_room.ask_settings.by_session``), and the hub types an operator message into a session's terminal
only through the member's ``typing`` entry, whose ``pid`` is the launched program. Measured 2026-12-09 ~08:5x Paris
(QTP Platform, relayed with the order *"another if the questions are not reported in telegram"*): every Claude
session in the rooms had restarted, but four members still carried the OLD session ids, so each question from the new
sessions would have logged ``unresolved`` and never reached Telegram; and two Codex members' typing entries named
dead launch pids. Nothing said so.

One row, read-only (it never re-points a member), over the declared rooms' members read from their hub:

- FAIL when a member's ``session_id`` names a Claude session whose transcript
  (``<CLAUDE_CONFIG_DIR or ~/.claude>/projects/*/<id>.jsonl``) has not been written for :data:`STALE` while a newer
  Claude session is live (written within :data:`STALE`) in the same project folder (the same repository), naming
  the member, the stale id and the live candidate: the live transcript whose ``customTitle`` or ``agentName`` is
  the member's name, else the newest live one;
- FAIL when a member's ``typing`` entry names a launch ``pid`` that is dead (on a loopback hub only: the pid lives on
  the hub's host);
- a ``session_id`` with no Claude transcript here (a Grok or Codex session) is not graded and is counted in the
  value; PASS otherwise; UNKNOWN when a hub does not answer.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from check_platform import room_listener_reads as reads
from check_platform.context import Context
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
ROW_ID = "room_ask/sessions"
#: A transcript not written for this long, while another session of the repository is, is a session that ended.
STALE = timedelta(hours=2)
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_TITLE_RE = re.compile(r'"(?:customTitle|agentName)":"([^"]*)"')
_PID_RE = re.compile(r"(?:^|,)pid=(\d+)(?:,|$)")
TARGET = (f"every member's session_id names a session written within {int(STALE.total_seconds() // 3600)} h (or "
          "the newest of its repository), and every typing entry's launch pid is alive")

Json = dict[str, object]


def projects_dir(ctx: Context) -> Path:
    """Where Claude Code keeps its transcripts, one folder per project (repository working directory)."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or ctx.home / ".claude") / "projects"


def transcript(projects: Path, session_id: str) -> Path | None:
    """The transcript of ``session_id`` in any project folder; ``None`` when this host has none (not Claude)."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
        return None
    return next(iter(sorted(projects.glob(f"*/{session_id}.jsonl"))), None)


def title_of(path: Path) -> str | None:
    """The transcript's last ``customTitle`` or ``agentName`` (its session name), ``None`` when it has none."""
    try:
        found = _TITLE_RE.findall(path.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{path}: {type(exc).__name__}: {exc}") from exc
    return found[-1] if found else None


def _age(path: Path, now: datetime) -> timedelta:
    return now - datetime.fromtimestamp(path.stat().st_mtime, tz=now.tzinfo)


def live_candidate(folder: Path, member: str, now: datetime, stale_id: str) -> str | None:
    """The live session (written within :data:`STALE`) of ``folder`` that should carry ``member``: the one titled
    with its name, else the newest; ``None`` when no other session there is live."""
    live = sorted((path for path in folder.glob("*.jsonl") if path.stem != stale_id and _age(path, now) <= STALE),
                  key=lambda path: path.stat().st_mtime, reverse=True)
    titled = [path for path in live if (title_of(path) or "").lower() == member.lower()]
    picks = titled or live
    return picks[0].stem if picks else None


def repair(hub: str, room: str, item: Json, live: str) -> str:
    """How to re-point ``item`` at ``live`` without losing its registration: ``--add`` REPLACES the member's driver
    and its whole config, so a member with other config keys is named with those keys (names only, never values)."""
    name, driver = str(item.get("name")), str(item.get("driver") or "channel")
    config = item.get("config") if isinstance(item.get("config"), dict) else {}
    others = sorted(str(key) for key in (config or {}) if key != "session_id")
    if others:
        return (f"re-register {name} on {hub} with driver {driver} and its current {', '.join(others)}, changing "
                f"only session_id to {live} (`--add` replaces the whole registration; `hstack room members {room} "
                f"--hub {hub}` shows it)")
    return f"`hstack room members {room} --hub {hub} --add {name} --driver {driver} --set session_id={live}`"


def session_problem(ctx: Context, hub: str, room: str, item: Json) -> str | None:
    """Why the member ``item``'s ``session_id`` is stale, or ``None`` (fresh, the repository's newest, or not
    Claude)."""
    member, config = str(item.get("name")), item.get("config")
    session_id = str(config.get("session_id")) if isinstance(config, dict) else ""
    path = transcript(projects_dir(ctx), session_id)
    if path is None or _age(path, ctx.now) <= STALE:
        return None
    live = live_candidate(path.parent, member, ctx.now, session_id)
    if live is None:
        return None
    hours = int(_age(path, ctx.now).total_seconds() // 3600)
    return (f"{room}/{member} session_id {session_id[:8]} idle {hours} h while {live[:8]} is live in the same "
            f"repository: {repair(hub, room, item, live)}")


def typing_problem(room: str, member: str, typing: str) -> str | None:
    """Why ``member``'s typing entry cannot type, or ``None``: its launch ``pid`` is dead."""
    match = _PID_RE.search(typing)
    if match is None or reads.pid_alive(int(match[1])):
        return None
    return f"{room}/{member} typing pid {match[1]} is dead: restart the member's session from its launcher"


def _members(hub: str, room: str) -> list[Json]:
    url = reads.room_url(hub, room, "members")
    members = reads.hub_get(url).get("members")
    if not isinstance(members, list) or not all(isinstance(item, dict) for item in members):
        raise MeasureError(f"GET {url}", "expected 'members' as a list of objects; check the hub version")
    return members


def room_problems(ctx: Context, hub: str, room: str) -> tuple[list[str], int]:
    """The problems of one room's members, and how many session ids were not graded (no Claude transcript)."""
    problems, ungraded = [], 0
    local = urlsplit(hub).hostname in LOOPBACK
    for item in _members(hub, room):
        name, config = str(item.get("name")), item.get("config")
        config = config if isinstance(config, dict) else {}
        session_id, typing = config.get("session_id"), config.get("typing")
        if isinstance(session_id, str) and session_id:
            ungraded += transcript(projects_dir(ctx), session_id) is None
            problem = session_problem(ctx, hub, room, item)
            problems += [problem] if problem else []
        if local and isinstance(typing, str):
            problem = typing_problem(room, name, typing)
            problems += [problem] if problem else []
    return problems, ungraded


def sessions_row(ctx: Context) -> Row:
    """The ``room_ask/sessions`` row over every declared room."""
    rooms = sorted({(item.hub, item.room) for item in ctx.board.room_listeners})
    problems, ungraded = [], 0
    for hub, room in rooms:
        found, skipped = room_problems(ctx, hub, room)
        problems, ungraded = problems + found, ungraded + skipped
    note = f"; {ungraded} session id(s) with no Claude transcript here (Grok, Codex) not graded" if ungraded else ""
    evidence = (str(projects_dir(ctx)), *(reads.room_url(hub, room, "members") for hub, room in rooms))
    if problems:
        head, details = f"{len(problems)} member(s) not reaching their live session: ", "; ".join(problems)
        text = f"{head}{details}{note}"
        if len(text) > VALUE_CHARS:  # never cut a repair command in half: the action holds every one in full
            members = ", ".join(dict.fromkeys(problem.split(" ", 1)[0] for problem in problems))
            text = f"{head}{members} (each repair is in the action){note}"
        return Row(ROW_ID, SECTION, Status.FAIL, text[:VALUE_CHARS], TARGET, evidence,
                   action="re-point each stale member as named, keeping its driver and other config keys (or "
                          "restart the session whose typing pid is dead); a question from a session no member "
                          f"carries logs `unresolved`: {details}")
    return Row(ROW_ID, SECTION, Status.PASS, f"every member's session id and typing pid is current{note}"
               [:VALUE_CHARS], TARGET, evidence)
