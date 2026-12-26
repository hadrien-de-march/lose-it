#!/usr/bin/env python3
"""A one-off script that spends much of the shared REST bucket stops at the ``bulk`` floor (hstack#6943).

A script an agent writes for one task declares no ``HSTACK_GH_CLASS``, so the quota floor reads it as ``default`` and
lets it run until 10 % of the bucket is left. On 2026-12-25 between 13:06 and 14:06 Paris one such script made 1,422 of
the 3,777 counted calls of a login; the bucket ran under every floor and 279 reads of the day were refused, those of
the platform board and the janitors among them.

:func:`judged_class` gives such a caller the class ``bulk`` (30 % kept in reserve) when all of these hold:

* it declares no class. A declared one always wins, ``default`` included, so ``critical`` is never touched;
* the script that made the call, told by its own path and never by a word elsewhere in its command line, is a file in a
  scratch folder. ``HSTACK_GH_SCRATCH_FOLDERS`` holds the ``:``-separated folder patterns, rendered from
  ``.hstack.yaml`` ``gh_quota.scratch_folders``; empty turns the rule off. A script inside a git checkout belongs to its
  repository (``scripts/merge_hold.py``), whichever of the two folders holds the other, so the rule leaves it alone;
* the same script, in the same session, made :data:`COUNTED_READS` REST reads that GitHub counted in the last hour, as
  the call ledger has them. Without a ledger nothing is counted, and without a session the reads of several cannot be
  told apart, so no class is lowered.

Each refusal of such a caller ends with the rule and the variable that answers it (:class:`ScratchBulk`).
"""

from __future__ import annotations

import fnmatch
import json
import os
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

CLASS_ENV = "HSTACK_GH_CLASS"
FOLDERS_ENV = "HSTACK_GH_SCRATCH_FOLDERS"
DEFAULT_FOLDERS = "*/scratchpad"
#: A tenth of the 5,000 calls a user has an hour.
COUNTED_READS = 500
WINDOW_SECONDS = 3600
#: The answers that cost nothing: from the wrapper's cache, or GitHub's 304 to a conditional request.
FREE_OUTCOMES = frozenset({"hit-floor", "hit-304", "hit-porcelain"})
NOT_MODIFIED = 304


class ScratchBulk(str):
    """The class ``bulk`` when this rule gave it; ``why`` ends the message of a refused read."""

    why = ""


def scratch_script(script: str, folders: Sequence[str]) -> bool:
    """Whether ``script`` is a file in a folder one of ``folders`` names, and in no git checkout."""
    if not os.path.isfile(script):
        return False  # a module, inline code, an unreadable caller: no path of its own
    above = Path(os.path.abspath(script)).parents
    return (any(fnmatch.fnmatchcase(str(folder), pattern) for folder in above for pattern in folders)
            and not any((folder / ".git").exists() for folder in above))


def _lines_naming(path: Path, name: bytes) -> Iterator[bytes]:
    """Each line of ``path`` that holds ``name``. The file is searched, not parsed: it can hold 18 MB for one hour."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return  # why: an hour in which nothing was recorded has no file
    at = data.find(name)
    while at >= 0:
        end = data.find(b"\n", at)
        end = len(data) if end < 0 else end
        yield data[data.rfind(b"\n", 0, at) + 1:end]
        at = data.find(name, end)


def _counted(row: Mapping[str, object]) -> bool:
    """Whether a ledger line is a REST read that GitHub counted (``check_platform.gh_callers.spent``, for reads)."""
    return (row.get("rest_read") is True and not row.get("refused") and row.get("revalidated_304") is not True
            and row.get("cache") not in FREE_OUTCOMES and row.get("http_status") != NOT_MODIFIED)


def counted_reads(root: Path, script: str, session: str, now: float) -> int:
    """The counted REST reads ``script`` made in ``session`` in the hour before ``now``, up to :data:`COUNTED_READS`."""
    from gh_quota_ledger import ledger_path, requests_of  # beside this file

    total, name = 0, json.dumps(script, ensure_ascii=False).encode()
    for hour in (now, now - WINDOW_SECONDS):
        path = ledger_path(root, hour)
        for line in _lines_naming(path, name):
            try:
                row = json.loads(line)
            except ValueError as exc:
                print(f"hstack/gh: a damaged line of {path} that names {script} was not counted "
                      f"({type(exc).__name__}: {exc})", file=sys.stderr)
                continue
            if (row.get("parent") == script and row.get("session") == session and _counted(row)
                    and row["t"] >= now - WINDOW_SECONDS):
                total += requests_of(row)
            if total >= COUNTED_READS:
                return total
    return total


def judged_class(klass: str, env: Mapping[str, str], root: Path, *, now: float | None = None) -> str:
    """The class the floor judges the call in: :class:`ScratchBulk` under the rule above, else ``klass``. A failure of
    this rule leaves the class as it was, and is said on stderr."""
    folders = [folder for folder in env.get(FOLDERS_ENV, DEFAULT_FOLDERS).split(":") if folder]
    if env.get(CLASS_ENV, "").strip() or not folders:
        return klass
    try:
        from gh_quota_ledger import parent_script, session_field  # beside this file; the floor says when it is missing

        script, session = parent_script(os.getppid())[0], session_field(env)
        if not session or not scratch_script(script, folders):
            return klass
        spent = counted_reads(root, script, session, time.time() if now is None else now)
    except Exception as exc:  # noqa: BLE001 - this rule must never stand between a caller and GitHub on its own bug
        print(f"hstack/gh: could not count the reads of a scratch script ({type(exc).__name__}: {exc}); "
              f"it keeps the class '{klass}'", file=sys.stderr)
        return klass
    if spent < COUNTED_READS:
        return klass
    lowered = ScratchBulk("bulk")
    lowered.why = (f" Rule: {script} lies in a scratch folder, declares no class and made {COUNTED_READS} counted "
                   "reads or more in the last hour, so it is read as 'bulk' (hstack#6943, gh_quota_scratch.py). "
                   f"Make it ask less often; a poller that must go on declares {CLASS_ENV}=default.")
    return lowered
