"""What the logs of a session on this machine show of its pushes, for the audit of the push records.

A record names a branch and a session by 8 characters each, so a branch is looked for by the hash of every name in a
log. ``shown`` finds a push by what git or a push service answered. A command is never read as proof: it only says what
was typed, and to know what a shell makes of that takes a shell. That ``shown`` finds none proves nothing: most honest
pushes write their report to a file. ``silence`` therefore asks for more before a silent log counts: every row is
there, and none names the branch or the commit. No text of a log leaves this module.
"""

from __future__ import annotations

import math
import re
import zlib
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from session_review_audit_logs import LogUnreadable, agent_logs, as_row, blocks_of, homes, opened, texts_in
from session_review_records import branch8

_MOVED = r"(?:[0-9a-f]{7,40}\.{2,3}[0-9a-f]{7,40}|\[new branch\])"
#: Git's report of a push, with and without ``--porcelain``, and what a push service answers to a request: that of a
#: repository with a queue of its own, then hstack's. Each has one group, the branch.
REPORT = re.compile(rf"(?m){_MOVED}\s+\S+ -> (\S+)|:refs/heads/(\S+)\t{_MOVED}"
                     r"|^push-spool: request \S+ \((\S+) at [0-9a-f]{40}, base "
                     r"|^submitted \S+: (\S+) at [0-9a-f]{40}$")
_MAY_PUSH = (b" -> ", b"refs/heads/", b"push-spool: request ", b"submitted ")
#: What stands between two names in the raw text of a row: an escaped sign or colour, and git's ranges.
_BETWEEN = re.compile(rb"\\+(?:u001b\[[0-9;]*m|u[0-9a-fA-F]{4}|[nrtbf\"])|\.{2,}")
#: All that git allows in a branch's name, and what almost every name is made of.
_NAME, _USUAL = re.compile(rb"[^\s\"'`:~^?*\[\\]+"), re.compile(rb"[A-Za-z0-9._/-]+")
_COMMIT = re.compile(rb"(?<![0-9A-Za-z])[0-9a-f]{7,40}(?![0-9A-Za-z])")
ROW, PARENT = re.compile(rb'"uuid":"([0-9a-f-]{36})"'), re.compile(rb'"parentUuid":"([0-9a-f-]{36})"')
AGENT = re.compile(rb'"agentId":"([0-9A-Za-z_-]+)"')
#: Rows at the end of a log that may hold its last time: the harness ends it with rows that have none.
_TAIL = 50
_KEPT_NAMES = 1_000_000


def logs_of(session8: str) -> tuple[list[Path], list[Path]]:
    """The logs of the session itself, and those of its agents."""
    found = homes(session8)
    main = [path for path in found if path.is_file() and path.name.endswith((".jsonl", ".jsonl.gz"))]
    return main, [path for home in found if home.is_dir()
                  for path in agent_logs(f"{home.parent.name}/{home.name}/subagents/**/agent-*.jsonl*")]


def lines_of(path: Path) -> Iterator[bytes]:
    """The rows of a log as they stand, packed or not."""
    with opened(path) as log:
        try:
            yield from log
        except (OSError, EOFError, zlib.error) as error:
            raise LogUnreadable(f"{path}: {error}") from error


def _names_in(text: bytes) -> set[bytes]:
    """Every piece of a text that may hold a branch's name."""
    return {name for name in _NAME.findall(_BETWEEN.sub(b" ", text)) if len(name) <= 255}


def branches_of(names: Iterable[bytes]) -> set[str]:
    """The names as records write a branch: also what stands below a remote's name or ``refs/heads/``, and in small
    letters, because a disk that ignores case lets a session write a branch in two ways."""
    whole = {part for name in names for part in (name, name.strip(b".,"), *_USUAL.findall(name))}
    every = {name[at:].decode("utf-8", "replace") for name in whole
             for at in (0, *(cut.end() for cut in re.finditer(rb"/", name)))}
    return {branch8(name) for name in every | {name.lower() for name in every}}


def _commits_in(names: Iterable[bytes], heads: Mapping[str, str]) -> Iterator[str]:
    """Those of the *heads*, by their first 7 characters, that a name spells, shortened or whole."""
    for name in (part.decode() for whole in names for part in _COMMIT.findall(whole)):
        head = heads.get(name[:7], "")
        if head and head.startswith(name[:12]):
            yield head


def _named(paths: Iterable[Path], wanted: frozenset[str]) -> frozenset[str]:
    """Those of the branches and heads that any row of these logs names. A name is looked at once, as long as memory
    allows."""
    heads = {one[:7]: one for one in wanted if len(one) == 12}
    seen: set[bytes] = set()
    found: set[str] = set()
    for line in (line for path in paths for line in lines_of(path)):
        fresh = _names_in(line) - seen
        found |= (wanted & branches_of(fresh)) | set(_commits_in(fresh, heads))
        if found == wanted:
            break
        if len(seen) > _KEPT_NAMES:
            seen.clear()
        seen |= fresh
    return frozenset(found)


def _pushed_in(line: bytes) -> Iterator[str]:
    """The branches whose push the answers in one row report."""
    for block in blocks_of(as_row(line)):
        if block.get("type") == "tool_result":
            for hit in REPORT.finditer("\n".join(texts_in(block.get("content")))):
                yield branch8(hit[hit.lastindex or 0])


def shown(session8: str) -> frozenset[str]:
    """Every branch that this session or an agent of it pushed, as far as their logs show it."""
    main, agents = logs_of(session8)
    return frozenset(branch for path in (*main, *agents) for line in lines_of(path)
                     if any(word in line for word in _MAY_PUSH) for branch in _pushed_in(line))


@dataclass
class _Rows:
    """What a log is made of: its rows, the rows they follow, the agents it names, and its first and last time."""

    rows: set[bytes] = field(default_factory=set)
    follows: set[bytes] = field(default_factory=set)
    agents: set[str] = field(default_factory=set)
    first: float = math.inf
    last: float = -math.inf


def _times(lines: Iterable[bytes]) -> Iterator[float]:
    for line in lines:
        try:
            yield datetime.fromisoformat(str(as_row(line)["timestamp"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):  # why: a row without a time covers nothing, so it accuses nobody
            continue


def _rows_of(paths: Iterable[Path]) -> _Rows:
    one = _Rows()
    for path in paths:
        tail: deque[bytes] = deque(maxlen=_TAIL)
        for line in lines_of(path):
            one.rows.update(ROW.findall(line))
            one.follows.update(PARENT.findall(line))
            one.agents.update(name.decode() for name in AGENT.findall(line))
            if one.first == math.inf:
                one.first = min(_times([line]), default=math.inf)
            tail.append(line)
        one.last = max([one.last, *_times(tail)])
    return one


@dataclass(frozen=True)
class Silence:
    """Why the logs of a session prove nothing by what they do not hold, empty when they can; the branches and heads
    that they name; and the time that the session's own log covers."""

    why: str
    named: frozenset[str] = frozenset()
    first: float = math.inf
    last: float = -math.inf


def silence(session8: str, wanted: frozenset[str]) -> Silence:
    """Whether the logs are whole, and which of these branches and heads they name, each as a record writes it: a
    script can put a branch's name together, and then only the commit shows. It reads all of them, so it is asked once a
    pass, and only for a session with a push that nothing else on this machine explains."""
    main, agents = logs_of(session8)
    if not main:
        return Silence("the session's own log is not on this machine")
    one = _rows_of(main)
    if any(not log.follows <= log.rows for log in (one, *(_rows_of([path]) for path in agents))):
        return Silence("rows of a log of the session are gone")
    if one.agents - {path.name.split(".jsonl")[0][len("agent-"):] for path in agents}:
        return Silence("the log of an agent of the session is gone")
    return Silence("", _named((*main, *agents), wanted), one.first, one.last)


def same_history(session8: str, other: str) -> bool:
    """Whether one of two sessions went on from the other under a new id: their logs then share rows."""
    mine, theirs = (_rows_of(logs_of(name)[0]).rows for name in (session8, other[:8]))
    return not mine.isdisjoint(theirs)
