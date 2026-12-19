"""A persistent, content-keyed cache of the full-tree size gate's per-file measurements.

``check_function_size_cap.py --full-tree`` measures every code file of a revision
on every ``quality`` run: an AST pass per Python file and, per shell file, one
``bash -n`` process plus a share of one ``declare -f`` driver. A pull request
changes a handful of those files, yet on a loaded runner host the step took
700-719 s (PRs #3724, #3729, October 2026). A measurement depends only on the
bytes, how they are measured, the measurer's code and the interpreter, so each
one is kept under exactly those inputs and a run re-measures only what changed.

The key
=======
``<root>/v<SCHEMA>/<mode>/<fingerprint>/<blob>.json``, where

* ``blob`` is the git blob id of the bytes measured, ``sha1("blob <size>\\0" + bytes)``,
  computed here so an uncommitted or untracked file keys like a committed one;
* ``mode`` is how those bytes are measured: ``python``, ``python-template``, ``shell``
  or ``shell-template`` (a ``.j2`` template is measured with its Jinja tags blanked);
* ``fingerprint`` is a sha256 over the source of every module the measurement of
  that language imports or runs (:data:`PYTHON_MEASURER`, :data:`SHELL_MEASURER`)
  plus the interpreter: :func:`python_identity` for Python, ``bash --version`` and
  the locale for shell (``function_size_cap_bash.identity``).

No path is in the key. Caps, exemptions and the path a violation names are applied
after the lookup, from the path, so a renamed file with the same bytes is a hit,
while changed bytes, a changed measurer module or another interpreter is a miss.
Every entry repeats its key; one that disagrees with where it was found is damaged.

What is stored
==============
Only a complete, successful measurement: every Python definition (qualname,
decorators, executable lines) or every shell function (name, executable lines), in
source order, from which the gate builds a report byte-identical to an uncached run.
A file that FAILS to measure is never stored and is measured again on every run: a
Python ``SyntaxError`` names the file's path, which the key omits, and a shell file
is "unmeasurable" on whatever bash prints to stderr, so a ``bash -n`` that could not
fork on a saturated host reads like a syntax error. Stored, that one transient would
fail every later run. A failing file fails the gate anyway: never the steady state.

The cache never decides the verdict
===================================
* An entry that cannot be read, does not parse or has the wrong shape is reported
  on stderr and measured again, then rewritten.
* A directory that cannot be created or written runs the step uncached; a later
  failed write stops writing for the run. Both are said on stderr; neither changes
  the exit code.
* An entry is written to a temporary file beside it, then ``os.replace``-d, so a
  concurrent job on the runner reads the old entry, the new one or none, never half
  of one. No fsync: an entry a crash truncated fails to parse and is measured again.

Location, growth, trust
=======================
* ``$HSTACK_SIZE_GATE_CACHE_DIR`` names the directory; ``off`` (any case) disables
  the cache. Unset or empty: ``$XDG_CACHE_HOME/hstack/size-gate`` when that is an
  absolute path, else ``~/.cache/hstack/size-gate`` (the runner user's home on CI).
* A hit refreshes its entry's mtime once the entry is a day old. At most once a day
  (a stamp file), a run deletes every entry and leftover temporary file untouched
  for :data:`PRUNE_AFTER_DAYS` days: a retired measurer's or interpreter's, and file
  versions no branch carries any more.
* Anything running as the runner's user can write an entry, as it can already write
  the runner's persistent virtualenv: a speed-up for a trusted pool, not a boundary.
"""

from __future__ import annotations

import errno
import hashlib
import importlib
import json
import os
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

CACHE_ENV = "HSTACK_SIZE_GATE_CACHE_DIR"
OFF = "off"
#: The entry layout. A new value starts a fresh ``v<N>`` tree, and the old one ages out.
SCHEMA = 1
#: An entry no run has read or written for this many days is deleted.
PRUNE_AFTER_DAYS = 14
_DAY_SECONDS = 86400.0
_PRUNE_STAMP = ".last-prune"
#: Every module whose source the measurement of a PYTHON file imports or runs: the ruler,
#: the template blanking and codecs of the full-tree mode, and this module's entry format.
PYTHON_MEASURER = ("function_size_cap", "function_size_cap_full_tree", "function_size_cap_cache")
#: The same for a SHELL file: bash's parse and its driver, plus the full-tree glue and this module.
#: ``tests/test_function_size_cap_cache.py`` fails when a measurer imports a module outside its tuple.
SHELL_MEASURER = ("function_size_cap_shell", "function_size_cap_bash",
                  "function_size_cap_full_tree", "function_size_cap_cache")

T = TypeVar("T")


class CacheUnavailable(RuntimeError):
    """The cache cannot key this run (a measurer source it cannot read); the run goes uncached."""


def blob_id(data: bytes) -> str:
    """The git blob id of ``data`` (SHA-1 object format), as ``git hash-object`` prints it."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def python_identity() -> str:
    """The interpreter a Python measurement depends on: ``ast`` is the running interpreter's own parser."""
    return f"{sys.implementation.name} {sys.version}"


def module_source(name: str) -> bytes:
    """The source of module ``name`` as this process LOADED it, so the hash covers the code that runs. The default
    ``SizeGateCache.source_of``; a test passes its own reader instead."""
    module = sys.modules.get(name) or importlib.import_module(name)
    if module.__file__ is None:
        raise CacheUnavailable(f"module {name} has no source file to fingerprint")
    try:
        return Path(module.__file__).read_bytes()
    except OSError as error:
        raise CacheUnavailable(f"cannot read {module.__file__} to fingerprint it: {error}") from error


def fingerprint(modules: tuple[str, ...], interpreter: str,
                source_of: Callable[[str], bytes] | None = None) -> str:
    """sha256 over the entry schema, each measurer module's source (read by ``source_of``, default
    :func:`module_source`), and the interpreter identity."""
    read = module_source if source_of is None else source_of
    digest = hashlib.sha256(f"hstack size-gate cache v{SCHEMA}\n".encode())
    for name in modules:
        source = read(name)
        digest.update(f"{name} {len(source)}\n".encode())
        digest.update(source)
    digest.update(interpreter.encode())
    return digest.hexdigest()


@dataclass(frozen=True)
class CacheKey:
    """Where one measurement lives: how the bytes were measured, by which measurer, and which bytes."""

    mode: str
    fingerprint: str
    blob: str

    def relative(self) -> Path:
        return Path(self.mode, self.fingerprint, f"{self.blob}.json")

    def fields(self) -> list[str]:
        return [self.mode, self.fingerprint, self.blob]


def cache_root(environ: Mapping[str, str]) -> Path | None:
    """The configured cache directory; ``None`` when ``$HSTACK_SIZE_GATE_CACHE_DIR`` is ``off``.

    Raises ``RuntimeError`` (from ``pathlib``) when the default needs a home directory nobody can name.
    """
    configured = environ.get(CACHE_ENV, "")
    if configured.strip().lower() == OFF:
        return None
    if configured:
        return Path(configured).expanduser()
    xdg = environ.get("XDG_CACHE_HOME", "")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache"
    return base / "hstack" / "size-gate"


def _warn(message: str) -> None:
    print(f"::warning::full-tree size gate cache: {message}", file=sys.stderr)


def _entry_value(data: bytes, key: CacheKey) -> object:
    """The value stored in an entry's bytes; ``ValueError`` when they are not a whole entry for ``key``."""
    envelope = json.loads(data)
    if not isinstance(envelope, dict) or set(envelope) != {"schema", "key", "value"}:
        raise ValueError("not an entry object with exactly schema, key and value")
    schema = envelope["schema"]
    if isinstance(schema, bool) or schema != SCHEMA:
        raise ValueError(f"schema {schema!r}, expected {SCHEMA}")
    if envelope["key"] != key.fields():
        raise ValueError(f"it is the entry of {envelope['key']!r}, not of {key.fields()!r}")
    return envelope["value"]


def _remove_if_empty(directory: Path) -> None:
    """Remove ``directory`` when nothing is left in it; a concurrent writer may have just used it."""
    try:
        directory.rmdir()
    except FileNotFoundError:
        return
    except OSError as error:
        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise


@dataclass
class SizeGateCache:
    """One run's view of the cache: lookups, writes, and what it did, for the closing report.

    ``directory`` is ``<root>/v<SCHEMA>``, or ``None`` when the run is uncached; ``state`` says which and why.
    """

    directory: Path | None
    state: str
    hits: dict[str, int] = field(default_factory=dict)
    misses: dict[str, int] = field(default_factory=dict)
    written: int = 0
    damaged: int = 0
    pruned: int = 0
    #: Reads a measurer module's source for the fingerprint; ``module_source`` (looked up when the cache is made).
    source_of: Callable[[str], bytes] = field(default_factory=lambda: module_source)
    _writable: bool = True
    _now: float = field(default_factory=time.time)
    _fingerprints: dict[tuple[str, ...], str] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.directory is not None

    def fingerprint(self, modules: tuple[str, ...], interpreter: Callable[[], str]) -> str | None:
        """The measurer fingerprint, once per run; ``None``, and uncached from here on, when it cannot be read."""
        if self.directory is None:
            return None
        if modules not in self._fingerprints:
            try:
                self._fingerprints[modules] = fingerprint(modules, interpreter(), self.source_of)
            except CacheUnavailable as error:
                _warn(f"{error}; running UNCACHED")
                self.directory, self.state = None, f"UNCACHED: {error}"
                return None
        return self._fingerprints[modules]

    def fetch(self, key: CacheKey, decode: Callable[[object], T]) -> T | None:
        """The stored measurement for ``key``; ``None`` (a miss) when absent, or damaged, which is reported."""
        if self.directory is None:
            return None
        path = self.directory / key.relative()
        try:
            value = decode(self._read(path, key))
        except FileNotFoundError:
            self._count(self.misses, key)
            return None
        except (OSError, ValueError) as error:
            self.damaged += 1
            _warn(f"damaged entry {path} ({error}); measured again")
            self._count(self.misses, key)
            return None
        self._count(self.hits, key)
        return value

    @staticmethod
    def _count(tally: dict[str, int], key: CacheKey) -> None:
        tally[key.mode] = tally.get(key.mode, 0) + 1

    def _read(self, path: Path, key: CacheKey) -> object:
        with path.open("rb") as handle:
            data = handle.read()
            modified = os.fstat(handle.fileno()).st_mtime
        value = _entry_value(data, key)
        if modified < self._now - _DAY_SECONDS:
            self._touch(path)
        return value

    def _touch(self, path: Path) -> None:
        """Mark a used entry as used, so pruning keeps it."""
        try:
            os.utime(path)
        except OSError as error:
            self._stop_writing(f"cannot refresh {path} ({error})")

    def store(self, key: CacheKey, value: object) -> None:
        """Write ``value`` for ``key`` atomically; a failure is said once and ends writing for this run."""
        if self.directory is None or not self._writable:
            return
        path = self.directory / key.relative()
        temporary = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        payload = json.dumps({"schema": SCHEMA, "key": key.fields(), "value": value}, separators=(",", ":"))
        try:
            # Every time, not once per directory: another job's prune may have just removed an empty one.
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, path)
        except OSError as error:
            self._stop_writing(f"cannot write {path} ({error}){_discard(temporary)}")
            return
        self.written += 1

    def _stop_writing(self, why: str) -> None:
        if self._writable:
            _warn(f"{why}; nothing more is stored by this run")
        self._writable = False

    def prune(self) -> None:
        """At most once a day, delete every entry and temporary file untouched for PRUNE_AFTER_DAYS days."""
        if self.directory is None or not self._writable:
            return
        stamp = self.directory / _PRUNE_STAMP
        try:
            if _modified(stamp) > self._now - _DAY_SECONDS:
                return
            stamp.touch()
            self._prune_older_than(self.directory, self._now - PRUNE_AFTER_DAYS * _DAY_SECONDS)
        except OSError as error:
            self._stop_writing(f"cannot prune {self.directory} ({error})")

    def _prune_older_than(self, directory: Path, cutoff: float) -> None:
        emptied: set[Path] = set()
        for entry in directory.glob("*/*/*"):
            if not entry.name.endswith((".json", ".tmp")):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    self.pruned += 1
                    emptied.add(entry.parent)
            except FileNotFoundError:
                continue  # another job on this runner pruned or replaced it first
        for parent in emptied:
            _remove_if_empty(parent)

    def report(self) -> str:
        """One line for the step log: where the cache is, how much of the tree came from it, what changed."""
        if self.directory is None:
            return f"full-tree size gate cache: {self.state}; every file was measured"
        modes = sorted(set(self.hits) | set(self.misses))
        split = ", ".join(f"{mode} {self.hits.get(mode, 0)}/{self.hits.get(mode, 0) + self.misses.get(mode, 0)}"
                          for mode in modes)
        hits, total = sum(self.hits.values()), sum(self.hits.values()) + sum(self.misses.values())
        return (
            f"full-tree size gate cache: {self.state}: {hits} of {total} file(s) from the cache ({split or 'none'}); "
            f"{self.written} stored, {self.damaged} damaged, {self.pruned} pruned"
        )


def _modified(path: Path) -> float:
    """``path``'s mtime; 0 when it does not exist."""
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def _discard(temporary: Path) -> str:
    """Remove a temporary file a failed write left; the clause to append to the warning when that fails too."""
    try:
        temporary.unlink(missing_ok=True)
    except OSError as error:
        return f"; temporary file {temporary} left behind ({error})"
    return ""


def _unwritable(directory: Path) -> str | None:
    """Why ``directory`` cannot hold entries after creating it; ``None`` when a probe file writes and goes."""
    probe = directory / f".probe.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as error:
        return str(error)
    return None


def uncached(why: str) -> SizeGateCache:
    """A cache that measures everything, its reason said on stderr now and in the closing report."""
    _warn(f"{why}; running UNCACHED")
    return SizeGateCache(None, f"UNCACHED: {why}")


def open_cache(environ: Mapping[str, str] | None = None) -> SizeGateCache:
    """This run's cache per ``$HSTACK_SIZE_GATE_CACHE_DIR``; an unusable directory runs uncached, said once."""
    environ = os.environ if environ is None else environ
    try:
        root = cache_root(environ)
    except RuntimeError as error:  # pathlib's "Could not determine home directory"
        return uncached(f"no cache directory: {error}")
    if root is None:
        return SizeGateCache(None, f"off (${CACHE_ENV}={environ.get(CACHE_ENV, '')})")
    directory = root / f"v{SCHEMA}"
    problem = _unwritable(directory)
    if problem is not None:
        return uncached(f"{directory} cannot be created or written ({problem})")
    return SizeGateCache(directory, str(directory))
