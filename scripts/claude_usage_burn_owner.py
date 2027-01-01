"""Whose tokens they are: the calls of ONE account among this machine's transcripts.

Claude Code writes the login of a session on its ``bridge-session`` lines (``ownerAccountUuid``), again after each
change of login; a subagent's own file names none. So a call belongs to the last account its SESSION named before it,
or to the first one named after it. Measured 2026-12-23: one week of one machine held four accounts, and 99.5 % of the
tokens found their account this way.
"""

from __future__ import annotations

import json
import os
import tempfile
from bisect import bisect_left
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from hashlib import blake2b
from pathlib import Path
from typing import BinaryIO

import claude_usage_burn_scan as scan
from claude_usage_burn_cache import OWNERS_PREFIX, anchors, note
from claude_usage_burn_model import BurnError, Call

MARK = b'"ownerAccountUuid"'
STAMP = b'"timestamp"'
#: How many lines naming a time are held before the last time among them is read: decoding each line of a large session
#: would take minutes.
STAMPED_LINES = 32
#: Part of each kept file's name. A new value has every session read in full again, so no login time that an older
#: rule placed wrongly stays in use.
KEPT_RULE = b"2:"
Timeline = list[tuple[float, str]]


def _field(raw: bytes, name: str) -> str:
    """A text field of a transcript line, or ``""``: a torn or malformed line is the scan's to report, not ours."""
    try:
        record: object = json.loads(raw)
    except ValueError:
        return ""
    value = record.get(name) if isinstance(record, dict) else None
    return value if isinstance(value, str) else ""


def _instant(raw: bytes) -> float | None:
    try:
        return datetime.fromisoformat(_field(raw, "timestamp").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Kept:
    """What is known of one transcript up to byte ``consumed``: its login changes and the time of its last line."""

    consumed: int = 0
    found: Timeline = field(default_factory=list)
    last: float | None = None
    marks: list[str] = field(default_factory=list)  # the digests of both ends of the read part (``anchors``)


def _kept_file(path: Path) -> Path | None:
    """Where ``path``'s logins are kept: in the scan's own cache directory, nowhere while that cache is off."""
    name = f"{OWNERS_PREFIX}{blake2b(KEPT_RULE + os.fsencode(str(path)), digest_size=16).hexdigest()}.json"
    return None if scan.CACHE is None else scan.CACHE.directory / name


def _load(where: Path | None, fd: int) -> Kept:
    """The kept part when the transcript still starts with it, else nothing: the file is then read in full."""
    if where is None:
        return Kept()
    try:
        raw = json.loads(where.read_bytes())
        kept = Kept(int(raw["consumed"]), [(float(at), str(owner)) for at, owner in raw["found"]],
                    None if raw["last"] is None else float(raw["last"]), [str(mark) for mark in raw["marks"]])
    except FileNotFoundError:
        return Kept()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        note(f"the kept logins {where} are ignored and rebuilt by a full read ({type(exc).__name__}: {exc})")
        return Kept()
    fits = os.fstat(fd).st_size >= kept.consumed and list(anchors(fd, kept.consumed)) == kept.marks
    return kept if fits else Kept()


def _save(where: Path, kept: Kept) -> None:
    """Atomic, and only ever a time saver: a failure is said and the next read is a full one."""
    try:
        handle, temporary = tempfile.mkstemp(prefix=where.stem, suffix=".tmp", dir=where.parent)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(asdict(kept), out)
        os.replace(temporary, where)
    except OSError as exc:
        note(f"the logins could not be kept in {where} ({type(exc).__name__}: {exc})")


def _last_instant(stamped: list[bytes], known: float | None) -> float | None:
    """The time of the last of ``stamped`` that has one of its own, else ``known``: a ``file-history-snapshot`` line
    holds its time only inside its snapshot, so the line above it is asked."""
    return next((at for raw in reversed(stamped) if (at := _instant(raw)) is not None), known)


def _advance(handle: BinaryIO, kept: Kept) -> None:
    """Read the complete lines after ``kept.consumed`` into ``kept``; a line still being written waits."""
    handle.seek(kept.consumed)
    stamped: list[bytes] = []
    for raw in handle:
        if not raw.endswith(b"\n"):
            break
        kept.consumed += len(raw)
        if MARK in raw and (owner := _field(raw, "ownerAccountUuid")):
            if not kept.found or kept.found[-1][1] != owner:
                at = _last_instant(stamped, kept.last)
                kept.found.append((at if at is not None else (kept.found[-1][0] if kept.found else 0.0), owner))
        elif STAMP in raw:
            if len(stamped) == STAMPED_LINES:
                kept.last = _last_instant(stamped, kept.last)
                stamped.clear()
            stamped.append(raw)
    kept.last = _last_instant(stamped, kept.last)


def timeline(path: Path, *, advance: Callable[[BinaryIO, Kept], None] = _advance) -> Timeline:
    """(from when, account id) at each change of login of one session. An owner line carries no time of its own: it
    takes that of the last line before it that has one, which was still the earlier login's, and the first owner also
    covers everything above it. A session of several hundred MB is read once; after that, only what it added."""
    where = _kept_file(path)
    try:
        with path.open("rb") as handle:
            kept = _load(where, handle.fileno())
            start = kept.consumed
            advance(handle, kept)
            if where is not None and kept.consumed > start:
                kept.marks = list(anchors(handle.fileno(), kept.consumed))
                _save(where, kept)
            elif where is not None and start:
                os.utime(where)  # used, nothing added: kept from pruning
    except OSError as exc:
        raise BurnError(f"cannot read the account of the session in {path}: {exc}") from exc
    return kept.found


def own_calls(
    calls: Iterable[Call], root: Path, account: str, name_of: Callable[[str], str]
) -> tuple[list[Call], int, int]:
    """(the calls of ``account``, how many were another account's, how many of the kept ones name no account).

    A call whose session names no account is KEPT and counted, so the caller can say so."""
    timelines: dict[tuple[str, str], Timeline] = {}
    kept: list[Call] = []
    others = unnamed = 0
    for call in calls:
        key = (call.project, call.session)
        if key not in timelines:
            path = root / call.project / f"{call.session}.jsonl"
            timelines[key] = timeline(path) if path.is_file() else []
        owners = timelines[key]
        if not owners:
            unnamed += 1
        elif name_of(owners[max(bisect_left(owners, (call.ts.timestamp(), "")) - 1, 0)][1]) != account:
            others += 1
            continue
        kept.append(call)
    return kept, others, unnamed
