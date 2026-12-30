"""Read a JSON snapshot only when it is young enough to act on.

The compliant form of the ``stale_input`` rule of ``scripts/check_added_lines.py``: a scheduler, tick or janitor that
acts on a snapshot, cache or board file proves the file's age first, so a writer that died hours ago cannot keep driving
decisions from its last file.

``read_fresh_json(path, max_age_seconds, what)`` returns the parsed JSON, or raises :class:`StaleInputError` naming
``what``, the file, its age and the limit. Nothing passes silently: a missing or unreadable file, a file dated in the
future (a wrong clock or a copied mtime, so its age is unknown) and a body that is not JSON all raise. The age and the
body come from the SAME open file, so a writer replacing the file between the two cannot slip an unchecked body through.

    from fresh_read import read_fresh_json
    board = read_fresh_json(cache_dir / "board.json", 900, "the platform board")
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path


class StaleInputError(RuntimeError):
    """A snapshot that is missing, unreadable, too old, dated in the future or not JSON."""


def _check_limit(max_age_seconds: float, what: str) -> None:
    if isinstance(max_age_seconds, bool) or not math.isfinite(max_age_seconds) or max_age_seconds <= 0:
        raise ValueError(
            f"read_fresh_json({what!r}): max_age_seconds must be a finite number of seconds above 0, got "
            f"{max_age_seconds!r}; an unbounded limit is the stale read this helper refuses"
        )
    if not what.strip():
        raise ValueError("read_fresh_json: `what` must name the snapshot for the error message")


def _check_age(what: str, path: Path, age: float, max_age_seconds: float) -> None:
    if age < 0:
        raise StaleInputError(
            f"{what}: {path} is dated {-age:.1f} s in the FUTURE (its mtime is ahead of this host's clock), so its age "
            f"is unknown; limit {max_age_seconds:g} s. Fix the writer's clock or the copied mtime; the file is not read"
        )
    if age > max_age_seconds:
        raise StaleInputError(
            f"{what}: {path} is {age:.1f} s old, over the {max_age_seconds:g} s limit; its writer has not refreshed "
            "it, so it is not acted on. Check the writer's job, or raise the limit in a reviewed change"
        )


def _refuse_constant(name: str) -> None:
    """``NaN`` and ``Infinity``, which Python reads and JSON does not have: any limit compared with NaN is False."""
    raise ValueError(f"{name} is not a JSON number")


def _finite(number: str) -> float:
    """A number too large for a float, as ``1e400``, would read as infinity."""
    value = float(number)
    if value in (float("inf"), float("-inf")):
        raise ValueError(f"{number} is too large for a float")
    return value


def read_fresh_json(path: Path | str, max_age_seconds: float, what: str, *, now: float | None = None) -> object:
    """The JSON at ``path`` if it was written at most ``max_age_seconds`` ago.

    ``now`` (epoch seconds) is for tests; it defaults to the clock read after the file is opened."""
    _check_limit(max_age_seconds, what)
    target = Path(path)
    try:
        with target.open("rb") as handle:
            mtime = os.fstat(handle.fileno()).st_mtime
            age = (time.time() if now is None else now) - mtime
            _check_age(what, target, age, max_age_seconds)
            raw = handle.read()
    except OSError as error:
        raise StaleInputError(
            f"{what}: {target} cannot be read ({type(error).__name__}: {error}); limit {max_age_seconds:g} s. A "
            "missing snapshot is not a fresh one"
        ) from error
    try:
        return json.loads(raw, parse_constant=_refuse_constant, parse_float=_finite)
    except ValueError as error:  # not UTF-8, or not JSON
        raise StaleInputError(f"{what}: {target} ({age:.1f} s old) is not valid JSON: {error}") from error
