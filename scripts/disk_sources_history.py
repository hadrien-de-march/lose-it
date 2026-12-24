"""The readings history of ``disk_sources.py`` and the rates measured from it.

``<state>/readings.jsonl`` holds one line per host and census: ``at`` (UTC ISO), ``at_epoch``, ``host``, ``volume``
(size, used, free in GiB) and ``sources`` {display path: reading}. A reading is ``{gib, apparent_gib, files, method,
as_of, carried}``; one that could not be measured is ``{gib: null, reason}``, NEVER 0 (a fake 0 followed by a real
reading reads as growth). ``as_of`` is when the bytes were read: a reading a later census carries forward keeps its
``as_of``, so a rate is only ever fitted between two real measurements; a lower bound (:func:`exact`) is never one.

Writers serialise on an exclusive ``flock`` of ``<file>.lock`` (never the readings file itself, which a trim replaces):
a census appends its line, and a trim reads, filters and replaces the file, each under that lock, so a trim never
drops a line another census appended meanwhile (hstack#5768).

A RATE is measured: the change between the first and the last reading of the window, per hour (``net``), and the sum
of the rises alone (``gross``: what the source wrote before any cleaning removed bytes). Fewer than two readings, or
readings closer than ``min_span_h``, give NO rate (None): the caller says "unrated" and never guesses 0.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

READINGS: Final = "readings.jsonl"
DEFAULT_WINDOW_H: Final = 24.0  # One day: the cadence of most hosts' cleanings.
DEFAULT_MIN_SPAN_H: Final = 0.5  # A shorter span fits noise (a burst of scratch), not a rate.
Point = tuple[float, float]


class HistoryError(ValueError):
    """A history file holds a line that is not a JSON object; the message names the file and the line."""


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def epoch(value: Any) -> float:
    """Seconds since the epoch of an ISO instant or of an epoch number."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return datetime.fromisoformat(str(value)).timestamp()


def read_lines(path: Path) -> list[dict[str, Any]]:
    """Every line of a JSONL file (absent: none). A line that is not a JSON object raises HistoryError naming it.
    Split on newlines alone: ``str.splitlines`` also splits on U+0085, U+2028 and U+2029, which a source's name may
    carry and :func:`append_line` writes unescaped."""
    if not path.exists():
        return []
    out = []
    for number, text in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not text.strip():
            continue
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HistoryError(f"{path}:{number}: not JSON ({exc})") from exc
        if not isinstance(doc, dict):
            raise HistoryError(f"{path}:{number}: a {type(doc).__name__}, not a JSON object")
        out.append(doc)
    return out


@contextmanager
def _writer_lock(path: Path) -> Iterator[None]:
    """The exclusive lock every writer of ``path`` holds: a sidecar ``<file>.lock`` whose inode never changes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def append_line(path: Path, doc: dict[str, Any]) -> None:
    with _writer_lock(path), path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(doc, ensure_ascii=False, sort_keys=True) + "\n")


def trim(path: Path, keep_days: float, now_epoch: float) -> int:
    """Drop the lines older than ``keep_days`` (atomic rewrite, under the writer lock); the count dropped. The history
    is a disk source too."""
    with _writer_lock(path):
        return _trim_locked(path, keep_days, now_epoch)


def _trim_locked(path: Path, keep_days: float, now_epoch: float) -> int:
    lines = read_lines(path)
    kept = [doc for doc in lines if now_epoch - epoch(doc.get("at_epoch", now_epoch)) <= keep_days * 86400]
    if len(kept) == len(lines):
        return 0
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.writelines(json.dumps(doc, ensure_ascii=False, sort_keys=True) + "\n" for doc in kept)
    os.replace(name, path)
    return len(lines) - len(kept)


def exact(reading: dict[str, Any]) -> bool:
    """Whether a reading is a complete measurement: a figure that is neither a ``lower_bound`` nor, as an older
    census wrote one, a figure with ``unreadable`` entries (hstack#5768)."""
    return reading.get("gib") is not None and not (reading.get("lower_bound") or reading.get("unreadable"))


def latest(lines: list[dict[str, Any]], host: str) -> dict[str, Any] | None:
    mine = [doc for doc in lines if doc.get("host") == host]
    return max(mine, key=lambda doc: float(doc["at_epoch"])) if mine else None


def series(lines: list[dict[str, Any]], host: str) -> dict[str, list[Point]]:
    """Per source, its real measurements (epoch of ``as_of``, GiB), oldest first, one point per ``as_of``."""
    seen: dict[str, dict[float, float]] = {}
    for doc in lines:
        if doc.get("host") != host:
            continue
        for name, reading in (doc.get("sources") or {}).items():
            if exact(reading) and reading.get("as_of"):
                seen.setdefault(name, {})[epoch(reading["as_of"])] = float(reading["gib"])
    return {name: sorted(points.items()) for name, points in seen.items()}


@dataclass(frozen=True)
class Rate:
    net: float  # GiB/h, signed: the change between the window's first and last reading.
    gross: float  # GiB/h, >= 0: the rises alone, what the source wrote before any cleaning.
    n: int
    span_h: float

    @property
    def basis(self) -> str:
        return f"[M] {self.n} readings over {self.span_h:.1f} h"


def rate(points: list[Point], now_epoch: float, window_h: float = DEFAULT_WINDOW_H,
         min_span_h: float = DEFAULT_MIN_SPAN_H) -> Rate | None:
    """The measured rate of a series inside the window ending now; None without two readings ``min_span_h`` apart."""
    inside = [point for point in points if 0 <= now_epoch - point[0] <= window_h * 3600]
    if len(inside) < 2:
        return None
    span_h = (inside[-1][0] - inside[0][0]) / 3600
    if span_h < min_span_h:
        return None
    rises = sum(max(0.0, later[1] - earlier[1]) for earlier, later in zip(inside, inside[1:], strict=False))
    return Rate((inside[-1][1] - inside[0][1]) / span_h, rises / span_h, len(inside), span_h)
