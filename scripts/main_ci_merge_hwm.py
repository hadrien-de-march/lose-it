#!/usr/bin/env python3
"""The persisted high-water mark that makes the merge reconciliation incremental.

WHY. A standalone ``reconcile-merges`` sweep that re-reads its whole lookback
window every tick costs one ``gh api .../check-runs`` read per merged PR,
sequentially, plus the coverage probes. The donor measured 318 PRs in 48h:
the sweep never finished inside its scheduler's 120s alarm, every tick died,
and a killed tick recorded NOTHING, so the next tick paid it all again.

The mark records the ``merged_at`` of the newest PR whose accounting is
COMPLETE, oldest-first CONTIGUOUS — never "the newest PR we happened to
finish", which could leave an unaccounted hole behind it that the mark then
hides. It is persisted PER PR as each is proven, so a killed run keeps its
progress and the next resumes from there (minus :data:`HWM_OVERLAP`).

A mark that exists but cannot be read, is empty, or does not parse raises
:class:`HighWaterMarkError` naming the file — never read as "no mark, sweep
everything", which would replay the full-window cost on every corruption. Only
a missing file is a legitimate first run.

Split out of ``main_ci_merge_reconcile.py`` on the 400-line cap. Ported from
the porting program's donor ``main_ci_merge_reconcile.py``.

Guard test: tests/test_main_ci_merge_reconcile.py
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from typing import TYPE_CHECKING

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_lock import write_lines_atomically  # noqa: E402
from main_ci_slot import log  # noqa: E402

if TYPE_CHECKING:
    from main_ci_merge_reconcile import MergedPR

#: The mark file's name beside the batch ledger.
HWM_FILE_NAME = "main-ci-batch-reconcile-hwm.txt"
_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
#: Re-sweep this much before the mark every run — a margin against GitHub's
#: search index surfacing a merge late, behind a newer one the mark passed.
HWM_OVERLAP = dt.timedelta(minutes=10)


class HighWaterMarkError(RuntimeError):
    """The persisted mark is unreadable, empty, or not a timestamp."""


def iso_timestamp(moment: dt.datetime) -> str:
    """``moment`` in the one format the mark and ``gh``'s ``merged:`` qualifier use."""
    return moment.strftime(_ISO_FORMAT)


def parse_iso(value: str) -> dt.datetime:
    """The inverse of :func:`iso_timestamp`, as UTC; ``ValueError`` otherwise."""
    return dt.datetime.strptime(value, _ISO_FORMAT).replace(tzinfo=dt.UTC)


def reconcile_window(since_hours: int, hwm: dt.datetime | None, now: dt.datetime | None = None) -> dt.datetime:
    """``hwm - HWM_OVERLAP``, never further back than ``since_hours`` (a stale
    mark must not balloon one tick); a missing mark uses the full window."""
    now = now or dt.datetime.now(dt.UTC)
    floor = now - dt.timedelta(hours=since_hours)
    return floor if hwm is None else max(floor, hwm - HWM_OVERLAP)


def read_high_water_mark(path: Path) -> dt.datetime | None:
    """The mark, or ``None`` when ``path`` does not exist (a first run)."""
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HighWaterMarkError(f"could not read the reconciliation high-water mark {path}: {exc}") from exc
    stripped = raw.strip()
    if not stripped:
        raise HighWaterMarkError(f"the reconciliation high-water mark {path} exists but is empty")
    try:
        return parse_iso(stripped)
    except ValueError as exc:
        raise HighWaterMarkError(
            f"the reconciliation high-water mark {path} holds {stripped!r}, which is not a "
            f"parseable {_ISO_FORMAT} timestamp: {exc}"
        ) from exc


def write_high_water_mark(path: Path, merged_at_iso: str) -> None:
    """Persist the mark atomically (same-directory temp file + ``os.replace``)."""
    write_lines_atomically(path, [merged_at_iso])


class HighWaterMark:
    """The persisted mark, advanced ONE PR AT A TIME and only forward.

    :meth:`advance` persists immediately. It returns ``False`` — and the
    caller must stop advancing for the rest of the run, since the mark never
    skips a hole — when the PR's ``merged_at`` is unusable (``stalled_on``) or
    the write failed (``write_failed``). Both must fail the caller's exit
    status: a stall that still reported success would re-sweep forever.
    """

    def __init__(self, path: Path, current: dt.datetime | None) -> None:
        self.path = path
        self.current = current
        self.write_failed = False
        self.stalled_on: MergedPR | None = None

    def advance(self, pr: MergedPR) -> bool:
        try:
            merged_at = parse_iso(pr.merged_at)
        except ValueError:
            log(f"ERROR — PR #{pr.number} ({pr.merge_sha}) has an unparseable mergedAt {pr.merged_at!r}; "
                f"the high-water mark {self.path} stops before it this run.")
            self.stalled_on = pr
            return False
        if self.current is not None and merged_at <= self.current:
            return True
        try:
            write_high_water_mark(self.path, iso_timestamp(merged_at))
        except OSError as exc:
            log(f"ERROR — could not persist the high-water mark {self.path} at PR #{pr.number}: {exc}")
            log("  No obligation is lost (the next run re-sweeps from the last persisted mark), but every")
            log("  run re-pays the sweep until the file is writable again.")
            self.write_failed = True
            return False
        self.current = merged_at
        return True
