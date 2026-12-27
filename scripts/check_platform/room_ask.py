"""``host`` rows ``room_ask/questions`` and ``room_ask/hook/<runtime>``: did the agents' questions reach Telegram?

OPERATOR ORDER 2026-12-09 ~08:35 Paris: the board FAILs when a question is not reported in Telegram. A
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
  it, a first send later than that, or no mirror of that room on this host); each pending question asked in
  the window and older than the hook's own timeout whose waiter still runs, and each unreadable pending file past that timeout, its miss and stderr naming
  what could not be read. A dead pid is not holding the question, nor is a pid that now runs a process started after
  the question (``Pending.count`` uses the same test; the hook closes such a record at the next question, audited
  ``question_abandoned``). Each miss is named with its Paris time, session, room and member;
- PASS when every question of the window reached Telegram; UNKNOWN when the audit or a send log cannot be read;
- a question older than the oldest line a rotated send log still holds is not graded.

The hook rows are :mod:`check_platform.room_ask_hooks`; ``room_ask/sessions`` (a member still carrying an ended
session's id, or a dead typing pid: either sends the next question nowhere) is
:mod:`check_platform.room_ask_sessions`. Both read nothing while no room is declared: one NA row.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from check_platform import room_delivery
from check_platform.context import Context, guarded
from check_platform.room_ask_hooks import collect_hooks
from check_platform.room_ask_sessions import ROW_ID as SESSIONS_ROW
from check_platform.room_ask_sessions import TARGET as SESSIONS_TARGET
from check_platform.room_ask_sessions import sessions_row
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
PLACE = 160
NONE_ROW = "room_ask"
ROW_ID = "room_ask/questions"
AUDIT_FILE, PENDING_DIR, ASK_FILE = "ask-audit.jsonl", "ask-pending", "ask.json"
LOOKBACK = timedelta(hours=24)
#: The mirror reads the room every 25 s; a question with no send line this long after it was asked is missed.
DUE_MINUTES = room_delivery.DUE_MINUTES
#: The hook's own defaults and margin (``hstack.agent_room.ask_settings``): its timeout is the longest wait + margin.
WAIT_DEFAULTS = {"wait_s": 1800.0, "present_wait_s": 45.0}
TIMEOUT_MARGIN_S = 60
#: ``ps`` gives whole seconds: a process this much younger than the record is not the one that wrote it.
START_SLACK_S = 2.0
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


def _send_time(line: Json, message_id: int, where: str) -> datetime:
    """When the send that ``line`` of the log at ``where`` records reached Telegram."""
    try:
        return datetime.fromisoformat(str(line["at"])).astimezone(UTC)
    except (KeyError, ValueError) as exc:
        raise MeasureError(f"read {where}", f"{where}: the send line of #{message_id} has no ISO time `at`: "
                                            f"{type(exc).__name__}: {exc}") from exc


def _sent(mirrors: list[room_delivery.Mirror], message_id: int, asked: datetime) -> str | None:
    """``None`` when a mirror's log shows the question sent to Telegram within :data:`DUE_MINUTES` of ``asked`` (or
    rotated past it, which is not graded), else why it did not reach Telegram in time."""
    if not mirrors:
        return "its room has no Telegram mirror on this host"
    found = [(mirror.where, line) for mirror in mirrors for line in mirror.lines if line.get("message") == message_id]
    lines = [line for _, line in found]
    sends = [_send_time(line, message_id, where) for where, line in found
             if isinstance(line.get("telegram"), list) and line["telegram"]]
    if sends:
        delay = min(sends) - asked
        return None if delay <= timedelta(minutes=DUE_MINUTES) else (
            f"sent {delay.total_seconds() / 60:.1f} min after it was asked, past the {DUE_MINUTES} min deadline")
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
    why = _sent(_mirrors(ctx, hub, room, cache), message_id, at)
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


def _pid_started(pid: int) -> float | None:
    """When ``pid`` started (``ps -o lstart=``, whole seconds), ``None`` when it ended. A ``ps`` that gives no
    start for a process that runs raises ``OSError`` with its exit status (as ``ask_settings.process_started``)."""
    done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=False,
                          timeout=10, env={**os.environ, "LC_ALL": "C"})
    text = done.stdout.strip()
    if done.returncode == 0 and text:
        return datetime.strptime(text, "%a %b %d %H:%M:%S %Y").timestamp()
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):  # no such process, or a number no process can have
        return None
    except PermissionError:
        pass  # it runs, as another user
    raise OSError(f"ps -o lstart= -p {pid} exited {done.returncode} for a running process: "
                  f"{done.stderr.strip() or 'no start time'}")


def _waiter_alive(path: Path) -> bool:
    """True when the hook that opened the question is still running, False when that pid is gone, or the file is (the
    question was answered while the board looked). A dead waiter is not holding the question, nor is another process
    that took its pid since: loseit/execution #6730 read as held for five days (hstack, 2026-12-23). A file that names no
    pid, or a pid that cannot be probed, raises naming the file and the cause."""
    try:
        asked = path.stat().st_mtime
        pid = int(json.loads(path.read_text(encoding="utf-8"))["pid"])
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise MeasureError(f"read {path}", f"{path.name} names no waiter pid ({type(exc).__name__}: {exc})") from exc
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, OverflowError) as exc:
        raise MeasureError(f"probe pid {pid}", f"{path.name}: waiter pid {pid} cannot be probed "
                                               f"({type(exc).__name__}: {exc})") from exc
    try:
        started = _pid_started(pid)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise MeasureError(f"ps -o lstart= -p {pid}", f"{path.name}: the start of waiter pid {pid} cannot be read "
                                                      f"({type(exc).__name__}: {exc})") from exc
    return started is not None and started <= asked + START_SLACK_S


def _held_open(path: Path, limit: timedelta) -> str | None:
    """Why the overdue pending file ``path`` is a miss, or ``None`` when no live waiter holds it. One whose waiter
    cannot be checked stays a miss and says why, here and on stderr: it is never read as a dead waiter."""
    why = f"still pending past the hook's {int(limit.total_seconds())} s timeout"
    try:
        return why if _waiter_alive(path) else None
    except MeasureError as exc:
        print(f"check-platform: overdue pending question {path}: {exc.detail}", file=sys.stderr)
        return f"{why}, waiter not checked: {exc.detail}"


def pending_misses(ctx: Context, root: Path) -> list[Miss]:
    """Each question of the window a live hook still holds open past its own timeout
    (``ask-pending/<room>.<member>.<id>.json``, written when it was asked)."""
    folder, limit = root / PENDING_DIR, hook_timeout(ask_settings(root))
    if not folder.is_dir():
        return []
    misses = []
    for path in sorted(folder.glob("*.json")):
        try:
            at = datetime.fromtimestamp(path.stat().st_mtime, tz=ctx.now.tzinfo)
        except FileNotFoundError:
            continue  # answered, so removed, since the folder was listed
        why = _held_open(path, limit) if limit < ctx.now - at <= LOOKBACK else None
        if why is not None:
            room, member, number = (path.stem.split(".") + ["?", "?"])[:3]
            misses.append(Miss(at, "", f"{room}/{member} #{number}", why))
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
                          "(`hstack room ask-hook map --repo <repo> --room <room> --member <member>`); not sent or "
                          "sent late: read the room's room_telegram, room_delivery and room_inbound rows and fix the "
                          "mirror")
    return Row(ROW_ID, SECTION, Status.PASS, f"{asked} question(s) asked in 24 h; no miss among those due and "
               "within the send logs' retained coverage", TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    if not ctx.board.room_listeners:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room declared (check_platform.room_listeners)", "no target")]
    return (guarded(ROW_ID, SECTION, TARGET, lambda: questions_row(ctx))
            + guarded(SESSIONS_ROW, SECTION, SESSIONS_TARGET, lambda: sessions_row(ctx)) + collect_hooks(ctx))
