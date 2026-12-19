#!/usr/bin/env python3
"""The ONE snapshot of a Fable gate decision (hstack#4693 round 27).

Every transcript a decision may read (the main transcript, a resume's target, the files of an inherited resume's launch
search, the run history's and the burn's candidates) is read AT MOST ONCE, by ``Reader.pass_of``, into a ``Pass`` that
keeps what EVERY consumer needs: the cap's /goal commands, the model lookup's named calls, the launch search's models,
the history's and the burn's calls, the undecodable lines, the pass's own failure and the mtime and IDENTITY of the
descriptor read. Files are known by that identity (``st_dev``, ``st_ino``), never by a path's spelling (round 28).
No other function of the gate opens a transcript, so two consumers of one decision can never see two versions of one
file, whichever entry (launch, resume, inherited resume) the decision took. Rounds 8-26 each found one more consumer
reading a file a second time; this is the shape that ends that class.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import agent_effort_gate_records as records  # a module reference: ``records.read_calls`` is the one pass, patchable
from agent_effort_gate_records import FABLE, GOAL_MARK, MTIME_SLACK_S, Call, Identity, call_model, identity_of
from agent_effort_gate_records import may_hold_goal, timestamp, within

SYNTHETIC_MODEL = "<synthetic>"  # a runtime-written record, never a model that ran
GOAL_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)

if TYPE_CHECKING:  # annotations only: the host's python3 can predate `type | None` at run time
    Line = tuple[float | None, int, str]  # (instant or None, line number, text): a named call's model, a /goal's args


def goal_body(text: str) -> str:
    """A /goal command's ``<command-args>`` ("" with none)."""
    return args.group(1) if (args := GOAL_ARGS.search(text)) else ""


def command_text(record: Mapping[str, object]) -> str:
    """A /goal COMMAND record's text: a user message STARTING with the command; a quote or a sidechain's is no goal."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    own = isinstance(content, str) and content.startswith(GOAL_MARK.decode()) and record.get("isSidechain") is not True
    return str(content) if own and record.get("type") == "user" else ""


def carries(record: Mapping[str, object], tool_use_id: str) -> bool:
    """Whether a record's content carries the tool call ``tool_use_id`` (the call that launched a subagent)."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("id") == tool_use_id for b in content)


@dataclass
class Pass:
    """What a decision keeps of ONE file's ONE verified pass (``read_pass``), for every consumer at once: its Fable or
    model-less calls (history, burn), its OTHER models' calls (the overall gate, hstack#4694), its calls naming a model
    (the model lookup), the models of its calls carrying the launch id (the launch search), its /goal commands (the
    cap), its undecodable lines (the first, the last, a count and the first that may hold a /goal: constant memory), the
    pass's own failure (a replaced, truncated or changed file: every consumer raises it) and the mtime (what eligibility
    judges) and identity of the descriptor that was read."""
    calls: list[Call] = field(default_factory=list)
    others: list[Call] = field(default_factory=list)
    named: list[Line] = field(default_factory=list)
    launched: set[str] = field(default_factory=set)
    goals: list[Line] = field(default_factory=list)
    first_bad: tuple[int, str] = (0, "")
    last_bad: tuple[int, str] = (0, "")
    bad_count: int = 0
    goal_bad: str = ""
    failure: str = ""
    mtime: float = -math.inf
    identity: Identity | None = None
    unverified: str = ""  # the cause, path last, of an identity that could not be read: the file was NOT opened
    writing: str = ""  # the unterminated final line skipped as still being written (``read_calls``'s ``partial``)

    def partial(self, number: int, note: str) -> None:  # the final line being written: named, not damage (#4851)
        self.writing = note

    def skip(self, number: int, error: str, raw: bytes) -> None:
        """An undecodable line, skipped by the pass and judged by each consumer (``read_calls``'s ``bad``)."""
        self.first_bad = self.first_bad if self.bad_count else (number, error)
        self.last_bad, self.bad_count = (number, error), self.bad_count + 1
        self.goal_bad = self.goal_bad or (error if may_hold_goal(raw) else "")

    def see(self, record: Mapping[str, object], number: int, launch: str, path: Path | None = None) -> None:
        """A decoded record (``read_calls``'s ``each``): a call naming a model (one of another model than Fable kept in
        ``others`` when ``path`` is given), a call carrying the launch, a /goal."""
        model = call_model(record)
        if model is not None and model != SYNTHETIC_MODEL:
            self.named.append((timestamp(record), number, model))
            other = model and FABLE not in model.lower() and path is not None and self.identity is not None
            if other and (found := records.call_of(record, number, path, self.identity, every=True)) is not None:
                self.others.append(found)
        if model is not None and launch and carries(record, launch):
            self.launched.add(model)
        if body := command_text(record):
            self.goals.append((timestamp(record), number, goal_body(body)))

    def strict(self) -> str:  # the error a strict read of the same bytes raises ("" none): ``problems``
        return self.problems()

    def fatal(self) -> bool:  # the pass itself failed: its version changed, or its identity could not be verified
        return bool(self.failure or self.unverified)

    def problems(self) -> str:
        """EVERY diagnostic the pass recorded, in ONE fixed order, never the first one found (review of 948cb3603):
        the undecodable lines (the first, the count, the first that may hold a /goal and the last, each once), the
        digest or prefix change, then the identity failure. A timeout is the exception that propagates (``carried``:
        its cause first, then these lines). Every refusal and warning formatter reports from this (round 32)."""
        named = {self.first_bad[1]} if self.bad_count else set()
        goal = self.goal_bad if self.goal_bad not in named else ""
        last = self.last_bad[1] if self.bad_count > 1 and self.last_bad[1] not in {*named, goal} else ""
        parts = (f"the first that may hold a /goal: {goal}" if goal else "", f"the last: {last}" if last else "")
        return "; ".join(filter(None, (self.unread(), *parts, self.failure, self.unverified)))

    def unread(self) -> str:
        """The undecodable lines the pass recorded ("" none): the first, and the count when there are more."""
        note = f" ({self.bad_count} undecodable lines skipped in all)" if self.bad_count > 1 else ""
        return self.first_bad[1] + note if self.bad_count else ""


def carried(error: OSError, kept: Pass) -> OSError:
    """``error`` (the deadline, an I/O error) carrying EVERY diagnostic ``kept`` recorded before it (``problems``),
    cause first: a timeout never hides a file and line already found (reviews of 2d1c9ec1d and 7e30b9d2d: the first
    malformed line alone dropped a second one that may hold a /goal). Callers raise it ``from error`` when ``kept``
    recorded one, else re-raise ``error`` as it is."""
    if error.errno is not None:  # its errno and filename are kept (review of #4965, hstack#5000)
        return type(error)(error.errno, f"{error.strerror or error}; read before it: {kept.problems()}", error.filename)
    return type(error)(f"{error}; read before it: {kept.problems()}")


def stream_pass(path: Path, deadline: float, kept: Pass, listed: Identity | None = None,
                launch: str = "", now: float | None = None) -> Iterator[Call]:
    """``path`` read ONCE (``read_calls``: one verified version) into ``kept``, everything every consumer needs kept,
    each call YIELDED AS ITS LINE IS DECODED: a consumer records what it learns (an unnamed call on line 1) before a
    later chunk can time out (review of b65c14837; the round-15/16 rule). A ``ValueError`` of the pass (replaced,
    truncated, changed during the read) is kept as its failure; an ``OSError`` (the deadline, an absent file)
    propagates, carrying the undecodable lines recorded before it."""
    def seen(info: os.stat_result) -> None:
        kept.mtime, kept.identity = info.st_mtime, identity_of(info)

    def each(record: Mapping[str, object], number: int) -> None:
        kept.see(record, number, launch, path)

    try:
        for found in records.read_calls(path, deadline, listed, each, kept.skip, seen, kept.partial, now):
            kept.calls.append(found)
            yield found
    except ValueError as error:
        kept.failure = str(error)
    except OSError as error:  # the deadline included: it carries the lines already recorded (``carried``)
        if not kept.bad_count:
            raise
        raise carried(error, kept) from error


#: The stream every ``Reader`` pass runs: ``stream_pass``, or the cache across hook runs that the hook process installs
#: (``agent_effort_gate_cache.install``), with the same arguments and the same ``Pass`` at its end.
pass_stream: Callable[[Path, float, Pass, Identity | None, str, float | None], Iterator[Call]] = stream_pass


def read_pass(path: Path, deadline: float, listed: Identity | None = None, launch: str = "") -> Pass:
    """``stream_pass`` run to its end: ``path``'s whole ``Pass`` (nothing is kept when an error propagates)."""
    kept = Pass()
    for _ in stream_pass(path, deadline, kept, listed, launch):
        pass
    return kept


class Reader:
    """A decision's passes: each file IDENTITY read AT MOST ONCE (``pass_of``) and every consumer served from that pass.
    Passes are stored by identity (``st_dev``, ``st_ino``) ONLY, never by path (review of 948cb3603): a path maps to an
    identity through the decision's listing, else ONE ``os.stat``, so a renamed file keeps its one pass under any name
    and a new file at an old name is a new identity, read once on its own. The launch id is fixed before the first
    pass (``search``), so every pass keeps the models of the calls carrying it."""

    def __init__(self, deadline: float = math.inf, identities: dict[Path, Identity] | None = None,
                 launch: str = "", now: float | None = None) -> None:
        self.deadline, self.launch, self.now = deadline, launch, now  # ``now``: the decision's ONE clock reading
        self.identities = identities if identities is not None else {}
        self.unverified: dict[Path, str] = {}  # a path whose identity could not be read: the cause, path last
        self.by_identity: dict[Identity, Pass] = {}  # THE cache: one pass per identity
        self.read_under: dict[Identity, Path] = {}  # the path each identity was first read under (``subagent_files``)
        self.partial_notes: list[str] = []  # #4851: every skipped partial line, kept even when its pass then raised

    def search(self, launch: str) -> None:  # the launch id every pass looks for, never changed once a file was read
        if launch != self.launch and self.by_identity:
            raise ValueError(f"the launch {launch!r} is searched after {len(self.by_identity)} file(s) were read "
                             "without it")
        self.launch = launch

    def identity(self, path: Path) -> Identity | None:
        """``path``'s CURRENT identity, never from an open: the listing's, else ONE ``os.stat`` (kept: the read that
        follows verifies it, so a file replaced in between is refused by name). None when it cannot be read: the cause
        is RECORDED (``unverified``) and the file is never opened with no expected identity (review of 948cb3603)."""
        if path in self.identities:
            return self.identities[path]
        if path not in self.unverified:
            try:
                self.identities[path] = identity_of(os.stat(path))
                return self.identities[path]
            except (OSError, ValueError) as error:
                self.unverified[path] = (f"{type(error).__name__}: {error} (its identity could not be read, so it was "
                                         f"not opened): {path}")
        return None

    def key(self, path: Path) -> Identity | Path:
        """What a set or map of the decision's FILES is keyed by: ``path``'s identity (``identity``), never its
        spelling; the path itself only when its identity could not be read (nothing is opened: it is carried to its
        refusal)."""
        known = self.identity(path)
        return path if known is None else known

    def cached(self, path: Path) -> Pass | None:
        """The pass of ``path``'s CURRENT identity if the decision read that identity (under any name), else None. An
        unverifiable path is served a pass naming why, with nothing opened (``Pass.unverified``)."""
        known = self.identity(path)
        return Pass(unverified=self.unverified[path]) if known is None else self.by_identity.get(known)

    def alias(self, path: Path, known: Identity) -> Path:
        """A name for the pass of identity ``known`` read under ``path`` when ``path`` now names ANOTHER identity (the
        file was replaced after its read): ``<name>@<dev>:<ino>``, so its verified run is never discarded."""
        name = path.with_name(f"{path.name}@{known.dev}:{known.ino}")
        self.identities[name] = known
        return name

    def _stream(self, path: Path, kept: Pass) -> Iterator[Call]:
        """``path`` read into ``kept`` (``stream_pass``) against its expected identity, kept under THAT identity only
        once the pass ENDS (a replaced file's failed pass included: it is that path's answer, served from then on)."""
        known = self.identity(path)
        if known is None:  # callers serve ``cached``'s unverified pass first: never opened with no expected identity
            raise ValueError(self.unverified[path])
        try:
            yield from pass_stream(path, self.deadline, kept, known, self.launch, self.now)
        finally:  # a timeout during verification keeps the partial line already skipped: it is named all the same
            if kept.writing and kept.writing not in self.partial_notes:
                self.partial_notes.append(kept.writing)
        self.by_identity[known] = kept
        self.read_under.setdefault(known, path)

    def pass_of(self, path: Path) -> Pass:
        """``path``'s ONE pass, made now if it was not: a file the decision already read is never opened again."""
        kept = self.cached(path)
        if kept is None:
            kept = Pass()
            for _ in self._stream(path, kept):
                pass
        return kept

    def read(self, path: Path) -> Iterator[Call]:
        """A STRICT read of ``path`` as a fresh ``read_calls`` ends: the calls before its first undecodable line, then
        EVERY diagnostic of the pass (``Pass.problems``). A first read STREAMS, each call yielded as its line is
        decoded (``stream_pass``); a cached pass is replayed with the hook deadline checked before each call, as a
        first read checks it per line."""
        kept = self.cached(path)
        if kept is None:
            kept = Pass()
            for found in self._stream(path, kept):
                if not kept.bad_count:  # the calls after the first undecodable line are not the strict read's
                    yield found
        else:
            yield from self._replay(path, kept)
        if error := kept.strict():
            raise ValueError(error)

    def _replay(self, path: Path, kept: Pass) -> Iterator[Call]:
        """A cached pass's calls up to its first undecodable line, the deadline checked before each (``carried``)."""
        stop = kept.first_bad[0] if kept.bad_count else math.inf
        for found in kept.calls:
            if found.number > stop:
                break
            try:
                within(self.deadline, path)
            except TimeoutError as error:
                if not kept.bad_count:
                    raise
                raise carried(error, kept) from error
            yield found


class Listed(NamedTuple):
    """One subagent file as the decision's ONE listing saw it: its mtime (a pre-filter) and its identity."""
    mtime: float
    identity: Identity


@dataclass
class Snapshot:
    """A decision's ONE view of the session: the main transcript, the ``Reader`` holding every pass, the ONE listing of
    the subagent files (made when first needed, never again: ``listing``) and the files the run history read, keyed by
    identity (``Reader.key``), each with the path it is read and shown under."""
    main: Path
    reader: Reader
    lister: Callable[[], dict[Path, Listed]]
    listed: dict[Path, Listed] | None = None
    history: dict[Identity | Path, Path] = field(default_factory=dict)

    def listing(self) -> dict[Path, Listed]:
        """The subagent files, listed ONCE per decision; each listed identity is then checked by that file's pass."""
        if self.listed is None:
            self.listed = self.lister()
            self.reader.identities.update({path: seen.identity for path, seen in self.listed.items()})
        return self.listed

    def mtime(self, path: Path) -> float:
        """The mtime eligibility judges: the one of the descriptor read when the decision read the file, else the
        listing's. A resume's target is so judged exactly as a launch judges it (review of 039a80f42: it was always
        eligible, so an eight-day-old target's bad line refused a resume that the launch allowed)."""
        kept = self.reader.cached(path)
        return kept.mtime if kept is not None else self.listing()[path].mtime

    def main_identity(self) -> Identity | None:
        """The main transcript's VERIFIED identity: the one of the descriptor its ONE pass read, that pass made now when
        the decision has not read it yet (an inherited resume lists the subagents before its launch search reads the
        main transcript), so the main transcript is still read once. None only when no descriptor was read."""
        return self.reader.pass_of(self.main).identity

    def subagent_files(self) -> list[Path]:
        """Every subagent file the decision knows, ONE path per file IDENTITY (``st_dev``, ``st_ino``), never one per
        spelling: listed (the listing's spelling, whose pass ``Reader.cached`` serves by identity), or read under a
        spelling whose identity nobody listed (a resume's target gone by the listing). Review of b65c14837: on a
        case-insensitive file system a resume's ``agent-T.jsonl`` and its listed ``agent-t.jsonl`` were two runs, and a
        hard link is two names of one file anywhere. The MAIN transcript's identity is excluded too (review of
        75572b136: its hard link in the subagent directory was one more run): it counts its burn once, as the main
        transcript. Every map keyed by these paths (the history, the burn) is so keyed by identity; a path is never
        lowercased, which would merge distinct files where case matters, and nothing is excluded by its name. A pass
        read under a name the listing now gives ANOTHER identity (its file renamed or replaced after the read) keeps
        its verified run under ``Reader.alias`` (review of 948cb3603); a renamed file listed under its new name is
        that name's, one run."""
        listing, main, reader = self.listing(), self.main_identity(), self.reader
        files: dict[Identity, Path] = {}  # KEYED BY IDENTITY: a path is only the name the run is shown under
        skip = {main} if main is not None else set()  # the main transcript is never a run
        for path, seen in sorted(listing.items(), key=lambda item: item[0].name):
            if seen.identity not in skip:
                files.setdefault(seen.identity, path)
        for identity, path in list(reader.read_under.items()):  # read, under a name nobody lists with that identity
            if path != self.main and identity not in files and identity not in skip:
                files[identity] = path if reader.identities.get(path) == identity else reader.alias(path, identity)
        return sorted(files.values(), key=lambda path: path.name)


def scan_jsonl(subagents: Path, deadline: float = math.inf) -> list[os.DirEntry[str]]:
    """The ``.jsonl`` entries of ``subagents``, by name. ONLY the open of an ABSENT directory means no entries: an error
    while enumerating (after some entries were yielded) is an ``OSError`` naming the directory, never an empty or a
    partial inventory (hstack#4717). The deadline is checked at the head of every entry."""
    try:
        scan = os.scandir(subagents)
    except FileNotFoundError:
        return []
    entries: list[os.DirEntry[str]] = []
    with scan as entered:
        iterator = iter(entered)
        while True:
            try:  # ONLY advancing the listing: an ETIMEDOUT OSError is a listing error, the deadline below is not
                entry = next(iterator, None)
            except OSError as error:
                raise OSError(error.errno, f"listing the subagent directory {subagents} failed after {len(entries)} "
                              f"transcript(s): {error.strerror or error}", str(subagents)) from error
            if entry is None:
                break
            within(deadline, Path(entry.path))
            if entry.name.endswith(".jsonl"):
                entries.append(entry)
    return sorted(entries, key=lambda e: e.name)


def list_files(subagents: Path, deadline: float = math.inf) -> dict[Path, Listed]:
    """``subagents`` listed ONCE (a removal before a file's read is the unreadable-path rule, never zero usage). Only an
    ABSENT directory means no subagents. Each file's mtime and identity come from ONE stat here."""
    entries = scan_jsonl(subagents, deadline)
    listed: dict[Path, Listed] = {}
    for entry in entries:
        within(deadline, Path(entry.path))  # raises naming the NEXT path, before its stat
        info = entry.stat()
        listed[Path(entry.path)] = Listed(info.st_mtime, identity_of(info))
    return listed


def session_snapshot(main: Path, subagents: Path, deadline: float = math.inf, now: float | None = None) -> Snapshot:
    """A decision's snapshot of one session with nothing read yet (its listing made when first needed), every pass
    judging a write window at the decision's ``now`` (hstack#5024)."""
    return Snapshot(main, Reader(deadline, now=now), lambda: list_files(subagents, deadline))


def list_session(main: Path, subagents: Path, deadline: float = math.inf) -> Snapshot:
    """``session_snapshot`` with its listing made now."""
    snapshot = session_snapshot(main, subagents, deadline)
    snapshot.listing()
    return snapshot


def candidates(snapshot: Snapshot, cut: float) -> list[Path]:
    """The subagent files (never the main transcript) that MAY hold a record stamped at or after ``cut``. A PRE-FILTER
    that never decides: what a file contributes comes from the stamps INSIDE it. ASSUMED: the runtime stamps each
    record when it appends it, so no record is stamped later than its file's mtime plus ``MTIME_SLACK_S``. A file that
    breaks it can only be SKIPPED here (its version judged to hold nothing that recent), never read as a mix."""
    return [path for path in snapshot.subagent_files() if snapshot.mtime(path) >= cut - MTIME_SLACK_S]
