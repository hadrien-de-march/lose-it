"""``host`` row ``disk_salvage_needs_owner``: the worktrees a disk sweep could not clear and only a person can.

The hourly disk job (``host_disk.salvage_remove`` with ``host_disk.self_heal``) stores a dead worktree's work and then
removes it. A tree it may not touch stays: its salvage or its removal was refused, its folder is gone, its keep marker
is stale and names no end, or it gave no answer at three runs in a row. ``host_disk_salvage_triage.py`` records each of
them as ``owner`` in ``salvage-triage.json``, and nothing but the job's own log said so.

* WARN when the record names such a tree that is still on disk or still registered, the longest waiting first;
* PASS when it names none;
* UNMEASURED without a record, or with one over :data:`FRESH_HOURS` old: the sweep runs only while the disk is short;
* UNKNOWN when the record cannot be read;
* NA when the repository runs no such sweep, and on a CI runner.

Ported from the reference's row of the same name (qtp-reference-2026-12). Read-only: it touches no worktree and no
salvage.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status
from check_platform.shared_checkout import registered

SECTION: Final = "host"
PLACE: Final = 240
ROW: Final = "disk_salvage_needs_owner"
TARGET: Final = "0 worktrees that only a person can clear"
FLOOR_LIBRARY: Final = Path("lib") / "host_disk_floor.sh"
RECORD_NAME: Final = "salvage-triage.json"
#: The job runs every hour. A day without a new record: no sweep ran, so what the record says may be over.
FRESH_HOURS: Final = 24
SHOWN: Final = 6
_STATE_DIR: Final = re.compile(r'^HOST_DISK_STATE_DIR="\$HOME/([^"$]+)"$', re.MULTILINE)
ACTION: Final = ("read each tree's reason in the evidence: push or discard the work it holds, end a stale keep marker "
                 "with `until=<time>` or delete it, or run `git worktree prune` for a folder that is gone; the next "
                 "sweep then clears it. Never delete a tree that holds work")


def record_path(ctx: Context) -> Path | None:
    """The record of the sweep this repository runs, from the rendered disk settings; ``None`` when it runs none."""
    library = ctx.scripts_dir / FLOOR_LIBRARY
    if not library.exists():
        return None
    text = library.read_text(encoding="utf-8")
    if not (re.search(r"^HOST_DISK_SALVAGE_REMOVE=1$", text, re.MULTILINE) and "HOST_DISK_SELF_HEAL=1" in text):
        return None
    folder = _STATE_DIR.search(text)
    if folder is None:
        raise MeasureError(f"read {library}", "no HOST_DISK_STATE_DIR line under $HOME")
    return ctx.home / folder.group(1) / RECORD_NAME


def _read(path: Path) -> tuple[datetime, list[tuple[str, str, datetime]]]:
    """When the record was written, and the path, reason and first day of each tree that waits for a person."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        waiting = [(str(tree), str(entry["why"]), parse_instant(str(entry["first_seen"])))
                   for tree, entry in record["trees"].items() if entry["state"] == "owner"]
        return parse_instant(str(record["updated_at"])), waiting
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MeasureError(f"read {path}", f"not a salvage triage record ({type(exc).__name__}: {exc})") from exc


def _row(ctx: Context) -> Row:
    path = record_path(ctx)
    if path is None:
        return Row(ROW, SECTION, Status.NA, "no salvage sweep here: host_disk.salvage_remove and host_disk.self_heal "
                                            "are not both on", TARGET)
    if not path.exists():
        return Row(ROW, SECTION, Status.UNMEASURED, f"no record at {path}", TARGET, (),
                   "nothing to do while the disk has room; else read why the hourly disk job does not run")
    written, waiting = _read(path)
    if not timedelta(0) <= ctx.now - written <= timedelta(hours=FRESH_HOURS):
        return Row(ROW, SECTION, Status.UNMEASURED, f"the record is of {ctx.when(written)}, not of the last "
                   f"{FRESH_HOURS} h; it named {len(waiting)} tree(s)", TARGET, (str(path),),
                   "nothing to do while the disk has room; else read why the hourly disk job does not run")
    known = {entry["worktree"] for entry in registered(ctx.repo_root)}
    left = sorted((one for one in waiting if os.path.lexists(one[0]) or one[0] in known), key=lambda one: one[2])
    if not left:
        return Row(ROW, SECTION, Status.PASS, f"0 at {ctx.when(written)}", TARGET, (str(path),))
    waits = [(tree, why, f"{(ctx.now - first).total_seconds() / 3600:.0f} h") for tree, why, first in left]
    named = ", ".join(f"{Path(tree).name} ({age})" for tree, _why, age in waits[:SHOWN])
    more = f" (+{len(left) - SHOWN} more)" if len(left) > SHOWN else ""
    return Row(ROW, SECTION, Status.WARN, f"{len(left)} tree(s) wait for a person: {named}{more}"[:VALUE_CHARS], TARGET,
               tuple(f"{tree} ({age}): {why}"[:VALUE_CHARS] for tree, why, age in waits), ACTION)


def collect(ctx: Context) -> list[Row]:
    if os.environ.get("GITHUB_ACTIONS"):
        return [Row(ROW, SECTION, Status.NA, "a CI runner keeps no worktree", TARGET)]
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
