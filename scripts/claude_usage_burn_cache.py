"""The usage scan's transcript cache ACROSS runs: a warm ``gauge`` reads only the lines it can count.

MEASURED 2026-12-05 on one Mac (load 46-65, 34 transcripts written in the hour, 2.4 GB): a room's ``claude-cli``
member never got a turn, because its budget gate (``gauge --hours 1``) took 153-247 s and the driver stopped it at
60 s. 85 % of that time decoded lines that cannot feed the gauge: tool results, attachments, snapshots, and old calls.

Kept per transcript path AND scan code (``entry_file``) in ``$HSTACK_USAGE_BURN_CACHE_DIR`` (default
``~/.hstack/claude-usage-burn-cache``, ``off`` turns it off; written atomically, dropped once unseen for
``KEEP_S``): the file's identity, size and mtime, the end of its last COMPLETE line, and one verdict per complete
line, window-free, taken from the record step 1 decoded:

* INERT: its type is a text other than ``assistant`` and no output's fields repeat a key: ``read_line`` returns
  nothing and records no failure for it, whatever the windows, the meter or the mode.
* TIMED: an ``assistant`` record with the same clean fields and a readable instant: ``read_line`` returns nothing and
  records nothing for it while that instant is outside both requested windows (``_read_record``, steps 2-4).
* RAW: anything else: always read again and judged in full, as a run without the cache judges it.

Beside its verdict a TIMED line's CALL is kept, and a main transcript's names (``claude_usage_burn_kept``).

A warm read skips the INERT lines and the TIMED lines outside the windows, gives back the kept calls, reads the other
lines at their offsets, all in line order, then reads only the bytes after the kept end: its result is the full
read's. An entry is used only for the same file (path, device, inode), not shrunk, its mtime unchanged when its size
is, the same pipeline sources (``pipeline_digest``), and the same bytes before the kept end, every one of them
(``claude_usage_burn_prefix``): a truncated or rewritten transcript is read again in full. A read for limits only keeps
an entry of its own kind, of the lines that can hold one; a full read replaces it. A damaged entry is ignored with a
stderr note and rebuilt; the cache never changes a figure. Only the CLI process installs it (``install``); a library
caller reads every line.

MEASURED 2026-12-24 on one Mac (load above 500): 2.6 GB of transcripts written in the hour, 8.8 GB in the week, and
the gauge did not end in 600 s: it decoded every call of the day again in each of its scans, read the week's older files
from their first byte for limits at every run, and listed the 25,000 files under the root once per scan (12.7 s each).
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from fnmatch import fnmatch
from hashlib import blake2b
from pathlib import Path

from claude_usage_burn_cache_entry import FORMAT, Entry, Row, entry_in
from claude_usage_burn_cache_entry import entry_out as entry_out  # the format, kept importable from here
from claude_usage_burn_cache_lines import Keeper, fresh, micros, read_at, replay
from claude_usage_burn_cache_lines import anchors as anchors  # kept importable from here, with ``instant``
from claude_usage_burn_cache_lines import instant as instant
from claude_usage_burn_line import CARRIER_TYPE, Seen, Wants, Window, _groups, record_ts
from claude_usage_burn_model import BurnError, JsonObject, open_regular
from claude_usage_burn_prefix import Digest, Proof, Proofs
from claude_usage_label_json import RECORD_ERRORS, resolutions

PREFIX = "claude_usage_burn"
ENV = "HSTACK_USAGE_BURN_CACHE_DIR"
#: An entry unseen this long is dropped: the longest window a scan reads is the 7-day week, plus a day.
KEEP_S = 8 * 86400.0
#: The modules whose code can decide a line's verdict or what the scan reads of it: EVERY ``claude_usage_*.py`` beside
#: this one (a list of named modules missed ``claude_usage_burn_kinds.py``, review of 36273b5c3), so a change to any of
#: them builds entries of its own once.
PIPELINE_GLOB = "claude_usage_*.py"
#: Every file the cache writes starts with this: ``prune`` deletes nothing else (review of 36273b5c3).
FILE_PREFIX = "claude-transcript-verdicts-"
#: And the kept logins of a session (``claude_usage_burn_owner``), pruned with them.
OWNERS_PREFIX = "claude-session-owners-"
#: The exact names the cache writes: ``entry_file``'s, and ``mkstemp``'s temporary files beside them (its random part:
#: EIGHT lowercase letters, digits or underscores, review of #5870). A file that merely starts with the prefix is not
#: one (review of c34feba30).
OWNED = re.compile(f"(?:{re.escape(FILE_PREFIX)}|{re.escape(OWNERS_PREFIX)})"
                   r"[0-9a-f]{32}(?:\.json|[a-z0-9_]{8}\.tmp)")
INERT, TIMED, RAW = "inert", "timed", "raw"
#: Judges one line the scan must read: ``(raw bytes, line number, the classifier or None) -> its record or None``.
type Process[T] = Callable[[bytes, int, Seen], T | None]


def note(what: str) -> None:
    """A loud, never-refusing note on stderr: the cache only saves time, so its failure is a full read."""
    print(f"{PREFIX}: WARNING: transcript cache: {what}", file=sys.stderr)


def pipeline_digest(directory: Path = Path(__file__).resolve().parent) -> str:
    """The digest of the format and of every ``PIPELINE_GLOB`` module's name and bytes, in name order. A directory
    that cannot be listed raises its own error, and one holding no such module a ``FileNotFoundError`` naming it: a
    digest of the format alone would vouch for no code (review of 57784d4d5)."""
    modules = sorted(module for module in directory.iterdir() if fnmatch(module.name, PIPELINE_GLOB))
    if not modules:
        raise FileNotFoundError(f"no {PIPELINE_GLOB} module in {directory}: the cache cannot name its scan code")
    digest = blake2b(str(FORMAT).encode())
    for module in modules:
        digest.update(module.name.encode() + b"\0" + module.read_bytes() + b"\0")
    return digest.hexdigest()


def verdict(record: JsonObject) -> tuple[str, int]:
    """A decoded record's window-free verdict (the module docstring) and, TIMED, its instant in microseconds."""
    try:
        kind = record.get("type")
        groups = _groups(record, Wants(None, None)).values()
        if not isinstance(kind, str) or not all(_single(fields) for fields in groups):
            return RAW, 0
        if kind != CARRIER_TYPE:
            return INERT, 0
        problems: list[tuple[str, BaseException]] = []
        moment = record_ts(record, problems)
        return (TIMED, micros(moment)) if moment is not None and not problems else (RAW, 0)
    except RECORD_ERRORS:
        return RAW, 0


def _single(fields: JsonObject) -> bool:
    readings = resolutions(fields)
    return readings is not None and len(readings) == 1 and readings[0] is fields


class Builder[T]:
    """The entry a read extends, one complete line at a time (``line`` then, when it returns a classifier, ``commit``).
    ``digest``: the running hash of the kept part, which takes each line as it is read; None when it is not known."""

    def __init__(self, base: Entry, digest: Digest | None = None, keeper: Keeper[T] | None = None) -> None:
        self.entry, self.digest, self.keeper = base, digest, keeper
        self.pending: tuple[int, int, int] = (0, 0, 0)
        self.kind: tuple[str, int] = (RAW, 0)
        self.row: Row | None = None
        self.unnamed: bytes | None = None  # the open line, until its name is read

    def line(self, lineno: int, offset: int, raw: bytes, how: tuple[bool, bool, bool]) -> Seen:
        """Open a complete line as RAW; the returned classifier turns it INERT or TIMED from its decoded record. None
        for a line this entry keeps nothing of. ``how``: (blank, passes the limit prefilter, judged by the scan)."""
        blank, prefiltered, judged = how
        if self.digest is not None:
            self.digest.update(raw)
        if blank or not (judged or self.entry.full):
            self.entry.lines, self.entry.consumed = lineno, offset + len(raw)
            return None
        self.pending, self.kind, self.row = (lineno, offset, len(raw)), (RAW, 0), None
        if prefiltered:
            self.entry.prefiltered.append(lineno)
        self.unnamed = raw if self.entry.full else None
        return self.seen

    def named(self, record: JsonObject | None) -> None:
        """Read the open line's name once: from the record the scan decoded, or from its bytes when it decoded none."""
        raw, self.unnamed = self.unnamed, None
        if raw is not None and self.keeper is not None:
            self.keeper.name(self.entry, raw, self.pending[0], record)

    def seen(self, record: JsonObject) -> None:
        self.named(record)
        self.kind = verdict(record)
        if self.kind[0] == TIMED and self.keeper is not None:
            self.row = self.keeper.row(record, self.pending[0])

    def commit(self) -> None:
        self.named(None)
        lineno, offset, length = self.pending
        kind, moment = self.kind
        if kind == TIMED and self.row != []:  # an empty row: the record feeds nothing, whatever is asked
            self.entry.timed.append([lineno, offset, length, moment])
            self.entry.calls += [self.row] if self.row else []
        elif kind == RAW:
            self.entry.raw.append([lineno, offset, length])
        self.entry.nonblank += 1
        self.entry.lines, self.entry.consumed = lineno, offset + length


class EntryStore:
    """The cache directory: one entry file per transcript path and scan code, named by the digest of both.

    Repositories on two releases scan the same transcripts. With one file per path each release overwrote the
    other's entry and refused it at its next run, so no run was ever warm: on 2026-12-26 five budget reports ran for
    14 to 41 minutes while 0.15.100 and 0.15.101 were both in use."""

    def __init__(self, directory: Path, pipeline: str) -> None:
        self.directory, self.pipeline = directory, pipeline

    def entry_file(self, path: Path) -> Path:
        name = blake2b(self.pipeline.encode() + b"\0" + os.fsencode(str(path)), digest_size=16).hexdigest()
        return self.directory / f"{FILE_PREFIX}{name}.json"

    def load(self, path: Path) -> Entry | None:
        """``path``'s kept entry, else None: an absent one silently, an unreadable or corrupt one with a note."""
        where = self.entry_file(path)
        try:
            with open_regular(where) as handle:
                return entry_in(handle.read())
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, RecursionError, OverflowError) as error:  # JSON, UTF-8: ValueErrors
            note(f"the entry {where} for {path} is ignored and rebuilt by a full read ({type(error).__name__}: "
                 f"{error})")
            return None

    def save(self, path: Path, entry: Entry) -> None:
        """Write ``entry`` atomically (a temporary file renamed over it): a reader sees the old entry or the new."""
        where = self.entry_file(path)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(prefix=where.stem, suffix=".tmp", dir=self.directory)
            with os.fdopen(handle, "wb") as out:
                out.write(entry_out(entry))
            os.replace(temporary, where)
        except OSError as error:
            note(f"the entry {where} for {path} could not be written ({type(error).__name__}: {error})")

    def touch(self, path: Path) -> None:
        """Mark ``path``'s unchanged entry as seen now, so ``prune`` keeps it."""
        try:
            os.utime(self.entry_file(path))
        except OSError as error:
            note(f"the entry for {path} could not be marked as seen ({type(error).__name__}: {error})")

    def legacy(self, item: Path) -> bool:
        """Whether ``item`` is an entry the first release wrote with no ``FILE_PREFIX`` (#5868): a checked entry whose
        name is the digest of the transcript path it stores. A name alone proves nothing (review of 57784d4d5)."""
        if item.suffix != ".json" or len(item.stem) != 32 or item.stem.strip("0123456789abcdef"):
            return False
        try:
            with open_regular(item) as handle:
                entry = entry_in(handle.read())
            return blake2b(os.fsencode(entry.path), digest_size=16).hexdigest() == item.stem
        except FileNotFoundError:
            return False  # a concurrent prune took it
        except (OSError, OverflowError, UnicodeEncodeError) as error:
            # Unreadable, an mtime no float holds, or a path no file name encodes (review of #5870): kept, and said.
            note(f"{item} is left in place: it could not be read to prove it is a cache entry ({type(error).__name__}: "
                 f"{error})")
            return False
        except (ValueError, TypeError, RecursionError):
            return False  # not a cache entry: not ours, left in place

    def prune(self, now: float) -> None:
        """Drop every entry (and left-over temporary file) unseen for ``KEEP_S``: the cache stays bounded."""
        try:
            listed = list(os.scandir(self.directory))
        except FileNotFoundError:
            return
        except OSError as error:
            note(f"{self.directory} could not be listed for pruning ({type(error).__name__}: {error})")
            return
        for item in listed:
            try:
                owned = OWNED.fullmatch(item.name) is not None
                if item.stat().st_mtime < now - KEEP_S and (owned or self.legacy(Path(item.path))):
                    os.unlink(item.path)
            except FileNotFoundError:
                continue  # a concurrent prune took it
            except OSError as error:
                note(f"{item.path} could not be pruned ({type(error).__name__}: {error})")


def _still_there(path: Path) -> bool:
    """Whether a listed transcript still exists; any other failure to read its state is a ``BurnError``."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise BurnError(f"cannot stat transcript {path}: {type(exc).__name__}: {exc}") from exc
    return True


class TranscriptCache(EntryStore):
    """The scan's reads through the kept entries: what may be used of each, and what a read keeps."""

    def __init__(self, directory: Path, pipeline: str) -> None:
        super().__init__(directory, pipeline)
        self.proofs = Proofs()
        #: The listing of each root, kept only by a run that turns this on (the CLI: one run is one snapshot).
        self.listings: dict[Path, list[Path]] | None = None

    def listed(self, root: Path, lister: Callable[[Path], list[Path]]) -> list[Path]:
        """``lister(root)``, or this run's listing of it less the files gone since. A file whose state cannot be read
        is not gone: a ``BurnError`` names it and the cause."""
        if self.listings is None:
            return lister(root)
        if root not in self.listings:
            self.listings[root] = lister(root)
        else:
            self.listings[root] = [path for path in self.listings[root] if _still_there(path)]
        return list(self.listings[root])

    def usable(self, path: Path, fd: int, full: bool, role: str) -> tuple[Entry | None, Proof]:
        """``path``'s entry when it checks out on this descriptor (the module docstring) and holds what is asked, and
        the proof its reading goes on from; else None and the proof of a file not read yet."""
        unread = self.proofs.unread(fd)
        entry = self.load(path)
        if entry is None or not entry.fits(path, os.fstat(fd)) or entry.role != role or full and not entry.full:
            return None, unread
        if entry.pipeline != self.pipeline:
            note(f"the entry for {path} was written by other scan code: it is rebuilt by a full read")
            return None, unread
        if anchors(fd, entry.consumed) != (entry.head, entry.tail):
            note(f"{path} changed before byte {entry.consumed} (its anchors differ): it is read in full")
            return None, unread
        proof = self.proofs.check(path, fd, entry)
        if proof is None:
            note(f"{path} changed before byte {entry.consumed} (its digest differs): it is read in full")
            return None, unread
        return entry, proof

    def records[T](self, path: Path, full: bool, windows: tuple[Window, Window], prefilter: Callable[[bytes], bool],
                   process: Process[T], skipped: Callable[[int], None],
                   keeper: Keeper[T] | None = None) -> Iterator[T]:
        """Every record ``process`` finds in ``path``, as a read of every line finds them, in line order. ``full``:
        every line is judged (else only those ``prefilter`` passes); ``skipped(n)``: n judged lines were skipped."""
        role, stats = "" if keeper is None else keeper.role, self.proofs.stats
        with open_regular(path) as opened:
            fd = opened.fileno()
            entry, proof = self.usable(path, fd, full, role)

            def read(row: list[int]) -> bytes:
                stats.bytes_read += row[2]
                return read_at(fd, path, row)

            if entry is not None:
                yield from replay(read, entry, (full, windows), process, skipped, keeper)
            base = entry or Entry(str(path), 0, 0, 0, 0.0, full=full, role=role)
            builder, start = Builder(base, proof.digest, keeper), base.consumed
            stats.reused, stats.fresh = stats.reused + (entry is not None), stats.fresh + (entry is None)
            yield from fresh(opened.handle, path, (start, base.lines, opened.size), (full, prefilter), process, builder)
            stats.bytes_read += opened.handle.tell() - start
            if keeper is not None:
                keeper.entry = base
            self.settle(path, fd, (builder, start, proof.stamp), entry is not None)

    def settle[T](self, path: Path, fd: int, read: tuple[Builder[T], int, int], used: bool) -> None:
        """Keep the entry a read extended, or whose change time can now be told; else mark a used one as seen."""
        builder, start, stamp = read
        entry = builder.entry
        news = entry.consumed > start or used and stamp not in (0, entry.ctime_ns)
        if news and builder.digest is not None:
            self.keep(path, fd, entry, (builder.digest, stamp))
        elif used:
            self.touch(path)

    def keep(self, path: Path, fd: int, entry: Entry, proof: tuple[Digest, int]) -> None:
        """Save what the next read may resume from, stamped with the file's identity and anchors now; ``proof``: the
        hash of its kept part and the change time that may stand for it."""
        info = os.fstat(fd)
        entry.dev, entry.ino, entry.size, entry.mtime = info.st_dev, info.st_ino, info.st_size, info.st_mtime
        entry.head, entry.tail = anchors(fd, entry.consumed)
        entry.pipeline, entry.digest, entry.ctime_ns = self.pipeline, proof[0].hexdigest(), proof[1]
        self.proofs.remember(path, entry, proof[0])
        self.save(path, entry)


def check_usable(directory: Path) -> None:
    """Create, list and write in ``directory`` BEFORE a cache is installed on it: ``prune`` swallows listing errors,
    so an unusable directory (a regular file, no permission) would otherwise leave a live cache that warns on every
    transcript. Raises the ``OSError`` that ``install_or_note`` turns into the one diagnostic (hstack#6521 section)."""
    directory.mkdir(parents=True, exist_ok=True)
    with os.scandir(directory) as entries:
        next(entries, None)
    with tempfile.TemporaryFile(dir=directory):
        pass


def install(directory: Path | None = None) -> TranscriptCache | None:
    """Turn the cache on for this process (the CLI's ``__main__`` only): every full ``scan`` then runs through it.
    ``$HSTACK_USAGE_BURN_CACHE_DIR`` names the directory, ``off`` turns it off. Entries unseen for ``KEEP_S`` go."""
    import claude_usage_burn_scan as scan  # here: the scan module imports this one

    configured = os.environ.get(ENV, "")
    if configured == "off":
        return None
    chosen = directory or Path(configured or Path.home() / ".hstack/claude-usage-burn-cache").expanduser()
    check_usable(chosen)
    cache = TranscriptCache(chosen, pipeline_digest())
    cache.prune(time.time())
    scan.CACHE = cache
    return cache


def install_or_note(directory: Path | None = None) -> TranscriptCache | None:
    """``install`` for a ``__main__`` block: an unusable directory is one stderr line naming it and the error, then the
    scan runs uncached (the cache only saves time; never a silent fallback). Never call it at import time."""
    try:
        return install(directory)
    except OSError as exc:
        where = directory or os.environ.get(ENV) or "~/.hstack/claude-usage-burn-cache"
        note(f"cannot install in {where}: {exc}; this run reads every transcript line")
        return None
