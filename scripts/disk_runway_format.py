"""The disk-runway ledger format: its ONE reader and its ONE record validation (hstack#4684).

``scripts/disk_runway_record.py`` writes the ledger and documents each field; it (its trim) and the board row
(``scripts/check_platform/disk_runway.py``) both read it here, so they never disagree on where a record starts, what a
sample is, or which records may expire. A record is the bytes between two LF bytes (``b"\\n"`` only, never
:meth:`str.splitlines`, which also splits on U+2028 inside a JSON string), numbered and decoded alone; every field,
``version`` included, is required.

THE INPUT CONTRACT (round 10), enforced in ONE place per kind, imported by the writer and the board alike:

- **control characters** (round 15): a path or a record's string field (host, volume, ts) with a NUL or other control
  character is malformed on both sides, never stripped.
- **paths** (ledger, volume): :func:`resolve_path`: ``~`` expanded (an unexpanded ``~user`` refused), absolute (a
  relative path refused), resolved (each symlink followed before the ``..`` after it). THE LEDGER SPELLING RULE
  (round 35, ending 34 rounds of one spelling at a time): a LEDGER spelling (the writer's ``--ledger``, the board's
  config), in its raw text AND every symlink target met while walking it, is refused before anything is created when
  it has a ``..`` component, ends in ``/`` or ``.``, or needs more than :data:`MAX_HOPS` symlink hops (for every
  path, a walk out of hops is a refusal, never a partial walk read as success). Volumes keep the rules before it.
- **messages** (round 35): every refusal names its CAUSE first and the spelling or path last, once, so the board's
  400-character cut keeps WHY (:func:`cause_first` orders an ``OSError``).
- **file kinds**: the ledger and its lock are a regular file or absent (:func:`require_regular`, ``lstat`` first; any
  other ``OSError`` propagates by its type); every open is :func:`open_nofollow` (``O_NOFOLLOW | O_NONBLOCK``, the
  opened descriptor re-checked), so no read waits on a FIFO and a symlink, dangling included, is a refused kind.
- **one name**: the ledger has ``st_nlink`` 1 on the path and the descriptor (the trim replaces one name by a new
  inode, so a second hard link would keep expired history); the lock is exempt.
- **ledger name**: a file with a parent and a name; ``/`` is refused before any sibling is derived.
- **numbers**: closed ranges where they enter: ``--floor-gib`` 1..:data:`MAX_FLOOR_GIB`, ``--keep-days`` 1..36500,
  ``disk_runway_warn_hours`` / ``disk_runway_fail_hours`` 1..:data:`MAX_HOURS`, ``free_bytes`` / ``floor_bytes``
  0..:data:`MAX_BYTES`, so everything the board divides or formats stays finite.

THE TRUST MODEL (round 27, the audit), each guarantee held by one function of this module:

- **G1, one rule per input**: the writer and the board accept or refuse a path (:func:`resolve_path`: the spelling
  rules on the text and its resolved target; nothing after an existing non-directory in the RAW text, symlink
  targets spliced in; the LEDGER SPELLING RULE above), a ledger name (:func:`check_reserved_name`), a file kind and
  link count (:func:`require_regular`, :func:`open_nofollow`) and a record (:func:`parse_sample`) alike.
- **G2** (the writer's ``rewrite``): one ``os.replace`` of a staged, fsynced file carrying the old owner, group and
  mode, or a refusal before it that leaves the old bytes; under the LEDGER SPELLING RULE the file it creates or
  replaces is never a path its own spelling walks through.
- **G3, one lock**: an accepted ledger name never compares equal to a lock or staging name (case folding, ignorable
  code points, trailing dots and spaces), and the lock is a sibling of the RESOLVED ledger: one inode per ledger.
- **G4, exact records**: EXACTLY the six fields (version 2), or the six and ``growers`` (version 3,
  ``disk_runway_fields.py``), each key once; anything else is malformed, kept, and UNKNOWN.
- **G5, grammars**: ``ts`` and the numbers are ASCII grammars (``ts`` years 1970..9998); ``host`` and ``volume`` are
  UTF-8 encodable, control-free and without surrounding whitespace.
"""

from __future__ import annotations

import errno
import json
import os
import posixpath
import re
import stat
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from disk_runway_fields import MAX_BYTES as MAX_BYTES  # re-exported: the contract names it here
from disk_runway_fields import MAX_GROWERS, Grower, absolute_name, check_name, parse_growers
from disk_runway_fields import byte_count as _bytes
from disk_runway_fields import has_control as _has_control
from disk_runway_fields import printable as _printable
from disk_runway_fields import text_field as _text

#: Version 2: the free-space sample alone (version 1 also carried per-tree sizes); version 3 adds ``growers``
#: (``disk_runway_fields.py``, plan row f19d), written only where growers are declared; any other version is malformed.
VERSION = 2
GROWERS_VERSION = 3
#: Closed ranges of the input contract: a floor of 1 PiB, a runway knob of one year, 2**63 - 1 bytes (``statvfs``).
MAX_FLOOR_GIB = 1024**2
MAX_HOURS = 8760


def _check_spelling(text: str, subject: str) -> None:
    """UTF-8, no control character, no surrounding whitespace: on the text AND on its resolved target."""
    _printable(text, "a path")
    if _has_control(text):
        raise ValueError(f"a path must not contain a NUL or other control character: {subject}")
    if text != text.strip():  # the config readers refuse it too: a stripped spelling would name another file
        raise ValueError(f"a path must not have leading or trailing whitespace: {subject}")


#: The symlink hops a walk may follow (Linux's own limit); one more is a refusal, never a partial walk.
MAX_HOPS = 40
#: The LEDGER SPELLING RULE, the cause every one of its refusals leads with (round 35).
LEDGER_RULE = "a ledger is a file, so its spelling must not contain a '..' component nor end in '/' or '.'"


def _refuse_parent_step(parts: list[str], where: str, text: str) -> None:
    """The LEDGER SPELLING RULE's ``..``: a ledger never creates a path its spelling walked (``/s/h/../h``)."""
    if ".." in parts:
        raise ValueError(f"{LEDGER_RULE}; it has '..' {where}: {text!r}")


def _refuse_component_after_file(expanded: str, text: str, file: bool) -> tuple[str, str]:
    """G1: nothing follows an existing non-directory; returns the PHYSICAL path (the ONE resolve) and last part."""
    current, pending, hops, last = "/", expanded.split("/"), 0, ""
    while pending:
        part = last = pending.pop(0)
        if part in ("", ".", ".."):
            current = posixpath.dirname(current) if part == ".." else current
            continue
        nxt = posixpath.join(current, part)
        try:  # any failure but "absent" propagates into resolve_path's handler, never read as a kind
            mode = os.lstat(nxt).st_mode
        except FileNotFoundError:
            mode = stat.S_IFDIR  # absent: a first run may still create it and what follows it
        if stat.S_ISLNK(mode):
            hops, target = hops + 1, os.readlink(nxt)
            if hops > MAX_HOPS:
                raise ValueError(f"more than {MAX_HOPS} symbolic links to follow, so the path cannot be checked: "
                                 f"{text!r}")
            if file:
                _refuse_parent_step(target.split("/"), f"in the target {target!r} of the link {nxt!r}", text)
            current = "/" if target.startswith("/") else current
            pending = target.split("/") + pending
        elif not stat.S_ISDIR(mode) and pending:
            raise ValueError(f"a path component is not a directory, so nothing may follow it; got "
                             f"{pending[0] or '/'!r} after it: {nxt!r} in {text!r}")
        else:
            current = nxt
    return current, last


def resolve_path(text: str, home: Path | None = None, file: bool = False) -> Path:
    """The contract's ONE path rule (module docstring); ``home`` is the board's ``~`` (``None``: the process's own;
    the separators after the tilde are kept as written); ``file`` adds the LEDGER SPELLING RULE."""
    _check_spelling(text, repr(text))
    if home is not None and (text == "~" or text.startswith("~/")):
        expanded = str(home).rstrip("/") + text[1:]
    else:
        expanded = os.path.expanduser(text)
    if expanded.startswith("~"):
        raise ValueError(f"the home directory of {text.split('/')[0]!r} cannot be expanded: {text!r}")
    if not posixpath.isabs(expanded):
        raise ValueError(f"must be an absolute path or start with '~/' (a relative path would name a different file "
                         f"from each directory): {text!r}")
    if file:
        _refuse_parent_step(expanded.split("/"), "in its text", text)
    try:  # EVERY filesystem call of the resolver runs inside this handler (round 33), and the walk is the only one
        physical, last = _refuse_component_after_file(expanded, text, file)
    except OSError as exc:  # an EIO on a link read surfaces here, never a different path (round 39)
        raise ValueError(f"cannot be resolved ({type(exc).__name__}: {exc.strerror or exc}): {text!r}") from exc
    if file and last in ("", "."):
        raise ValueError(f"{LEDGER_RULE}; it ends in {last or '/'!r}: {text!r}")
    _check_spelling(physical, f"{text!r} resolves to {physical!r}")
    return Path(physical)


def physical_directory(directory: str, text: str) -> str:
    """The PHYSICAL path of the absolute ``directory`` by the resolver's one checked walk, refused naming ``text``.
    No spelling rule on the directory alone: in ``/a/dir /file`` its last part ends in a space that is interior to
    the whole name, which the caller checks (hstack#5718)."""
    try:
        physical, _last = _refuse_component_after_file(directory + "/", text, False)
    except OSError as exc:
        raise ValueError(f"cannot be resolved ({type(exc).__name__}: {exc.strerror or exc}): {text!r}") from exc
    return physical


def cause_first(exc: BaseException, path: object) -> str:
    """A ``MeasureError`` detail, cause first and the path last, once: an ``OSError``'s ``strerror`` then its own file
    (the lock, say) or ``path``; this module's ``ValueError`` messages already end with their path."""
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}: {exc.strerror}: {exc.filename if exc.filename is not None else path}"
    return f"{type(exc).__name__}: {exc}"


def _kind(mode: int) -> str:
    kinds = ((stat.S_ISLNK, "symbolic link"), (stat.S_ISREG, "regular file"), (stat.S_ISDIR, "directory"), (stat.S_ISFIFO, "FIFO"),
             (stat.S_ISSOCK, "socket"), (stat.S_ISCHR, "character device"), (stat.S_ISBLK, "block device"))
    return next((name for test, name in kinds if test(mode)), "special file")


def _not_regular(mode: int, path: Path) -> str:
    return f"the ledger and its lock must be regular files; this is a {_kind(mode)}, not a regular file: {path}"


def _require_one_name(path: Path, links: int) -> None:
    if links > 1:
        raise ValueError(f"a ledger must have exactly one name, as atomic replacement would split its history; it "
                         f"has {links} hard links: {path}")


def require_regular(path: Path, single_name: bool = False) -> bool:
    """Whether ``path`` is a regular file (False: absent); another kind, a symlink (dangling too) included, raises
    ``ValueError``; another stat failure is its ``OSError``. ``lstat`` never blocks nor follows a link."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(_not_regular(info.st_mode, path))
    if single_name:
        _require_one_name(path, info.st_nlink)
    return True


def open_nofollow(path: Path, flags: int, mode: int = 0o666, single_name: bool = False) -> int:
    """The ONE open of the writer and the board: no symlink, no blocking, the OPENED descriptor a regular file."""
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(_not_regular(stat.S_IFLNK, path)) from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(_not_regular(info.st_mode, path))
        if single_name:
            _require_one_name(path, info.st_nlink)
    except BaseException:
        os.close(fd)
        raise
    return fd


LOCK_SUFFIX = ".lock"
TMP_SUFFIX = ".tmp"
#: The longest ledger name whose staging sibling ``.<name>.<8 hex>.tmp`` (14 bytes more) fits a 255-byte file name.
MAX_LEDGER_NAME_BYTES = 255 - 14


def lock_path(ledger: Path) -> Path:
    """The sibling lock: a stable file the rewrite never replaces, so every writer locks the same inode."""
    return ledger.with_name(f".{ledger.name}{LOCK_SUFFIX}")


def _comparable(name: str) -> str:
    """``name`` as file systems compare it: format characters (HFS+), case (APFS), trailing dots/spaces (SMB) gone."""
    kept = "".join(ch for ch in name if unicodedata.category(ch) != "Cf")
    return kept.casefold().rstrip(". ")


def _is_reserved(name: str) -> bool:
    comparable = _comparable(name)
    return comparable.startswith(".") and comparable.endswith((LOCK_SUFFIX, TMP_SUFFIX))


def check_reserved_name(ledger: Path) -> None:
    """The ledger-NAME rule (G3) on the RESOLVED path: ``ValueError`` when the name or an ancestor could BE a lock or
    staging file (as :func:`_comparable`), or the name is too long for them (:data:`MAX_LEDGER_NAME_BYTES`)."""
    name = ledger.name
    for part in ledger.parts[:-1]:  # EVERY ancestor: a mkdir of one must not take a path the writer needs later
        if _is_reserved(part):
            raise ValueError(f"the path component {part!r} is reserved for the writer's lock and staging files, "
                             f"so no directory is created under that name: {ledger}")
    if _is_reserved(name):
        raise ValueError(f"this ledger name is reserved for the writer's lock and staging files: {name!r}")
    if len(os.fsencode(name)) > MAX_LEDGER_NAME_BYTES:
        raise ValueError(f"a ledger name is at most {MAX_LEDGER_NAME_BYTES} bytes, so its lock and staging file "
                         f"names fit 255 bytes; this one is {len(os.fsencode(name))} bytes: "
                         f"{ascii(name[:40])}...")


def read_ledger_bytes(path: Path) -> bytes | None:
    """The bytes of ``path``, a :func:`resolve_path` result (never resolved again here, round 39: a link is a refused
    kind), ``None`` when absent; a non-regular file raises ``ValueError`` without ever blocking."""
    check_reserved_name(path)
    present = require_regular(path, single_name=True)  # same order as the writer: ledger first, then its lock
    require_regular(lock_path(path))  # lstat only: the board never creates, opens or takes the lock
    if not present:
        return None
    fd = open_nofollow(path, os.O_RDONLY, single_name=True)
    with os.fdopen(fd, "rb") as fh:
        mode = os.fstat(fh.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(_not_regular(mode, path))
        return fh.read()


@dataclass(frozen=True)
class Sample:
    """One ledger line: when, where (host and absolute volume), how much was free, and the floor."""

    at: datetime
    host: str
    volume: str
    free_bytes: int
    floor_bytes: int
    #: Version 3 only: the private bytes of each declared grower, sorted by path; ``()`` on a version-2 record.
    growers: tuple[Grower, ...] = ()


# The writer's only two spellings (microseconds; seconds in older fixtures); any other is refused, never guessed at.
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{6})?Z", re.ASCII)
#: The years a ``ts`` may carry: every board time zone (an offset under a day) can print such an instant.
YEARS = range(1970, 9999)


def _instant(raw: object) -> datetime:
    """``ts``: exactly ``YYYY-MM-DDTHH:MM:SS[.ffffff]Z`` (UTC), a year in :data:`YEARS`."""
    text = _text(raw, "ts")
    if _INSTANT.fullmatch(text) is None:
        raise ValueError(f"timestamp {raw!r} is not YYYY-MM-DDTHH:MM:SSZ or YYYY-MM-DDTHH:MM:SS.ffffffZ (UTC)")
    try:  # the grammar passes an impossible date (Feb 30): the refusal names the field and the value (round 39)
        at = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ" if "." in text else "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ValueError(f"ts is not a calendar date ({exc}), got {text!r}") from None
    if at.year not in YEARS:
        raise ValueError(f"timestamp {raw!r} is outside the years {YEARS.start}..{YEARS.stop - 1}")
    return at.replace(tzinfo=UTC)


#: The record's fields, in the order a missing one is reported; a version-2 record carries exactly these keys, a
#: version-3 record these and ``growers``.
FIELDS = ("version", "ts", "host", "volume", "free_bytes", "floor_bytes")
GROWERS_FIELD = "growers"
#: The most keys any object of a record may have: the growers object is the largest one.
MAX_OBJECT_KEYS = MAX_GROWERS


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object whose every key appears once (a repeated key has no one meaning: ``json`` keeps the last) and
    that has at most :data:`MAX_OBJECT_KEYS` keys. The hook sees every object, a grower's included, so the exact
    fields of the RECORD are checked by :func:`_fields`."""
    seen: set[str] = set()
    for key, _ in pairs:  # ONE pass, the first repeat or key past the bound refused (linear in the object's size)
        if key in seen:
            raise ValueError(f"a record names a key more than once: {[key]}")
        if len(seen) >= MAX_OBJECT_KEYS:
            raise ValueError(f"an object of a record has at most {MAX_OBJECT_KEYS} keys; also got {[key]}")
        seen.add(key)
    return dict(pairs)


def _fields(text: str) -> dict[str, object]:
    """The record's object: exactly :data:`FIELDS` (and :data:`GROWERS_FIELD` when present), each once (a missing
    one is the ``KeyError`` naming it)."""
    raw = json.loads(text, object_pairs_hook=_unique_keys)
    if not isinstance(raw, dict):
        raise ValueError(f"a sample is a JSON object, got {type(raw).__name__}")
    missing = [key for key in FIELDS if key not in raw]
    if missing:
        raise KeyError(missing[0])
    extra = sorted(set(raw) - {*FIELDS, GROWERS_FIELD})
    if extra:
        raise ValueError(f"a record has exactly the fields {list(FIELDS)}, and {GROWERS_FIELD!r} at version "
                         f"{GROWERS_VERSION}; also got {extra}")
    return raw


def _version(raw: dict[str, object]) -> int:
    """The version the record's keys call for: :data:`GROWERS_VERSION` with ``growers``, else :data:`VERSION`."""
    expected = GROWERS_VERSION if GROWERS_FIELD in raw else VERSION
    if isinstance(raw["version"], bool) or not isinstance(raw["version"], int) or raw["version"] != expected:
        why = " for a record with growers" if expected != VERSION else ""
        raise ValueError(f"version must be {expected}{why}, got {raw['version']!r}")
    return expected


def parse_sample(text: str) -> Sample:
    """The ONE validation of a record (the trim and the board): raises unless it is exactly a version-2 sample, or
    exactly a version-3 sample (the six fields and ``growers``, ``disk_runway_fields.parse_growers``)."""
    raw = _fields(text)
    growers = parse_growers(raw[GROWERS_FIELD]) if _version(raw) == GROWERS_VERSION else ()
    return Sample(_instant(raw["ts"]), check_name(raw["host"], "host"), absolute_name(raw["volume"], "volume"),
                  _bytes(raw["free_bytes"], "free_bytes"), _bytes(raw["floor_bytes"], "floor_bytes"), growers)


@dataclass(frozen=True)
class Record:
    """One ledger record: its 1-based ``number``, its original ``raw`` bytes, and its sample or why it is malformed."""

    number: int
    raw: bytes
    sample: Sample | None
    error: str | None


def _one_record(number: int, raw: bytes) -> Record:
    try:
        return Record(number, raw, parse_sample(raw.decode("utf-8")), None)
    except Exception as exc:  # ANY failure (UnicodeDecodeError, RecursionError, ...) makes ONE record malformed
        return Record(number, raw, None, repr(exc))


def records(data: bytes) -> list[Record]:
    """The ONE reader: ``data`` split on LF only, each record numbered and decoded alone; a blank one is malformed."""
    chunks = data.split(b"\n")
    if chunks[-1] == b"":
        chunks.pop()
    return [_one_record(number, raw) for number, raw in enumerate(chunks, 1)]


def newer_than(record: Record, cutoff: datetime) -> bool:
    """Whether the trim keeps a record: a sample at or after ``cutoff``, or any malformed record (never expires)."""
    return record.sample is None or record.sample.at >= cutoff
