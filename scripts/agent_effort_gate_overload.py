"""The agent gate's overload hold (plan row a8: the reference consumer agent gate, ported).

While the API answers ``529 Overloaded``, a NEW subagent launch only adds a death, and each resume of a dead agent
re-writes its whole context: on 2026-12-07 five builders of the reference consumer died on ``API Error: 529`` within
40 minutes. So ``agent_effort_gate.py`` HOLDS a new Agent launch while the launching session's transcript shows at
least ``min_errors`` API 529 errors in the last ``window_minutes`` (2 in 10 minutes by default). The knobs are
``agent_hooks.launch_overload`` in ``.hstack.yaml``, rendered into ``agent_bash_guards.json`` beside this file.

* What counts: only records Claude Code writes itself. The session's own API error record (``isApiErrorMessage``
  with the 529 text, or with ``error: overloaded``, the API's name for a 529, whatever its text) and the task
  notification of a subagent that died on one (a user record whose ``origin.kind`` is ``task-notification``, status
  ``failed``, with the 529 text as the failure its summary names). A subagent whose report or name only mentions the
  error never counts. A tool result NEVER counts, failed or not: this hold's own refusal names the error and is
  recorded as a failed tool result, so counting it kept a retrying session held for good. Tool output that only
  quotes the text (a grep, a log read), a typed prompt and the session's own prose never count.
* A line ``Overload override: <reason>`` in the prompt or description passes, logged to ``overload-overrides.jsonl``
  in the gate's audit directory; an empty reason does not pass.
* A resume (SendMessage) is never checked: the gate calls this for a NEW launch only, and running work is never stopped.
* It fails OPEN. No transcript allows silently (no evidence of an overload). Anything else it cannot read (the
  transcript, the config, this module itself) raises, and the gate allows with one warning line naming it.
* It reads only the transcript's tail, backwards, stopping at the first record older than the window and after
  ``MAX_TAIL_BYTES``, so a long session costs a launch milliseconds.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The gate imports this module after putting its own directory on ``sys.path``, so its helpers import back from it.
from agent_effort_gate import append_override, tagged_value

PREFIX = "hstack/agent-effort-gate"
OVERRIDE_KEY, OVERRIDE_LOG_NAME = "Overload override:", "overload-overrides.jsonl"
MARK = "API Error: 529"
# Claude Code's own records: an API error's ``error`` field, and the ``origin.kind`` of a subagent's task notification.
OVERLOADED, NOTIFICATION_KIND = "overloaded", "task-notification"
# A dead subagent's notification: the error follows `" failed: ` in its summary, never in its name or its report.
DEATH = re.compile(rf'<status>failed</status>\s*<summary>[^<]*" failed: [^<]*{re.escape(MARK)}')
CONFIG_NAME, CONFIG_KEY = "agent_bash_guards.json", "launch_overload"
CHUNK = 1 << 16
#: Ten minutes of a transcript is far less; a tail this long ends the read, counting what it saw.
MAX_TAIL_BYTES = 16 << 20
TIME_ZONE = "Europe/Paris"  # the operator's zone for every time a refusal names (the managed agent rules)


class Knobs(NamedTuple):
    """``agent_hooks.launch_overload``: the hold is on, its window in seconds and the errors that trigger it."""

    enabled: bool = True
    window_s: float = 600.0
    min_errors: int = 2


def knobs(directory: Path) -> Knobs:
    """The rendered knobs beside the gate. A missing file or block is the defaults; a corrupt one raises ValueError."""
    path = directory / CONFIG_NAME
    if not path.is_file():
        return Knobs()
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    block = loaded.get(CONFIG_KEY) if isinstance(loaded, dict) else None
    if block is None:
        return Knobs()
    enabled, minutes, errors = (block.get(key) if isinstance(block, dict) else None
                                for key in ("enabled", "window_minutes", "min_errors"))
    if not isinstance(enabled, bool) or (window := _positive(minutes)) is None or (least := _positive(errors)) is None:
        raise ValueError(f"{path}: `{CONFIG_KEY}` must hold a boolean `enabled` and positive integers "
                         f"`window_minutes` and `min_errors`, got {block!r}")
    return Knobs(enabled, window * 60.0, least)


def _positive(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def tail_lines(path: Path, budget: int = MAX_TAIL_BYTES) -> Iterator[bytes]:
    """The lines of ``path``, newest first, from its last ``budget`` bytes (a line cut by that edge is dropped)."""
    with path.open("rb") as handle:
        pos = handle.seek(0, 2)
        floor, rest = max(0, pos - budget), b""
        while pos > floor:
            step = min(CHUNK, pos - floor)
            pos -= step
            handle.seek(pos)
            lines = (handle.read(step) + rest).split(b"\n")
            rest = lines[0]
            yield from reversed(lines if pos == 0 else lines[1:])


def record_time(record: dict[str, object]) -> float | None:
    """The record's ``timestamp`` in epoch seconds (a zone-less stamp is UTC), None without a readable one."""
    stamp = record.get("timestamp")
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None
    except ValueError:
        return None
    if moment is None:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def is_overload(record: dict[str, object]) -> bool:
    """Whether ``record`` is Claude Code's own report of an API 529 (see the module docstring), never a quote of one."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if record.get("type") == "assistant":
        return record.get("isApiErrorMessage") is True and (
            record.get("error") == OVERLOADED or MARK in json.dumps(content))
    origin = record.get("origin")
    notified = isinstance(origin, dict) and origin.get("kind") == NOTIFICATION_KIND
    return record.get("type") == "user" and notified and isinstance(content, str) and bool(DEATH.search(content))


def overload_times(path: Path, cut: float) -> list[float]:
    """When ``path`` recorded an API 529 since ``cut``; the read stops at the first older record."""
    hits: list[float] = []
    for raw in tail_lines(path):
        try:
            record: object = json.loads(raw) if raw.strip() else None
        except ValueError:  # a line still being written, or cut by the tail's edge
            continue
        stamp = record_time(record) if isinstance(record, dict) else None
        if stamp is None or not isinstance(record, dict):
            continue
        if stamp < cut:
            break
        if is_overload(record):
            hits.append(stamp)
    return hits


def clock(epoch: float) -> str:
    """``HH:MM <zone>`` in the operator's zone; UTC, named, on a host without zone data."""
    try:
        return datetime.fromtimestamp(epoch, ZoneInfo(TIME_ZONE)).strftime("%H:%M Paris")
    except ZoneInfoNotFoundError:
        return datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M UTC")


def verdict(fields: dict[str, object], session: object, transcript: object, audit: Path) -> tuple[str | None, str]:
    """``(refusal or None, note)`` for a NEW launch; raises on what it cannot read (the gate then allows, warned)."""
    limits = knobs(Path(__file__).resolve().parent)
    path = Path(transcript) if isinstance(transcript, str) and transcript.strip() else None
    if not limits.enabled or path is None or not path.exists():
        return None, ""
    now = time.time()
    hits = overload_times(path, now - limits.window_s)
    if len(hits) < limits.min_errors:
        return None, ""
    stated = (f"{len(hits)} x '{MARK}' in this session's last {limits.window_s / 60:g} min, newest "
              f"{clock(max(hits))}")
    reason = tagged_value(fields, OVERRIDE_KEY)
    if reason:
        return None, _override(fields, session, audit / OVERRIDE_LOG_NAME, stated, reason)
    empty = "" if reason is None else f" The `{OVERRIDE_KEY}` line has an empty reason."
    return (f"{PREFIX}: Agent launch held: the API is overloaded ({stated}); a launch now likely dies and its resume "
            f"re-writes its whole context. Retry after {clock(max(hits) + limits.window_s)}, or add a line "
            f"`{OVERRIDE_KEY} <reason>` for work that cannot wait (logged).{empty}"), ""


def _override(fields: dict[str, object], session: object, log: Path, stated: str, reason: str) -> str:
    entry: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session,
                                "model": fields.get("model"), "effort": fields.get("effort"), "overload": stated,
                                "reason": reason}
    try:
        append_override(log, entry)
    except OSError as error:  # the hold fails open: an override that cannot be logged still passes, and says so
        return f"{PREFIX}: overload override ({stated}); reason: {reason}; NOT logged to {log}: {error}."
    return f"{PREFIX}: overload override ({stated}); reason: {reason}; logged to {log}."
