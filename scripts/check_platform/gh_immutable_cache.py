"""A bounded file cache for GitHub answers that can never change, shared by every reader of a board batch (row b16).

WHAT may be stored: only an answer that cannot change, under a key that names everything it depends on. The CALLER
owns that judgement; this module never decides it. The board has two callers:

- the pool-tier job pages: the jobs of ONE ATTEMPT of a run the listing returned as ``status=completed`` (a rerun is
  another attempt, so another key);
- the reviews section's records: one merged PR reduced to its verdicts, keyed by the PR's ``updatedAt`` (an update is
  another key), in their own ``reviews`` folder (hstack#6447).

SHARED: one directory per host (:func:`default_root`), so every reader of a batch (the board's reader, an owner's
runner, a second board run an hour later, a replay) answers the same pages from one place and a cache hit spends no
GitHub call. :func:`shared` returns one process-wide instance per directory.

AN UNREADABLE ENTRY IS A MISS, NEVER A WRONG ANSWER. An entry that exists but cannot be read, is not the JSON this
module wrote, or names another key is named on stderr (file and cause), removed, and read as a miss, so the answer is
fetched again and stored afresh. It is never returned. A write that fails is named the same way and never fails the
read it follows: the cache only ever saves calls. :meth:`ImmutableCache.get` itself raises :class:`ImmutableCacheError`
so a caller that wants the failure sees it.

BOUNDED: at most ``MAX_ENTRIES`` entries per folder; a write that finds more removes the oldest (by modification
time) down to ``PRUNE_TO``. Writes are atomic (a temporary file in the same directory, then ``os.replace``).

WHERE: ``$HSTACK_GH_IMMUTABLE_CACHE`` (an absolute directory; tests point it at a temporary one), else
``gh-immutable`` under the tool folder of ``$XDG_CACHE_HOME`` (else ``~/.cache``), created 0700.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

CACHE_ENV: Final = "HSTACK_GH_IMMUTABLE_CACHE"
CACHE_DIRS: Final = ("hstack", "gh-immutable")
# What a folder keeps after a cut must hold every page the board reads of its 7-day window, with room for growth: a page
# cut too early is one more GitHub call when a changed setting empties the board's own cache, and the tier-wait sample
# has 400 calls and 450 s. Measured 2026-12-28: one sample needs the pages of 3,086 runs, so a cut to 3,072 left two of
# the seven days. An entry takes one 4 KiB block (a job page 1.3 KB, a review record 1.8 KB on average): 48 MiB a folder.
MAX_ENTRIES: Final = 12_288
PRUNE_TO: Final = 10_240
SCHEMA: Final = 1
_TMP_PREFIX: Final = ".tmp-"
_SUFFIX: Final = ".json"
_ENTRY_NAME: Final = re.compile(r"[0-9a-f]{64}\.json")


class ImmutableCacheError(RuntimeError):
    """The cache could not be read or written; the message names the file and the fix."""


def default_root() -> Path:
    """``$HSTACK_GH_IMMUTABLE_CACHE``, else the XDG cache directory's ``gh-immutable`` (module docstring)."""
    pinned = os.environ.get(CACHE_ENV, "")
    if pinned:
        root = Path(pinned)
        if not root.is_absolute():
            raise ImmutableCacheError(f"{CACHE_ENV}={pinned!r} must be an absolute directory")
        return root
    base = Path(os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache"))
    return base.joinpath(*CACHE_DIRS)


@dataclass(frozen=True)
class ImmutableCache:
    """Answers that cannot change, one JSON file per key (module docstring)."""

    root: Path
    max_entries: int = MAX_ENTRIES
    prune_to: int = PRUNE_TO

    def path_of(self, key: str) -> Path:
        return self.root / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}{_SUFFIX}"

    def get(self, key: str) -> str | None:
        """The stored answer for ``key``; ``None`` only when no entry exists. Anything unreadable raises."""
        path = self.path_of(key)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            raise ImmutableCacheError(f"immutable cache entry {path} (key {key!r}) is unreadable: {exc}") from exc
        try:
            entry = json.loads(text)
        except ValueError as exc:
            raise ImmutableCacheError(f"immutable cache entry {path} (key {key!r}) is not JSON ({exc})") from exc
        if (not isinstance(entry, dict) or entry.get("schema") != SCHEMA or entry.get("key") != key
                or not isinstance(entry.get("value"), str)):
            raise ImmutableCacheError(f"immutable cache entry {path} does not hold schema {SCHEMA} for key {key!r} "
                                      f"(got {text[:200]!r})")
        return str(entry["value"])

    def put(self, key: str, value: str) -> None:
        """Store ``value`` for ``key`` atomically, then keep the directory within its bound."""
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=_SUFFIX, dir=self.root)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump({"schema": SCHEMA, "key": key, "value": value}, out)
                os.replace(tmp, self.path_of(key))
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
                raise
            self._prune()
        except OSError as exc:
            raise ImmutableCacheError(f"immutable cache {self.root}: storing key {key!r} failed: {exc}") from exc

    def entries(self) -> list[Path]:
        """Only files named as :meth:`path_of` names them: an unrelated JSON file is never pruned."""
        return [p for p in self.root.iterdir() if p.suffix == _SUFFIX and _ENTRY_NAME.fullmatch(p.name) is not None]

    def written_since(self, since: float) -> Iterator[tuple[str, str]]:
        """Key and answer of every entry written at or after ``since`` (epoch seconds), newest first, for a reader that
        does not know the keys. One that cannot be read is named on stderr and skipped: its owner removes it."""
        if not self.root.is_dir():
            return
        aged: list[tuple[float, Path]] = []
        for path in self.entries():
            with contextlib.suppress(FileNotFoundError):  # pruned or replaced meanwhile
                aged.append((path.stat().st_mtime, path))
        for written, path in sorted(aged, reverse=True):
            if written < since:
                return
            try:
                key = str(json.loads(path.read_text(encoding="utf-8"))["key"])
                if self.path_of(key) != path:
                    raise ValueError(f"it names key {key!r}, which belongs in another file")
                value = self.get(key)
            except (OSError, KeyError, TypeError, ValueError, ImmutableCacheError) as exc:
                print(f"check-platform: immutable cache entry {path} is skipped: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                continue
            if value is not None:
                yield key, value

    def _prune(self) -> None:
        if len(os.listdir(self.root)) <= self.max_entries:  # every write asks, and the names alone answer it
            return
        entries = self.entries()
        if len(entries) <= self.max_entries:
            return
        aged: list[tuple[float, Path]] = []
        for path in entries:
            with contextlib.suppress(FileNotFoundError):
                aged.append((path.stat().st_mtime, path))
        aged.sort()
        for _mtime, path in aged[:max(0, len(aged) - self.prune_to)]:
            path.unlink(missing_ok=True)

    def read(self, key: str) -> str | None:
        """:meth:`get`, with an unreadable entry named on stderr, removed and read as a miss."""
        try:
            return self.get(key)
        except ImmutableCacheError as exc:
            print(f"check-platform: {exc}; removed, read as a miss", file=sys.stderr)
            with contextlib.suppress(OSError):  # a root that is no directory has nothing to remove
                self.path_of(key).unlink(missing_ok=True)
            return None

    def write(self, key: str, value: str) -> None:
        """:meth:`put`, a failure named on stderr and never raised: the read it follows already has its answer."""
        try:
            self.put(key, value)
        except ImmutableCacheError as exc:
            print(f"check-platform: {exc}; the answer is served uncached", file=sys.stderr)


_SHARED: dict[Path, ImmutableCache] = {}


def shared(family: str = "") -> ImmutableCache:
    """The one :class:`ImmutableCache` of this process for :func:`default_root`, or for its ``family`` folder: each
    folder holds its own bound, so one family's writes never evict another's entries."""
    root = default_root() / family
    return _SHARED.setdefault(root, ImmutableCache(root))


def immutable_pages(fetch: Callable[[str], object], *, scope: str,
                    cache: ImmutableCache | None = None) -> Callable[[str], object]:
    """``fetch`` (path -> parsed answer) through the shared cache, keyed by ``scope`` and the path.

    The CALLER vouches that every path it passes names an answer that cannot change; ``scope`` names what else the
    answer depends on (the repository, the ``--jq`` projection). A failed fetch is never stored.
    """
    store = cache if cache is not None else shared()

    def read(path: str) -> object:
        key = f"{scope}|{path}"
        stored = store.read(key)
        if stored is not None:
            try:
                return json.loads(stored)
            except ValueError:
                print(f"check-platform: immutable cache value of {key!r} is not JSON; read as a miss", file=sys.stderr)
        answer = fetch(path)
        store.write(key, json.dumps(answer))
        return answer

    return read
