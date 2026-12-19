#!/usr/bin/env python3
"""SubagentStop hook: a subagent waits on its OWN background work inside its stop, so its parent is never woken.

hstack#5779 (a consumer's retro finding F20261122-90d587; operator 2026-12-03: "Fix it properly").
A Claude Code subagent that ends its turn while its own background work runs (a ``run_in_background`` Bash
waiter, an auto-backgrounded command, a ``Monitor``) makes the harness send its parent an interim
``<task-notification>`` ("... is waiting on its own background work"), and each one wakes the parent's main
thread. Measured in the consumer on 2026-12-03 00:00-16:05 Paris: 79 interim against 21 final agent
notifications (3.76 per finished agent, target 0.25), one waiter per phase (test run, push, review gate,
merge) each followed by an end of turn. Brief text cannot stop it: a phase IS a wait.

This hook receives ``background_tasks`` (Claude Code 2.1.335) and, when the stopping subagent owns a running
task (its id appears in a result of the agent's own Bash or Monitor call), waits inside the stop for that
work's first event (a shell task's process exits, a monitor emits a line or reaches its expiry), then
answers ``decision: block`` with the output tail: the turn never ends, so no interim notice is sent.

Bounds, so it never traps an agent: no own running task allows the stop at once (a final stop is never held);
the wait is bounded by ``HSTACK_SUBAGENT_STOP_WAIT_SECONDS`` (default 1800: 94.6 % of 534 measured waits
ended within 30 min), after which the stop is allowed, the old behaviour; a task with no visible writer is
reported at most once per agent. ``HSTACK_SUBAGENT_STOP_WAIT=off`` allows every stop. Every decision, and any
error (which allows the stop), is appended to ``$HSTACK_AGENT_AUDIT_DIR/subagent-stop-wait.jsonl``.
Stdlib only; registered for ``SubagentStop`` only, so a main session's own ``Stop`` is never touched.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

WAIT_ENV, OFF_ENV = "HSTACK_SUBAGENT_STOP_WAIT_SECONDS", "HSTACK_SUBAGENT_STOP_WAIT"
TASKS_DIR_ENV = "HSTACK_CLAUDE_TASKS_DIR"
AUDIT_DIR_ENV, LOG_NAME, STATE_DIR = "HSTACK_AGENT_AUDIT_DIR", "subagent-stop-wait.jsonl", "subagent-stop-wait-state"
# PROVENANCE: a consumer's transcripts 2026-12-01..03, 534 stop-to-wake waits: p90 20.8 min, 94.6 % within 30 min.
DEFAULT_WAIT_S = 1800.0
POLL_S = 3.0
TAIL_LINES, TAIL_CHARS = 12, 1500
MONITOR_DEFAULT_MS, MONITOR_MAX_MS = 300_000, 3_600_000
_WAITER_TOOLS = frozenset({"Bash", "Monitor"})
_OUTPUT_PATH = re.compile(r"(/\S+/tasks/)[A-Za-z0-9]+\.output")
_NOTICE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
_NOTICE_ID = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
_FINISHED = ("completed", "failed")  # a finished task whose notice may still wait for the agent's next tool call

JsonDict = dict[str, object]


@dataclass(frozen=True)
class Task:
    """A running background task the stopping subagent launched itself."""

    task_id: str
    kind: str  # "shell" (Bash, waits for its process to exit) or "monitor" (waits for a line or its expiry)
    description: str
    output: Path
    expires_at: float | None


@dataclass
class Watch:
    """What one poll loop has seen of a task: its starting size and whether a writer was ever seen."""

    task: Task
    size0: int
    writer_seen: bool = False


def has_writer(path: Path) -> bool:
    """True when a process holds ``path`` open: the shell task's own command writes its output file."""
    lsof = shutil.which("lsof")
    if lsof is not None:
        done = subprocess.run([lsof, "-t", "--", str(path)], capture_output=True, text=True, timeout=30, check=False)
        if done.returncode not in (0, 1):
            raise RuntimeError(f"lsof -t {path} exited {done.returncode}: {done.stderr.strip()[:300]}")
        return bool(done.stdout.split())
    proc = Path("/proc")
    if not proc.is_dir():
        raise RuntimeError(f"cannot see the writers of {path}: no lsof on PATH and no /proc")
    target = str(path.resolve())
    for fd_dir in proc.glob("[0-9]*/fd"):
        try:
            if any(os.readlink(fd) == target for fd in fd_dir.iterdir()):
                return True
        except OSError:
            continue  # a process that exited or is not ours mid-scan holds nothing we can see
    return False


@dataclass(frozen=True)
class Probe:
    """The clock and file probes, injectable so tests never sleep or spawn."""

    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    has_writer: Callable[[Path], bool] = has_writer


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


@dataclass(frozen=True)
class Transcript:
    """What the stopping agent's transcript says: its waiter launches, and the tasks whose final notice it read."""

    launches: list[tuple[str, JsonDict, float, str]]  # (tool name, input, launch epoch, result text)
    delivered: frozenset[str]


def _delivered_ids(line: str) -> set[str]:
    """Task ids whose terminal notice (a ``<task-notification>`` carrying a ``<status>``) this line holds."""
    return {found.group(1) for block in _NOTICE.findall(line) if "<status>" in block
            for found in [_NOTICE_ID.search(block)] if found}


def read_transcript(path: Path) -> Transcript:
    """Every Bash and Monitor launch of the agent, and the notices delivered to it; a damaged line raises."""
    calls: dict[str, tuple[str, JsonDict, float]] = {}
    launches: list[tuple[str, JsonDict, float, str]] = []
    delivered: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number} is not JSON: {exc}") from exc
        if "<task-notification>" in line:
            delivered |= _delivered_ids(line)
        message = entry.get("message") if isinstance(entry, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") in _WAITER_TOOLS:
                calls[str(part.get("id"))] = (str(part["name"]), dict(part.get("input") or {}), _epoch(entry))
            elif part.get("type") == "tool_result" and str(part.get("tool_use_id")) in calls:
                name, given, launched = calls[str(part.get("tool_use_id"))]
                launches.append((name, given, launched, _text(part.get("content"))))
    return Transcript(launches, frozenset(delivered))


def _epoch(entry: JsonDict) -> float:
    stamp = str(entry.get("timestamp") or "")
    try:
        return float(calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return time.time()  # an unstamped entry: its monitor expiry counts from now, never from the past


def tasks_dir(session_id: str, launches: list[tuple[str, JsonDict, float, str]]) -> Path | None:
    """The session's task-output folder: the env override, an output path the transcript names, or the glob."""
    override = os.environ.get(TASKS_DIR_ENV)
    if override:
        return Path(override)
    for _name, _given, _launched, text in launches:
        found = _OUTPUT_PATH.search(text)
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


def _task(listed: JsonDict, launch: tuple[str, JsonDict, float], folder: Path) -> Task:
    name, given, launched = launch
    task_id, expires = str(listed.get("id")), None
    if name == "Monitor":
        timeout_ms = min(float(str(given.get("timeout_ms") or MONITOR_DEFAULT_MS)), MONITOR_MAX_MS)
        expires = launched + timeout_ms / 1000.0 + 5.0
    kind = "monitor" if name == "Monitor" else "shell"
    return Task(task_id, kind, str(listed.get("description") or ""), folder / f"{task_id}.output", expires)


def own_tasks(payload: JsonDict, transcript: Path) -> Mine:
    """Split the listed tasks: the agent's own running ones, its finished ones with an undelivered notice, others."""
    raw = payload.get("background_tasks")
    listed = [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []
    live = [t for t in listed if t.get("status") in ("running", *_FINISHED)]
    if not live:
        return Mine([], [], [])
    seen = read_transcript(transcript)
    folder = tasks_dir(str(payload.get("session_id") or ""), seen.launches)
    running: list[Task] = []
    pending: list[Task] = []
    foreign: list[str] = []
    for task in live:
        task_id = str(task.get("id") or "")
        launch = next(((n, g, at) for n, g, at, text in seen.launches if task_id and task_id in text), None)
        if launch is None or folder is None:
            foreign += [task_id] if task.get("status") == "running" else []
        elif task.get("status") == "running":
            running.append(_task(task, launch, folder))
        elif task_id not in seen.delivered:
            pending.append(_task(task, launch, folder))
    return Mine(running, pending, foreign)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return -1  # a monitor's file appears with its first line


def _event(watch: Watch, probe: Probe, reported: set[str]) -> str | None:
    """The task's event since the watch began, if any: exited, emitted or expired."""
    task = watch.task
    if task.kind == "monitor":
        if _size(task.output) > watch.size0:
            return "emitted"
        if task.expires_at is not None and probe.now() >= task.expires_at and task.task_id not in reported:
            return "expired"
        return None
    if probe.has_writer(task.output):
        watch.writer_seen = True
        return None
    if watch.writer_seen or task.task_id not in reported:
        return "exited"  # seen running then gone, or never seen at all: reported once per agent
    return None


def wait_for_event(owned: list[Task], deadline_s: float, probe: Probe, reported: set[str]) -> list[tuple[Task, str]]:
    """Poll until at least one owned task has an event, or the deadline passes (then an empty list)."""
    watches = [Watch(task, _size(task.output)) for task in owned]
    ends = probe.now() + deadline_s
    while True:
        events = [(w.task, e) for w in watches if (e := _event(w, probe, reported)) is not None]
        if events or probe.now() >= ends:
            return events
        probe.sleep(POLL_S)


def _tail(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return "(no output file yet)"
    return "\n".join(lines[-TAIL_LINES:])[-TAIL_CHARS:] or "(empty)"


_TOOL_CALL = ("FIRST make one tool call: Read the output file above. The harness delivers a finished task's own "
              "notice only at a tool call, and a stop while that notice is pending still wakes your parent.")


def block_reason(events: list[tuple[Task, str]], waited_s: float, deadline_s: float) -> str:
    """The text the subagent continues with, in place of the parent wake it would have caused."""
    if all(event == "notice pending" for _task, event in events):
        head = ("hstack subagent-stop-wait (hstack#5779): your own background task finished, but its notice has not "
                "reached you yet, so ending your turn now would still wake your parent with an interim notice:")
    else:
        head = (f"hstack subagent-stop-wait (hstack#5779): you ended your turn while your own background work ran, "
                f"which would wake your parent with an interim notice. This hook waited {waited_s:.0f} s inside "
                f"your stop instead:")
    lines = [head]
    for task, event in events:
        lines.append(f"- task {task.task_id} ({task.kind}, {task.description!r}) {event}; "
                     f"output {task.output}, last lines:")
        lines.append(_tail(task.output))
    lines.append(_TOOL_CALL)
    lines.append(f"Then continue. To wait again, end your turn: the hook waits up to {deadline_s / 60:.0f} min on "
                 f"what still runs. If your work is done, stop leftover waiters with TaskStop, then give your final "
                 f"report.")
    return "\n".join(lines)


def audit_dir() -> Path:
    return Path(os.environ.get(AUDIT_DIR_ENV) or str(Path.home() / ".hstack" / "agent-audit"))


def log(record: JsonDict) -> None:
    folder = audit_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / LOG_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}) + "\n")


def _state_path(agent_id: str) -> Path:
    return audit_dir() / STATE_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', agent_id) or 'unknown'}.json"


def load_reported(agent_id: str) -> set[str]:
    path = _state_path(agent_id)
    return set(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else set()


def save_reported(agent_id: str, reported: set[str]) -> None:
    path = _state_path(agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(reported)), encoding="utf-8")


def deadline_seconds() -> float:
    raw = os.environ.get(WAIT_ENV)
    if raw is None or raw == "":
        return DEFAULT_WAIT_S
    value = float(raw)
    # At most the default: the registered hook timeout (1900 s) keeps its margin over it for polling and the audit
    # record; a longer wait would let the harness kill the hook before it decides (hstack#6456).
    if not 0 < value <= DEFAULT_WAIT_S:
        raise ValueError(f"{WAIT_ENV}={raw!r} must be greater than zero and at most {DEFAULT_WAIT_S:g} seconds")
    return value


def _blocked(record: JsonDict, events: list[tuple[Task, str]], why: str, agent_id: str, reported: set[str]) -> JsonDict:
    """Record the block and remember what it reported, so a task with no visible change is reported once per agent."""
    keys = {f"pending:{task.task_id}" if event == "notice pending" else task.task_id for task, event in events}
    save_reported(agent_id, reported | keys)
    return {**record, "decision": "block", "why": why, "events": [f"{task.task_id}:{event}" for task, event in events]}


def decide(payload: JsonDict, probe: Probe) -> tuple[str | None, JsonDict]:
    """The block reason (None allows the stop) and the audit record of the decision."""
    record: JsonDict = {"session_id": payload.get("session_id"), "agent_id": payload.get("agent_id"),
                        "agent_type": payload.get("agent_type"), "decision": "allow"}
    if payload.get("hook_event_name") != "SubagentStop":
        return None, {**record, "why": "not_subagent_stop", "event": payload.get("hook_event_name")}
    if os.environ.get(OFF_ENV, "").lower() == "off":
        return None, {**record, "why": "disabled"}
    mine = own_tasks(payload, Path(str(payload.get("agent_transcript_path") or "")))
    record.update(own=[t.task_id for t in mine.running], pending=[t.task_id for t in mine.pending],
                  foreign=mine.foreign)
    agent_id, deadline = str(payload.get("agent_id") or ""), deadline_seconds()
    reported = load_reported(agent_id)
    pending = [(task, "notice pending") for task in mine.pending if f"pending:{task.task_id}" not in reported]
    if pending:
        return block_reason(pending, 0.0, deadline), _blocked(record, pending, "notice_pending", agent_id, reported)
    if not mine.running:
        return None, {**record, "why": "no_own_running_task"}
    started = probe.now()
    events = wait_for_event(mine.running, deadline, probe, reported)
    waited = probe.now() - started
    record["waited_s"] = round(waited, 1)
    if not events:
        return None, {**record, "why": "deadline"}
    return block_reason(events, waited, deadline), _blocked(record, events, "event", agent_id, reported)


def main(stdin: str, probe: Probe | None = None) -> int:
    """Exit 0 always: a block is a JSON decision on stdout; an error allows the stop, logged and on stderr."""
    try:
        payload = json.loads(stdin)
        if not isinstance(payload, dict):
            raise ValueError(f"hook input is a {type(payload).__name__}, expected an object")
        reason, record = decide(payload, probe or Probe())
    except Exception as exc:  # noqa: BLE001 - any failure allows the stop: a hook must never trap an agent
        detail = f"{type(exc).__name__}: {exc}"
        print(f"hstack/subagent-stop-wait: error, the stop is allowed: {detail}", file=sys.stderr)
        log({"decision": "allow", "why": "error", "error": detail, "trace": traceback.format_exc(limit=3)[-1500:]})
        return 0
    log(record)
    if reason is not None:
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
