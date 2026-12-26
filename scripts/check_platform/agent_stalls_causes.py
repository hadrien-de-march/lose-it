"""Why a stalled subagent stalled, read from its own transcript up to the stall (``agent_stalls`` rows).

The stream watchdog kills a subagent after 600 s without progress. Its transcript
(``<session>/subagents/agent-<task id>.jsonl``) says what it was doing at that instant: only the records written at or
before the parent's stall notification count, never what the kill itself writes after it. A cause is read, never
guessed: a transcript that is missing or does not parse raises :class:`MeasureError`.

* ``background``: it ended its turn while a command it had started in the background had not reported its end;
* ``foreground``: its last tool call never got a result, so a foreground call outran the watchdog;
* ``wait loop``: that call, or that background command, is a Monitor or a shell loop that sleeps;
* ``other``: anything else, named.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Final

from check_platform.context import parse_instant
from check_platform.rows import MeasureError

BACKGROUND: Final = "background"
FOREGROUND: Final = "foreground"
WAIT_LOOP: Final = "wait loop"
OTHER: Final = "other"
CLASS_TEXT: Final = {
    BACKGROUND: "ended its turn while its own background command ran",
    FOREGROUND: "a foreground call outran the watchdog",
    WAIT_LOOP: "waited on a Monitor or a shell loop",
    OTHER: "other",
}
#: A loop keyword, then a sleep inside it (``sleep``, or perl's ``select(undef,...)``).
LOOP: Final = re.compile(r"\b(?:until|while|for)\b[\s\S]*?(?:\bsleep\b|select\(undef)")
#: What a tool result says of a command that runs on after the call returned.
STARTED: Final = re.compile(r"(?:background[^\n]*?\bID: |Monitor started \(task )([A-Za-z0-9]+)")
NOTIFICATION: Final = re.compile(r"<task-notification>([\s\S]*?)</task-notification>")
TASK_ID: Final = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
ENDED: Final = re.compile(r"<status>(?:completed|failed|killed|stopped)</status>")
HEAD_CHARS: Final = 60


@dataclass(frozen=True)
class Call:
    tool: str
    head: str
    loop: bool


@dataclass(frozen=True)
class Cause:
    kind: str
    detail: str

    def text(self) -> str:
        return f"{CLASS_TEXT[self.kind]} ({self.detail})"


@dataclass
class Tail:
    """The agent at the stall: its calls without a result, its background commands without an end, its last record."""

    pending: dict[str, Call] = field(default_factory=dict)
    running: dict[str, Call] = field(default_factory=dict)
    last: str = "absent (nothing was written before the stall)"


def records(path: Path, marker: bytes = b"") -> Iterator[tuple[int, dict[str, object]]]:
    """Every complete record holding ``marker``. A line still being written is not read; a broken one raises, naming the
    file and the line. The marker spares parsing the other lines of a transcript of several hundred MB."""
    try:
        with path.open("rb") as handle:
            for number, line in enumerate(handle, 1):
                if not line.endswith(b"\n"):
                    return
                if marker not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError as exc:
                    raise MeasureError(f"read {path}", f"line {number} does not parse: {exc}") from exc
                if isinstance(record, dict):
                    yield number, record
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _call(block: Mapping[str, object]) -> Call:
    raw = block.get("input")
    args = raw if isinstance(raw, dict) else {}
    command, tool = str(args.get("command") or ""), str(block.get("name"))
    head = " ".join(str(args.get("description") or command).split())[:HEAD_CHARS]
    return Call(tool, head, tool == "Monitor" or bool(LOOP.search(command)))


def _blocks(record: Mapping[str, object]) -> list[Mapping[str, object]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _still_running(record: Mapping[str, object], block: Mapping[str, object]) -> str | None:
    """The background command a tool result left running, None when it left none."""
    meta = record.get("toolUseResult")
    task = meta.get("backgroundTaskId") if isinstance(meta, dict) else None
    if isinstance(task, str) and task:
        return task
    content = block.get("content")
    started = STARTED.search(content if isinstance(content, str) else json.dumps(content))
    return started.group(1) if started is not None else None


def _reported_ends(record: Mapping[str, object]) -> Iterator[str]:
    if record.get("type") not in ("user", "attachment", "queue-operation"):
        return
    for note in NOTIFICATION.findall(json.dumps(record)):
        task = TASK_ID.search(note)
        if task is not None and ENDED.search(note):
            yield task.group(1)


def step(tail: Tail, record: Mapping[str, object]) -> None:
    """Move the agent's state by one record."""
    kind = record.get("type")
    for block in _blocks(record):
        if kind == "assistant" and block.get("type") == "tool_use":
            tail.pending[str(block.get("id"))] = _call(block)
        elif kind == "assistant" and block.get("type") == "text":
            tail.last = "a final text"
        elif kind == "user" and block.get("type") == "tool_result":
            call = tail.pending.pop(str(block.get("tool_use_id")), None)
            task = _still_running(record, block)
            if task is not None:
                tail.running[task] = call or Call("?", "", False)
            tail.last = f"a result of {call.tool if call else 'a tool'} the model never answered"
    for task in _reported_ends(record):
        tail.running.pop(task, None)


def classify(tail: Tail) -> Cause:
    if tail.pending:
        call = list(tail.pending.values())[-1]
        return Cause(WAIT_LOOP if call.loop else FOREGROUND, f"{call.tool}: {call.head}")
    if tail.running:
        task, call = list(tail.running.items())[-1]
        return Cause(WAIT_LOOP if call.loop else BACKGROUND, f"{task} still running, {call.tool}: {call.head}")
    return Cause(OTHER, f"its last record is {tail.last}, nothing running")


def cause_at(path: Path, until: datetime) -> Cause:
    """The cause of the stall at ``until``, from the records written at or before it."""
    if not path.is_file():
        raise MeasureError(f"read {path}", "the subagent's transcript is missing")
    tail = Tail()
    for number, record in records(path):
        stamp = record.get("timestamp")
        if not isinstance(stamp, str):
            continue
        try:
            late = parse_instant(stamp) > until
        except ValueError as exc:
            raise MeasureError(f"read {path}", f"line {number}: timestamp {stamp!r}: {exc}") from exc
        if late:
            break
        step(tail, record)
    return classify(tail)
