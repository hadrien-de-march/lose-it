"""Session labels: each session's NAME from its main transcripts and the sessions metadata, each source read in
isolation. An unreadable source, or a name that is no non-empty text, is a counted, NAMED failure, never no name.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import claude_usage_burn_scan as scanner
from claude_usage_burn_model import BurnError, JsonObject, open_regular
from claude_usage_burn_scan import _as_obj, classify_path, list_transcripts
from claude_usage_json_prefix import JSON_UNICODE_ESCAPE, NonJson, is_partial_tail
from claude_usage_label_json import LABEL_ERRORS as LABEL_ERRORS
from claude_usage_label_json import Duplicated, inert_json, present_label, read_session_meta, validate_label
from claude_usage_label_json import MetaRead as MetaRead
from claude_usage_label_json import clean_label as clean_label
from claude_usage_label_json import load_session_meta as load_session_meta

SessionKey = tuple[str, str]  # (project dir, session uuid)
SessionsDir = Callable[[], Path]  # the sessions directory as a deferred setup (``deferred_dir``)

#: line ``type`` -> its NAME field: the operator's /rename, the agent name, an auto-generated title (ranks last).
_TRANSCRIPT_NAME_FIELDS = {"custom-title": "customTitle", "agent-name": "agentName", "ai-title": "aiTitle"}
_NAME_RANK = ("custom-title", "agent-name", "ai-title")  # highest first, as ``_label_of`` ranks them


class _AmbiguousName(ValueError):
    """A duplicated "type" that could name a name record: its failure is charged at the highest rank it could take."""

    def __init__(self, kind: str, problem: str) -> None:
        super().__init__(problem)
        self.kind = kind
#: A SUPERSET pre-filter: a line it skips holds none of the three types literally AND no JSON escape.
_NAME_LINE = re.compile(rb'"(?:custom-title|agent-name|ai-title)"|"type"\s*:\s*[^"\s]')  # or a non-text type


#: One unreadable name source: (the record type its line names, "" when that cannot be told, the named error).
Fail = tuple[str, str]
NameFound = tuple[dict[str, str], list[Fail]]


def _line_kind(obj: JsonObject | None) -> str | None:
    """The name type a decoded line names (None: none). An unreadable type is charged at the highest rank whose name
    field the line holds; a duplicated type with a non-text value raises (the contract)."""
    kind = obj.get("type") if obj else None
    if isinstance(kind, NonJson):
        texts = isinstance(kind, Duplicated) and all(isinstance(v, str) for v in kind.values)
        if isinstance(kind, Duplicated) and not texts:
            raise ValueError(f"type {kind.problem}")
        named = [rank for rank in _NAME_RANK
                 if _TRANSCRIPT_NAME_FIELDS[rank] in obj and (not texts or rank in kind.values)]
        if not named:
            return None
        raise _AmbiguousName(named[0], f"type {kind.problem}")
    return kind if obj is not None and isinstance(kind, str) and kind in _TRANSCRIPT_NAME_FIELDS else None


def _name_of_kind(obj: JsonObject | None, kind: str) -> tuple[str, str] | None:
    """``(kind, label)`` of a decoded name record, validated (every number checked) only when its name field is
    present; None when absent; a malformed one raises one of ``LABEL_ERRORS``."""
    name = _TRANSCRIPT_NAME_FIELDS[kind]
    if obj is None or name not in obj:
        return None
    validate_label(obj)
    return kind, present_label(f"{kind} {name}", obj[name])


def _kept_names(path: Path) -> NameFound | None:
    """The names the transcript cache keeps of ``path``, brought up to its end; None without a cache, or when the file
    is missing (the read below then says so for a listed path)."""
    if scanner.CACHE is None:
        return None
    from claude_usage_burn_kept import transcript_names  # here: it applies this module's ``name_line``

    return transcript_names(scanner.CACHE, path)


def transcript_name_fails(path: Path, listed: bool = False) -> NameFound:
    """The LAST name of each kind in a main transcript and every unreadable name source, each with its record
    type ("" for the file); a ``listed`` path that is missing is a named failure."""
    kept = _kept_names(path)
    if kept is not None:
        return kept
    names: dict[str, str] = {}
    fails: list[Fail] = []
    marks: dict[str, int] = {}
    try:  # no pre-check: only the open's FileNotFoundError means absent (a directory there is a failure)
        with open_regular(path) as handle:
            for number, raw in enumerate(handle, 1):
                name_line(names, fails, raw, f"transcript {path}:{number}", marks)
    except FileNotFoundError as exc:
        fails += [("", f"transcript {path}: gone after it was listed ({type(exc).__name__}: {exc})")] if listed else []
    except OSError as exc:
        fails.append(("", f"transcript {path}: {type(exc).__name__}: {exc}"))
    return names, fails


def read_transcript_names(path: Path, listed: bool = False) -> tuple[dict[str, str], int, str]:
    """``transcript_name_fails`` as (names, unreadable sources, the first of them with its error, "" when none)."""
    names, fails = transcript_name_fails(path, listed)
    return names, len(fails), fails[0][1] if fails else ""


def name_line(names: dict[str, str], fails: list[Fail], raw: bytes, where: str,
              marks: dict[str, int] | None = None, record: JsonObject | None = None) -> None:
    """ONE transcript line applied to ``names`` and ``fails`` (a failure: its record type, "" when unknown, and the
    error naming ``where``); a valid name marks this file's EARLIER failures of its kind "^" (superseded). The
    pre-filter is a superset: only a ``\\u`` escape can hide a name type. ``record``: the line, already decoded."""
    kind: str | None = ""
    if _NAME_LINE.search(raw) is None and JSON_UNICODE_ESCAPE not in raw:
        return
    try:
        # Decoded ONCE: the kind, then the name, are read from it.
        obj = _as_obj(inert_json(raw)) if record is None else record
        kind = _line_kind(obj)
        found = None if kind is None else _name_of_kind(obj, kind)
    except LABEL_ERRORS as exc:  # the scanner's own partial-tail rule: the line still being appended is no failure
        problem = "" if is_partial_tail(raw) else f"{where}: name line unreadable ({type(exc).__name__}: {exc})"
        fails += [(exc.kind if isinstance(exc, _AmbiguousName) else kind or "", problem)] if problem else []
        return
    if found is not None:
        names.update([found])  # ``marks``: where each kind's last marking stopped, so no failure is re-visited
        marks = {} if marks is None else marks
        start = marks.get(found[0], 0)
        fails[start:] = [("^" + k if _superseded_by(k, (found[0],)) else k, why) for k, why in fails[start:]]
        marks[found[0]] = len(fails)


def _superseded_by(fail_kind: str, found: Iterable[str]) -> bool:
    """Whether a valid name of a kind in ``found`` supersedes an EARLIER failure of ``fail_kind``: its own kind, and,
    for a custom title (the highest rank), a failure whose type cannot be told."""
    kinds = set(found)
    return fail_kind in kinds or (fail_kind == "" and "custom-title" in kinds)


@dataclass
class NameReads:
    """The names of each MAIN transcript the usage scan read, from that same read (``line``), per path: a path
    here is never opened again."""

    root: Path
    found: dict[Path, NameFound] = field(default_factory=dict)
    mains: dict[SessionKey, list[Path]] = field(default_factory=dict)  # EVERY main transcript of each session
    marks: dict[Path, dict[str, int]] = field(default_factory=dict)  # per path, ``name_line``'s marks

    projects: dict[str, set[str]] = field(default_factory=dict)  # session id -> EVERY project listing it, any kind
    listing_recorded: bool = False  # True once the scan's own listing is in ``mains`` and ``projects``

    def record_listing(self, listed: Iterable[Path]) -> None:
        """EVERY transcript the scan's ONE listing found, read or skipped by mtime: its mains, and the projects of
        each session id over every kind."""
        paths = list(listed)
        for path in paths:
            self._main(path)
        index_session_projects(self.root, paths, self.projects)
        self.listing_recorded = True

    def _main(self, path: Path) -> bool:
        project, session, role = classify_path(self.root, path)  # THE path model, the scanner's
        if role == "main":
            paths = self.mains.setdefault((project, session), [])
            paths += [] if path in paths else [path]
        return role == "main"

    def line(self, path: Path, number: int, raw: bytes) -> None:
        if not self._main(path):
            return
        names, fails = self.found.setdefault(path, ({}, []))
        if number:
            name_line(names, fails, raw, f"transcript {path}:{number}", self.marks.setdefault(path, {}))


@dataclass
class LabelSet:
    labels: dict[SessionKey, str] = field(default_factory=dict)
    sources: dict[SessionKey, str] = field(default_factory=dict)
    transcript_lines_malformed: int = 0
    meta_files_malformed: int = 0
    meta_dir_present: bool | None = None  # None: NOT read, as no session needed metadata
    first_problem: str = ""  # the first unreadable label source, its file and error ("" when none: hstack#4565)

    def summary_line(self) -> str:
        counts = Counter(self.sources.values())
        sources = " ".join(f"{name}={counts[name]}" for name in sorted(counts)) or "none"
        return (
            f"labels: {sources} sessions_dir={_presence(self.meta_dir_present)} "
            f"label_lines_malformed={self.transcript_lines_malformed} "
            f"sessions_meta_malformed={self.meta_files_malformed}"
            + (f" first_problem={self.first_problem!r}" if self.first_problem else "")  # a count names its cause
        )


def index_session_projects(root: Path, paths: Iterable[Path], into: dict[str, set[str]]) -> None:
    """``into``: session id -> every project with a listed transcript of it, of EVERY kind ``classify_path`` returns
    (main, subagent, any other): the ONE index the metadata-name attribution reads."""
    for path in paths:
        project, session, _role = classify_path(root, path)
        into.setdefault(session, set()).add(project)


def classified_mains(root: Path, projects: dict[str, set[str]] | None = None
                     ) -> tuple[dict[SessionKey, list[Path]], str]:
    """EVERY main transcript of each session as ``classify_path`` classifies them, and why the root could not be
    listed ("" when it was); ``projects`` receives that listing's index."""
    try:
        paths = scanner.listing(root, list_transcripts)
    except BurnError as exc:
        return {}, f"transcript listing of {root}: {exc}"
    index_session_projects(root, paths, {} if projects is None else projects)
    found: dict[SessionKey, list[Path]] = {}
    for path in paths:
        project, session, role = classify_path(root, path)
        if role == "main":
            found.setdefault((project, session), []).append(path)
    return found, ""


def _main_paths(root: Path, key: SessionKey, reads: NameReads | None,
                listing: tuple[dict[SessionKey, list[Path]], str]) -> list[Path]:
    """Every LISTED main transcript of ``key``, in path order: the scan's recorded listing, else this lookup's
    own; a session with none listed has no main transcript (no path is ever guessed)."""
    if reads is not None and reads.listing_recorded:
        return sorted(reads.mains.get(key, []))
    return sorted({*(reads.mains.get(key, []) if reads is not None else []), *listing[0].get(key, [])})


def _names_of(paths: list[Path], reads: NameReads | None) -> NameFound:
    """The names of a session's main transcripts in path order (a later name of a kind wins) and every unreadable
    source; a valid name supersedes every EARLIER failure of its kind."""
    names: dict[str, str] = {}
    fails: list[Fail] = []
    for path in paths:
        seen = None if reads is None else reads.found.get(path)
        found, more = seen if seen is not None else transcript_name_fails(path, listed=True)
        names.update(found)
        fails = [fail for fail in fails if not _superseded_by(fail[0], found)] + [
            fail for fail in more if fail[0][:1] != "^"]
    return names, fails


def _label_of(key: SessionKey, names: dict[str, str], meta: dict[str, str]) -> tuple[str, str]:
    project, session = key
    if "custom-title" in names:
        return names["custom-title"], "transcript:custom-title"
    if "agent-name" in names:
        return names["agent-name"], "transcript:agent-name"
    if session in meta:
        return meta[session], "sessions-meta"
    if "ai-title" in names:
        return names["ai-title"], "transcript:ai-title"
    return f"{project}/{session[:8]}", "fallback"


def attributable_meta(meta: dict[str, str], keys: list[SessionKey], projects: dict[str, set[str]],
                      fails: list[Fail]) -> dict[str, str]:
    """The metadata names that name ONE session with calls (``keys``); a relevant id found in several ``projects`` is
    one NAMED failure in ``fails``, and the name names neither."""
    active: dict[str, set[str]] = {}
    for project, session in keys:
        active.setdefault(session, set()).add(project)
    kept: dict[str, str] = {}
    for session, name in sorted(meta.items()):
        if session not in active:
            continue
        where = sorted(active[session] | projects.get(session, set()))
        if len(where) == 1:
            kept[session] = name
            continue
        fails.append((session, f"sessions metadata names session {session} {name!r}, which occurs in projects "
                               f"{', '.join(where)}: the name cannot be attributed to one of them (hstack#4565)"))
    return kept


#: The transcript names that outrank the sessions metadata: a session holding one never needs its metadata.
_ABOVE_META = ("custom-title", "agent-name")


def _presence(present: bool | None) -> str:
    return "NOT-READ" if present is None else "present" if present else "ABSENT"


def resolve_labels(root: Path, sessions_dir: Path | Callable[[], Path], keys: Iterable[SessionKey],
                   reads: NameReads | None = None) -> LabelSet:
    """Name each session: custom-title, agent-name, sessions metadata, ai-title, else a fallback (``reads``: the
    scan's listing and names). The metadata is read only for the sessions that NEED it."""
    ordered = sorted(set(keys))
    if not ordered:  # no contributing session: no label source is read, so none can fail
        return LabelSet()
    out = LabelSet()
    recorded = reads is not None and reads.listing_recorded
    projects: dict[str, set[str]] = reads.projects if reads is not None and recorded else {}
    listing: tuple[dict[SessionKey, list[Path]], str] = ({}, "") if recorded else classified_mains(root, projects)
    found = {key: _names_of(_main_paths(root, key, reads, listing), reads) for key in ordered}
    needing = {key for key in ordered if not any(kind in found[key][0] for kind in _ABOVE_META)}
    read = _needed_meta(sessions_dir, {session for _, session in needing}) if needing else MetaRead()
    ambiguous: list[Fail] = []
    meta = attributable_meta(read.names, sorted(needing), projects, ambiguous)
    for key in ordered:
        out.labels[key], out.sources[key] = _label_of(key, found[key][0], meta)
    out.meta_dir_present = read.present
    _charge_all(out, listing[1], found, read, ambiguous, needing)
    return out


def deferred_dir(configured: str) -> SessionsDir:
    """The sessions directory as a DEFERRED setup: ``configured`` expanded only when called; a ``~user`` naming no
    user is a ValueError naming the configured text."""
    def expand() -> Path:
        try:
            return Path(configured).expanduser()
        except RuntimeError as exc:
            raise ValueError(f"sessions directory {configured!r}: cannot expand '~': {exc}") from exc
    return expand


def _needed_meta(sessions_dir: Path | Callable[[], Path], needing: set[str]) -> MetaRead:
    """The metadata of the sessions that need it; a deferred ``sessions_dir`` is set up only HERE, and its failure
    (an unexpandable ``~user``) is one named unattributed failure, never an UNKNOWN row."""
    try:
        where = sessions_dir() if callable(sessions_dir) else sessions_dir
    except ValueError as exc:
        return MetaRead(unattributed=1, first_unattributed=f"sessions metadata directory: {exc}")  # presence unknown
    return read_session_meta(where, needing)


#: Label rank by source, highest first (``_label_of``'s order).
_RANK = {"transcript:custom-title": 0, "transcript:agent-name": 1, "sessions-meta": 2, "transcript:ai-title": 3,
         "fallback": 4}
#: A source whose type cannot be told could be any type: it is taken as the HIGHEST rank.
_UNKNOWN = "transcript:custom-title"


def counts(source: str, selected: Iterable[str]) -> bool:
    """THE relevance rule: a failure counts unless it ranks STRICTLY BELOW each possible session's selected label."""
    return any(_RANK[source] <= _RANK[chosen] for chosen in selected)


def _charge(out: LabelSet, meta: bool, source: str, selected: Iterable[str], problem: str, n: int = 1) -> None:
    """``n`` failures of ``source`` into ``out`` when ``counts`` says they could change a selected label."""
    if n and problem and counts(source, selected):
        if meta:
            out.meta_files_malformed += n
        else:
            out.transcript_lines_malformed += n
        out.first_problem = out.first_problem or problem


def _first_meta_in_read_order(read: MetaRead, attributed: bool, live: list) -> str:
    """The first COUNTED metadata failure in the sorted reading order, whatever its category: an attributed one that
    still counts, or an unattributed one a needing session reads (review of 17e1f45c9, MEDIUM 2: a category-first
    pick named a later file). "" when neither counted."""
    kept = {problem for _session, problem in read.failed} if attributed else set()
    every = [failure for failure in read.files_failed if failure[1] in kept] + live
    return min(every)[1] if every else ""


def _charge_all(out: LabelSet, listing: str, found: dict[SessionKey, NameFound], read: MetaRead,
                ambiguous: list[Fail], needing: set[SessionKey]) -> None:
    """EVERY label failure site through ``counts``, in reading order."""
    every = list(out.sources.values())
    _charge(out, False, _UNKNOWN, every, listing)
    for key, (_names, fails) in found.items():
        for kind, problem in fails:
            _charge(out, False, f"transcript:{kind}" if kind else _UNKNOWN, [out.sources[key]], problem)
    before = out.first_problem
    attributed = [out.sources[key] for key in needing]
    _charge(out, True, "sessions-meta", attributed, read.first, read.bad)
    for session, problem in ambiguous:
        _charge(out, True, "sessions-meta", [s for (_, sid), s in out.sources.items() if sid == session], problem)
    # Only a session needing a metadata name (for an ambiguous file, one it may name) can be changed by one.
    ids = [sid for _, sid in needing]
    live = [(at, problem) for at, problem in read.unread
            if any(at >= read.won.get(sid, 0) for sid in ids if sid in read.ids.get(at, (sid,)))]
    gone = len(read.unread) - len(live)
    unattributed = read.unattributed - gone
    _charge(out, True, "sessions-meta", every, live[0][1] if live else read.first_unattributed, unattributed)
    if not before and out.first_problem:
        first = _first_meta_in_read_order(read, bool(read.bad and read.first and counts("sessions-meta", attributed)),
                                          live if unattributed and counts("sessions-meta", every) else [])
        out.first_problem = first or out.first_problem
