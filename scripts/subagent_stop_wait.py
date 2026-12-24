#!/usr/bin/env python3
"""SubagentStop hook: a subagent waits on its OWN background work inside its stop, so its parent is never woken.

hstack#5779 (a consumer's retro finding F20261122-90d587; operator 2026-12-03: "Fix it properly"). A Claude Code
subagent that ends its turn while its own background work runs (a ``run_in_background`` Bash waiter, an
auto-backgrounded command, a ``Monitor``) makes the harness send its parent an interim ``<task-notification>`` ("... is
waiting on its own background work"), and each one wakes the parent's main thread. Measured in the consumer on
2026-12-03 00:00-16:05 Paris: 79 interim against 21 final agent notifications (3.76 per finished agent, target 0.25),
one waiter per phase (test run, push, review gate, merge) each followed by an end of turn, which no brief can stop.

This hook receives ``background_tasks`` (Claude Code 2.1.335) and, when the stopping subagent owns a running task (the
harness says one of the agent's own Bash or Monitor calls started it; an id its commands merely printed, a sibling's in
a listing say, is not its own), waits inside the stop for that work's first event (a shell task's process exits, a
monitor emits a line or reaches its expiry), then answers ``decision: block`` with the output tail: the turn never
ends, so no interim notice is sent.

Bounds, so it never traps an agent: no own running task allows the stop at once (a final stop is never held). One stop
waits at most ``HSTACK_SUBAGENT_STOP_WAIT_SECONDS`` (default 540), below the 600 s after which the harness kills a
helper that makes no progress; work still running then blocks with one short line, and the helper ends its turn again
to keep waiting, at most ``MAX_WAKES`` times per task, after which the stop is allowed. A task with no visible writer
is reported at most once per agent. ``HSTACK_SUBAGENT_STOP_WAIT=off`` allows every stop. Every decision, any error
(which allows the stop) and any gap in the writer probe is appended to
``$HSTACK_AGENT_AUDIT_DIR/subagent-stop-wait.jsonl``. The harness's own internal agents (prompt suggestions, ``/btw``)
stop through this hook too, with an empty ``agent_type`` and no transcript: logged ``harness_internal``. Stdlib only;
registered for ``SubagentStop`` only, so a main session's own ``Stop`` is never touched.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# The isolated interpreter (python3 -I) excludes the script directory; the task reader ships beside this hook.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from subagent_stop_tasks import JsonDict, Task, own_tasks  # noqa: E402

WAIT_ENV, OFF_ENV = "HSTACK_SUBAGENT_STOP_WAIT_SECONDS", "HSTACK_SUBAGENT_STOP_WAIT"
AUDIT_DIR_ENV, LOG_NAME, STATE_DIR = "HSTACK_AGENT_AUDIT_DIR", "subagent-stop-wait.jsonl", "subagent-stop-wait-state"
# PROVENANCE: this hook's log, 2026-12-03..22: of 1,185 waits that ended on an event the longest is 600 s, though
# the bound was 1800 s. The harness ends a subagent after 600 s without progress ("Agent stalled: no progress for
# 600s", CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS). 540 s leaves room for one slow lsof (30 s) and the hook's start.
DEFAULT_WAIT_S = 540.0
MAX_WAIT_S = 1800.0  # the override's ceiling: the registered hook timeout (1900 s) keeps its margin over it
MAX_WAKES = 12  # wake-ups for one task that is still running: 12 x 540 s = 108 min, then the stop is allowed
# The harness ends the turn over the 9th block in a row with no tool call between (CLAUDE_CODE_STOP_HOOK_BLOCK_CAP,
# default 8), so every 7th wake-up asks for one tool call, which resets its count.
TOOL_CALL_EVERY = 7
POLL_S = 3.0
TAIL_LINES, TAIL_CHARS = 12, 1500
VANISHED = (FileNotFoundError, ProcessLookupError)  # a process or descriptor that ended while /proc was read
TAIL_BYTES = 8192  # read from the output's end: over 4 bytes per kept character, so a cut first one never shows

@dataclass
class Watch:
    """What one poll loop has seen of a task: its starting size and whether a writer was ever seen."""

    task: Task
    size0: int
    writer_seen: bool = False

    def still_running(self, now: float) -> bool:
        """Whether this watch has evidence the task runs: a writer it saw, or a monitor before its expiry."""
        if self.task.kind == "monitor":
            return self.task.expires_at is None or now < self.task.expires_at
        return self.writer_seen


@lru_cache(maxsize=128)
def probe_warning(path: str, diagnostic: str) -> None:
    """Say, on stderr and in the log, that ``path``'s writers may not all have been seen: once per hook run for each
    diagnostic, since the probe repeats every ``POLL_S``. The decision is unchanged."""
    detail = f"the writer probe of {path} may be incomplete: {diagnostic}"
    print(f"hstack/subagent-stop-wait: {detail}", file=sys.stderr)
    log({"warning": detail})


def has_writer(path: Path) -> bool:
    """True when a process holds ``path`` open for writing, as the shell task's own command does its output file. A
    descriptor known to be read-only (a ``tail -f`` on the output) does not count; one of unknown mode does."""
    lsof = shutil.which("lsof")
    if lsof is not None:
        done = subprocess.run([lsof, "-Fa", "--", str(path)], capture_output=True, text=True, timeout=30, check=False)
        said = done.stderr.strip()[:300]
        if done.returncode not in (0, 1):
            raise RuntimeError(f"lsof -Fa {path} exited {done.returncode}: {said}")
        if said:
            probe_warning(str(path), said)
        # One ``a`` line per descriptor: ``ar`` read, ``aw`` write, ``au`` both, ``a`` and a blank when unknown.
        modes = {line[1:].strip() for line in done.stdout.splitlines() if line.startswith("a")}
        if unknown := modes - {"r", "w", "u"}:
            probe_warning(str(path), f"lsof gives an unknown access mode {sorted(unknown)}, taken for a writer")
        return bool(modes - {"r"})
    proc = Path("/proc")
    if not proc.is_dir():
        raise RuntimeError(f"cannot see the writers of {path}: no lsof on PATH and no /proc")
    return proc_writer(proc, str(path.resolve()))


def proc_writer(proc: Path, target: str) -> bool:
    """``has_writer`` read from ``/proc``, where no lsof is installed. A ``/proc`` that cannot be listed raises."""
    for process in [entry for entry in proc.iterdir() if entry.name.isdecimal()]:
        try:
            descriptors = list((process / "fd").iterdir())
        except OSError as error:
            _scan_gap(process, target, error)
            continue
        if any(_fd_writes(fd, target) for fd in descriptors):
            return True
    return False


def _scan_gap(process: Path, target: str, error: OSError) -> None:
    """Report a process whose descriptors could not all be read, unless that is normal; the scan goes on."""
    try:
        # Linux refuses the descriptors of every process of another user, at every scan: normal, so not a warning.
        if isinstance(error, VANISHED) or isinstance(error, PermissionError) and process.stat().st_uid != os.geteuid():
            return
    except OSError as unread:  # its owner is unknown: the refusal is reported, unless the process has ended
        if isinstance(unread, VANISHED):
            return
    probe_warning(target, f"the descriptors of {process} cannot all be read: {error.strerror or error}")


def _fd_writes(fd: Path, target: str) -> bool:
    """Whether ``/proc/<pid>/fd/<n>`` is ``target`` and not read-only: ``fdinfo``'s octal ``flags`` (proc(5))."""
    try:
        if os.readlink(fd) != target:
            return False
    except OSError as error:
        _scan_gap(fd.parent.parent, target, error)
        return False
    try:
        info = (fd.parent.parent / "fdinfo" / fd.name).read_text(encoding="utf-8")
    except VANISHED:
        return False  # closed between the two reads
    except OSError as error:  # open on the target but its mode cannot be read: unknown counts as a writer
        probe_warning(target, f"the access mode of {fd} cannot be read, taken for a writer: {error}")
        return True
    flags = re.search(r"^flags:\s*([0-7]+)", info, re.MULTILINE)
    if flags is None:
        probe_warning(target, f"the fdinfo of {fd} gives no flags, taken for a writer")
        return True
    return int(flags[1], 8) & (os.O_WRONLY | os.O_RDWR) != 0


@dataclass(frozen=True)
class Probe:
    """The clock and file probes, injectable so tests never sleep or spawn."""

    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    has_writer: Callable[[Path], bool] = has_writer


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


def wait_for_event(owned: list[Task], deadline_s: float, probe: Probe,
                   reported: set[str]) -> tuple[list[tuple[Task, str]], list[Task]]:
    """Poll until an owned task has an event, or the deadline passes: then no event, and the tasks seen running."""
    watches = [Watch(task, _size(task.output)) for task in owned]
    watches.sort(key=lambda watch: watch.task.kind == "monitor")  # read last: a slow writer probe may cross the bound
    ends = probe.now() + deadline_s
    while True:
        # No writer probe starts past the bound: on a loaded host each lsof takes seconds, and a full pass would
        # overrun it. A monitor costs one stat, so its last seconds are still read at the bound.
        events = [(w.task, e) for w in watches
                  if (w.task.kind == "monitor" or probe.now() < ends)
                  and (e := _event(w, probe, reported)) is not None]
        now = probe.now()
        if events or now >= ends:
            return events, [w.task for w in watches if w.still_running(now)]
        probe.sleep(min(POLL_S, ends - now))


def _tail(path: Path) -> str:
    """The last lines of a task's output, from its last ``TAIL_BYTES`` only: an output can be gigabytes long."""
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - TAIL_BYTES))
            lines = handle.read(TAIL_BYTES).decode("utf-8", errors="replace").splitlines()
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


def wake_reason(tasks: list[Task], waited_s: float, ask_tool_call: bool, now: float) -> str:
    """One short line per task still running at the bound: the helper only has to end its turn again."""
    lines = []
    for task in tasks:
        last = _tail(task.output).splitlines()[-1][:200]
        age = f"started {max(0.0, now - task.launched_at) / 60:.0f} min ago"
        lines.append(f"hstack subagent-stop-wait: task {task.task_id} ({task.description!r}) still runs, {age}, "
                     f"waited {waited_s:.0f} s in this stop; last output line: {last}")
    lines.append("Make one tool call first (Read the output file), then end your turn again to keep waiting."
                 if ask_tool_call else "End your turn again to keep waiting; no tool call is needed.")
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


def _state_text(path: Path, absent: str) -> str:
    """A state file's text, ``absent`` when there is none yet; one that cannot be read raises, never reads as empty."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return absent


def load_reported(agent_id: str) -> set[str]:
    return set(json.loads(_state_text(_state_path(agent_id), "[]")))


def save_reported(agent_id: str, reported: set[str]) -> None:
    path = _state_path(agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(reported)), encoding="utf-8")


def _wakes_path(agent_id: str) -> Path:
    return _state_path(agent_id).with_suffix(".wakes.json")


def load_wakes(agent_id: str) -> dict[str, int]:
    """How often each of the agent's tasks was still running at the bound of a stop."""
    return {str(k): int(v) for k, v in json.loads(_state_text(_wakes_path(agent_id), "{}")).items()}


def save_wakes(agent_id: str, wakes: dict[str, int]) -> None:
    path = _wakes_path(agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(wakes, sort_keys=True), encoding="utf-8")


def deadline_seconds() -> float:
    raw = os.environ.get(WAIT_ENV)
    if raw is None or raw == "":
        return DEFAULT_WAIT_S
    value = float(raw)
    # The registered hook timeout (1900 s) keeps its margin over the ceiling for polling and the audit record; a
    # longer wait would let the harness kill the hook before it decides (hstack#6456).
    if not 0 < value <= MAX_WAIT_S:
        raise ValueError(f"{WAIT_ENV}={raw!r} must be greater than zero and at most {MAX_WAIT_S:g} seconds")
    return value


def _blocked(record: JsonDict, events: list[tuple[Task, str]], why: str, agent_id: str, reported: set[str]) -> JsonDict:
    """Record the block and remember what it reported, so a task with no visible change is reported once per agent."""
    # A printed line is seen by the file's growth, never by this set: remembering it would hide the monitor's expiry.
    keys = {f"pending:{task.task_id}" if event == "notice pending" else task.task_id
            for task, event in events if event != "emitted"}
    save_reported(agent_id, reported | keys)
    return {**record, "decision": "block", "why": why, "events": [f"{task.task_id}:{event}" for task, event in events]}


def _at_bound(record: JsonDict, running: list[Task], agent_id: str, waited: float,
              probe: Probe) -> tuple[str | None, JsonDict]:
    """The bound passed with no event: wake the helper for what still runs, at most MAX_WAKES times per task."""
    if not running:
        return None, {**record, "why": "deadline"}  # listed as running, but nothing seen running: nothing to await
    wakes = load_wakes(agent_id)
    due = [task for task in running if wakes.get(task.task_id, 0) < MAX_WAKES]
    if not due:
        return None, {**record, "why": "wake_cap", "wakes": {t.task_id: wakes[t.task_id] for t in running}}
    total = wakes.get("", 0) + 1  # every wake-up of this agent, whichever task it was for
    wakes.update({"": total, **{task.task_id: wakes.get(task.task_id, 0) + 1 for task in due}})
    save_wakes(agent_id, wakes)
    reason = wake_reason(due, waited, total % TOOL_CALL_EVERY == 0, probe.now())
    return reason, {**record, "decision": "block", "why": "still_running",
                    "wakes": {task.task_id: wakes[task.task_id] for task in due}}


def _is_harness_internal(payload: JsonDict, transcript: Path) -> bool:
    """The harness's own agents fire SubagentStop with an empty ``agent_type`` (documented) and keep no transcript."""
    return payload.get("agent_type") == "" and not transcript.is_file()


def decide(payload: JsonDict, probe: Probe) -> tuple[str | None, JsonDict]:
    """The block reason (None allows the stop) and the audit record of the decision."""
    record: JsonDict = {"session_id": payload.get("session_id"), "agent_id": payload.get("agent_id"),
                        "agent_type": payload.get("agent_type"), "decision": "allow"}
    if payload.get("hook_event_name") != "SubagentStop":
        return None, {**record, "why": "not_subagent_stop", "event": payload.get("hook_event_name")}
    if os.environ.get(OFF_ENV, "").lower() == "off":
        return None, {**record, "why": "disabled"}
    transcript = Path(str(payload.get("agent_transcript_path") or ""))
    if _is_harness_internal(payload, transcript):
        return None, {**record, "why": "harness_internal"}
    mine = own_tasks(payload, transcript, probe.sleep)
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
    events, running = wait_for_event(mine.running, deadline, probe, reported)
    waited = probe.now() - started
    record["waited_s"] = round(waited, 1)
    if not events:
        return _at_bound(record, running, agent_id, waited, probe)
    return block_reason(events, waited, deadline), _blocked(record, events, "event", agent_id, reported)


def main(stdin: str, probe: Probe | None = None) -> int:
    """Exit 0 always: a block is a JSON decision on stdout; an error allows the stop, logged and on stderr."""
    who: JsonDict = {}
    try:
        payload = json.loads(stdin)
        if not isinstance(payload, dict):
            raise ValueError(f"hook input is a {type(payload).__name__}, expected an object")
        who = {key: payload.get(key) for key in ("session_id", "agent_id", "agent_type")}
        reason, record = decide(payload, probe or Probe())
    except Exception as exc:  # noqa: BLE001 - any failure allows the stop: a hook must never trap an agent
        detail = f"{type(exc).__name__}: {exc}"
        print(f"hstack/subagent-stop-wait: error, the stop is allowed: {detail}", file=sys.stderr)
        log({**who, "decision": "allow", "why": "error", "error": detail,
             "trace": traceback.format_exc(limit=3)[-1500:]})
        return 0
    log(record)
    if reason is not None:
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
