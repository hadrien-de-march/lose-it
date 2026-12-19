#!/usr/bin/env python3
"""How ``agent_effort_gate_fable.py`` reads a transcript (hstack#4581): ONE verified pass per file (``lines``), each
line a record with its instant, a call recognised as the gauge recognises one, and the CHRONOLOGICAL choice of a newest
entry (``newest``: by timestamp only, never file position; a missing time or a tie that leaves it open refuses)."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from datetime import datetime
from hashlib import blake2b
from pathlib import Path
from typing import BinaryIO, NamedTuple, TypeVar

FABLE = "fable"
GOAL_MARK = b"<command-name>/goal</command-name>"
V = TypeVar("V")  # not PEP 695: the hook runs under the host's python3, which can be older than 3.12


def within(deadline: float, path: Path) -> None:
    """A ``TimeoutError`` once ``deadline`` (monotonic) has passed: a hook that times out does not block."""
    if time.monotonic() > deadline:
        raise TimeoutError(f"reading {path} passed the hook's deadline")


def text(value: object) -> str:
    """A string field, stripped: anything else, and a blank one, is absent ("")."""
    return value.strip() if isinstance(value, str) else ""


AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")  # a subagent id: what a resume target must be to name one


class HookInput(NamedTuple):
    """The hook input fields the Fable gate reads, judged in ONE step (``hook_input``, round 30): the transcript's path
    (None when unusable, ``problem`` naming the value and the cause) and the subagent id a resume target names ("")."""
    path: Path | None
    problem: str
    agent: str

    def transcript(self) -> Path:
        """The usable transcript path, else a ``ValueError`` naming the value and the cause (a Fable call refuses)."""
        if self.path is None:
            raise ValueError(self.problem)
        return self.path


def hook_input(transcript: object, target: object = None) -> HookInput:
    """THE validation of every hook field the gate reads, never raising: a non-string or blank ``transcript_path``, one
    naming no file (``.``, ``..``, ``/``: ``with_suffix`` raised on ``.``, review of 2d1c9ec1d) and a directory are
    unusable, named; a resume target that is no subagent id names none. The path itself is kept as given."""
    agent = text(target) if AGENT_ID.fullmatch(text(target)) else ""
    if not isinstance(transcript, str) or not transcript.strip():
        kind = type(transcript).__name__
        kind = "" if transcript is None or isinstance(transcript, str) else f" (a {kind} value, not a path string)"
        return HookInput(None, f"the hook input carries no `transcript_path`{kind}", agent)
    path, why = Path(transcript), ""
    if path.name in ("", ".", ".."):
        why = "names no transcript file (no file name)"
    elif os.path.isdir(path):  # never raises: an unusable path (a NUL byte) is judged by the read that opens it
        why = "is a directory, not a transcript"
    return HookInput(None if why else path, f"the hook input's `transcript_path` {transcript!r} {why}", agent)


def timestamp(record: Mapping[str, object]) -> float | None:
    """The record's instant, None when unreadable: a timestamp with no UTC offset is never read in the host's zone."""
    stamp = text(record.get("timestamp"))
    try:
        moment = datetime.fromisoformat(stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp)
        return moment.timestamp() if moment.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


#: How recently a transcript was modified for its unterminated FINAL line to be a record still being written, skipped;
#: older, it is damage, refused (hstack#4851). The newline and the mtime decide, never which JSON prefixes complete.
WRITE_WINDOW_S = 120.0


def being_written(info: os.stat_result, now: float | None = None) -> bool:
    """Whether ``info``'s mtime is in the ``WRITE_WINDOW_S`` before ``now`` (the decision's ONE clock, #5024)."""
    return 0 <= (time.time() if now is None else now) - info.st_mtime <= WRITE_WINDOW_S


def decode(raw: bytes, number: int, path: Path, lenient: bool = False,
           in_progress: bool = False) -> dict[str, object] | None:
    """Line ``number`` as a JSON object; None if blank, or undecodable with no newline while ``in_progress`` (being
    written). Any other undecodable line (an older file's unterminated final line too, hstack#4851) or complete
    non-object is a ``ValueError`` (None if ``lenient``)."""
    if not raw.strip():
        return None
    try:
        record: object = json.loads(raw)
    except ValueError as error:  # JSONDecodeError and UnicodeDecodeError both say where
        if lenient or (in_progress and not raw.endswith(b"\n")):
            return None
        raise ValueError(f"line {number} of {path} does not decode: {error}") from error
    if not isinstance(record, dict) and not lenient:
        raise ValueError(f"line {number} of {path} is not a JSON object (a {type(record).__name__})")
    return {str(k): v for k, v in record.items()} if isinstance(record, dict) else None


CHUNK_BYTES = 1 << 16
#: A file's mtime only PRE-FILTERS which files are read (the snapshot's ``candidates``), with the gauge's slack.
MTIME_SLACK_S = 60.0


def chunks(handle: BinaryIO, limit: int, path: Path, deadline: float, start: int = 0) -> Iterator[bytes]:
    """``handle``'s bytes from ``start`` to ``limit`` in chunks of at most ``CHUNK_BYTES``, the ``deadline`` checked
    before EVERY chunk. A SHORT read (truncated below ``limit``) is a ``ValueError`` naming ``path``, never complete."""
    handle.seek(start)
    remaining = limit - start
    while remaining > 0:
        within(deadline, path)
        chunk = handle.read(min(CHUNK_BYTES, remaining))
        if not chunk:
            raise ValueError(f"{path} was truncated below its {limit} bytes captured when it was opened "
                             f"({limit - remaining} bytes read, {remaining} bytes missing): a partial transcript is "
                             "never read as complete")
        remaining -= len(chunk)
        yield chunk


def bounded_lines(handle: BinaryIO, limit: int, path: Path = Path("<transcript>"),
                  deadline: float = math.inf, digest: blake2b | None = None, start: int = 0) -> Iterator[bytes]:
    """The lines of ``handle`` from the line boundary ``start`` to ``limit`` (its size at the open: nothing appended
    later is read, review of 70c11ee62), each chunk scanned ONCE (review of 1907a0896), ``digest`` fed EXACTLY the bytes
    parsed, the ``deadline`` checked before every chunk and line. A line cut by the bound is its partial prefix."""
    parts: list[bytes] = []
    for chunk in chunks(handle, limit, path, deadline, start):
        if digest is not None:
            digest.update(chunk)
        begin = 0
        while (end := chunk.find(b"\n", begin)) != -1:
            parts.append(chunk[begin:end + 1])
            within(deadline, path)  # before EVERY line: decoding the previous one may have crossed it
            yield b"".join(parts)
            parts, begin = [], end + 1
        if begin < len(chunk):
            parts.append(chunk[begin:])
    if parts:
        within(deadline, path)
        yield b"".join(parts)


def open_regular(path: Path) -> BinaryIO:
    """``path`` opened UNBUFFERED (a read-ahead buffer would serve both passes stale bytes) and NONBLOCKING (a FIFO
    never holds the hook, hstack#4852), in ONE ``open`` an open spy counts once; only a regular file is opened."""
    return open(path, "rb", buffering=0, opener=_nonblocking)  # noqa: SIM115 -- returned to the caller


NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # absent on Windows, where no FIFO can block an open this way
_OS_OPEN = os.open  # the opener's own descriptor call: part of the one ``open``, never a second open of the path


def _nonblocking(name: str, flags: int) -> int:
    """The descriptor, checked BEFORE ``open`` builds a file on it, so a directory is a ``ValueError`` too (#5000)."""
    descriptor = _OS_OPEN(name, flags | NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{name} is not a regular file (mode {stat.filemode(info.st_mode)}): a transcript is "
                             "never read from a pipe, a socket, a device or a directory")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def fstat_of(handle: BinaryIO) -> os.stat_result:
    """The open file's own stat (a seam): its size bounds the one pass, its identity is checked against the listing."""
    return os.fstat(handle.fileno())


class Identity(NamedTuple):
    """A LISTED file's identity: the file opened later must be the one listed (review of c06cf0602)."""
    dev: int
    ino: int


def identity_of(info: os.stat_result) -> Identity:
    """The ``Identity`` of one stat result."""
    return Identity(info.st_dev, info.st_ino)


def verify(handle: BinaryIO, size: int, parsed: bytes, path: Path, deadline: float, start: int = 0) -> None:
    """Re-read bytes ``start`` to ``size`` on the SAME descriptor and compare their digest with ``parsed`` (the bytes
    the pass parsed). Equal: what was parsed is the file's (any growth was a pure append, never read). Different: a
    ``ValueError`` naming ``path``; shorter: ``chunks``'s truncation error. Always run: two writes inside one coarse
    file-system tick leave size, mtime and ctime unchanged (git's "racy")."""
    again = blake2b()
    for chunk in chunks(handle, size, path, deadline, start):
        again.update(chunk)
    if again.digest() != parsed:
        raise ValueError(f"{path} changed during the read (its bytes {start} to {size} are not the bytes parsed): a "
                         "mixed version is never read as one")


def lines(path: Path, deadline: float, listed: Identity | None = None,
          seen: Callable[[os.stat_result], None] | None = None,
          resume: Callable[[BinaryIO, os.stat_result], tuple[int, int]] | None = None) -> Iterator[tuple[int, bytes]]:
    """``path``'s lines as (number, raw), the ONE pass every reader makes: one descriptor, its ``listed`` identity
    verified (a replaced file is a ``ValueError``), the read bounded by its size at the open, then VERIFIED (``verify``)
    as ONE version, nothing appended later. ``seen`` gets that descriptor's stat first (its mtime is the one eligibility
    judges, round 27); ``resume`` (the cache across hook runs) names, on it, the line boundary and number to begin."""
    within(deadline, path)
    with open_regular(path) as handle:
        opened = fstat_of(handle)
        if seen is not None:
            seen(opened)
        if listed is not None and listed != identity_of(opened):
            raise ValueError(f"{path} is not the file that was listed (identity {opened.st_dev}:{opened.st_ino}, "
                             f"listed {listed.dev}:{listed.ino}): a replaced transcript is never read as listed")
        start, first = resume(handle, opened) if resume is not None else (0, 1)
        parsed = blake2b()
        yield from enumerate(bounded_lines(handle, opened.st_size, path, deadline, parsed, start), first)
        verify(handle, opened.st_size, parsed.digest(), path, deadline, start)


def may_hold_goal(raw: bytes) -> bool:
    """Whether an undecodable line could be a /goal command: it names the marker, or an escape could write it."""
    return GOAL_MARK in raw or b"\\u" in raw or b"\\/" in raw


class Call(NamedTuple):
    """One call of a transcript: what the run history and the burn both need (Fable or model-less: ``call_of``)."""
    moment: float | None
    number: int
    model: str
    key: tuple[str, str]
    counts: Counts | str  # a str is the unreadable-usage error, raised only where the call is counted


def counted(call: Call) -> Counts:
    """The call's counts, or the ``ValueError`` its usage deferred."""
    if isinstance(call.counts, str):
        raise ValueError(call.counts)
    return call.counts


def call_of(record: Mapping[str, object], number: int, path: Path, identity: Identity, *,
            every: bool = False) -> Call | None:
    """Line ``number``'s record as a ``Call`` if it is a Fable or model-less call (any call with ``every``), else None;
    ``identity`` is the VERIFIED identity of the descriptor read: a call with no id is keyed by it (``call_key``)."""
    model = call_model(record)
    if model is None or not (every or model == "" or FABLE in model.lower()):
        return None
    try:
        counts: Counts | str = usage_counts(record, path)
    except ValueError as error:
        counts = f"line {number}: {error}"
    return Call(timestamp(record), number, model, call_key(record, identity, number), counts)


def read_calls(path: Path, deadline: float, listed: Identity | None = None,
               each: Callable[[Mapping[str, object], int], None] | None = None,
               bad: Callable[[int, str, bytes], None] | None = None,
               seen: Callable[[os.stat_result], None] | None = None,
               partial: Callable[[int, str], None] | None = None, now: float | None = None) -> Iterator[Call]:
    """EVERY line of ``path`` decoded in its ONE pass (``lines``: one version or a ``ValueError`` naming it; ``seen``
    gets its descriptor's stat), each judged by ``line_call``. A GENERATOR: each Fable or model-less call is yielded as
    its line is decoded; the prefix is checked after the last line, so trust a total only then."""
    opened: list[tuple[Identity, bool]] = []  # set by ``lines`` at the open, before its first line

    def saw(info: os.stat_result) -> None:
        opened.append((identity_of(info), being_written(info, now)))
        if seen is not None:
            seen(info)

    for number, raw in lines(path, deadline, listed, saw):
        if (found := line_call(raw, number, path, opened[0], each, bad, partial)) is not None:
            yield found


def line_call(raw: bytes, number: int, path: Path, opened: tuple[Identity, bool],
              each: Callable[[Mapping[str, object], int], None] | None = None,
              bad: Callable[[int, str, bytes], None] | None = None,
              partial: Callable[[int, str], None] | None = None) -> Call | None:
    """ONE line of a pass, its call or None (``opened``: the descriptor's identity, whether it is being written). A
    complete line that does not decode raises, or goes to ``bad`` (number, error, raw bytes; ``Pass.skip`` judges it);
    ``each`` sees every decoded record; a final line still being written goes to ``partial``. Keyed by ``call_key``."""
    try:
        record = decode(raw, number, path, in_progress=opened[1])
    except ValueError as error:
        if bad is None:
            raise
        bad(number, str(error), raw)
        return None
    if record is None:
        if partial is not None and raw.strip() and not raw.endswith(b"\n"):
            partial(number, f"line {number} of {path} is unterminated in a file modified within "
                            f"{WRITE_WINDOW_S:g} s: skipped as the record still being written")
        return None
    if each is not None:
        each(record, number)
    return call_of(record, number, path, opened[0])


def decision_warning(prefix: str, what: str, notes: list[str]) -> str:
    """The decision's warning: EVERY diagnostic the decision accumulated (cap source, skipped calls with file:line),
    rendered the same way on EVERY exit, so no verdict loses one (review of 70c11ee62; round 15)."""
    return f"{prefix}: WARNING: " + "; ".join(f"{what}: {note}" for note in notes) if notes else ""


def call_model(record: Mapping[str, object]) -> str | None:
    """A CALL's model, as the gauge counts calls (an assistant record whose message carries usage): "" when it names
    none (blank included: which pool it burned cannot be read); None for any other record, which names no model."""
    message = record.get("message")
    if record.get("type") != "assistant" or not isinstance(message, dict) or "usage" not in message:
        return None
    return text(message.get("model"))


Counts = tuple[int, int, int, int]  # (input, cache write, cache read, output) of one call
#: The gauge's bound on one usage counter (``claude_usage_burn_model.MAX_FIELD_TOKENS``), kept here because the hook
#: may run where the gauge's modules are absent; a test pins the two equal (hstack#4850).
MAX_FIELD_TOKENS = 10**12


def usage_counts(record: Mapping[str, object], path: Path) -> Counts:
    """(input, cache write, cache read, output) of one call record; ``ValueError`` names an unreadable one."""
    message = record.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        raise ValueError(f"a call record in {path} carries no usage object")
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    if not any(key in usage for key in keys):
        raise ValueError(f"a call record in {path} carries no usage counter: {str(usage)[:200]}")
    counts = [usage.get(key, 0) for key in keys]  # ABSENT is 0; a PRESENT null is unreadable, as in the gauge (#4850)
    if not all(isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= MAX_FIELD_TOKENS
               for count in counts):
        raise ValueError(f"a call record in {path} has a usage counter that is not a non-negative integer of at most "
                         f"{MAX_FIELD_TOKENS} (a null one included): {str(usage)[:200]}")
    return counts[0], counts[1], counts[2], counts[3]


def call_key(record: Mapping[str, object], identity: Identity, number: int) -> tuple[str, str]:
    """A call's key as the gauge's _dedupe_key keys it (message and request id, else uuid, else line). The line
    fallback is the FILE IDENTITY (``st_dev``, ``st_ino``) and the line number, never the path (review of 7e30b9d2d):
    two distinct files read under one path are two calls, and one file read under two names (a hard link, a rename)
    is one call."""
    message, uuid, req = record.get("message"), record.get("uuid"), record.get("requestId")
    msg_id = message.get("id") if isinstance(message, dict) else None
    line = (f"line {number} of file {identity.dev}:{identity.ino}", "")  # the file, never the path it was read under
    return (msg_id, req if isinstance(req, str) else "") if isinstance(msg_id, str) and msg_id else (
        (f"uuid {uuid}", "") if isinstance(uuid, str) and uuid else line)


def merge_counts(merged: dict[tuple[str, str], Counts], key: tuple[str, str], counts: Counts) -> None:
    """Add one call to ``merged``, max-merged by key, so a call written twice counts once."""
    a, b = merged.get(key, counts), counts
    merged[key] = (max(a[0], b[0]), max(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def present(path: Path) -> bool:
    """False only for an ABSENT path: any other stat error propagates (3.14's ``is_file`` reads it as absent)."""
    try:
        return path.stat() is not None
    except (FileNotFoundError, NotADirectoryError):
        return False


def newest(entries: Sequence[tuple[float | None, int, V]], where: str, what: str,  # noqa: UP047 -- see V
           kind: Callable[[V], Hashable] | None = None, order: Callable[[V], str] | None = None) -> V | None:
    """The value of the CHRONOLOGICALLY newest of ``entries`` (instant or None, line, value); None with none. The
    candidates are every entry AT the newest instant (a tie) and every entry with NO readable instant. When they agree
    on ``kind`` (default: the value) the smallest of their values by ``order`` (default ``repr``) is returned, whatever
    the file order (reviews of 22115ca23 and cd3e3cda8); when they disagree, a ``ValueError`` refuses."""
    top = max((entry[0] for entry in entries if entry[0] is not None), default=None)
    candidates = [entry for entry in entries if entry[0] is None or entry[0] == top]
    if len({(kind or _same)(entry[2]) for entry in candidates}) > 1:
        untimed = [entry[1] for entry in candidates if entry[0] is None]
        why = (f"line {untimed[0]} has no readable time" if len(untimed) == 1 else  # EVERY untimed line (round 32)
               f"lines {', '.join(str(line) for line in untimed)} have no readable time" if untimed else
               f"lines {', '.join(str(entry[1]) for entry in candidates)} share the newest time")
        raise ValueError(f"the newest {what} in {where} cannot be decided: {why}, and they disagree")
    return min((entry[2] for entry in candidates), key=order or repr) if candidates else None


def _same(value: object) -> Hashable:
    return value if isinstance(value, Hashable) else repr(value)


def meta(path: Path) -> dict[str, object] | None:
    """A subagent's meta file, None when ABSENT; a ``ValueError`` naming it when it is no JSON object."""
    if not present(path):
        return None
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"its {type(payload).__name__} is not a JSON object")
    except ValueError as error:
        raise ValueError(f"the meta file {path} cannot be read: {error}") from error
    return {str(k): v for k, v in payload.items()}
