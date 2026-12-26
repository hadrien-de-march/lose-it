"""What the transcript cache keeps of a line beside its verdict: the call it describes, and a session's names.

A verdict alone (``claude_usage_burn_cache``) still sends every call of the window back to the decoder, and one gauge
scans the same transcripts up to four times: the session, the account over the window, and the use since the last
reading of each weekly limit. Here the call itself is kept, taken from the record the first read decoded, by the scan's
own extractors, so a later read of ANY window decodes only the lines appended since.

A line is kept as a call only when its outcome does not depend on what is asked: no limit source, no failure. Any other
line is read and judged again. A model test (a weekly reading of one family) also notes the calls of the OTHER models,
so such a scan reads its lines as before.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from claude_usage_burn_cache_entry import Entry, Row
from claude_usage_burn_cache_lines import classify, instant
from claude_usage_burn_fields import MalformedRead, RecordFailure
from claude_usage_burn_labels import NameFound, name_line
from claude_usage_burn_line import Seen, Wants, _read_record
from claude_usage_burn_model import Call, JsonObject, ScanResult
from claude_usage_burn_scan import Bounds, CallKey, Origin, _isolated_record, call_of, limit_candidate
from claude_usage_label_json import RECORD_ERRORS

if TYPE_CHECKING:
    from claude_usage_burn_cache import TranscriptCache

#: Every instant: what a record gives whatever window is asked.
EVER = (datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC))


class CallKeeper:
    """Turns one transcript's decoded records into kept rows, and kept rows back into the scan's records."""

    def __init__(self, path: Path, origin: Origin, replays: bool = True) -> None:
        self.path, self.origin, self.replays = path, origin, replays
        self.role = origin.path_role
        self.entry: Entry | None = None  # what the last read kept, set by ``TranscriptCache.records``

    def row(self, record: JsonObject, lineno: int) -> Row | None:
        """The call ``record`` describes in every window, as a row; an EMPTY row when it describes nothing in any;
        None when the line must be judged again."""
        failures: list[RecordFailure] = []
        try:
            parts = _read_record(record, failures, Wants(EVER, EVER, main_path=self.role != "subagent"))
            if parts is None:
                return None if failures else []
            found = None if parts.limits else call_of(failures, parts, (self.path, lineno), self.origin)
        except (*RECORD_ERRORS, MalformedRead):  # why: None sends the line back to the scan, which records the error
            return None
        if failures or found is None:
            return None
        key, call = found
        return [lineno, *key, call.model, call.input, call.cache_write, call.cache_read, call.output, call.role,
                call.agent, *call.tool_kinds]

    def restore(self, moment: int, row: Row) -> tuple[CallKey, Call]:
        """The record the scan would yield for the line of ``row``, at the instant ``moment``."""
        kind, first, second, model = (str(value) for value in row[1:5])
        given, written, reused, output = (int(value) for value in row[5:9])
        role, agent, *tools = (str(value) for value in row[9:])
        return (kind, first, second), Call(instant(moment), self.origin.project, self.origin.session, role, agent,
                                           model, given, written, reused, output, tuple(tools))

    def name(self, entry: Entry, raw: bytes, lineno: int, record: JsonObject | None = None) -> None:
        """A main transcript's complete line applied to the kept names of its session; ``record``: the line decoded."""
        if self.role == "main":
            name_line(entry.names, entry.name_fails, raw, f"transcript {self.path}:{lineno}", entry.name_marks,
                      record)


def cached_records(cache: TranscriptCache, result: ScanResult, path: Path, where: tuple[Origin, Bounds],
                   full: bool) -> Iterator[tuple[CallKey, Call]]:
    """The scan's read of one transcript through the cross-run cache: the same lines judged the same way, those it
    proves cannot feed this scan only counted, the calls it kept given back without a second decoding."""
    origin, bounds = where

    def judge(line: bytes, lineno: int, seen: Seen) -> tuple[CallKey, Call] | None:
        result.lines += 1
        return _isolated_record(result, line, (path, lineno), origin, bounds, full, seen)

    def skipped(count: int) -> None:
        result.lines += count

    keeper = CallKeeper(path, origin, replays=bounds.model is None)
    yield from cache.records(path, full, bounds.windows(full), limit_candidate, judge, skipped, keeper)


def transcript_names(cache: TranscriptCache, path: Path) -> NameFound | None:
    """``claude_usage_burn_labels.transcript_name_fails`` from the kept names, reading only what was appended since;
    None when the file is missing, so the caller tells an optional path from a listed one. Any other failed read is the
    result's one named failure: a second read that succeeds would hide it."""
    tail: list[tuple[bytes, int]] = []

    def read(raw: bytes, lineno: int, seen: Seen) -> tuple[CallKey, Call] | None:
        if raw.endswith(b"\n"):
            classify(raw, seen)
        else:
            tail.append((raw, lineno))  # still being written: read at every run, never kept
        return None

    keeper = CallKeeper(path, Origin("", "", "main", ""))
    try:
        for _ in cache.records(path, True, (None, None), limit_candidate, read, lambda count: None, keeper):
            pass
    except FileNotFoundError:  # why: only the caller knows whether this path had to exist
        return None
    except OSError as exc:
        return {}, [("", f"transcript {path}: {type(exc).__name__}: {exc}")]
    if keeper.entry is None:
        return None
    names, fails, marks = dict(keeper.entry.names), list(keeper.entry.name_fails), dict(keeper.entry.name_marks)
    for raw, lineno in tail:
        name_line(names, fails, raw, f"transcript {path}:{lineno}", marks)
    return names, fails
