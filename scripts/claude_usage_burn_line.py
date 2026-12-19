"""THE per-line pipeline of the usage scan, in ONE fixed order (``read_line``): 1. inert decode; 2. the record type;
3. the timestamp, only if the line could feed a requested output; 4. relevance per output; 5. in the caller, each
RELEVANT output's extractor reads the line, so a refused value counts only for the extractor that reads it."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from datetime import datetime

from claude_usage_burn_fields import API_ERROR_PARAMS, QUOTA_LIMITS, RecordFailure, extract_limits, parse_line_ts
from claude_usage_burn_kinds import argument_keys
from claude_usage_burn_model import SYNTHETIC_MODEL, USAGE_COUNTERS, JsonObject, bounded_repr
from claude_usage_json_prefix import NonJson, is_partial_tail
from claude_usage_label_json import (
    RECORD_ERRORS,
    RESOLUTION_CAP,
    Duplicated,
    MalformedRead,
    ReadObject,
    _as_obj,
    inert_json,
    read_value,
    resolutions,
)

#: The only record type that carries usage or a limit source.
CARRIER_TYPE = "assistant"
#: A requested window [start, end); None: that output is not requested for this line.
Window = tuple[datetime, datetime] | None
#: A meter's model test (None: every model is the scan's).
ModelTest = Callable[[str], bool] | None


@dataclass(frozen=True)
class Wants:
    """What the scan requests of a line: the usage window (None in a limit-only file) and the limit window (None
    for an empty limit interval)."""

    usage: Window
    limits: Window
    model: ModelTest = None
    others: list[JsonObject] = field(default_factory=list)  # usage records the model test rejected
    sources: tuple[str, ...] | None = None  # the limit sources a line can feed (None: both)
    main_path: bool = True  # a main transcript (a subagent's role comes from its path)


@dataclass(frozen=True)
class LineParts:
    """A relevant line: its instant, whether each output is RELEVANT, and the record its extractors read through."""

    ts: datetime
    usage: bool
    limits: bool
    record: ReadObject
    #: The usage block as the line WROTE it (numbers as their text), for a diagnostic.
    shown_usage: str = ""
    sources: tuple[str, ...] | None = None  # the limit sources to read (None: both)


#: Sees each record step 1 decoded with no failure, before steps 2-4 read it (the cross-run line cache classifies it
#: there, so a cold read decodes every line once: ``claude_usage_burn_cache``).
Seen = Callable[[JsonObject], None] | None


def read_line(raw: bytes, failures: list[RecordFailure], wants: Wants, seen: Seen = None) -> LineParts | None:
    """Steps 1-4 for one line, each failure into ``failures``; a duplicated key's readings are resolved per group,
    and only the outputs and sources a reading could feed are read as written."""
    record = decoded(raw, failures, inert_json)  # 1
    if record is None:
        return None
    if seen is not None and not failures:
        seen(record)
    feeds = {name: _group_feeds(name, fields, failures, wants) for name, fields in _groups(record, wants).items()}
    if all(feed is None for feed in feeds.values()):  # no group holds a duplicate: the record as written
        return _read_record(record, failures, wants)
    sources = tuple(key for key in _LIMIT_SOURCES if key in feeds and feeds[key] is not False)
    wants = replace(wants, usage=wants.usage if feeds["call"] is not False else None,
                    limits=wants.limits if sources else None, sources=sources)
    return _read_record(record, failures, wants) if wants.usage or wants.limits else None


_LIMIT_SOURCES = (QUOTA_LIMITS, API_ERROR_PARAMS)


def _groups(record: JsonObject, wants: Wants) -> dict[str, JsonObject]:
    """The fields each output reads: the call's (``isSidechain``, ``agentId`` only where ``_role_of`` reads them)
    and each limit source's."""
    base = {key: record[key] for key in ("type", "timestamp") if key in record}
    call = base | {key: record[key] for key in ("requestId", "uuid") if key in record}
    if wants.main_path and "isSidechain" in record:
        call["isSidechain"] = record["isSidechain"]
        if "agentId" in record and any(one is True for one in _values(record["isSidechain"])):
            call["agentId"] = record["agentId"]
    if "message" in record:
        call["message"] = _message_fields(record["message"])
    return {"call": call} | {key: base | {key: record[key]} for key in _LIMIT_SOURCES if key in record}


def _group_feeds(name: str, fields: JsonObject, failures: list[RecordFailure], wants: Wants) -> bool | None:
    """None without a duplicate; else whether ANY reading could feed the group's output. Past the cap: a failure."""
    readings = resolutions(fields)
    if readings is not None and len(readings) == 1 and readings[0] is fields:
        return None
    if readings is None:
        if (wants.usage if name == "call" else wants.limits) is not None:
            problem = f"{name}: duplicated keys with more than {RESOLUTION_CAP} readings"
            failures.append(("skipped_malformed", ValueError(problem)))
        return False
    only = replace(wants, limits=None) if name == "call" else replace(wants, usage=None)
    return any([_feeds(reading, only) for reading in readings])


def _message_fields(message: object) -> object:
    """The message fields the call reads, every reading kept so the cap counts them: of the usage block its
    counters, of the content what ``tool_kinds_of`` reads."""
    if isinstance(message, Duplicated):
        return Duplicated(*[_message_fields(value) for value in message.values])
    found = _as_obj(message)
    if found is None:
        return message
    kept = {key: found[key] for key in ("id", "model") if key in found}
    if "content" in found:
        kept["content"] = _blocks(found["content"])
    return kept | ({"usage": _picked(found["usage"], USAGE_COUNTERS)} if "usage" in found else {})


def _blocks(content: object) -> object:
    """A content as ``tool_kinds_of`` reads it: each block's type and, for a tool_use reading, its name and an
    argument tool's own keys."""
    if isinstance(content, Duplicated):
        return Duplicated(*[_blocks(value) for value in content.values])
    return [_block(block) for block in content] if isinstance(content, list) else True


def _block(block: object) -> object:
    found = _as_obj(block)
    if found is None or "tool_use" not in _values(found.get("type")):
        return True if found is None else {key: found[key] for key in ("type",) if key in found}
    keys = {key for name in _values(found.get("name")) if isinstance(name, str) for key in argument_keys(name)}
    part = {key: found[key] for key in ("type", "name") if key in found}
    return part | ({"input": _picked(found["input"], keys)} if keys and "input" in found else {})


def _values(value: object) -> list[object]:
    return list(value.values) if isinstance(value, Duplicated) else [value]


def _picked(value: object, keys: Collection[str]) -> object:
    """``value``'s ``keys``, every reading kept; True when it is no object (nothing in it is read)."""
    if isinstance(value, Duplicated):
        return Duplicated(*[_picked(one, keys) for one in value.values])
    found = _as_obj(value)
    return True if found is None else {key: found[key] for key in keys if key in found}


def _feeds(reading: JsonObject, wants: Wants) -> bool:
    probe: list[RecordFailure] = []
    return _read_record(reading, probe, wants) is not None or bool(probe)


def _read_record(record: JsonObject, failures: list[RecordFailure], wants: Wants) -> LineParts | None:
    """Steps 2-4 for one decoded record."""
    if not _carrier(record, failures, wants):  # 2
        return None
    carries = wants.usage is not None and _could_carry_usage(record)
    could = (carries and _usage_relevant(record, wants),
             wants.limits is not None and bool(extract_limits(record, wants.sources)))
    if carries and not could[0]:
        _note_other_meter(record, wants)
    if not any(could):
        return None
    ts = record_ts(record, failures)  # 3
    if ts is None:
        return None
    usage, limits = could[0] and _inside(ts, wants.usage), could[1] and _inside(ts, wants.limits)  # 4
    if usage and wants.model is not None and not isinstance(_model_of(record), str):
        # A meter scan cannot place usage with no readable model: uncounted, never guessed.
        failures.append(("skipped_bad_usage", ValueError("message.model absent or unreadable: its meter is unknown")))
        usage = False
    if not usage and not limits:
        return None
    return LineParts(ts, usage, limits, ReadObject(record, "record"), _shown_usage(record), wants.sources)


def _note_other_meter(record: JsonObject, wants: Wants) -> None:
    """Another meter's call, for the scan's conflict check (its key read inertly), only when its
    instant is READABLE and inside the usage window; an unreadable one stays unrelated."""
    try:
        ts = record_ts(record, [])
    except RECORD_ERRORS:
        return
    if ts is not None and _inside(ts, wants.usage):
        wants.others.append(record)


def _shown_usage(record: JsonObject) -> str:
    """The record's ``message.usage`` as written (numbers as their text), bounded, for a diagnostic."""
    message = _as_obj(record.get("message"))
    return bounded_repr(None if message is None else message.get("usage"))


def _carrier(record: JsonObject, failures: list[RecordFailure], wants: Wants) -> bool:
    """Whether the record's type can carry usage or a limit; an unreadable type is malformed only when the record
    could carry a REQUESTED output."""
    kind = record.get("type")
    if isinstance(kind, NonJson):
        if _could_feed(record, wants):
            failures.append(("skipped_malformed", ValueError(f"type {kind.problem}")))
        if wants.usage is not None and _could_carry_usage(record) and not _usage_relevant(record, wants):
            _note_other_meter(record, wants)
        return False
    return kind == CARRIER_TYPE


def _could_feed(record: JsonObject, wants: Wants) -> bool:
    """Whether a record of unknown type could feed a requested output: a usage block or a limit, at an instant
    inside its window or unreadable (an old call is no failure)."""
    usage = _usage_relevant(record, wants)
    limits = wants.limits is not None and bool(extract_limits(record, wants.sources))
    if not (usage or limits):
        return False
    try:
        ts = record_ts(record, [])
    except RECORD_ERRORS:
        return True
    return ts is None or (usage and _inside(ts, wants.usage)) or (limits and _inside(ts, wants.limits))


def _usage_relevant(record: JsonObject, wants: Wants) -> bool:
    """THE usage relevance of a record, whatever its type reads as: a usage window, a countable or unreadable
    message, and a model that could be the meter's."""
    return wants.usage is not None and _could_carry_usage(record) and _could_be_the_meters(record, wants.model)


def _could_carry_usage(record: JsonObject) -> bool:
    """A countable usage block in the message, or a ``message`` that cannot be read and so could hold one."""
    message = record.get("message")
    if isinstance(message, NonJson):
        return True
    found = _as_obj(message)
    return found is not None and countable_usage(found)


def _could_be_the_meters(record: JsonObject, model: ModelTest) -> bool:
    """Whether a usage record could belong to the scan's meter: a READABLE model failing the test never does; an
    absent or unreadable one could, so its failures still count."""
    name = _model_of(record)
    return model is None or not isinstance(name, str) or model(name)


def _model_of(record: JsonObject) -> object:
    """The record's model name; None when absent, unreadable or blank (``""`` was excluded)."""
    message = _as_obj(record.get("message"))
    name = message.get("model") if message is not None else None
    return name if not isinstance(name, str) or name.strip() else None


def _inside(ts: datetime, window: Window) -> bool:
    return window is not None and window[0] <= ts < window[1]


def record_ts(obj: JsonObject, failures: list[RecordFailure]) -> datetime | None:
    """The record's UTC timestamp (via ``read_value``); else None, its failure with its OWN cause."""
    errors: list[BaseException] = []
    try:
        value = read_value(obj.get("timestamp"), "record.timestamp")
    except MalformedRead as exc:
        failures.append(("skipped_bad_timestamp", exc))
        return None
    ts = parse_line_ts(value, errors)
    if ts is None:
        failures.append(("skipped_bad_timestamp", errors[0] if errors else ValueError(
            f"timestamp {bounded_repr(value)}: absent, not text or no UTC offset")))
    return ts


def decoded(raw: bytes, failures: list[RecordFailure], decode: Callable[[bytes], object]) -> JsonObject | None:
    """The object under ``decode``; else a malformed line or a partial tail."""
    error: BaseException | None = None
    try:
        loaded: object = decode(raw)
    except (ValueError, RecursionError) as exc:  # JSONDecodeError, UnicodeDecodeError, a deeply nested record
        loaded, error = None, exc
    obj = _as_obj(loaded)
    if obj is None:
        if not is_partial_tail(raw):
            failures.append(("skipped_malformed", error or ValueError(
                f"the line is JSON but not an object: {bounded_repr(loaded)}")))
        else:
            failures.append(("partial_tail", ValueError("a partial tail")))
    return obj


def usage_block(message: JsonObject) -> tuple[bool, object]:
    """THE usage extractor's notion of a usage block: whether the message carries one, and its raw value."""
    return "usage" in message, message.get("usage")


def model_name(message: JsonObject) -> str:
    model = message.get("model")
    return model if isinstance(model, str) and model else "unknown"


def countable_usage(message: JsonObject) -> bool:
    """Whether the usage extractor would produce a COUNTABLE call (a usage block, a non-synthetic model)."""
    return usage_block(message)[0] and model_name(message) != SYNTHETIC_MODEL
