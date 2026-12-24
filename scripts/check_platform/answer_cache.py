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
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Final

from check_platform.rows import MeasureError

#: Entries of the run's own configuration older than this are dropped when the cache is saved.
CACHE_RETENTION_SECONDS: Final = 7 * 86400
#: Entries of any other configuration are dropped after this.
OTHER_SCOPE_RETENTION_SECONDS: Final = 86400
#: The board run's spacing: after a save, fifty times its cost before the next one.
RUN_SAVE_GAP: Final = 50.0

Entry = dict[str, object]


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


class AnswerCache:
    """The entries of ``path``, read once; ``now`` stamps and ages them. A ``read_only`` one, an offline run's, drops
    and saves nothing: it measures no answer, and a save would lose the old ones the run is asked to show."""

    def __init__(self, path: Path, now: float, *, save_gap: float = 0.0, read_only: bool = False,
                 clock: Callable[[], float] = time.monotonic) -> None:
        #: The configuration of the run, as in the keys' ``<scope>|`` prefix.
        self.scope = ""
        self._path = path
        self._now = now
        self._gap = save_gap
        self._read_only = read_only
        self._clock = clock
        self._entries: dict[str, Entry] | None = None
        self._unsaved = False
        self._next_save = -math.inf

    def entries(self) -> dict[str, Entry]:
        if self._entries is None:
            try:
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = {}
            except (OSError, ValueError) as exc:
                raise MeasureError(f"read {self._path}", f"cache unreadable ({exc}); delete it") from exc
            self._entries = cache_entries(loaded, self._path)
        return self._entries

    def put(self, key: str, data: object) -> None:
        self.entries()[key] = {"at": self._now, "data": data}
        self._changed()

    def drop(self, keys: Iterable[str]) -> None:
        if self._read_only:
            return
        for key in keys:
            self.entries().pop(key, None)
        self._changed()

    def _changed(self) -> None:
        self._unsaved = True
        if self._clock() >= self._next_save:
            self.flush()

    def _kept(self, key: str, entry: Entry) -> bool:
        own = key.startswith(f"{self.scope}|")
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
        kept = {key: entry for key, entry in self.entries().items() if self._kept(key, entry)}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # One temporary file per process: two boards of one host may save at the same time.
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(kept), encoding="utf-8")
            os.replace(tmp, self._path)
        finally:
            tmp.unlink(missing_ok=True)
        self._entries, self._unsaved = kept, False
        ended = self._clock()
        self._next_save = ended + self._gap * (ended - started)
