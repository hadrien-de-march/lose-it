"""Read Claude Code transcripts into calls and limit events (the aggregation: ``claude_usage_burn_aggregate``)."""

from __future__ import annotations

import stat
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

# The aggregation lives in claude_usage_burn_aggregate; re-exported for this module's importers.
from claude_usage_burn_aggregate import Aggregate as Aggregate
from claude_usage_burn_aggregate import aggregate as aggregate
from claude_usage_burn_aggregate import paris_label as paris_label
from claude_usage_burn_aggregate import top_sessions as top_sessions
from claude_usage_burn_fields import (
    LIMIT_SOURCE_KEYS,
    LimitFields,
    MalformedRead,
    RecordFailure,
    count_record,
    extract_limits,
    limit_event,
    list_transcripts,
    present_text,
)
from claude_usage_burn_fields import parse_line_ts as _parse_line_ts  # noqa: F401  (re-exported for its importers)
from claude_usage_burn_kinds import merge_kinds, tool_kinds_of
from claude_usage_burn_line import ModelTest, Seen, Wants, Window, countable_usage, model_name, read_line, usage_block
from claude_usage_burn_model import (
    MTIME_SLACK,
    BurnError,
    Call,
    FileShrank,
    JsonObject,
    LimitEvent,
    NotRegularFile,
    ScanResult,
    open_regular,
    usage_field_counts,
)
from claude_usage_json_prefix import JSON_UNICODE_ESCAPE
from claude_usage_label_json import RECORD_ERRORS, _as_obj  # re-exported for their importers

if TYPE_CHECKING:
    from claude_usage_burn_cache import TranscriptCache
    from claude_usage_burn_line import LineParts

#: Receives each in-window usage record as it is read: its dedupe key and the call it describes.
#: A call's dedupe key: an exact TUPLE of its parts, never a joined string.
CallKey = tuple[str, str, str]
Sink = Callable[[CallKey, Call], None]
#: Sees every line the scan reads, as read: ``(path, line number, raw bytes)``; line 0, no bytes: a file opened.
LineHook = Callable[[Path, int, bytes], None]
LIMIT_KEY_BYTES = tuple(key.encode() for key in LIMIT_SOURCE_KEYS)
#: The cross-run transcript cache, set only by the CLI (``claude_usage_burn_cache.install``); None reads every line.
CACHE: TranscriptCache | None = None


def listing(root: Path, lister: Callable[[Path], list[Path]]) -> list[Path]:
    """The transcripts under ``root`` as ``lister`` finds them, listed ONCE by a run whose cache keeps the listing."""
    return lister(root) if CACHE is None else CACHE.listed(root, lister)


def no_line_hook(path: Path, lineno: int, raw: bytes) -> None:
    """The default ``LineHook``: the line is not looked at again."""


@dataclass(frozen=True)
class Origin:
    """Where a transcript file sits: its project, session, role and (subagent) agent id."""

    project: str
    session: str
    path_role: str  # "main" | "subagent"
    agent: str  # subagent id from the file name; "" for a main file


def classify_path(root: Path, path: Path) -> tuple[str, str, str]:
    """(project, session, role) from a transcript's location under the root."""
    parts = path.relative_to(root).parts
    if len(parts) == 1:
        return "(root)", path.stem, "main"
    project = parts[0]
    if "subagents" in parts[1:-1]:
        return project, parts[1], "subagent"
    if len(parts) == 2:
        return project, path.stem, "main"
    return project, parts[1], "main"


def agent_id_from_path(path: Path) -> str:
    """``agent-abc123.jsonl`` -> ``abc123`` (the id the harness uses for the subagent)."""
    return path.stem.removeprefix("agent-")


def origin_of(root: Path, path: Path) -> Origin:
    project, session, role = classify_path(root, path)
    return Origin(project, session, role, agent_id_from_path(path) if role == "subagent" else "")


@dataclass(frozen=True)
class Bounds:
    """Usage counts only inside [start, end), limit records only inside [limit_since, end); both end at the
    scan's end (the snapshot on the live path)."""

    start: datetime
    end: datetime
    limit_since: datetime
    #: A meter's model test: a usage record whose readable model fails it is not this scan's.
    model: ModelTest = None

    def windows(self, full: bool) -> tuple[Window, Window]:
        """THE (usage, limit) windows a line is judged against: usage only in a full read, limits if not empty."""
        limits = (self.limit_since, self.end) if self.limit_since < self.end else None
        return (self.start, self.end) if full else None, limits


def limit_candidate(line: bytes) -> bool:
    """Whether a line can hold a limit record: the SAME keys the source reader uses (a superset), or a \\u escape."""
    return any(key in line for key in LIMIT_KEY_BYTES) or JSON_UNICODE_ESCAPE in line


def _file_records(
    result: ScanResult,
    path: Path,
    origin: Origin,
    bounds: Bounds,
    full: bool,
    on_line: LineHook,
) -> Iterator[tuple[CallKey, Call]]:
    """Each in-window usage record of one transcript, YIELDED as read: the sink runs outside this generator's I/O
    guard, so a sink error reaches the caller unchanged (never a BurnError)."""
    try:
        if CACHE is not None and on_line is no_line_hook:
            from claude_usage_burn_kept import cached_records  # here: it judges lines through this module

            yield from cached_records(CACHE, result, path, (origin, bounds), full)
            return
        with open_regular(path) as handle:  # never blocks on a FIFO; refuses a non-regular file by name
            on_line(path, 0, b"")
            for lineno, line in enumerate(handle, 1):
                on_line(path, lineno, line)
                if not line.strip(b" \t\r\n"):  # JSON whitespace only; any other byte is decoded
                    continue
                if not full and not limit_candidate(line):
                    continue  # provably no limit source
                result.lines += 1
                record = _isolated_record(result, line, (path, lineno), origin, bounds, full)
                if record is not None:
                    yield record
    except FileShrank as exc:  # truncated while read: a named uncounted failure, the row INCOMPLETE
        count_record(result, [("skipped_malformed", exc)], str(path))
    except OSError as exc:
        raise _read_failure(result, "read", path, exc) from exc


def _read_failure(result: ScanResult, what: str, path: Path, exc: OSError) -> BurnError:
    """``cannot <what> transcript <path>``, naming too the uncounted records and partial tails an earlier file had."""
    noted = result.uncounted() + result.partial_tail
    earlier = f"; earlier, {result.uncounted_report('transcripts')}" if noted else ""
    return BurnError(f"cannot {what} transcript {path}: {exc}{earlier}")


def _isolated_record(result: ScanResult, line: bytes, at: tuple[Path, int], origin: Origin, bounds: Bounds,
                     full: bool, seen: Seen = None) -> tuple[CallKey, Call] | None:
    """ONE record, isolated: anything it raises makes it an uncounted record and the scan goes on; ``at`` is its
    file and line number, sampled when it adds an uncounted record or a partial tail."""
    path, lineno = at
    failures: list[RecordFailure] = []  # every extraction failure of this record; counted ONCE, here
    try:
        record = _scan_line(result, failures, line, at, (origin, bounds, full), seen)
    except RECORD_ERRORS as exc:
        record = None
        failures.append(("skipped_malformed", exc))
    count_record(result, failures, f"{path}:{lineno}")
    return record


def scan(root: Path, window_start: datetime, window_end: datetime, limit_since: datetime,
         on_line: LineHook = no_line_hook, model: ModelTest = None) -> ScanResult:
    """Every transcript that can hold usage in the window or a recent limit record, duplicates merged AS THEY ARE
    READ (one call per key in memory, as before hstack#4565; never a list of every record)."""
    merge = Merge()
    result = read_into(root, window_start, window_end, limit_since, merge.add, on_line, model)
    drop_conflicts(result, [merge])
    result.calls, result.duplicates_merged = merge.calls(), merge.duplicates
    return result


def drop_conflicts(result: ScanResult, merges: Sequence[Merge]) -> None:
    """One call logged under another meter's model, or under two models, is uncounted in every window, once."""
    dropped: set[tuple[str, str]] = set()
    held = {key for merge in merges for key in merge.merged}
    for key in sorted((result.other_meter_keys | {key for merge in merges for key in merge.mixed}) & held):
        for merge in merges:
            merge.merged.pop(key, None)
        dropped |= result.key_sessions.get(key, set())
        count_record(result, [("skipped_bad_usage", ValueError(
            f"call {key[1:]} is also logged under another meter's model (or another model): its meter is unknown"))],
            f"call {key[1]}")
    result.counted_sessions -= dropped - {s for merge in merges for key in merge.merged
                                          for s in result.key_sessions.get(key, set())}


def read_into(root: Path, window_start: datetime, window_end: datetime, limit_since: datetime,
              sink: Sink, on_line: LineHook = no_line_hook, model: ModelTest = None) -> ScanResult:
    """ONE pass over the transcripts into ``ScanResult`` (``calls`` empty), each in-window usage record handed to
    ``sink`` as read. A file modified before ``window_start`` is only searched for limit records (a prefilter that
    never skips a line with a \\u escape); older files are not opened.
    """
    result = ScanResult()
    bounds = Bounds(window_start, window_end, limit_since, model)
    window_floor = (window_start - MTIME_SLACK).timestamp()
    limit_floor = (min(window_start, limit_since) - MTIME_SLACK).timestamp()
    result.listed = listing(root, list_transcripts)  # THE one listing: the label lookup reads it, never lists again
    for path in result.listed:
        try:
            status = path.lstat()  # the entry ITSELF: a symlink is judged by its own type and time
        except OSError as exc:
            raise _read_failure(result, "stat", path, exc) from exc
        mtime = status.st_mtime
        # The AGE decides whether an entry matters, except a symlink's: its own time says nothing of its target,
        # which is never followed, so a link is always named.
        if mtime < limit_floor and not stat.S_ISLNK(status.st_mode):
            continue
        if not stat.S_ISREG(status.st_mode):  # one that matters but cannot be read: named, never dropped
            count_record(result, [("skipped_malformed", NotRegularFile(
                f"not a regular file (mode {stat.filemode(status.st_mode)}): {path}"))], str(path))
            continue
        _read_file(result, root, path, (bounds, mtime >= window_floor), sink, on_line)
    return result


def _read_file(result: ScanResult, root: Path, path: Path, how: tuple[Bounds, bool], sink: Sink,
               on_line: LineHook) -> None:
    """THE per-file accounting of EVERY scan entry point (``read_into``, ``scan_files``; hstack#4565). ``how``: the
    bounds, and whether every line is read (else only the limit records)."""
    bounds, full = how
    result.files_full, result.files_limit_only = result.files_full + full, result.files_limit_only + (not full)
    for record in _file_records(result, path, origin_of(root, path), bounds, full, on_line):
        result.counted_sessions.add((record[1].project, record[1].session))
        result.key_sessions.setdefault(record[0], set()).add((record[1].project, record[1].session))
        sink(*record)


def scan_files(
    root: Path, paths: Sequence[Path], window_start: datetime, window_end: datetime
) -> ScanResult:
    """Read exactly these transcript files (a session drill-down, one subagent poll)."""
    result, merge = ScanResult(), Merge()
    bounds = Bounds(window_start, window_end, window_end)
    result.listed = list(paths)  # these files ARE this scan's listing
    for path in paths:
        _read_file(result, root, path, (bounds, True), merge.add, no_line_hook)
    drop_conflicts(result, [merge])
    result.calls, result.duplicates_merged = merge.calls(), merge.duplicates
    return result


def _scan_line(result: ScanResult, failures: list[RecordFailure], raw: bytes, at: tuple[Path, int],
               how: tuple[Origin, Bounds, bool], seen: Seen = None) -> tuple[CallKey, Call] | None:
    """Step 5 of THE per-line pipeline (``read_line`` runs 1-4): each RELEVANT output's extractor reads the record
    in its OWN try, so a refused value counts only for the output that read it."""
    origin, bounds, full = how
    wants = Wants(*bounds.windows(full), bounds.model, main_path=origin.path_role != "subagent")
    parts = read_line(raw, failures, wants, seen)
    for other in wants.others:
        _note_other(result, other)
    if parts is None:
        return None
    if parts.limits:  # each source in its own try (``extract_limits``)
        _record_limit(result, failures, extract_limits(parts.record, parts.sources), parts.ts, origin)
    return call_of(failures, parts, at, origin)


def call_of(failures: list[RecordFailure], parts: LineParts, at: tuple[Path, int],
            origin: Origin) -> tuple[CallKey, Call] | None:
    """The call a relevant line describes, under its dedupe key; ``at`` is its file and line number."""
    try:
        message = _as_obj(parts.record.get("message")) if parts.usage else None
        if message is None or not countable_usage(message):
            return None
        call = _usage_call(failures, (parts.record, message, parts.shown_usage), parts.ts, origin)
        return None if call is None else (_dedupe_key(message, parts.record, *at), call)
    except MalformedRead as exc:
        failures.append(("skipped_malformed", ValueError(str(exc))))
        return None


def _note_other(result: ScanResult, record: JsonObject) -> None:
    """Another meter's usage record: its call key, read INERTLY, so a call this meter counts too is a conflict."""
    message = _as_obj(record.get("message")) or {}
    try:
        msg_id = present_text(message, "id", "")
        key = ("message", msg_id, present_text(record, "requestId", "")) if msg_id else (
            "uuid", present_text(record, "uuid", ""), "")
    except RECORD_ERRORS:
        return
    if key[1]:
        result.other_meter_keys.add(key)


def _record_limit(result: ScanResult, failures: list[RecordFailure],
                  extracted: list[tuple[str, LimitFields | ValueError]], ts: datetime, origin: Origin) -> None:
    """Each limit source on its OWN: a malformed one is a failure, a valid one still yields its event; the preferred
    event (``quotaLimits`` first) carries every other source's diagnosis."""
    events: list[tuple[str, LimitEvent]] = []
    for name, fields in extracted:
        if isinstance(fields, ValueError):
            failures.append(("skipped_malformed", fields))
            continue
        events.append((name, limit_event(fields, ts, (origin.project, origin.session))))
    if events:
        others = "; ".join(f"{name}: {event.reset_problem}" for name, event in events[1:] if event.reset_problem)
        result.limits.append(replace(events[0][1], other_problems=others))


def _usage_call(failures: list[RecordFailure], read: tuple[JsonObject, JsonObject, str], ts: datetime,
                origin: Origin) -> Call | None:
    """The call this in-window usage record describes, else None (the window was judged in ``read_line``). ``read``:
    the usage part, its message and the usage block as written (``LineParts.shown_usage``, for the diagnostic).

    A ``usage`` that is not an object, an object with none of the known counters, or a counter that is not a
    non-negative integer is a record this scan cannot count: it is counted in ``skipped_bad_usage`` (so the
    reading reports ``uncounted`` records and where the first ones are), never skipped in silence. Before, the
    first two returned nothing and the total read as complete while short (QTP #16355)."""
    obj, message, shown = read
    usage = _as_obj(usage_block(message)[1])
    error: ValueError | None = None
    try:
        counts = None if usage is None else usage_field_counts(usage)
    except ValueError as exc:  # names the field: "usage field input_tokens is not an integer in [0, ...]"
        counts, error = None, exc
    if counts is None:
        failures.append(("skipped_bad_usage", error or ValueError(
            f"usage {shown} is no counter object")))
        return None
    role, agent = _role_of(origin, obj)
    return Call(ts, origin.project, origin.session, role, agent, model_name(message), *counts,
                tool_kinds=tool_kinds_of(message.get("content")))


def _role_of(origin: Origin, obj: JsonObject) -> tuple[str, str]:
    if origin.path_role == "subagent":
        return "subagent", origin.agent
    if obj.get("isSidechain") is True:
        return "subagent", present_text(obj, "agentId", "(sidechain)")
    return "main", ""


def _dedupe_key(message: JsonObject, obj: JsonObject, path: Path, lineno: int) -> CallKey:
    """One API call can be logged on several lines; they share a message/request id. The key is an exact tuple."""
    # Every identifier is ABSENT (its default) or a non-empty text; anything else is a named failure.
    msg_id, req_id = present_text(message, "id", ""), present_text(obj, "requestId", "")
    uuid = present_text(obj, "uuid", "")
    if msg_id:
        return "message", msg_id, req_id
    if uuid:
        return "uuid", uuid, ""
    return "line", str(path), str(lineno)


class Merge:
    """THE duplicate merge, streaming: one call per key (earliest timestamp, maximum counters), counting the
    records merged; ``add`` is a ``Sink``, so memory is one call per key."""

    def __init__(self) -> None:
        self.merged: dict[CallKey, Call] = {}
        self.duplicates = 0
        self.mixed: set[CallKey] = set()  # keys logged under two models, which ``drop_conflicts`` uncounts

    def add(self, key: CallKey, call: Call) -> None:
        previous = self.merged.get(key)
        if previous is not None:
            self.duplicates += 1
            if previous.model != call.model:
                self.mixed.add(key)
            call = Call(min(previous.ts, call.ts), previous.project, previous.session, previous.role, previous.agent,
                        previous.model, max(previous.input, call.input), max(previous.cache_write, call.cache_write),
                        max(previous.cache_read, call.cache_read), max(previous.output, call.output),
                        merge_kinds(previous.tool_kinds, call.tool_kinds))
        self.merged[key] = call

    def calls(self) -> list[Call]:
        return sorted(self.merged.values(), key=lambda c: (c.ts, c.project, c.session))
