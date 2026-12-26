"""The kept form of one transcript's line verdicts (``claude_usage_burn_cache``): ``Entry``, and the file it is kept
in, its digest and every field checked on the way back in (``entry_in``)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from hashlib import blake2b
from pathlib import Path

#: The entry format: an entry of another format is rebuilt.
FORMAT = 2
#: One kept call: its line number, then what ``claude_usage_burn_kept.CallKeeper`` writes and reads back.
Row = list[int | str]


def _ints(value: object, size: int = -1) -> list[int]:
    if not isinstance(value, list) or size >= 0 and len(value) != size:
        raise ValueError(f"{str(value)[:80]} is not a list" + (f" of {size}" if size >= 0 else ""))
    if not all(isinstance(item, int) and not isinstance(item, bool) for item in value):
        raise ValueError(f"{str(value)[:80]} holds a value that is not a whole number")
    return value


@dataclass
class Entry:
    """One transcript's kept verdicts: the file (``path``, ``dev``, ``ino``, ``size``, ``mtime``), where its last
    complete line ends (``consumed``) and its number (``lines``), how many of those are not blank (``nonblank``), the
    digests of its anchors and of the pipeline, the lines the limit-only prefilter passes (``prefiltered``), and the
    TIMED (line, offset, length, instant) and RAW (line, offset, length) lines, each in line order.

    ``digest`` is the hash of every byte before ``consumed`` and ``ctime_ns`` the change time that spares hashing them
    again (``claude_usage_burn_prefix``). ``full``: every line was judged, not only the ones that can hold a limit.
    ``role`` is the path's (main or subagent), which decides how a call reads; ``calls`` are the kept calls of TIMED
    lines, and ``names``, ``name_fails``, ``name_marks`` a main transcript's names (``claude_usage_burn_labels``)."""
    path: str
    dev: int
    ino: int
    size: int
    mtime: float
    consumed: int = 0
    lines: int = 0
    nonblank: int = 0
    head: str = ""
    tail: str = ""
    pipeline: str = ""
    prefiltered: list[int] = field(default_factory=list)
    timed: list[list[int]] = field(default_factory=list)
    raw: list[list[int]] = field(default_factory=list)
    digest: str = ""
    ctime_ns: int = 0
    full: bool = True
    role: str = ""
    calls: list[Row] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    name_fails: list[tuple[str, str]] = field(default_factory=list)
    name_marks: dict[str, int] = field(default_factory=dict)

    def fits(self, path: Path, info: os.stat_result) -> bool:
        """Whether this entry may be ``info``'s file: same path and identity, not shrunk, same mtime at same size."""
        same = self.path == str(path) and (self.dev, self.ino) == (info.st_dev, info.st_ino)
        moved = info.st_size == self.size and info.st_mtime != self.mtime
        return same and info.st_size >= self.size >= self.consumed and not moved


def entry_out(entry: Entry) -> bytes:
    """The file an entry is kept in: the digest of its body on the first line, then the body."""
    body = json.dumps({"format": FORMAT, **entry.__dict__}, separators=(",", ":")).encode()
    return blake2b(body).hexdigest().encode() + b"\n" + body


def entry_in(data: bytes) -> Entry:
    """An entry file read back, its digest and EVERY field checked; a ``ValueError`` names what does not check out (an
    mtime too large for a float is ``float``'s own ``OverflowError``)."""
    digest, _, body = data.partition(b"\n")
    if blake2b(body).hexdigest().encode() != digest:
        raise ValueError("its digest does not match its body")
    raw: object = json.loads(body)
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise ValueError(f"it is not a format-{FORMAT} entry")
    texts = _texts([raw.get(key) for key in ("path", "head", "tail", "pipeline", "digest", "role")])
    whole = _ints([raw.get(key) for key in ("dev", "ino", "size", "consumed", "lines", "nonblank", "ctime_ns")])
    mtime, full = raw.get("mtime"), raw.get("full")
    if not isinstance(mtime, (int, float)) or not isinstance(full, bool):
        raise ValueError("its mtime or its full mark is not of its type")
    timed = [_ints(item, 4) for item in _items(raw.get("timed"))]
    rows = [_ints(item, 3) for item in _items(raw.get("raw"))]
    path, head, tail, pipeline, prefix, role = texts
    dev, ino, size, consumed, lines, nonblank, ctime_ns = whole
    calls = [_call_row(item) for item in _items(raw.get("calls"))]
    return Entry(path, dev, ino, size, float(mtime), consumed, lines, nonblank, head, tail, pipeline,
                 _ints(raw.get("prefiltered")), timed, rows, prefix, ctime_ns, full, role, calls, *_names_in(raw))


def _texts(value: object, size: int = -1) -> list[str]:
    found = _items(value)
    texts = [item for item in found if isinstance(item, str)]
    if len(texts) != len(found) or size >= 0 and len(found) != size:
        raise ValueError(f"{str(value)[:80]} is not a list of texts" + (f" of {size}" if size >= 0 else ""))
    return texts


def _call_row(value: object) -> Row:
    """One kept call: its line, its key (3 texts) and model, its 4 counters, its role, its agent, its tool kinds."""
    row = _items(value)
    if len(row) < 11:
        raise ValueError(f"{str(value)[:80]} is not a kept call")
    return [*_ints(row[:1]), *_texts(row[1:5]), *_ints(row[5:9]), *_texts(row[9:])]


def _names_in(raw: dict[str, object]) -> tuple[dict[str, str], list[tuple[str, str]], dict[str, int]]:
    names, marks = raw.get("names"), raw.get("name_marks")
    if not isinstance(names, dict) or not isinstance(marks, dict):
        raise ValueError("its names or their marks are not an object")
    fails = [_texts(item, 2) for item in _items(raw.get("name_fails"))]
    return (dict(zip(names, _texts(list(names.values())), strict=True)), [(kind, why) for kind, why in fails],
            dict(zip(marks, _ints(list(marks.values())), strict=True)))


def _items(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{str(value)[:80]} is not a list")
    return value
