#!/usr/bin/env python3
"""The Agent gate's transcript cache ACROSS hook runs.

MEASURED 2026-12-05 on one long session (a 505 MB main transcript, 248 subagent transcripts): launches above medium
effort were refused as "could not be measured": the gate re-read every transcript in full on every launch and passed
its ``DEADLINE_S``, while the measured burn was under its cap. The snapshot's ``Reader`` keeps a pass for ONE decision.

Kept per transcript path in ``$HSTACK_AGENT_AUDIT_DIR/transcript-cache/`` (written atomically, dropped once unseen for
``KEEP_S``): the file's identity, size and mtime, the end of its last COMPLETE line, and everything a ``Pass`` keeps of
the lines before it (calls with instants, models, keys and counts; named calls; /goal commands; undecodable lines; the
tool call ids each call carries, for a launch search). The next pass reads only the bytes after it, each new line
judged by ``records.line_call`` as a full read judges it: the result is the full read's ``Pass``.

An entry is used only by the parsing code that wrote it (``code_digest``) and for the same file (path, device, inode),
not shrunk, its mtime unchanged when its size is, the same first and last ``ANCHOR_BYTES`` before the kept end; else
the file is read in full. ASSUMED, as the runtime writes them: a transcript is only appended to, so a rewrite of its
middle that keeps its size, mtime and both anchors is not seen. An unterminated final line is never kept. A pass the
deadline stops keeps its lines as PENDING, verified by the next pass. A damaged entry is ignored with a stderr note and
rebuilt; the cache never decides anything. Only the hook process installs it (``install``).
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import blake2b
from pathlib import Path
from typing import BinaryIO

import agent_effort_gate_records as records
import agent_effort_gate_snapshot as snapshot
from agent_effort_gate_prune import prune_hourly
from agent_effort_gate_records import Call, Counts, Identity, being_written, call_model, identity_of, within
from agent_effort_gate_snapshot import Pass, carried

PREFIX = "hstack/agent-effort-gate"
CACHE_DIR, FORMAT = "transcript-cache", 2  # format 2: an entry carries its PENDING lines (review of e8a20d2d4)
#: An entry unseen this long is dropped: the gate's longest look-back is the 7-day run history, plus a day.
KEEP_S = 8 * 86400.0
#: How many bytes at each end of the kept region are compared before a kept entry is trusted.
ANCHOR_BYTES = 1 << 16
#: The modules whose code decides what an entry holds: a change to any of them rebuilds every entry once.
PARSERS = ("agent_effort_gate_cache.py", "agent_effort_gate_records.py", "agent_effort_gate_snapshot.py")


def code_digest(directory: Path = Path(__file__).resolve().parent) -> str:
    """The digest of the ``PARSERS`` modules' bytes; the ``OSError`` of one that cannot be read names it."""
    return blake2b(b"\0".join((directory / name).read_bytes() for name in PARSERS)).hexdigest()


def note(what: str) -> None:
    """A loud, never-refusing note on stderr: the cache only saves time, so its failure is a full read."""
    print(f"{PREFIX}: WARNING: transcript cache: {what}", file=sys.stderr)


def _whole(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    raise ValueError(f"{value!r} is not a whole number")


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    raise ValueError(f"{value!r} is not a string")


def _number(value: object) -> float:
    if isinstance(value, float) or isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    raise ValueError(f"{value!r} is not a number")


def _list(value: object, size: int = -1) -> list[object]:
    if isinstance(value, list) and (size < 0 or len(value) == size):
        return value
    raise ValueError(f"{str(value)[:80]} is not a list" + (f" of {size}" if size >= 0 else ""))


def _counts(value: object) -> Counts | str:
    if isinstance(value, str):
        return value
    a, b, c, d = (_whole(item) for item in _list(value, 4))
    return a, b, c, d


def call_out(call: Call) -> list[object]:
    """A ``Call`` as the JSON list ``call_in`` reads back."""
    counts = call.counts if isinstance(call.counts, str) else list(call.counts)
    return [call.moment, call.number, call.model, call.key[0], call.key[1], counts]


def call_in(value: object) -> Call:
    """A kept call, every field checked: a ``ValueError`` names the first that is not what ``call_out`` writes."""
    moment, number, model, first, second, counts = _list(value, 6)
    instant = None if moment is None else _number(moment)
    return Call(instant, _whole(number), _text(model), (_text(first), _text(second)), _counts(counts))


def line_in(value: object) -> tuple[float | None, int, str]:
    """A kept (instant, line, text) entry of ``Pass.named`` or ``Pass.goals``."""
    moment, number, text = _list(value, 3)
    return None if moment is None else _number(moment), _whole(number), _text(text)


@dataclass
class Entry:
    """One transcript's kept pass: what the file was (``path``, ``dev``, ``ino``, ``size``, ``mtime``), where its last
    complete line ends (``consumed``) and its number (``lines``), the digests of its anchors, and the ``Pass`` content
    of those lines with the tool call ids of each call (``ids``: id -> the models of the calls carrying it)."""
    path: str
    dev: int
    ino: int
    size: int
    mtime: float
    consumed: int
    lines: int
    head: str
    tail: str
    calls: list[Call] = field(default_factory=list)
    others: list[Call] = field(default_factory=list)
    named: list[tuple[float | None, int, str]] = field(default_factory=list)
    goals: list[tuple[float | None, int, str]] = field(default_factory=list)
    ids: dict[str, list[str]] = field(default_factory=dict)
    bad: tuple[int, str, int, str, int, str] = (0, "", 0, "", 0, "")
    pending: tuple[int, str] = (0, "")  # (start, digest) of lines a deadline stopped before their verification
    code: str = ""  # ``code_digest`` of the code that wrote it; an entry from before the digest reads as ""

    def fits(self, path: Path, info: os.stat_result) -> bool:
        """Whether this entry may be ``info``'s file: same path and identity, not shrunk, same mtime at same size."""
        same = self.path == str(path) and Identity(self.dev, self.ino) == identity_of(info)
        moved = info.st_size == self.size and info.st_mtime != self.mtime
        return same and info.st_size >= self.size >= self.consumed and not moved

    def restore_bad(self, kept: Pass) -> None:  # give ``kept`` the undecodable lines this entry kept
        first_n, first, last_n, last, count, goal = self.bad
        kept.first_bad, kept.last_bad, kept.bad_count, kept.goal_bad = (first_n, first), (last_n, last), count, goal


def entry_out(entry: Entry) -> bytes:
    """The file an entry is kept in: the digest of its body on the first line, then the body."""
    body = json.dumps({
        "format": FORMAT, "path": entry.path, "dev": entry.dev, "ino": entry.ino, "size": entry.size,
        "mtime": entry.mtime, "consumed": entry.consumed, "lines": entry.lines, "head": entry.head,
        "tail": entry.tail, "calls": [call_out(c) for c in entry.calls], "others": [call_out(c) for c in entry.others],
        "named": entry.named, "goals": entry.goals, "ids": entry.ids, "bad": list(entry.bad),
        "pending": list(entry.pending), "code": entry.code},
        separators=(",", ":")).encode()
    return blake2b(body).hexdigest().encode() + b"\n" + body


def entry_in(data: bytes) -> Entry:
    """An entry file read back, its digest and EVERY field checked; a ``ValueError`` names what does not check out."""
    digest, _, body = data.partition(b"\n")
    if blake2b(body).hexdigest().encode() != digest:
        raise ValueError("its digest does not match its body")
    raw: object = json.loads(body)
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise ValueError(f"it is not a format-{FORMAT} entry")
    ids = raw.get("ids")
    if not isinstance(ids, dict):
        raise ValueError("its ids are not an object")
    a, b, c, d, e, f = _list(raw.get("bad"), 6)
    start, digest = _list(raw.get("pending"), 2)
    return Entry(
        _text(raw.get("path")), _whole(raw.get("dev")), _whole(raw.get("ino")), _whole(raw.get("size")),
        _number(raw.get("mtime")), _whole(raw.get("consumed")), _whole(raw.get("lines")),
        _text(raw.get("head")), _text(raw.get("tail")), [call_in(v) for v in _list(raw.get("calls"))],
        [call_in(v) for v in _list(raw.get("others"))], [line_in(v) for v in _list(raw.get("named"))],
        [line_in(v) for v in _list(raw.get("goals"))],
        {_text(k): [_text(m) for m in _list(v)] for k, v in ids.items()},
        (_whole(a), _text(b), _whole(c), _text(d), _whole(e), _text(f)), (_whole(start), _text(digest)),
        _text(raw.get("code", "")))


def anchors(head: bytes | bytearray, tail: bytes | bytearray) -> tuple[str, str]:
    """The digests an entry keeps of the first and the last ``ANCHOR_BYTES`` of its kept region."""
    return blake2b(head).hexdigest(), blake2b(tail).hexdigest()


class Store:
    """The cache directory: one entry file per transcript path, named by the path's digest."""

    def __init__(self, directory: Path, code: str | None = None) -> None:
        self.directory, self.code, self.told = directory, code_digest() if code is None else code, False

    def entry_file(self, path: Path) -> Path:
        return self.directory / f"{blake2b(os.fsencode(str(path)), digest_size=16).hexdigest()}.json"

    def load(self, path: Path) -> Entry | None:
        """``path``'s kept entry, else None: an absent one silently, an unreadable or corrupt one with a note, those
        of other parsing code with ONE note. Opened as a transcript is: a FIFO there never blocks the hook."""
        where = self.entry_file(path)
        try:
            with records.open_regular(where) as handle:
                entry = entry_in(handle.read())
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as error:  # JSON and UTF-8 errors are ValueErrors
            note(f"the entry {where} for {path} is ignored and rebuilt by a full read ({type(error).__name__}: "
                 f"{error})")
            return None
        if entry.code != self.code and not self.told:  # one note: a session holds hundreds of entries
            self.told = True
            note(f"entries kept by other parsing code are rebuilt by a full read, first the one for {path}")
        return entry if entry.code == self.code else None

    def save(self, path: Path, entry: Entry) -> None:
        """Write ``entry`` atomically (a temporary file renamed over it): a reader sees the old entry or the new."""
        where = self.entry_file(path)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(prefix=where.stem, suffix=".tmp", dir=self.directory)
            with os.fdopen(handle, "wb") as out:
                out.write(entry_out(entry))
            os.replace(temporary, where)
        except OSError as error:
            note(f"the entry {where} for {path} could not be written ({type(error).__name__}: {error})")

    def touch(self, path: Path) -> None:
        """Mark ``path``'s unchanged entry as seen now, so ``agent_effort_gate_prune`` keeps it."""
        try:
            os.utime(self.entry_file(path))
        except OSError as error:
            note(f"the entry for {path} could not be marked as seen ({type(error).__name__}: {error})")

    def stream(self, path: Path, deadline: float, kept: Pass, listed: Identity | None = None,
               launch: str = "", now: float | None = None) -> Iterator[Call]:
        """``snapshot.stream_pass`` with this cache: the same arguments, the same ``kept`` at the end."""
        yield from CachedPass(self, path, kept, launch, now).run(deadline, listed)


class CachedPass:
    """ONE pass of one file through the cache: the kept entry replayed, then the lines after it read and judged."""

    def __init__(self, store: Store, path: Path, kept: Pass, launch: str, now: float | None) -> None:
        self.store, self.path, self.kept, self.launch, self.now = store, path, kept, launch, now
        self.entry = store.load(path)
        self.base: Entry | None = None  # the entry this pass resumed from
        self.info: os.stat_result | None = None
        self.opened: tuple[Identity, bool] = (Identity(0, 0), False)
        self.persisted = Pass()  # the undecodable COMPLETE lines: what the next entry keeps
        self.ids: dict[str, list[str]] = {}
        self.consumed, self.lines, self.replayed, self.deadline = 0, 0, False, math.inf
        self.head, self.tail = bytearray(), bytearray()
        self.fresh, self.pending_from = blake2b(), 0  # the digest of the complete lines this pass read, from where

    def seen(self, info: os.stat_result) -> None:
        """The descriptor's stat, as ``snapshot.stream_pass`` keeps it."""
        self.info, self.opened = info, (identity_of(info), being_written(info, self.now))
        self.kept.mtime, self.kept.identity = info.st_mtime, identity_of(info)

    def resume(self, handle: BinaryIO, info: os.stat_result) -> tuple[int, int]:
        """Where ``records.lines`` starts: after the kept entry when it checks out on this descriptor, else at 0."""
        entry = self.entry
        if entry is None or not entry.fits(self.path, info):
            return 0, 1
        start = max(0, entry.consumed - ANCHOR_BYTES)
        head = b"".join(records.chunks(handle, min(ANCHOR_BYTES, entry.consumed), self.path, self.deadline))
        tail = b"".join(records.chunks(handle, entry.consumed, self.path, self.deadline, start))
        if (now := anchors(head, tail)) != (entry.head, entry.tail):
            note(f"{self.path} changed in bytes {0 if now[0] != entry.head else start}-{entry.consumed}: read in full")
            return 0, 1
        if entry.pending[1] and not self.verified(handle, entry):
            return 0, 1
        self.base, self.ids = entry, {key: list(models) for key, models in entry.ids.items()}
        self.consumed, self.lines, self.pending_from = entry.consumed, entry.lines, entry.consumed
        self.head, self.tail = bytearray(head), bytearray(tail)
        entry.restore_bad(self.persisted)
        return entry.consumed, entry.lines + 1

    def verified(self, handle: BinaryIO, entry: Entry) -> bool:
        """Whether the lines a deadline-stopped pass kept before their verification (``Entry.pending``) are still the
        file's bytes, re-read on this descriptor: a kept line is never trusted unverified (review of e8a20d2d4)."""
        start, digest = entry.pending
        try:
            records.verify(handle, entry.consumed, bytes.fromhex(digest), self.path, self.deadline, start)
        except ValueError as error:
            note(f"the unverified lines kept for {self.path} are ignored and read again in full ({error})")
            return False
        return True

    def run(self, deadline: float, listed: Identity | None) -> Iterator[Call]:
        """The pass, failures kept as ``snapshot.stream_pass`` keeps them. The entry is saved after a whole, verified
        pass, and after the deadline stops one: a file longer than one deadline (a 505 MB main transcript, measured)
        is then read across several launches instead of refusing them all; its lines read before the deadline are
        kept as PENDING, verified by the next pass before it trusts them (``verified``)."""
        kept, self.deadline = self.kept, deadline
        try:
            for number, raw in records.lines(self.path, deadline, listed, self.seen, self.resume):
                yield from self.replay(deadline)
                if (found := self.line(raw, number)) is not None:
                    kept.calls.append(found)
                    yield found
            yield from self.replay(deadline)
        except ValueError as error:
            kept.failure = str(error)
            return
        except OSError as error:  # the deadline included: it carries the lines already recorded
            if isinstance(error, TimeoutError):
                self.keep(False)  # the lines read before the deadline: the next pass verifies them, then resumes
            if not kept.bad_count:
                raise
            raise carried(error, kept) from error
        self.keep(True)

    def replay(self, deadline: float) -> Iterator[Call]:
        """The kept entry's content, once, before any new line: its calls yielded in order, the deadline checked before
        each, and its undecodable lines restored as the first one is passed (``Reader.read`` stops yielding there)."""
        base, kept, done = self.base, self.kept, self.replayed
        self.replayed = True
        if done or base is None:
            return
        kept.others.extend(base.others)
        kept.named.extend(base.named)
        kept.goals.extend(base.goals)
        if self.launch:
            kept.launched.update(base.ids.get(self.launch, ()))
        first = base.bad[0] if base.bad[4] else math.inf
        for call in base.calls:
            if call.number > first and not kept.bad_count:
                base.restore_bad(kept)
            within(deadline, self.path)
            kept.calls.append(call)
            yield call
        if not kept.bad_count:
            base.restore_bad(kept)

    def line(self, raw: bytes, number: int) -> Call | None:
        """One new line, judged by ``records.line_call``; a COMPLETE line also joins what the next entry keeps."""
        done = raw.endswith(b"\n")
        if done:
            self.consumed, self.lines = self.consumed + len(raw), number
            self.fresh.update(raw)
            if len(self.head) < ANCHOR_BYTES:
                self.head.extend(raw[:ANCHOR_BYTES - len(self.head)])
            self.tail.extend(raw)
            if len(self.tail) > 2 * ANCHOR_BYTES:
                del self.tail[:-ANCHOR_BYTES]

        def each(record: Mapping[str, object], at: int) -> None:
            self.kept.see(record, at, self.launch, self.path)
            if done:
                self.collect(record)

        def bad(at: int, error: str, text: bytes) -> None:
            self.kept.skip(at, error, text)
            if done:
                self.persisted.skip(at, error, text)

        return records.line_call(raw, number, self.path, self.opened, each, bad, self.kept.partial)

    def collect(self, record: Mapping[str, object]) -> None:
        """The tool call ids a call carries, with its model: what a later launch search (``Pass.see``) looks for."""
        model = call_model(record)
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if model is None or not isinstance(content, list):
            return
        for block in content:
            ident = block.get("id") if isinstance(block, dict) else None
            if isinstance(ident, str) and model not in self.ids.setdefault(ident, []):
                self.ids[ident].append(model)

    def keep(self, verified: bool) -> None:
        """Save what the next pass may resume from: ``verified`` after a whole pass, else PENDING. An entry this pass
        added no line to is only touched (a replay the deadline stopped holds part of its calls: review of e8a20d2d4),
        unless a whole pass now verified its pending lines; a pass that read nothing and resumed nothing saves none."""
        info, kept, base = self.info, self.kept, self.base
        if info is None or base is None and self.lines == 0:
            return
        if base is not None and base.consumed == self.consumed and not (verified and base.pending[1]):
            self.store.touch(self.path)
            return
        pending = (0, "") if verified else (self.pending_from, self.fresh.hexdigest())
        mine = self.persisted
        bad = (mine.first_bad[0], mine.first_bad[1], mine.last_bad[0], mine.last_bad[1], mine.bad_count, mine.goal_bad)
        upto = self.lines
        head, tail = anchors(self.head, self.tail[-ANCHOR_BYTES:] if len(self.tail) > ANCHOR_BYTES else self.tail)
        self.store.save(self.path, Entry(
            str(self.path), info.st_dev, info.st_ino, info.st_size, info.st_mtime, self.consumed, upto, head, tail,
            [c for c in kept.calls if c.number <= upto], [c for c in kept.others if c.number <= upto],
            [n for n in kept.named if n[1] <= upto], [g for g in kept.goals if g[1] <= upto], self.ids, bad, pending,
            self.store.code))


def install(audit: Path) -> Store:
    """Turn the cache on for this process (the hook's ``__main__`` only): every ``Reader`` pass then runs through it.
    Entries unseen for ``KEEP_S`` are dropped first, at most once an hour."""
    store = Store(audit / CACHE_DIR)
    prune_hourly(store.directory, time.time(), KEEP_S, note)
    snapshot.pass_stream = store.stream
    return store
