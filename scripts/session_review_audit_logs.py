"""What this machine's harness logs hold about one session review: its reviewers' logs, and the launches of them.

The harness keeps a subagent's log in the folder of the session that started it, and the session's own log beside that
folder. Both may be compressed later, and a project folder may have moved: the search is by the run id in the first
prompt of every reviewer's log, in every session, never by a path that ``prepare`` or a session wrote down. The
session's own log is a second witness: it holds each launch, how the harness answered it, and the reviewer's text.
"""

from __future__ import annotations

import gzip
import itertools
import json
import math
import re
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO

from session_review_brief import prompt_fields
from session_review_extract import AGENT_TYPE
from session_review_run import LOG_COPY, root
from session_review_submit import logs_root

HEAD_ROWS = 40
LAUNCH_TOOLS, WORKFLOW_TOOL = ("Agent", "Task"), "Workflow"
Launches = Mapping[str, "Launch"]
_FOLDER = re.compile(r"^[ \t]*Read (.+)/INDEX\.txt \(sha256 ", re.MULTILINE)
#: One notice of the harness; several may share a row, and one without a result must not take the next one's.
_NOTICE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>(?:(?!</?task-notification>|<tool-use-id>).)*?"
                     r"<result>(.*?)</result>", re.DOTALL)


class LogUnreadable(RuntimeError):
    """A log is there and could not be read now; it says nothing about the review."""


@dataclass(frozen=True)
class ReviewerLog:
    """One agent's log that belongs to a run by its first prompt."""

    path: Path
    session_id: str
    meta: Mapping[str, object]
    prompt: str

    @property
    def folder(self) -> str:
        """The brief's folder the prompt names, empty when it names none."""
        found = _FOLDER.search(self.prompt)
        return found[1] if found else ""

    def content(self) -> bytes:
        """The log's bytes, unpacked."""
        with opened(self.path) as log:
            return _whole(log, self.path)

    @property
    def agent(self) -> str:
        """The harness's name of this agent: copies of one log share it."""
        return self.path.name.split(".jsonl")[0]

    @property
    def by_workflow(self) -> bool:
        """Whether a workflow started it: the harness then notes no tool call beside the log."""
        return "workflows" in self.path.parts or not self.meta.get("toolUseId")


@dataclass
class Launch:
    """One tool call of a session that names the run. ``reviewer``: it starts the reviewer itself; a workflow or
    another agent that names the run may start several, of several runs. ``started``: the harness did not refuse it.
    ``answers``: what the harness gave the session back for a reviewer, its own text among it. ``given``: what the
    session asked for. ``noted``: the harness answered the call. ``answered``: the facts beside that answer, among them
    the agent's id and the model it chose."""

    reviewer: bool
    started: bool = True
    answers: list[str] = field(default_factory=list)
    given: Mapping[str, object] = field(default_factory=dict)
    noted: bool = False
    answered: Mapping[str, object] = field(default_factory=dict)

    def beside(self, other: Launch) -> Launch:
        """This launch with what another session's log says of the same call: a resumed session repeats its rows."""
        return replace(self, reviewer=self.reviewer or other.reviewer, started=self.started and other.started,
                       answers=[*self.answers, *other.answers], noted=self.noted or other.noted,
                       answered={**other.answered, **self.answered})


@dataclass(frozen=True)
class Here:
    """What this machine knows of a run. ``present``: the start's session ran here. ``sessions``: the launches in the
    log of that session and of every session that holds a reviewer's log, None where that log is gone."""

    present: bool
    logs: tuple[ReviewerLog, ...] = ()
    sessions: Mapping[str, Launches | None] = field(default_factory=dict)
    kept: bytes = b""

    @property
    def launches(self) -> dict[str, Launch]:
        """Every launch of the run, whatever session made it."""
        known: dict[str, Launch] = {}
        for found in self.sessions.values():
            for call, one in (found or {}).items():
                known[call] = known[call].beside(one) if call in known else one
        return known


def opened(path: Path) -> IO[bytes]:
    """A log to read from, packed or not."""
    try:
        return gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb")  # type: ignore[return-value]
    except OSError as error:
        raise LogUnreadable(f"{path}: {error}") from error


def _whole(log: IO[bytes], path: Path) -> bytes:
    try:
        return log.read()
    except (OSError, EOFError, zlib.error) as error:
        raise LogUnreadable(f"{path}: {error}") from error


def as_row(line: bytes) -> Mapping[str, object]:
    """A row, empty when it is none: the last one may still be half written."""
    try:
        row = json.loads(line)
    except ValueError:  # why: the harness may be writing this row now
        return {}
    return row if isinstance(row, dict) else {}


def blocks_of(row: Mapping[str, object]) -> list[Mapping[str, object]]:
    """The parts of a row's message."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, Mapping)] if isinstance(content, list) else []


def first_prompt(path: Path) -> str:
    """What the agent of this log was told before its first word, empty when its first rows hold no prompt. A workflow
    puts words of its own around a prompt, sometimes in a row before it."""
    told = []
    with opened(path) as log:
        try:
            for row in map(as_row, itertools.islice(log, HEAD_ROWS)):
                if row.get("type") == "assistant":
                    break
                if row.get("type") == "user":
                    told.append("".join(str(block.get("text") or "") for block in blocks_of(row)))
        except (OSError, EOFError, zlib.error) as error:
            raise LogUnreadable(f"{path}: {error}") from error
    return "\n".join(told)


def _meta(log: Path) -> Mapping[str, object]:
    path = log.with_name(log.name.split(".jsonl")[0] + ".meta.json")
    try:
        return as_row(path.read_bytes())
    except OSError:  # why: no facts beside the log is an answer: the run is judged missing
        return {}


def _of_run(prompt: str, meta: Mapping[str, object], run_id: str) -> bool:
    """A reviewer whose prompt was changed, or indented by a workflow, is still this run's: its log is judged."""
    fields = prompt_fields(prompt)
    if fields is not None:
        return fields.run_id == run_id
    named = re.search(rf"^[ \t]*Scope: review run {run_id} of ", prompt, re.MULTILINE) is not None
    return named and meta.get("agentType") == AGENT_TYPE


def _session_of(log: Path) -> str:
    """The id of the session whose folder holds this agent's log."""
    parts = log.parts
    return parts[len(parts) - 1 - parts[::-1].index("subagents") - 1]


def agent_logs(pattern: str) -> Iterator[Path]:
    """The logs below the harness's folder that match, packed ones too."""
    return (path for path in sorted(logs_root().glob(pattern)) if path.name.endswith((".jsonl", ".jsonl.gz")))


def _reviewer(path: Path) -> ReviewerLog:
    return ReviewerLog(path, _session_of(path), _meta(path), first_prompt(path))


def reviewers(since: float, unread: dict[str, float]) -> tuple[ReviewerLog, ...]:
    """Every reviewer's log changed after *since*, in every session of this machine. An agent whose facts file is gone
    is read too, so deleting that file hides nothing, and no ``touch`` sets this time back. A log that cannot be read
    is named in *unread* with the time it last changed; one that went away meanwhile may be of any run."""
    found = []
    for path in agent_logs("*/*/subagents/**/agent-*.jsonl*"):
        changed = math.inf
        try:
            changed = path.stat().st_ctime
            if changed >= since and _meta(path).get("agentType") in (None, AGENT_TYPE):
                found.append(_reviewer(path))
        except (LogUnreadable, OSError) as error:
            unread[str(error)] = changed
    return tuple(found)


def homes(session8: str) -> list[Path]:
    """The folders and logs of every session whose id starts so."""
    return [path for path in sorted(logs_root().glob("*/*")) if path.name[:8] == session8]


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def texts_in(value: object) -> Iterator[str]:
    """Every text in a row, wherever the harness put it."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for inner in value.values():
            yield from texts_in(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from texts_in(inner)


def _starts_reviewer(call: Mapping[str, object]) -> bool:
    """Whether a tool call starts the reviewer itself, also with a prompt that was changed."""
    given = call.get("input")
    if call.get("name") not in LAUNCH_TOOLS or not isinstance(given, Mapping):
        return False
    return given.get("subagent_type") == AGENT_TYPE or prompt_fields(str(given.get("prompt"))) is not None


def _answer(launch: Launch, block: Mapping[str, object], facts: object) -> None:
    """Add how the harness answered a launch. A row that repeats the answer has no facts and takes none away."""
    launch.started, launch.noted = launch.started and not block.get("is_error"), True
    launch.answered = {**launch.answered, **facts} if isinstance(facts, Mapping) else launch.answered
    launch.answers += ["".join(texts_in(block.get("content")))] if launch.reviewer else []


def _note(row: Mapping[str, object], needle: str, known: dict[str, Launch]) -> None:
    """Add what one row of a session's log says about the launches of the run."""
    blocks = blocks_of(row)
    for block in blocks:
        if block.get("type") == "tool_use" and block.get("name") in (*LAUNCH_TOOLS, WORKFLOW_TOOL):
            given = block.get("input")
            if any(needle in text for text in texts_in(given)):
                known.setdefault(str(block.get("id")), Launch(_starts_reviewer(block), given=_mapping(given)))
        launch = known.get(str(block.get("tool_use_id")))
        if block.get("type") == "tool_result" and launch:
            _answer(launch, block, row.get("toolUseResult") if len(blocks) == 1 else None)
    for text in texts_in(row):
        for call, answer in _NOTICE.findall(text) if "<result>" in text else ():
            if call in known and known[call].reviewer:
                known[call].answers.append(answer)


def _launches(paths: Iterable[Path], run_id: str) -> dict[str, Launch]:
    """The launches of the run in a session's logs. They may be large: read line by line."""
    needle, known = f"review run {run_id} of ", dict[str, Launch]()
    for path in paths:
        with opened(path) as log:
            try:
                for line in log:
                    if needle.encode() in line or any(call.encode() in line for call in known):
                        _note(as_row(line), needle, known)
            except (OSError, EOFError, zlib.error) as error:
                raise LogUnreadable(f"{path}: {error}") from error
    return known


def _own_log(session_id: str) -> list[Path]:
    return [path for path in sorted(logs_root().glob(f"*/{session_id}.jsonl*")) if path.is_file()
            and path.name.endswith((".jsonl", ".jsonl.gz"))]


def _kept(run_id: str) -> bytes:
    path = root() / run_id / LOG_COPY
    if not path.is_file():
        return b""
    with opened(path) as log:
        return _whole(log, path)


def look(run_id: str, session8: str, others: Sequence[ReviewerLog] = ()) -> Here:
    """Everything this machine holds about the run; *others* are the reviewers' logs of all sessions. Another copy of a
    reviewer's log counts by its agent's name, also when its prompt is another one."""
    found_homes = homes(session8)
    own = [_reviewer(path) for home in found_homes if home.is_dir()
           for path in agent_logs(f"{home.parent.name}/{home.name}/subagents/**/agent-*.jsonl*")]
    agents = {log.agent for log in (*own, *others) if _of_run(log.prompt, log.meta, run_id)}
    logs = {log.path: log for log in (*own, *others) if log.agent in agents}
    ids = {log.session_id for log in logs.values()} | {home.name.split(".jsonl")[0] for home in found_homes}
    sessions = {one: _launches(paths, run_id) if (paths := _own_log(one)) else None for one in sorted(ids)}
    present = bool(found_homes) or (root() / run_id).is_dir()
    return Here(present, tuple(logs[path] for path in sorted(logs)), sessions, _kept(run_id))
