"""The kept form of one transcript's line verdicts (``claude_usage_burn_cache``): ``Entry``, and the file it is kept
in, its digest and every field checked on the way back in (``entry_in``)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from hashlib import blake2b
from pathlib import Path

#: The entry format: an entry of another format is rebuilt.
FORMAT = 1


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
    TIMED (line, offset, length, instant) and RAW (line, offset, length) lines, each in line order."""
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
    texts = [raw.get(key) for key in ("path", "head", "tail", "pipeline")]
    whole = _ints([raw.get(key) for key in ("dev", "ino", "size", "consumed", "lines", "nonblank")])
    mtime = raw.get("mtime")
    if not all(isinstance(text, str) for text in texts) or not isinstance(mtime, (int, float)):
        raise ValueError("its path, anchors, pipeline or mtime is not of its type")
    lists = [raw.get(key) for key in ("prefiltered", "timed", "raw")]
    timed = [_ints(item, 4) for item in _ints_list(lists[1])]
    rows = [_ints(item, 3) for item in _ints_list(lists[2])]
    path, head, tail, pipeline = (str(text) for text in texts)
    dev, ino, size, consumed, lines, nonblank = whole
    return Entry(path, dev, ino, size, float(mtime), consumed, lines, nonblank, head, tail, pipeline, _ints(lists[0]),
                 timed, rows)


def _ints_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{str(value)[:80]} is not a list")
    return value
