"""How the transcript cache (``claude_usage_burn_cache``) reads a file: the kept lines replayed, then the bytes after
the kept end judged as a read of every line judges them. The cache module re-exports what its callers use."""

from __future__ import annotations

import heapq
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from hashlib import blake2b
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol

from claude_usage_burn_cache_entry import Entry, Row
from claude_usage_burn_fields import RecordFailure
from claude_usage_burn_line import Seen, Window, decoded
from claude_usage_burn_model import FileShrank, JsonObject
from claude_usage_label_json import inert_json

if TYPE_CHECKING:
    from claude_usage_burn_cache import Builder, Process

#: How many bytes at each end of the kept region are compared before the whole of it is hashed.
ANCHOR_BYTES = 1 << 16
WHITESPACE = b" \t\r\n"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Keeper[T](Protocol):
    """What keeps a line's outcome beside its verdict (``claude_usage_burn_kept.CallKeeper``)."""

    role: str
    replays: bool
    entry: Entry | None

    def row(self, record: JsonObject, lineno: int) -> Row | None: ...
    def restore(self, moment: int, row: Row) -> T: ...
    def name(self, entry: Entry, raw: bytes, lineno: int, record: JsonObject | None = None) -> None: ...


def micros(moment: datetime) -> int:
    """An aware instant as whole microseconds since the epoch: exact, as ``instant`` reads it back."""
    return (moment - EPOCH) // timedelta(microseconds=1)


def instant(value: int) -> datetime:
    return EPOCH + timedelta(microseconds=value)


def outside(value: int, windows: tuple[Window, Window]) -> bool:
    """Whether a TIMED line's instant is outside every requested window ([start, end), None: not requested)."""
    moment = instant(value)
    return not any(window is not None and window[0] <= moment < window[1] for window in windows)


def classify(raw: bytes, seen: Seen) -> None:
    """Show ``seen`` the record of a line this scan does not judge, so its verdict is kept too: a line that does not
    decode cleanly stays one that is always read again."""
    failures: list[RecordFailure] = []
    record = None if seen is None else decoded(raw, failures, inert_json)
    if seen is not None and record is not None and not failures:
        seen(record)


def anchors(fd: int, end: int) -> tuple[str, str]:
    """The digests of the first and the last ``ANCHOR_BYTES`` before ``end``."""
    head = os.pread(fd, min(ANCHOR_BYTES, end), 0)
    start = max(0, end - ANCHOR_BYTES)
    return blake2b(head).hexdigest(), blake2b(os.pread(fd, end - start, start)).hexdigest()


def read_at(fd: int, path: Path, row: list[int]) -> bytes:
    """A kept line's bytes, which must still be one complete line of its length (``FileShrank`` otherwise)."""
    lineno, offset, length = row[:3]
    data = os.pread(fd, length, offset)
    if len(data) != length or not data.endswith(b"\n"):
        raise FileShrank(f"changed while it was read (line {lineno}: {len(data)} of {length} bytes at byte {offset} "
                         f"or no line end): {path}")
    return data


def replay[T](read: Callable[[list[int]], bytes], entry: Entry, how: tuple[bool, tuple[Window, Window]],
              process: Process[T], skipped: Callable[[int], None], keeper: Keeper[T] | None = None) -> Iterator[T]:
    """The kept region, in line order: a kept call inside the usage window is given back as it was, each other TIMED
    line inside a window and each RAW line is read at its offset and judged; every other line the scan would judge is
    only counted (``skipped``)."""
    full, windows = how
    allowed = None if full else set(entry.prefiltered)
    total, judged = (entry.nonblank if full else len(entry.prefiltered)), 0
    calls = {row[0]: row for row in entry.calls} if keeper is not None and keeper.replays else {}
    for row in heapq.merge(entry.timed, entry.raw):
        if allowed is not None and row[0] not in allowed or len(row) == 4 and outside(row[3], windows):
            continue
        call = calls.get(row[0])
        if keeper is not None and call is not None:  # it carries no limit: only the usage window can want it
            if not outside(row[3], (windows[0], None)):
                yield keeper.restore(row[3], call)
            continue
        judged += 1
        found = process(read(row), row[0], None)
        if found is not None:
            yield found
    skipped(total - judged)


def fresh[T](handle: BinaryIO, path: Path, where: tuple[int, int, int], how: tuple[bool, Callable[[bytes], bool]],
             process: Process[T], builder: Builder[T] | None) -> Iterator[T]:
    """The bytes after the kept end, judged as a read of every line judges them, each complete line's verdict recorded
    in ``builder`` (a FULL entry keeps every line's, also in a read for limits only). ``where``: (start offset, its
    line number, the file's size at open). The read STOPS after an unterminated line: a writer finishing it meanwhile
    would hand its rest to the iterator as a line of its own, and the kept end must stay before it (review of
    36273b5c3)."""
    offset, lineno, size = where
    full, prefilter = how
    handle.seek(offset)
    for raw in handle:
        lineno, complete, blank = lineno + 1, raw.endswith(b"\n"), not raw.strip(WHITESPACE)
        passes = not blank and prefilter(raw)
        judged = passes or full and not blank
        seen = builder.line(lineno, offset, raw, (blank, passes, judged)) if builder is not None and complete else None
        found = None
        if judged:
            found = process(raw, lineno, seen)
        else:
            classify(raw, seen)
        if seen is not None and builder is not None:
            builder.commit()
        offset += len(raw)
        if found is not None:
            yield found
        if not complete:
            break
    if offset < size:
        raise FileShrank(f"shrank while it was read ({size} bytes at open, {offset} read): {path}")
