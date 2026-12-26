"""The ``github`` section's kept readings: one small file, so a row can say how fast its number grows.

``github-growth-history.json`` in the board's state directory holds, per repository and metric, ``[epoch, value]``
samples: at most one an hour, none older than :data:`KEEP_SECONDS`. The epoch is the instant GitHub was read, so a
cached answer served again adds nothing. An offline run reads the file and never writes it. A file that cannot be read
is a named failure, never an empty history, and it is left as it is.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from check_platform.context import Context, state_dir
from check_platform.rows import MeasureError

FILE_NAME: Final = "github-growth-history.json"
DAY: Final = 86400.0
#: A week-old comparison plus its tolerance, and one spare day.
KEEP_SECONDS: Final = 9 * DAY
#: An hourly archiver starts a few minutes early or late: 50 min keeps one sample per run.
MIN_GAP_SECONDS: Final = 3000.0
# UNVALIDATED: board choice, no ruling; a holder only reads and replaces one small file, on a host that may be loaded.
LOCK_WAIT_SECONDS: Final = 60.0
LOCK_POLL_SECONDS: Final = 0.1
#: ``(label, how long ago, how far from it a sample may be)``.
SPANS: Final = (("a day", DAY, DAY / 4), ("a week", 7 * DAY, DAY))

Series = dict[str, list[tuple[float, float]]]


def path_for(ctx: Context) -> Path:
    return state_dir(ctx.board, ctx.home) / FILE_NAME


def _load(path: Path) -> dict[str, Series]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {repo: {metric: [(float(at), float(value)) for at, value in samples] for metric, samples in held.items()}
                for repo, held in raw.items()}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise MeasureError(f"read {path}", f"the history cannot be read ({type(exc).__name__}: {exc}); delete it and "
                           "rerun to start a new one") from exc


def _write(path: Path, whole: Mapping[str, Series]) -> None:
    """Replace the file in one step: a run stopped here leaves the previous one."""
    fd, tmp = tempfile.mkstemp(prefix=f".{FILE_NAME}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(whole, handle)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _added(series: Series, measured: Mapping[str, tuple[float, float]]) -> bool:
    """Append each new ``(epoch, value)`` to ``series``; whether any was."""
    added = False
    for metric, (at, value) in measured.items():
        samples = series.setdefault(metric, [])
        if not samples or at - samples[-1][0] >= MIN_GAP_SECONDS:
            samples.append((at, value))
            added = True
    return added


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold the lock file at ``path``; one that stays held past LOCK_WAIT_SECONDS is a named failure."""
    limit = time.monotonic() + LOCK_WAIT_SECONDS
    with path.open("a", encoding="utf-8") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= limit:
                    raise MeasureError(f"lock {path}", f"another board run held it for {LOCK_WAIT_SECONDS:g} s; the "
                                       "readings of this run are not kept") from exc
                time.sleep(LOCK_POLL_SECONDS)
        yield


def record(ctx: Context, measured: Mapping[str, tuple[float, float]]) -> Series:
    """Add each metric's ``(epoch, value)`` under the file's lock, trim, and return this repository's samples."""
    path = path_for(ctx)
    if ctx.offline:
        return _load(path).get(ctx.repo, {})
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path.with_name(f"{FILE_NAME}.lock")):
        whole = _load(path)
        series = whole.setdefault(ctx.repo, {})
        if _added(series, measured):
            floor = ctx.now.timestamp() - KEEP_SECONDS
            whole[ctx.repo] = {metric: [s for s in samples if s[0] >= floor] for metric, samples in series.items()}
            _write(path, whole)
    return whole[ctx.repo]


def change(series: Series, metric: str, at: float, value: float, show: Callable[[float], str]) -> str:
    """``+12 in a day, +80 in a week``; a span with no sample near it says so instead of reading 0."""
    parts: list[str] = []
    missing = 0
    for label, ago, tolerance in SPANS:
        near = [s for s in series.get(metric, []) if abs(at - ago - s[0]) <= tolerance]
        if not near:
            missing += 1
            parts.append(f"no reading {label} ago yet")
            continue
        delta = value - min(near, key=lambda s: abs(at - ago - s[0]))[1]
        parts.append(f"{'-' if delta < 0 else '+'}{show(abs(delta))} in {label}")
    return ", ".join(parts) if missing < len(SPANS) else "no earlier reading to compare yet"
