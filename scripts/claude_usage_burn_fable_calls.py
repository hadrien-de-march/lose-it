"""The Fable calls of a week of transcripts, each byte searched once (QuantTradingPoule#21927).

The server gives no figure for Fable's own weekly limit, so its use is counted from the transcripts, 16 GB for one
week of one machine (measured 2026-12-26). A small file (``state_file``) keeps, per transcript, how far it was searched
and the Fable calls found there. A run searches only what was appended since, so its answer is always as of now: the
kept part holds calls with their own instants, never a percent that ages.

* Only a line that names a Fable model is decoded, by the scan's own reader (``_isolated_record``).
* A kept part is used only while the transcript still starts with it (``anchors``); else that transcript is read again.
* A deadline stops the search between two blocks. What was read is kept, and the next run goes on from there.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from hashlib import blake2b
from pathlib import Path

from atomic_write import atomic_write_text
from claude_usage_burn_cache_entry import Row
from claude_usage_burn_cache_lines import anchors, micros
from claude_usage_burn_calib import WEEK
from claude_usage_burn_fields import list_transcripts
from claude_usage_burn_kept import EVER, CallKeeper
from claude_usage_burn_model import MTIME_SLACK, BurnError, FileShrank, ScanResult, open_regular
from claude_usage_burn_scan import Bounds, Merge, _isolated_record, origin_of
from claude_usage_burn_split import split_state_file, state_lock

#: Part of the file's name: raise it when a kept entry no longer means what the code reads in it.
FORMAT = 1
#: A line that can hold a Fable answer: its model as written, or one written with an escape. Text quoted inside a
#: message has its quotes escaped, so it does not match.
NAMES_FABLE = re.compile(rb'"model"[ \t]*:[ \t]*"[^"\n]*(?:[Ff][Aa][Bb][Ll][Ee]|\\u)')
BLOCK = 8 << 20
ALL_TIME = Bounds(*EVER, EVER[1], lambda model: "fable" in model.lower())


@dataclass
class Searched:
    """One transcript: its identity when it was read, the end of its last complete line read, and its Fable calls."""

    identity: list[int] = field(default_factory=list)  # inode, size, mtime in ns
    consumed: int = 0
    marks: list[str] = field(default_factory=list)
    calls: list[tuple[int, Row]] = field(default_factory=list)  # (instant, ``CallKeeper.restore``'s row)
    uncounted: int = 0
    first: str = ""  # where the first uncounted line is, and why


@dataclass
class Found:
    """What one run knows: the calls by key, and every reason they are not all of them."""

    merge: Merge
    missing: list[str]


class Late(Exception):
    """The deadline came before every transcript of the week was read."""


def note(what: str) -> None:
    print(f"claude_usage_burn: Fable calls: {what}", file=sys.stderr)


def state_file(root: Path) -> Path:
    """Beside the pool split the Agent gate reads; one file per transcript root."""
    name = blake2b(os.fsencode(str(root)), digest_size=6).hexdigest()
    return split_state_file().with_name(f"fable-calls-v{FORMAT}-{name}.json")


def _entry(raw: object) -> Searched:
    """A kept entry, every field checked: a wrong one raises, and its transcript is read again."""
    if not isinstance(raw, dict):
        raise ValueError("it is no object")
    entry = Searched([int(part) for part in raw["identity"]], int(raw["consumed"]), [str(m) for m in raw["marks"]],
                     [(int(at), list(row)) for at, row in raw["calls"]], int(raw["uncounted"]), str(raw["first"]))
    if entry.consumed < 0:
        raise ValueError(f"it was read up to byte {entry.consumed}")
    _restore(entry, Path(), Path("any.jsonl"))
    return entry


def load(path: Path) -> dict[str, Searched]:
    """The kept entries. A file or an entry that cannot be read is said, and what it held is read again."""
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("it is no object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        note(f"{path} cannot be used ({type(exc).__name__}: {exc}); every transcript of the week is read again")
        return {}
    kept: dict[str, Searched] = {}
    for name, entry in raw.items():
        try:
            kept[name] = _entry(entry)
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            note(f"{path}: the entry of {name} cannot be used ({type(exc).__name__}: {exc}); it is read again")
    return kept


def save(path: Path, changed: dict[str, Searched], recent: set[str]) -> None:
    """Put ``changed`` in the file under its lock, whole or not at all, and drop the transcripts not in ``recent``.
    Another run's entries stay. A failure is said: the next run then reads those transcripts again."""
    try:
        with state_lock(path) as held:
            if not held:
                note(f"{path} stayed locked by another run; what was read now is not kept")
                return
            entries = {**load(path), **changed}
            document = {name: asdict(entry) for name, entry in entries.items() if name in recent}
            atomic_write_text(path, json.dumps(document))
    except OSError as exc:
        note(f"{path} cannot be written ({type(exc).__name__}: {exc}); what was read now is not kept")


def take_lines(entry: Searched, merge: Merge, lines: bytes, end: int, at: tuple[Path, Path]) -> None:
    """The Fable calls of the complete lines ``lines[:end]``, into ``merge``; a line that cannot be counted is noted."""
    root, path = at
    done = 0
    for found in NAMES_FABLE.finditer(lines, 0, end):
        if found.start() < done:
            continue  # its line was read for an earlier match
        start, done = lines.rfind(b"\n", 0, found.start()) + 1, lines.index(b"\n", found.start()) + 1
        result, byte = ScanResult(), entry.consumed + start
        record = _isolated_record(result, lines[start:done], (path, byte), origin_of(root, path), ALL_TIME, True)
        if record is not None:
            merge.add(*record)
        if result.uncounted():
            entry.uncounted += result.uncounted()
            entry.first = entry.first or f"{path}, byte {byte}: {result.first_error}"


#: What ``search`` does with the complete lines it reads: ``take_lines``, or a test's own.
Take = Callable[[Searched, Merge, bytes, int, tuple[Path, Path]], None]


def _restore(entry: Searched, root: Path, path: Path, merge: Merge | None = None) -> Merge:
    """The kept calls of ``path``, into ``merge`` when it is given."""
    merge, keeper = Merge() if merge is None else merge, CallKeeper(path, origin_of(root, path))
    for at, row in entry.calls:
        merge.add(*keeper.restore(at, row))
    return merge


def _rows(merge: Merge) -> list[tuple[int, Row]]:
    return [(micros(call.ts), [0, *key, call.model, call.input, call.cache_write, call.cache_read, call.output,
                               call.role, call.agent]) for key, call in merge.merged.items()]


def search(root: Path, path: Path, kept: Searched | None, deadline: float,
           take: Take = take_lines) -> tuple[Searched, bool]:
    """(``path``'s entry with what was appended since ``kept``, whether its end was reached before ``deadline``).
    ``take`` receives the bytes read after ``kept``, up to the end of a complete line."""
    with open_regular(path) as opened:
        handle, info = opened.handle, os.fstat(opened.handle.fileno())
        usable = kept is not None and list(anchors(handle.fileno(), kept.consumed)) == kept.marks
        if kept is not None and not usable:
            note(f"{path} no longer starts with what was read of it; it is read again from its first byte")
        entry = kept if kept is not None and usable else Searched()
        merge, rest, ended = _restore(entry, root, path), b"", False
        handle.seek(entry.consumed)
        while not ended and time.monotonic() < deadline:
            block = handle.read(BLOCK)
            rest, ended = rest + block, not block
            end = rest.rfind(b"\n") + 1
            take(entry, merge, rest, end, (root, path))
            entry.consumed, rest = entry.consumed + end, rest[end:]
        if ended and entry.consumed + len(rest) < info.st_size:
            raise FileShrank(f"it was cut while it was read: {path}")
        entry.calls, entry.marks = _rows(merge), list(anchors(handle.fileno(), entry.consumed))
        entry.identity = [info.st_ino, info.st_size, info.st_mtime_ns] if ended else []
    return entry, ended


def recent_transcripts(root: Path, now: float) -> list[tuple[Path, os.stat_result]]:
    """Every transcript written in the last week; an older one holds no call of it. A symbolic link always counts:
    its own time says nothing of the file it names."""
    floor = now - (WEEK + MTIME_SLACK) / timedelta(seconds=1)
    listed = [(path, path.lstat()) for path in list_transcripts(root)]
    return [(path, info) for path, info in listed if info.st_mtime >= floor or stat.S_ISLNK(info.st_mode)]


def _current(root: Path, at: tuple[Path, os.stat_result], entries: tuple[dict[str, Searched], dict[str, Searched]],
             deadline: float) -> Searched:
    """The entry of one transcript as it is now: the kept one when nothing changed, else one brought up to its end and
    put in ``changed``. ``Late`` when the deadline comes first."""
    (path, info), (kept, changed) = at, entries
    if time.monotonic() >= deadline:  # a kept entry too: its calls are still to be restored and joined
        raise Late
    entry = kept.get(str(path))
    if entry is not None and entry.identity == [info.st_ino, info.st_size, info.st_mtime_ns]:
        return entry
    entry, ended = search(root, path, entry, deadline)
    changed[str(path)] = entry
    if not ended:
        raise Late
    return entry


def fable_calls(root: Path, now: float, deadline: float) -> Found:
    """Every Fable call under ``root`` in the transcripts of the last week, as of now, and what is missing from them.
    ``deadline`` is an instant of ``time.monotonic``."""
    try:
        recent = recent_transcripts(root, now)
    except OSError as exc:
        raise BurnError(f"cannot list the transcripts under {root}: {exc}") from exc
    where, found = state_file(root), Found(Merge(), [])
    changed: dict[str, Searched] = {}
    entries = load(where), changed
    for done, (path, info) in enumerate(recent):
        try:
            _join(found, _current(root, (path, info), entries, deadline), root, path)
        except Late:  # why: it is the answer's own reason, told by every caller
            found.missing.append(f"the time limit came when {done} of the week's {len(recent)} transcripts were read; "
                                 "what was read is kept, and the next launch or `report` goes on from there")
            break
        except OSError as exc:  # NotRegularFile and FileShrank too: named, and the other transcripts are read
            found.missing.append(f"cannot read {path}: {type(exc).__name__}: {exc}")
    if changed:
        save(where, changed, {str(path) for path, _ in recent})
    return found


def _join(found: Found, entry: Searched, root: Path, path: Path) -> None:
    """One transcript's calls into the whole: a call two transcripts hold (a resumed session) is one call."""
    if entry.uncounted:
        found.missing.append(f"{entry.uncounted} line(s) naming a Fable model could not be counted, the first at "
                             f"{entry.first}")
    _restore(entry, root, path, found.merge)


def keep_current(root: Path, seconds: float) -> None:
    """``report``'s part: move the kept file on for the Agent gate, for ``seconds`` at most. It prints no figure and
    fails no report; what stops it is one stderr line."""
    try:
        found = fable_calls(root, time.time(), time.monotonic() + seconds)
    except BurnError as exc:
        note(str(exc))
        return
    for reason in found.missing:
        note(reason)
