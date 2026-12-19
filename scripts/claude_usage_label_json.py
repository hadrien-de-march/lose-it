"""The decode of a label source with NO number conversion (hstack#4565): a number stays its text (``RawNumber``)
until ``label_record`` checks it, so it raises nothing but a ValueError, a named failure."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from claude_usage_burn_fields import MalformedRead as MalformedRead
from claude_usage_burn_fields import present_text
from claude_usage_burn_model import LABEL_MAX, JsonObject, bounded_repr, open_regular
from claude_usage_json_prefix import (
    JSON_INT_DIGITS,
    MAX_JSON_DEPTH,
    NonJson,
    TooDeep,
    nesting_exceeds,
    refuse_non_json,
    strict_utf8,
)
from claude_usage_lazy_read import Duplicated as Duplicated  # defined beside the walk that judges it
from claude_usage_lazy_read import RawNumber, strict_value
from claude_usage_lazy_read import ReadList as ReadList  # the lazy readers, kept importable from here
from claude_usage_lazy_read import ReadObject as ReadObject
from claude_usage_lazy_read import check_number as check_number
from claude_usage_lazy_read import read_value as read_value

# DUPLICATE-KEY CONTRACT (OPERATOR RULING 2026-11-19, DECIDED on hstack#4580: "Declare a dup-key contract"). A
# duplicated key is judged per reading (``resolutions``: each value, none picked) in the usage scan, per group (the
# call, each limit source), and in a name line's type or a metadata sessionId when every value is a text. Every
# other duplicated shape (a non-text value there, a group past the cap) is unreadable: it fails closed.
RESOLUTION_CAP = 256


def resolutions(value: object) -> list[object] | None:
    """Every duplicate-free reading of ``value``, one per choice of value at each duplicated key (none is picked);
    ``[value]`` itself when it holds no duplicate; None past ``RESOLUTION_CAP``."""
    if isinstance(value, Duplicated):
        found: list[object] = []
        for one in value.values:
            more = resolutions(one)
            if more is None or len(found) + len(more) > RESOLUTION_CAP:
                return None
            found += more
        return found
    readings: list[object] = [value]
    for key, item in value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ():
        options = resolutions(item)
        if options is None or len(readings) * len(options) > RESOLUTION_CAP:
            return None
        if len(options) > 1 or options[0] is not item:
            readings = [_with(base, key, option) for base in readings for option in options]
    return readings


def _with(base: object, key: object, option: object) -> object:
    copy = dict(base) if isinstance(base, dict) else list(base)  # type: ignore[call-overload]
    copy[key] = option  # type: ignore[index]
    return copy


class AmbiguousSession(ValueError):
    """A duplicated ``sessionId`` whose values are all texts: the file names one of ``ids``, nobody can tell which."""

    def __init__(self, ids: list[object], problem: str) -> None:
        super().__init__(problem)
        self.ids = ids


#: What one unreadable record can raise: counted malformed, never fatal.
RECORD_ERRORS = (ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError)


def _as_obj(value: object) -> JsonObject | None:
    return value if isinstance(value, dict) else None


#: The most digits a label source's integer may carry: the record limit (``int_digit_limit`` applies it).
LABEL_INT_DIGITS = JSON_INT_DIGITS


def inert_json(raw: bytes) -> object:
    """A label source's bytes decoded with NO number conversion, constants and duplicated keys kept as
    ``NonJson`` markers: only UTF-8, the nesting cap and the syntax can fail, each a ValueError."""
    text = strict_utf8(raw)
    if nesting_exceeds(text, MAX_JSON_DEPTH):
        raise TooDeep(f"the JSON nests too deeply (deeper than {MAX_JSON_DEPTH} levels)")
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        built: dict[str, object] = {}
        for key, value in items:
            if isinstance(built.get(key), Duplicated):
                built[key].values.append(value)  # type: ignore[union-attr]
            elif key in built:
                first = built.pop(key) if _judged_clean(built[key]) else built[key]
                built[key] = Duplicated(first, value)  # where it repeats, unless its first value refuses first
            else:
                built[key] = value
        return built
    return json.loads(text, object_pairs_hook=pairs, parse_constant=NonJson, parse_float=RawNumber,
                      parse_int=RawNumber)


def _judged_clean(value: object) -> bool:
    # Whether a duplicated key's FIRST value holds no refusal of its own: then the duplicate is refused where the key
    # repeats, after every key between the two (review of ea2bcab38), as the strict decoder does.
    try:
        strict_value(value, "")
    except ValueError:
        return False
    return True


def label_record(raw: bytes) -> object:
    """THE strict decode of a label source (a metadata file of a contributing session, a transcript name line):
    ``inert_json``, then ``validate_label``."""
    return validate_label(inert_json(raw))


def validate_label(loaded: object) -> object:
    """A decoded label source checked as ``label_record`` checks it, with no second decode: the FIRST ``NonJson``
    marker or unrepresentable number in document order, whichever its kind, refused by field path. Returns the STRICT
    decode that walk builds, every ``RawNumber`` converted to its int or float, never the inert input (hstack#4853)."""
    return strict_value(loaded, "record")  # ONE walk in document order (``claude_usage_lazy_read``)


#: What ONE label source (metadata file, transcript, name line) can raise: counted, never fatal.
LABEL_ERRORS = (OSError, *RECORD_ERRORS)


def clean_label(value: object) -> str | None:
    """A printable, single-line, truncated name; None when there is nothing to show."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    if not text:
        return None
    return text if len(text) <= LABEL_MAX else text[: LABEL_MAX - 1] + "…"


def present_label(name: str, value: object) -> str:
    """A name field that is PRESENT: its clean label, else a ValueError naming the field and value (a wrong type, an
    empty or blank text). Only an ABSENT field means "no name"."""
    label = clean_label(value)
    if label is None:
        raise ValueError(f"{name} {bounded_repr(value)} is not a non-empty text")
    return label


def _meta_record(path: Path) -> tuple[str, JsonObject]:
    """``(sessionId, its object)`` of one metadata file, read with ``inert_json``; "" for a nameless object. An
    unreadable file or a missing or malformed ``sessionId`` raises one of ``LABEL_ERRORS``."""
    with open_regular(path) as handle:  # never blocks on a FIFO; a non-regular file is a named failure
        raw = handle.read()
    loaded = inert_json(raw)  # no number is converted: no exponent or digit count can raise here
    obj = _as_obj(loaded)
    if obj is None:
        raise ValueError(f"{bounded_repr(loaded)} is no object, so it names no sessionId")
    ids = obj.get("sessionId")
    texts = isinstance(ids, Duplicated) and all(isinstance(one, str) for one in ids.values)
    if isinstance(ids, Duplicated) and not texts:
        refuse_non_json(ids, "sessionId")  # a duplicated id holding a non-text value fails closed (the contract)
    if "name" not in obj:
        return "", obj  # no name: whichever session it names, no label can change
    if "sessionId" not in obj:
        raise ValueError(f"{bounded_repr(obj)} names no sessionId")
    if texts:
        raise AmbiguousSession(ids.values, f"sessionId {ids.problem}: {bounded_repr(list(ids.values))}")
    refuse_non_json(ids, "sessionId")  # a duplicated id names that cause
    return present_text(obj, "sessionId", ""), obj  # a non-empty text, never a silent "" key


@dataclass
class MetaRead:
    """The sessions metadata as the labels need it: ``names``, ``failed`` (session id, diagnostic) in reading
    order, and ``unattributed`` failures that name no session."""

    names: dict[str, str] = field(default_factory=dict)
    failed: list[tuple[str, str]] = field(default_factory=list)  # those a later valid name has not superseded
    files_failed: list[tuple[int, str]] = field(default_factory=list)  # (position, diagnostic): EVERY attributed
    unattributed: int = 0
    first_unattributed: str = ""
    at: int = 0  # files read so far: a position in the sorted reading order
    won: dict[str, int] = field(default_factory=dict)  # session -> position of its winning name
    unread: list[tuple[int, str]] = field(default_factory=list)  # (position, diagnostic) of each file failure
    ids: dict[int, list[object]] = field(default_factory=dict)  # position -> the sessions an ambiguous file may name
    present: bool | None = None  # None: not observed (no session needed it, or its setup or listing failed)

    @property
    def bad(self) -> int:
        return len(self.failed)

    @property
    def first(self) -> str:
        return self.failed[0][1] if self.failed else ""

    @property
    def first_in_read_order(self) -> str:
        """The diagnostic of the FIRST failing file in the sorted reading order, attributed or not, superseded or not
        (a failed listing, which reads no file, is the only failure then)."""
        every = sorted(self.unread + self.files_failed, key=lambda failure: failure[0])
        return every[0][1] if every else self.first_unattributed


def _meta_file(path: Path, relevant: set[str] | None, out: MetaRead) -> None:
    """ONE metadata file into ``out``: its ``sessionId`` first; a file of a session outside ``relevant`` (None: all
    are) is ignored whatever its other fields hold; a relevant one's name is validated."""
    out.at += 1
    try:
        session_id, obj = _meta_record(path)
    except LABEL_ERRORS as exc:
        if isinstance(exc, AmbiguousSession):
            if relevant is not None and relevant.isdisjoint(exc.ids):
                return  # none of the sessions it may name needs a name
            out.ids[out.at] = exc.ids
        out.unattributed += 1
        out.unread.append((out.at, f"sessions metadata {path}: {type(exc).__name__}: {exc}"))
        out.first_unattributed = out.first_unattributed or out.unread[-1][1]
        return
    if relevant is not None and session_id not in relevant:
        return  # relevance first: nothing else in a non-contributing session's file is checked
    if "name" not in obj:
        return  # no name: nothing in the file can change a label, so nothing in it is validated
    try:  # a contributing session's file: the full strict check (a duplicate key, NaN...) as every record
        validate_label(obj)
        if "name" in obj:  # a valid name supersedes its session's EARLIER failures
            out.names[session_id], out.won[session_id] = present_label("name", obj["name"]), out.at
            out.failed = [fail for fail in out.failed if fail[0] != session_id]
    except LABEL_ERRORS as exc:
        out.failed.append((session_id, f"sessions metadata {path}: {type(exc).__name__}: {exc}"))
        out.files_failed.append((out.at, out.failed[-1][1]))  # superseded for the label, never for the count


def _printable(text: str) -> str:
    """``text`` whole, each unprintable character escaped (an embedded NUL reads ``\\x00``)."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def _dangling_link(path: Path) -> Path | None:
    """The first component of ``path``, from the root, that is a symlink to a missing target; None when none is."""
    for part in (*reversed(path.parents), path):
        if os.path.islink(part) and not os.path.exists(part):
            return part
    return None


def _link_target(link: Path) -> str:
    """The target a symlink names, quoted; ``unreadable`` when the link changed under the read."""
    try:
        return repr(os.readlink(link))
    except OSError as exc:
        return f"unreadable ({type(exc).__name__})"


def read_session_meta(sessions_dir: Path, relevant: set[str] | None = None) -> MetaRead:
    """``~/.claude/sessions/*.json`` for the ``relevant`` ids (None: all), one listing; a missing file is absent."""
    out = MetaRead()
    try:
        with os.scandir(sessions_dir) as listing:
            paths = sorted(Path(entry.path) for entry in listing if entry.name.endswith(".json"))
    except FileNotFoundError as exc:
        link = _dangling_link(sessions_dir)  # a broken configuration, never absence
        if link is not None:
            out.unattributed = 1
            out.first_unattributed = (f"sessions metadata directory {sessions_dir}: {link} is a symlink whose "
                                      f"target {_link_target(link)} is missing: {type(exc).__name__}")
            return out
        out.present = False
        return out
    except (OSError, ValueError) as exc:  # ValueError: an embedded NUL in the path
        out.unattributed = 1  # the listing failed: presence was not observed (``present`` stays None)
        out.first_unattributed = (f"sessions metadata directory {_printable(str(sessions_dir))}: "
                                  f"{type(exc).__name__}: {_printable(str(exc))}")
        return out
    out.present = True
    for path in paths:
        _meta_file(path, relevant, out)
    return out


def load_session_meta(sessions_dir: Path) -> tuple[dict[str, str], int, bool | None, str]:
    """``sessionId -> name`` of EVERY metadata file: (names, unreadable sources, present, the first one), each
    failure counted whichever session it names, a later valid name of its session included (``read_session_meta``
    with no relevance gate)."""
    meta = read_session_meta(sessions_dir)
    return meta.names, len(meta.files_failed) + meta.unattributed, meta.present, meta.first_in_read_order
