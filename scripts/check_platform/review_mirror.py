"""Section ``ci``: does each review box's verified hstack mirror carry the newest release tag (hstack#6337)?

A review renders the hstack tag a sync pull request pins from the review box's mirror. The scaler tick sends each
newly staged release bundle to every review box (``hstack_pool_mirror_review.py``, in the linux-runners ``scripts``
directory) and records, per box, the tag the box confirmed installed and its last attempt, in
``hstack-review-mirror.json`` beside the stage stamp. While a box's mirror lags, every consumer sync review there
grades canonical files as pull request code. This row grades that record against the stamp's newest release tag:

* NA: ``linux_runners.pool_mirror.enabled`` is off (no ``pool_mirror_stamp``), or the record lists no review box;
* PASS: every review box carries the newest tag, or the tag was staged less than :data:`LAG_WINDOW_SECONDS` ago (the
  refresh's own tick window);
* WARN: a review box lags past that window, naming the box, both tags, its last attempt and the fix;
* UNMEASURED: no record yet (the tick has not run the refresh launch since it shipped);
* UNKNOWN: the stamp or the record cannot be read (the row names it).
"""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.rows import Row, Status

SECTION = "ci"
ROW = "ci_review_mirror_tag"
#: Equal to ``hstack_pool_mirror_review.RECORD_NAME`` and ``RECORD_VERSION`` (a test pins them).
RECORD_NAME = "hstack-review-mirror.json"
RECORD_VERSION = 1
#: One tick window of the refresh: the next scaler tick (60 s) plus the longest send it starts
#: (``hstack_pool_mirror_review.SEND_TIMEOUT_SECONDS``, 900 s; a test pins the sum).
LAG_WINDOW_SECONDS = 960
TARGET = "every review box's verified hstack mirror carries the newest hstack release tag"
WHERE = "in the linux-runners scripts directory on the scaler host"


def _read_regular(path: Path) -> dict[str, object]:
    """The JSON object at ``path``, opened without following a link or blocking on a FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"{path} is not a regular file")
        node = json.loads(handle.read().decode("utf-8"))
    if not isinstance(node, dict):
        raise ValueError(f"{path} holds {str(node)[:120]}, expected a JSON object")
    return node


def newest_since(stamp: Path) -> tuple[str, datetime | None]:
    """The stamp's newest release tag, and when it was staged (``None`` while the staged tag is another)."""
    node = _read_regular(stamp)
    newest, staged = node.get("newest_tag"), node.get("staged")
    if not isinstance(newest, str) or not newest:
        raise ValueError(f"{stamp} names no newest_tag")
    if isinstance(staged, dict) and staged.get("tag") == newest and isinstance(staged.get("staged_at"), str):
        return newest, parse_instant(str(staged["staged_at"]))
    return newest, None


def box_entries(record: Path) -> dict[str, dict[str, object]] | None:
    """The record's per-box entries, or ``None`` when there is no record."""
    if not os.path.lexists(record):
        return None
    node = _read_regular(record)
    boxes = node.get("boxes")
    if node.get("v") != RECORD_VERSION or not isinstance(boxes, dict) \
            or not all(isinstance(entry, dict) for entry in boxes.values()):
        raise ValueError(f"{record}: expected a version-{RECORD_VERSION} record with per-box objects")
    return {str(name): dict(entry) for name, entry in boxes.items()}


def lag_text(name: str, entry: dict[str, object], newest: str) -> str:
    """One lagging box: its tag, the newest, and its last attempt."""
    last = entry.get("attempt")
    tried = (f"last attempt at {last.get('tag')} at {last.get('at')}: {str(last.get('reply'))[:300]}"
             if isinstance(last, dict) else "no attempt recorded")
    return f"review box {name} carries {entry.get('tag') or 'no confirmed tag'}, newest release tag {newest} ({tried})"


def _row(ctx: Context, stamp: Path, record: Path) -> Row:
    evidence = (str(stamp), str(record))
    entries = box_entries(record)
    if entries is None:
        return Row(ROW, SECTION, Status.UNMEASURED, f"no review mirror record at {record}", TARGET, evidence,
                   action="the scaler tick writes it on its next good stage step: read the scaler log for "
                          "`hstack-review-mirror` lines")
    if not entries:
        return Row(ROW, SECTION, Status.NA, "no review box in linux_runners.pool.guest_boxes", "no target", evidence)
    newest, since = newest_since(stamp)
    lagging = {name: entry for name, entry in entries.items() if entry.get("tag") != newest}
    if not lagging:
        return Row(ROW, SECTION, Status.PASS, f"{', '.join(entries)} carry {newest}", TARGET, evidence)
    if since is not None and (ctx.now - since).total_seconds() <= LAG_WINDOW_SECONDS:
        return Row(ROW, SECTION, Status.PASS, f"{newest} staged {ctx.when(since)}; the refresh of "
                   f"{', '.join(lagging)} is within its {LAG_WINDOW_SECONDS // 60} min window", TARGET, evidence)
    log = record.parent / "hstack-review-mirror.log"
    return Row(ROW, SECTION, Status.WARN, "; ".join(lag_text(name, entry, newest) for name, entry in lagging.items()),
               TARGET, evidence,
               action=f"read {log} and fix what the last attempt names (a box answering `unknown guest-slot request` "
                      f"needs the new guest scripts: install-ci-pool-guest.sh --review-account hstack-review, as "
                      f"root, on the box); the next tick retries, or run `python3 hstack_pool_mirror_review.py run` "
                      f"{WHERE}")


def collect(ctx: Context) -> list[Row]:
    stamp = ctx.board.pool_mirror_stamp
    if stamp is None:
        return [Row(ROW, SECTION, Status.NA, "linux_runners.pool_mirror.enabled is off: no release bundle is staged "
                                             "for the review boxes", "no target")]
    path = expand(stamp, ctx.home)
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path, path.parent / RECORD_NAME))
