"""What the logs of a session on this machine show of its work on a change, for the audit of the lent reviews.

That a log names a commit proves nothing: whoever reviews a change names its commits. ``Call`` therefore keeps when a
command ran and what it answered, so that its reader can ask whether a commit was made, or a push happened, while that
very command ran. No text of a log leaves this module.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from session_review_audit_answers import seconds
from session_review_audit_logs import LogUnreadable, as_row, blocks_of, texts_in
from session_review_audit_push_logs import AGENT, PARENT, REPORT, lines_of, logs_of
from session_review_pushes import own_records
from session_review_records import branch8

HERE = Path(__file__).resolve().parent
#: A command that makes a commit, itself or on the way.
_MAKES = re.compile(r"\bgit\b[^\n|;&]*\s(?:commit|merge|cherry-pick|rebase|revert|am)\b")
#: One that pushes, or gives a push to a push service. What it pushed is read from its answer alone.
_PUSHES = re.compile(r"\bgit\b[^\n|;&]{0,1000}?\spush\b|\bpr-push\.sh\b|\bpush[_-]spool\b")
_MAY_WORK = re.compile(rb"\bgit\b|\bpr-push\.sh\b|\bpush[_-]spool\b")
_ID = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{7,40}(?![0-9A-Za-z])")
_ANSWERS = re.compile(rb'"tool_use_id":"([^"]+)"')
#: A row's id with its time, which the harness writes right after it, seldom right before it.
_ROW = re.compile(rb'"uuid":"([0-9a-f-]{36})"(?:,"timestamp":"([^"]{10,40})")?')
_TIME_BEFORE = re.compile(rb'"timestamp":"([^"]{10,40})",$')


@dataclass(frozen=True)
class Call:
    """One shell command that ended while its session waited for it. ``made``: the commits that its answer spells, when
    it makes commits. ``pushed``: each branch whose push it reported, as a record writes it, with the branch's name and
    the new commit as git prints it, empty for a new branch."""

    began: float
    ended: float
    made: frozenset[str] = frozenset()
    pushed: tuple[tuple[str, str, str], ...] = ()


@dataclass
class Log:
    """One log: its rows with the time each names, the rows they follow, the agents it names, and its calls that
    committed or pushed."""

    rows: dict[bytes, bytes] = field(default_factory=dict)
    follows: set[bytes] = field(default_factory=set)
    agents: set[str] = field(default_factory=set)
    calls: list[Call] = field(default_factory=list)


@dataclass(frozen=True)
class Work:
    """The calls of a session and its agents, and why their logs may hide some, empty when they are whole."""

    calls: tuple[Call, ...]
    gap: str = ""


def _asked(row: Mapping[str, object]) -> Iterator[tuple[str, tuple[float, str]]]:
    """The commands of a row that commit or push. One in the background ends at a time that its answer does not tell."""
    began = seconds(row.get("timestamp"))
    for block in blocks_of(row):
        given = block.get("input")
        if block.get("name") != "Bash" or not isinstance(given, Mapping) or given.get("run_in_background"):
            continue
        command = str(given.get("command"))
        if began is not None and (_MAKES.search(command) or _PUSHES.search(command)):
            yield str(block.get("id")), (began, command)


def _reported(text: str) -> Iterator[tuple[str, str, str]]:
    """The pushes that git itself reports: what a push service answers is a request, not a push."""
    for hit in REPORT.finditer(text):
        name = hit[hit.lastindex or 0]
        if ".." in hit[0] or "[new branch]" in hit[0]:
            moved = re.search(r"\.{2,3}([0-9a-f]{7,40})", hit[0])
            yield branch8(name), name, moved[1] if moved else ""


def _answered(row: Mapping[str, object], open_calls: dict[str, tuple[float, str]]) -> Iterator[Call]:
    ended = seconds(row.get("timestamp"))
    for block in blocks_of(row):
        began, command = open_calls.pop(str(block.get("tool_use_id")), (None, ""))
        if began is None or ended is None:
            continue
        text = "\n".join(texts_in(block.get("content")))
        made = frozenset(_ID.findall(text)) if _MAKES.search(command) else frozenset[str]()
        pushed = tuple(_reported(text)) if _PUSHES.search(command) else ()
        if made or pushed:
            yield Call(began, ended, made, pushed)


def _ids(line: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Each id that a row's text holds, with the time beside it, empty when there is none."""
    for hit in _ROW.finditer(line):
        before = None if hit[2] else _TIME_BEFORE.search(line, max(0, hit.start() - 60), hit.start())
        yield hit[1], hit[2] or (before[1] if before else b"")


def read(path: Path) -> Log:
    """Everything of one log, in one reading."""
    one, open_calls = Log(), dict[str, tuple[float, str]]()
    for line in lines_of(path):
        one.rows.update(_ids(line))
        one.follows.update(PARENT.findall(line))
        one.agents.update(name.decode() for name in AGENT.findall(line))
        if b'"tool_use"' in line and _MAY_WORK.search(line):
            open_calls.update(_asked(as_row(line)))
        if open_calls and any(name.decode() in open_calls for name in _ANSWERS.findall(line)):
            one.calls += _answered(as_row(line), open_calls)
    return one


class SessionLogs:
    """The logs of this machine's sessions and its own record of pushes, each read once in a pass, whatever number of
    reviews asks for it."""

    def __init__(self) -> None:
        self._read: dict[Path, Log] = {}
        self._pushes: dict[str, list[dict[str, object]]] = {}
        self._shared = lru_cache(maxsize=None)(self._shared_times)

    def own_pushes(self, repo: str) -> list[dict[str, object]]:
        """What this machine wrote down of the pushes to a repository."""
        if repo not in self._pushes:
            self._pushes[repo] = own_records(repo, HERE) or []
        return self._pushes[repo]

    def _of(self, path: Path) -> Log:
        if path not in self._read:
            self._read[path] = read(path)
        return self._read[path]

    def _rows(self, session8: str) -> dict[bytes, bytes]:
        return {name: at for path in logs_of(session8)[0] for name, at in self._of(path).rows.items()}

    def work(self, session8: str, since: float) -> Work:
        """What the session and its agents did. The log of an agent that ended before *since* is not opened."""
        main, agents = logs_of(session8)
        try:
            mine = [self._of(path) for path in (*main, *(path for path in agents if path.stat().st_ctime >= since))]
        except OSError as error:
            raise LogUnreadable(f"a log of session {session8}: {error}") from error
        known = {path.name.split(".jsonl")[0][len("agent-"):] for path in agents}
        gap = ("its own log is not on this machine" if not main
               else "rows of one of its logs are gone" if any(not one.follows <= one.rows.keys() for one in mine)
               else "the log of one of its agents is gone" if any(one.agents - known for one in mine) else "")
        return Work(tuple(call for one in mine for call in one.calls), gap)

    def _shared_times(self, session8: str, other: str) -> tuple[float, ...]:
        """The time of each row that both sessions' own logs hold. A row whose two copies have two times counts from
        the older one, and one without a time as the oldest."""
        mine, theirs = self._rows(session8), self._rows(other)
        return tuple(min(seconds(one[name].decode()) or 0.0 for one in (mine, theirs))
                     for name in mine.keys() & theirs.keys())

    def shared_until(self, session8: str, other: str, ended: float) -> float | None:
        """When the last row was written that both sessions' own logs hold, of those up to *ended*; None when they
        share none of them."""
        return max((at for at in self._shared(session8, other) if at <= ended), default=None)

    def strangers(self, session8: str, other: str) -> bool:
        """Whether the own logs of both sessions are here and whole, and share no row."""
        whole = not any(self.work(one, math.inf).gap for one in (session8, other))
        return whole and not self._shared(session8, other)
