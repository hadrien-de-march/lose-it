"""The board's answers on disk: one JSON file of timestamped entries, saved no oftener than its size allows.

A save rewrites the whole file. Until 2026-12-23 every live read saved it, so a run of 500 reads over a 132 MB file
wrote 66 GB, and on a loaded host one save took 20 s. Two rules bound that cost:

- **Spacing.** After a save, the next one waits ``save_gap`` times what the last one took, whatever the size of the file
  or the load of the host. Two saves do not wait: the first (:meth:`AnswerCache.prepare`), before a run measures
  anything, and the last (:meth:`AnswerCache.flush`), which saves what is left at its end, a run stopped by a signal
  included. ``save_gap=0`` saves on every change.
- **Retention.** An answer is only ever served to the configuration that measured it (the ``<scope>|`` prefix of its
  key), so the entries of another configuration are kept one day, for a second checkout on the same host, and this
  configuration's seven. Before, each configuration change left a full copy behind for a week: 120 of those 132 MB.
  An answer that no setting changes is kept under :func:`lasting_key` instead: every configuration of the same login is
  served it, for seven days.

- **Size.** Each save leaves out the answers over :data:`ANSWER_MAX_BYTES`, those it found in the file too, and names
  them on stderr; the run keeps them in memory. On 2026-12-27 a
  few such answers, 14 MB each, had made another repository's file 1.58 GB, and each run that opened it took 6 GB.
  A file whose one entry holds many answers states its own bound (``answer_max_bytes``).

Two boards of one host may run at once. A save first takes in what another board saved since this one read the file (the
newer of two answers to one key wins), so neither erases what the other paid GitHub calls for, and leaves out what that
board dropped. A file that broke meanwhile is refused at every save until it is repaired, never written over.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Final

from check_platform.rows import MeasureError
from check_platform.state_lock import locked

#: Entries of the run's own configuration older than this are dropped when the cache is saved.
CACHE_RETENTION_SECONDS: Final = 7 * 86400
#: Entries of any other configuration are dropped after this.
OTHER_SCOPE_RETENTION_SECONDS: Final = 86400
#: The board run's spacing: after a save, fifty times its cost before the next one.
RUN_SAVE_GAP: Final = 50.0
#: UNVALIDATED: judged. The largest answer of hstack's own board was 0.42 MB on 2026-12-27, over 7,644 of them.
ANSWER_MAX_BYTES: Final = 1_000_000

#: How the key of an answer that no setting of the board changes starts.
LASTING: Final = "any-setting|"

Entry = dict[str, object]


def lasting_key(login: str, key: str) -> str:
    """The key of an answer that depends on the ``login`` that asked and on the question ``key`` alone, so a changed or
    a new setting of the board does not have it read again. The CALLER vouches for that: ``key`` names the whole
    question, and nothing the board's settings choose went into the answer."""
    return f"{LASTING}{login}|{key}"


def scoped_key(scope: str, key: str) -> str:
    """``key`` as the file holds it: under the configuration ``scope``, a :func:`lasting_key` as it is."""
    return key if key.startswith(LASTING) else f"{scope}|{key}"


def cache_entries(raw: object, path: Path) -> dict[str, Entry]:
    """The entries of a cache file, or a named failure on anything that is not one."""
    if not isinstance(raw, dict):
        raise MeasureError(f"read {path}", "cache must be an object of timestamped entries; delete it")
    entries: dict[str, Entry] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict) or "data" not in entry:
            raise MeasureError(f"read {path}", f"malformed cache entry {key!r}; delete it")
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, int | float):
            raise MeasureError(f"read {path}", f"cache entry {key!r} has an invalid timestamp; delete it")
        try:
            finite = math.isfinite(at)
        except OverflowError as exc:
            raise MeasureError(f"read {path}", f"cache entry {key!r} timestamp overflows; delete it") from exc
        if not finite:
            raise MeasureError(f"read {path}", f"cache entry {key!r} has an invalid timestamp; delete it")
        entries[key] = entry
    return entries


def too_large(texts: dict[str, str], known: set[str], bound: int) -> set[str]:
    """The keys whose entry, as JSON, is over what the file takes; those not in ``known`` are said on stderr."""
    found = {key for key, text in texts.items() if len(text) > bound}
    for key in sorted(found - known):
        print(f"check-platform: the answer {key[:200]} is {len(texts[key])} bytes, over the {bound} the "
              "cache file takes: this run uses it, the next one reads it again. Let its reader keep only what "
              "the row needs",
              file=sys.stderr)
    return found


class AnswerCache:
    """The entries of ``path``, read once; ``now`` stamps and ages them. A ``read_only`` one, an offline run's, drops
    and saves nothing: it measures no answer, and a save would lose the old ones the run is asked to show."""

    def __init__(self, path: Path, now: float, *, save_gap: float = 0.0, read_only: bool = False,
                 clock: Callable[[], float] = time.monotonic, answer_max_bytes: int | None = None) -> None:
        #: The configuration of the run, as in the keys' ``<scope>|`` prefix.
        self.scope = ""
        self._path = path
        self._now = now
        self._gap = save_gap
        self._read_only = read_only
        self._clock = clock
        self._max_bytes = ANSWER_MAX_BYTES if answer_max_bytes is None else answer_max_bytes
        self._entries: dict[str, Entry] | None = None
        self._unsaved = False
        self._next_save = -math.inf
        #: The file as this cache last read or wrote it, and the keys dropped and written since; a dropped one with the
        #: instant up to which its answers are refused.
        self._seen: tuple[int, int, int] | None = None
        self._dropped: dict[str, float] = {}
        self._written: set[str] = set()
        #: The answers the last save left out as too large: in memory only, so no other board dropped them.
        self._too_large: set[str] = set()

    def _stamp(self) -> tuple[int, int, int] | None:
        try:
            found = self._path.stat()
        except FileNotFoundError:
            return None
        return found.st_ino, found.st_mtime_ns, found.st_size

    def _read(self) -> dict[str, Entry]:
        stamp = self._stamp()  # before the read: a file replaced meanwhile is read again at the next save
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            loaded = {}
        except (OSError, ValueError) as exc:
            raise MeasureError(f"read {self._path}", f"cache unreadable ({exc}); delete it") from exc
        entries = cache_entries(loaded, self._path)
        self._seen = stamp  # only a file that could be read counts as seen
        return entries

    def entries(self) -> dict[str, Entry]:
        if self._entries is None:
            self._entries = self._read()
        return self._entries

    def _take_in(self) -> None:
        """Follow what another board saved since this one last read or wrote the file: its new answers come in, except
        those this one dropped or older, and the ones it dropped go, except those this one measured."""
        mine = self.entries()
        if self._stamp() == self._seen:
            return
        disk = self._read()
        for key in mine.keys() - disk.keys() - self._written - self._too_large:
            del mine[key]
        for key, entry in disk.items():
            held, at = mine.get(key), float(str(entry["at"]))
            newer = held is None or at > float(str(held["at"]))
            if newer and at > self._dropped.get(key, -math.inf):
                mine[key] = entry

    def put(self, key: str, data: object) -> None:
        self.entries()[key] = {"at": self._now, "data": data}
        self._dropped.pop(key, None)
        self._written.add(key)
        self._changed()

    def drop(self, keys: Iterable[str]) -> None:
        if self._read_only:
            return
        for key in keys:
            held = self.entries().pop(key, None)
            # The answer dropped can come from a board that started after this one, so be newer than ``now``.
            measured = self._now if held is None else float(str(held["at"]))
            self._dropped[key] = max(self._now, measured, self._dropped.get(key, -math.inf))
            self._written.discard(key)
        self._changed()

    def _changed(self) -> None:
        self._unsaved = True
        if self._clock() >= self._next_save:
            self.flush()

    def _kept(self, key: str, entry: Entry) -> bool:
        own = key.startswith((f"{self.scope}|", LASTING))
        age = self._now - float(str(entry["at"]))
        return age <= (CACHE_RETENTION_SECONDS if own else OTHER_SCOPE_RETENTION_SECONDS)

    def prepare(self) -> None:
        """Save once before the run measures anything: it raises here, not at the end, when the disk refuses."""
        self._unsaved = True
        self.flush()

    def flush(self) -> None:
        """Save what is not on disk yet; nothing when everything is, or when the cache is read-only."""
        if self._read_only or not self._unsaved:
            return
        started = self._clock()
        self.entries()  # an unreadable file is named before anything is written beside it
        with locked(self._path.parent):
            self._take_in()
            kept = {key: entry for key, entry in self.entries().items() if self._kept(key, entry)}
            self._replace(kept)
        self._entries, self._unsaved = kept, False
        ended = self._clock()
        self._next_save = ended + self._gap * (ended - started)

    def _replace(self, kept: dict[str, Entry]) -> None:
        # One temporary file per process: a board that died while saving leaves nothing another one writes into.
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
        texts = {key: json.dumps(entry) for key, entry in kept.items()}
        left_out = too_large(texts, self._too_large, self._max_bytes)
        lines = (f"{json.dumps(key)}: {text}" for key, text in texts.items() if key not in left_out)
        try:
            tmp.write_text("{" + ", ".join(lines) + "}", encoding="utf-8")
            os.replace(tmp, self._path)
        finally:
            tmp.unlink(missing_ok=True)
        self._seen, self._too_large = self._stamp(), left_out
        self._dropped.clear()
        self._written.clear()
