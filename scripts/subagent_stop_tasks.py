"""Which background tasks a stopping subagent launched itself: the transcript reader of ``subagent_stop_wait.py``.

Split out of the hook to keep it under the file cap; it ships beside it and is never run on its own. Stdlib only.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

TASKS_DIR_ENV = "HSTACK_CLAUDE_TASKS_DIR"
MONITOR_DEFAULT_MS, MONITOR_MAX_MS = 300_000, 3_600_000
_WAITER_TOOLS = frozenset({"Bash", "Monitor"})
_OUTPUT_PATH = re.compile(r"(/\S+/tasks/)[A-Za-z0-9]+\.output")
_NOTICE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
_NOTICE_ID = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
# The harness's own launch sentences, read only from an entry that carries no ``toolUseResult`` (the harness also writes
# such entries to a subagent's transcript). A Bash call that was moved to the background may have printed first, so
# that sentence is searched for, and its last occurrence is the harness's: it comes after the output.
_STARTED = re.compile(r"\ACommand running in background with ID: ([A-Za-z0-9_-]+)\. Output is being written to: ")
_MOVED = re.compile(r"Command (?:did not complete within|was moved to the background)[^\n]*?\(ID: ([A-Za-z0-9_-]+)\)"
                    r"[^\n]*? Output is being written to: ")
_MONITORING = re.compile(r"\AMonitor started \(task ([A-Za-z0-9_-]+),")
_RESULT_KEY = {"Bash": "backgroundTaskId", "Monitor": "taskId"}
_FINISHED = ("completed", "failed")  # a finished task whose notice may still wait for the agent's next tool call

REREADS, REREAD_S = 5, 1.0  # a last line the harness is still writing is read again, five times over 5 s

JsonDict = dict[str, object]


@dataclass(frozen=True)
class Task:
    """A running background task the stopping subagent launched itself."""

    task_id: str
    kind: str  # "shell" (Bash, waits for its process to exit) or "monitor" (waits for a line or its expiry)
    description: str
    output: Path
    expires_at: float | None
    launched_at: float


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


@dataclass(frozen=True)
class Launch:
    """One finished Bash or Monitor call: ``task_id`` is the background task the harness says it started, if any."""

    name: str
    given: JsonDict
    at: float
    text: str
    task_id: str | None


@dataclass(frozen=True)
class Transcript:
    """What the stopping agent's transcript says: its waiter launches, and the tasks whose final notice it read."""

    launches: list[Launch]
    delivered: frozenset[str]


def _delivered_ids(line: str) -> set[str]:
    """Task ids whose terminal notice (a ``<task-notification>`` carrying a ``<status>``) this line holds."""
    return {found.group(1) for block in _NOTICE.findall(line) if "<status>" in block
            for found in [_NOTICE_ID.search(block)] if found}


def launched_id(name: str, result: object, text: str) -> str | None:
    """The background task this call started, from the harness's own words, never from what the command printed.

    ``result`` is the entry's ``toolUseResult``: where it is an object it decides alone, so a command that lists
    another agent's task, or prints an old launch sentence, owns nothing."""
    if isinstance(result, dict):
        found = result.get(_RESULT_KEY[name])
        return found if isinstance(found, str) and found else None
    if name == "Monitor":
        monitoring = _MONITORING.match(text)
        return monitoring.group(1) if monitoring else None
    # The moved sentence first: the harness writes it last, after whatever the command printed, an old start sentence
    # included. A result that starts with the harness's own start sentence holds nothing else.
    moved = _MOVED.findall(text)
    if moved:
        return str(moved[-1])
    started = _STARTED.match(text)
    return started.group(1) if started else None


def _entries(path: Path, sleep: Callable[[float], None]) -> list[tuple[str, JsonDict]]:
    """Every transcript line with its parsed entry; a cut LAST line is read again, any other damage raises."""
    for left in range(REREADS, -1, -1):
        # Split on "\n" only: str.splitlines() also cuts at a raw U+2028 inside a JSON string, which lost every wait
        # of each helper that had printed one (11 of 11 "is not JSON" errors in the log, 2026-12-08..16).
        lines = path.read_bytes().rstrip(b"\n").split(b"\n")
        entries: list[tuple[str, JsonDict]] = []
        for number, raw in enumerate(lines, start=1):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except ValueError as exc:  # not JSON, or cut inside a UTF-8 character
                if number == len(lines) and left:
                    break  # still being written: read the file again shortly
                raise ValueError(f"{path}:{number} is not JSON: {exc}") from exc
            entries.append((raw.decode("utf-8"), entry if isinstance(entry, dict) else {}))
        else:
            return entries
        sleep(REREAD_S)
    raise AssertionError("unreachable: the last read returns or raises")


def read_transcript(path: Path, sleep: Callable[[float], None] = time.sleep) -> Transcript:
    """Every Bash and Monitor launch of the agent, and the notices delivered to it; a damaged line raises."""
    calls: dict[str, tuple[str, JsonDict, float]] = {}
    launches: dict[str, Launch] = {}
    decided: set[str] = set()  # calls whose result object was read: a copy of the entry without one adds nothing
    delivered: set[str] = set()
    for line, entry in _entries(path, sleep):
        if "<task-notification>" in line:
            delivered |= _delivered_ids(line)
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") in _WAITER_TOOLS:
                calls[str(part.get("id"))] = (str(part["name"]), dict(part.get("input") or {}), _epoch(entry))
            elif part.get("type") == "tool_result" and (call := str(part.get("tool_use_id"))) in calls:
                result, text = entry.get("toolUseResult"), _text(part.get("content"))
                if isinstance(result, dict):
                    decided.add(call)
                elif call in decided:
                    continue
                name, given, launched = calls[call]
                launches[call] = Launch(name, given, launched, text, launched_id(name, result, text))
    return Transcript(list(launches.values()), frozenset(delivered))


def _epoch(entry: JsonDict) -> float:
    stamp = str(entry.get("timestamp") or "")
    try:
        return float(calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return time.time()  # an unstamped entry: its monitor expiry counts from now, never from the past


def tasks_dir(session_id: str, launches: list[Launch]) -> Path | None:
    """The session's task-output folder: the env override, an output path the transcript names, or the glob."""
    override = os.environ.get(TASKS_DIR_ENV)
    if override:
        return Path(override)
    for launch in launches:
        found = _OUTPUT_PATH.search(launch.text)
        if found and session_id in found.group(1):
            return Path(found.group(1))
    roots = {Path(tempfile.gettempdir()), Path("/tmp"), Path("/private/tmp")}
    for root in sorted(roots):
        for candidate in sorted(root.glob(f"claude-*/*/{session_id}/tasks")):
            return candidate
    return None


@dataclass(frozen=True)
class Mine:
    """The stopping agent's own tasks: running ones, finished ones whose notice is still pending, and the rest."""

    running: list[Task]
    pending: list[Task]
    foreign: list[str]


def _task(listed: JsonDict, launch: Launch, folder: Path) -> Task:
    task_id, expires = str(listed.get("id")), None
    if launch.name == "Monitor":
        timeout_ms = min(float(str(launch.given.get("timeout_ms") or MONITOR_DEFAULT_MS)), MONITOR_MAX_MS)
        expires = launch.at + timeout_ms / 1000.0 + 5.0
    kind = "monitor" if launch.name == "Monitor" else "shell"
    return Task(task_id, kind, str(listed.get("description") or ""), folder / f"{task_id}.output", expires, launch.at)


def own_tasks(payload: JsonDict, transcript: Path, sleep: Callable[[float], None] = time.sleep) -> Mine:
    """Split the listed tasks: the agent's own running ones, its finished ones with an undelivered notice, others."""
    if not transcript.is_file():  # said even when no task is live, where the transcript itself is not read
        raise FileNotFoundError(f"{payload.get('agent_type')} agent {payload.get('agent_id')} has no transcript at "
                                f"{str(transcript)!r}")
    raw = payload.get("background_tasks")
    listed = [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []
    live = [t for t in listed if t.get("status") in ("running", *_FINISHED)]
    if not live:
        return Mine([], [], [])
    seen = read_transcript(transcript, sleep)
    folder = tasks_dir(str(payload.get("session_id") or ""), seen.launches)
    running: list[Task] = []
    pending: list[Task] = []
    foreign: list[str] = []
    for task in live:
        task_id = str(task.get("id") or "")
        launch = next((made for made in seen.launches if task_id and made.task_id == task_id), None)
        if launch is None or folder is None:
            foreign += [task_id] if task.get("status") == "running" else []
        elif task.get("status") == "running":
            running.append(_task(task, launch, folder))
        elif task_id not in seen.delivered:
            pending.append(_task(task, launch, folder))
    return Mine(running, pending, foreign)
