"""``host`` rows ``room_ask/questions`` and ``room_ask/hook/<runtime>``: did the agents' questions reach Telegram?

OPERATOR ORDER 2026-12-09 ~08:35 Paris, verbatim: *"another if the questions are not reported in telegram"*. A
Claude, Codex or Grok session's question to the operator is posted in its room by the runtime's ask hook, and the
room's Telegram mirror sends it to his phone. Each step leaves a trace on this host: the hook appends one line per
event to ``~/.hstack/agent-room/ask-audit.jsonl`` (``hstack.agent_room.ask_settings.audit``: ``question`` with the
room, member, session and room message id; ``unresolved`` when no room could be found, so nothing was posted;
``error`` when the hook faulted), keeps one ``ask-pending/<room>.<member>.<id>.json`` file per question it is waiting
on, and the mirror logs each room message it handled in its ``sends.jsonl`` (``room_delivery/<room>``). On 2026-12-09
02:31 Paris a QTP session's question went nowhere (an ``unresolved`` event: no member carried its session id and
``ask.json`` mapped no repository), and no row said so.

``room_ask/questions``, read-only, over the last :data:`LOOKBACK` (a fixed past miss clears):

- FAIL for each ``unresolved`` or ``error`` event; each ``question`` whose room message has no Telegram send in the
  mirror's log :data:`DUE_MINUTES` minutes after it was asked (no line, a line saying why the mirror did not send
  it, or no mirror of that room on this host); each pending question older than the hook's own timeout whose
  waiter pid is still alive, and each unreadable pending file past that timeout (a dead pid is not holding the
  question; ``Pending.count`` uses the same test). Each miss is named with its Paris time, session, room and member;
- PASS when every question of the window reached Telegram; UNKNOWN when the audit or a send log cannot be read;
- a question older than the oldest line a rotated send log still holds is not graded.

The hook rows are :mod:`check_platform.room_ask_hooks`; ``room_ask/sessions`` (a member still carrying an ended
session's id, or a dead typing pid: either sends the next question nowhere) is
:mod:`check_platform.room_ask_sessions`. Both read nothing while no room is declared: one NA row.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from check_platform import room_delivery
from check_platform.context import Context, guarded
from check_platform.room_ask_hooks import collect_hooks
from check_platform.room_ask_sessions import ROW_ID as SESSIONS_ROW
from check_platform.room_ask_sessions import TARGET as SESSIONS_TARGET
from check_platform.room_ask_sessions import sessions_row
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
NONE_ROW = "room_ask"
ROW_ID = "room_ask/questions"
AUDIT_FILE, PENDING_DIR, ASK_FILE = "ask-audit.jsonl", "ask-pending", "ask.json"
LOOKBACK = timedelta(hours=24)
#: The mirror reads the room every 25 s; a question with no send line this long after it was asked is missed.
DUE_MINUTES = room_delivery.DUE_MINUTES
#: The hook's own defaults and margin (``hstack.agent_room.ask_settings``): its timeout is the longest wait + margin.
WAIT_DEFAULTS = {"wait_s": 1800.0, "present_wait_s": 45.0}
TIMEOUT_MARGIN_S = 60
NAMED = 5
TARGET = (f"every question an agent asked the operator in the last {int(LOOKBACK.total_seconds() // 3600)} h was "
          f"posted in its room and sent to Telegram by the room's mirror within {DUE_MINUTES} min")

Json = dict[str, object]


@dataclass(frozen=True)
class Miss:
    """One question that did not reach Telegram: when, whose, where, and why."""

    at: datetime
    session: str
    where: str
    why: str


def ask_root(ctx: Context) -> Path:
    """The hook's folder (``hstack.agent_room.ask_settings.ROOT``) under the context's home."""
    return ctx.home / ".hstack" / "agent-room"


def audit_events(path: Path, since: datetime) -> list[Json]:
    """The audit lines at or after ``since``, oldest first; none when the file does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{path}: {type(exc).__name__}: {exc}") from exc
    events = []
    for number, line in enumerate(text.splitlines(), start=1):
        try:
            event = json.loads(line)
            at = datetime.fromisoformat(str(event["at"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise MeasureError(f"read {path}:{number}", f"{path}:{number} is not an audit event: {exc}") from exc
        if at >= since:
            events.append({**event, "at": at})
    return events


def ask_settings(root: Path) -> Json:
    """``ask.json``'s ``ask`` settings object; empty when the file or the object is absent."""
    try:
        data = json.loads((root / ASK_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {root / ASK_FILE}", f"{root / ASK_FILE}: {type(exc).__name__}: {exc}") from exc
    settings = data.get("ask") if isinstance(data, dict) else None
    return settings if isinstance(settings, dict) else {}


def hook_timeout(settings: Json) -> timedelta:
    """How long the hook may wait on a question (``hstack.agent_room.ask_settings.hook_timeout``)."""
    waits = [settings.get(key, default) for key, default in WAIT_DEFAULTS.items()]
    if not all(isinstance(wait, int | float) and not isinstance(wait, bool) for wait in waits):
        raise MeasureError(f"read {ASK_FILE}", f"ask.wait_s and ask.present_wait_s must be numbers, got {waits!r}")
    return timedelta(seconds=max(float(str(wait)) for wait in waits) + TIMEOUT_MARGIN_S)


def _sent(mirrors: list[room_delivery.Mirror], message_id: int) -> str | None:
    """``None`` when a mirror's log shows the question sent to Telegram (or rotated past it, which is not graded),
    else why it did not reach Telegram."""
    if not mirrors:
        return "its room has no Telegram mirror on this host"
    lines = [line for mirror in mirrors for line in mirror.lines if line.get("message") == message_id]
    if any(isinstance(line.get("telegram"), list) and line["telegram"] for line in lines):
        return None
    if lines:
        return f"the mirror did not send it ({lines[-1].get('reason', 'no Telegram id')})"
    covered = [room_delivery.covered_from(mirror.lines, mirror.where) for mirror in mirrors if mirror.lines]
    if covered and message_id <= min(covered):
        return None  # older than every retained log line: not graded
    return "no line in the mirror's send log"


def _mirrors(ctx: Context, hub: str, room: str, cache: dict[str, list[room_delivery.Mirror]]) -> list[
        room_delivery.Mirror]:
    if room not in cache:
        found = room_delivery.mirrors(ctx, hub, room)
        broken = [mirror.error for mirror in found if mirror.error is not None]
        if broken:
            raise broken[0]
        cache[room] = found
    return cache[room]


def question_miss(ctx: Context, hub: str, event: Json, cache: dict[str, list[room_delivery.Mirror]]) -> Miss | None:
    """The miss a ``question`` event records, or ``None`` when it reached Telegram or is not yet due."""
    at, room, message_id = event["at"], str(event.get("room")), event.get("message_id")
    if not isinstance(at, datetime) or ctx.now - at <= timedelta(minutes=DUE_MINUTES):
        return None
    where = f"{room}/{event.get('member')} #{message_id}"
    if type(message_id) is not int:
        return Miss(at, str(event.get("session", "")), where, "the audit records no room message id")
    why = _sent(_mirrors(ctx, hub, room, cache), message_id)
    return None if why is None else Miss(at, str(event.get("session", "")), where, why)


def event_misses(ctx: Context, root: Path, hub: str) -> tuple[list[Miss], int]:
    """The misses of the audit's window and the number of questions it holds."""
    events, cache = audit_events(root / AUDIT_FILE, ctx.now - LOOKBACK), {}
    misses, asked = [], 0
    for event in events:
        kind, at = event.get("event"), event["at"]
        if kind == "question":
            asked += 1
            miss = question_miss(ctx, hub, event, cache)
            misses += [miss] if miss else []
        elif kind in ("unresolved", "error") and isinstance(at, datetime):
            why = str(event.get("why") or event.get("error") or kind)
            where = f"repo {event.get('cwd')}" if event.get("cwd") else f"runtime {event.get('runtime', 'claude')}"
            misses.append(Miss(at, str(event.get("session", "")), where, f"{kind}: nothing posted; {why}"))
    return misses, asked


def _waiter_alive(path: Path) -> bool | None:
    """True when the hook that opened the question is still running, False when that pid is gone, None when the
    file does not name a pid. A dead waiter is not holding the question (``Pending.count`` uses the same test)."""
    try:
        pid = int(json.loads(path.read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def pending_misses(ctx: Context, root: Path) -> list[Miss]:
    """Each question a live hook still holds open past its own timeout (``ask-pending/<room>.<member>.<id>.json``)."""
    folder, limit = root / PENDING_DIR, hook_timeout(ask_settings(root))
    if not folder.is_dir():
        return []
    misses = []
    for path in sorted(folder.glob("*.json")):
        if _waiter_alive(path) is False:
            continue
        at = datetime.fromtimestamp(path.stat().st_mtime, tz=ctx.now.tzinfo)
        if ctx.now - at > limit:
            room, member, number = (path.stem.split(".") + ["?", "?"])[:3]
            misses.append(Miss(at, "", f"{room}/{member} #{number}", f"still pending past the hook's "
                                                                     f"{int(limit.total_seconds())} s timeout"))
    return misses


def _named(ctx: Context, miss: Miss) -> str:
    session = f" session {miss.session[:8]}" if miss.session else ""
    return f"{ctx.when(miss.at)}{session} {miss.where}: {miss.why}"


def declared_hub(ctx: Context) -> str:
    """The hub the hook posts to when ``ask.json`` names none: it resolves the hub like every room client
    (``hstack.agent_room.hub_url``), the hub the declared room listeners were rendered with. Listeners naming several
    hubs cannot tell which one, so that is a measure error asking for ``ask.hub``."""
    hubs = sorted({item.hub.rstrip("/") for item in ctx.board.room_listeners})
    if len(hubs) != 1:
        raise MeasureError("resolve the ask hook's hub", f"ask.json names no hub and the declared room listeners "
                                                         f"name {len(hubs)} hubs ({', '.join(hubs)}); set ask.hub")
    return hubs[0]


def questions_row(ctx: Context) -> Row:
    """The ``room_ask/questions`` row."""
    root = ask_root(ctx)
    hub = str(ask_settings(root).get("hub") or declared_hub(ctx))
    misses, asked = event_misses(ctx, root, hub)
    misses += pending_misses(ctx, root)
    evidence = (str(root / AUDIT_FILE), str(root / PENDING_DIR))
    if misses:
        named = "; ".join(_named(ctx, miss) for miss in sorted(misses, key=lambda m: m.at, reverse=True)[:NAMED])
        more = f" and {len(misses) - NAMED} more" if len(misses) > NAMED else ""
        text = f"{len(misses)} question(s) NOT reported in Telegram in 24 h: {named}{more}"
        return Row(ROW_ID, SECTION, Status.FAIL, text[:VALUE_CHARS], TARGET, evidence,
                   action="unresolved: register the session's member with its session_id or map its repository "
                          "(`hstack room ask-hook map --repo <repo> --room <room> --member <member>`); not sent: "
                          "read the room's room_telegram, room_delivery and room_inbound rows and fix the mirror")
    return Row(ROW_ID, SECTION, Status.PASS, f"{asked} question(s) asked in 24 h; no miss among those due and "
               "within the send logs' retained coverage", TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    if not ctx.board.room_listeners:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room declared (check_platform.room_listeners)", "no target")]
    return (guarded(ROW_ID, SECTION, TARGET, lambda: questions_row(ctx))
            + guarded(SESSIONS_ROW, SECTION, SESSIONS_TARGET, lambda: sessions_row(ctx)) + collect_hooks(ctx))
