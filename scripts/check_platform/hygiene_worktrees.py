"""``host`` row ``hygiene_worktrees_stale``: claimed worktrees that nobody uses any more.

Each one holds disk and its slot name. The claim store decides, never a folder's date: the row asks
``worktree-claim.sh clean --dry-run`` about a slot, which removes nothing and calls it in use while its lease is
fresh, a process works in it, its claiming session lives, or anything in it changed in the last 24 h.

That answer takes seconds per slot, so three cheap readings go first, each a reason for which the slot is not stale:
its claim was written or renewed in the last 24 h, its claiming session is alive, or a keep marker
(``gc_keep_markers.py``) holds it; a marker that names a pull request holds it without asking GitHub. What is left is
asked one slot at a time, for :data:`ASK_SECONDS` in all.

* WARN when a slot is stale while the disk has less than :data:`LOW_DISK_GIB` GiB free, also when another slot gave no
  answer: the value counts that one as not read;
* PASS when none is, or when there is room: the value and the evidence name the stale ones, and say which hold work
  that is not on the remote;
* UNMEASURED when the row would otherwise pass and some slot was not read: no answer in that time, or a keep marker that
  is not valid;
* UNKNOWN when the claims or the process table cannot be read.

A claim that names no worktree is ``hygiene_claim_locks``' and one whose folder is gone ``hygiene_worktrees_missing``'s.
Ported from the reference's row of the same name (qtp-reference-2026-12). Read-only: no slot is released here.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from check_platform.bounded_command import run_bounded
from check_platform.context import Context, guarded, run_command
from check_platform.hygiene import _lock_key
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status
from check_platform.shared_checkout import listed, main_root

SECTION: Final = "host"
PLACE: Final = 230
ROW: Final = "hygiene_worktrees_stale"
ACTIVE_HOURS: Final = 24  #: the claim store's own window (``WORKTREE_ACTIVE_WINDOW_HOURS``)
#: Twice ``host_disk.floor_gib``'s default, the free space under which heavy local work is refused.
LOW_DISK_GIB: Final = 30
#: UNVALIDATED: one slot took about 15 s on a busy host (2026-12-26); a section has 900 s for all its rows.
ASK_SECONDS: Final = 120.0
SHOWN: Final = 6
TARGET: Final = f"0 stale claims while the disk has less than {LOW_DISK_GIB} GiB free"
#: The store's classes for a slot nobody uses, with what a release would lose.
FREE: Final = frozenset({"safe-free", "owner-ended"})
HOLDS_WORK: Final = "needs-human-review"
IN_USE: Final = frozenset({"active", "active-unheartbeated", "populating"})
#: How the claim store ends when its verdict stands: well, or with a size it could not measure
#: (``CLEAN_SIZE_UNMEASURED_RC`` of worktree-claim-clean.sh).
VERDICT_STANDS: Final = (0, 7)


@dataclass
class Found:
    """What the claims of this repository are, slot by slot."""

    claims: int = 0
    stale: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)


def session_starts() -> dict[str, str]:
    """Each process's start, by pid, as a claim records its session's (``ps -o lstart=``, C locale, UTC)."""
    proc = run_command(["env", "LC_ALL=C", "TZ=UTC", "ps", "-A", "-o", "pid=,lstart="], timeout=60.0)
    starts = {pid: " ".join(start.split()) for pid, _, start in
              (line.strip().partition(" ") for line in proc.stdout.splitlines())}
    if proc.returncode != 0 or str(os.getpid()) not in starts:
        raise MeasureError("ps -A -o pid=,lstart=", f"exit {proc.returncode}, and a list without this very process "
                                                    f"proves no session gone: {proc.stderr.strip()[-200:]}")
    return starts


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def _session_lives(lock: Path, starts: Mapping[str, str]) -> bool:
    """Whether the session that took the claim runs: its pid, and its start too where the claim recorded one."""
    pid, start = _text(lock / "session_pid"), " ".join(_text(lock / "session_pid_start").split())
    return pid in starts and start in ("", starts[pid])


def _kept(tree: Path, now: float) -> bool:
    """Whether a keep marker holds the tree, by the marker reader's own rule. One it refuses raises, so the slot is
    named as not read: the claim store keeps such a tree, and nobody would see why."""
    from gc_keep_markers import decision, snapshot  # scripts/, only where a claim may be stale

    try:
        markers = snapshot(tree)
    except ValueError as exc:
        raise MeasureError(f"read the keep markers of {tree}", str(exc)) from exc
    return any(decision(marker, "", now, (7, 0), {marker["fields"].get("pr"): "OPEN"})["status"]
               .startswith("keep-marker") for marker in markers)


def _may_be_stale(ctx: Context, lock: Path, starts: Mapping[str, str]) -> bool:
    """Whether the three cheap readings leave the claim open. One released meanwhile is no claim any more."""
    now = ctx.now.timestamp()
    try:
        tree = Path(_text(lock / "worktree_path") or "/nonexistent")
        newest = max(path.stat().st_mtime for path in (lock, *lock.iterdir()))
        return (tree.is_dir() and now - newest >= ACTIVE_HOURS * 3600 and not _session_lives(lock, starts)
                and not _kept(tree, now))
    except FileNotFoundError:
        return False


def ask_store(root: Path, slot: str, seconds: float) -> str:
    """What the claim store calls the slot: ``in use``, ``free``, or ``holds work``; no answer raises."""
    argv = ["bash", str(root / "scripts" / "worktree-claim.sh"), "clean", "--dry-run", "--", slot]
    proc = run_bounded(argv, cwd=root, seconds=seconds, waiting_for=f"the claim store's reading of slot {slot}")
    line = next((one for one in proc.stdout.splitlines() if one.startswith(f"slot={slot} ")), "")
    found = re.search(r" class=(\S+) ", line)
    kind = found.group(1) if found else ""
    readable = " fingerprint=ok worktree_path_lookup=ok " in line
    if proc.returncode not in VERDICT_STANDS:
        raise MeasureError(" ".join(argv), f"exit {proc.returncode}, so what it says of {slot} does not count: "
                                           f"{(proc.stderr.strip()[-200:] or line or 'it printed nothing')[:300]}")
    if kind in IN_USE:
        return "in use"
    if kind in FREE:
        return "free"
    if kind == HOLDS_WORK and readable:
        return "holds work"
    raise MeasureError(" ".join(argv), f"exit {proc.returncode}, no verdict on {slot}: "
                                       f"{(line or proc.stderr.strip()[-200:] or 'it printed nothing')[:300]}")


def survey(ctx: Context) -> Found:
    root, starts = main_root(ctx), session_starts()
    folder = Path(os.environ.get("HSTACK_WORKTREE_LOCK_TMPDIR") or "/tmp")
    prefix = f"hstack-worktree-{_lock_key(root)}-"
    locks = [path for path in listed(folder, f"{prefix}*.lock") if path.is_dir()]
    found, ends = Found(claims=len(locks)), time.monotonic() + ASK_SECONDS
    for lock in locks:
        slot = lock.name[len(prefix):-len(".lock")]
        try:
            if not _may_be_stale(ctx, lock, starts):
                continue
            if (left := ends - time.monotonic()) <= 0:
                raise MeasureError("worktree-claim.sh clean", f"the {ASK_SECONDS:.0f} s for all slots are over")
            said = ask_store(root, slot, left)
        except MeasureError as exc:
            found.unread.append(f"{slot}: {exc.detail}"[:VALUE_CHARS])
            continue
        if said != "in use":
            found.stale.append(f"{slot} ({'nothing to lose' if said == 'free' else 'holds unpublished work'})")
    return found


def stale_row(ctx: Context) -> Row:
    found = survey(ctx)
    free = shutil.disk_usage(ctx.home).free / 1024**3
    names = ", ".join(found.stale[:SHOWN]) + (f" (+{len(found.stale) - SHOWN} more)" if found.stale[SHOWN:] else "")
    value = f"{len(found.stale)} of {found.claims} claim(s) stale" + (f": {names}" if names else "")
    value += f"; {free:.0f} GiB free" + (f"; {len(found.unread)} not read" if found.unread else "")
    evidence = (*found.stale, *(f"not read: {one}" for one in found.unread))
    if found.stale and free < LOW_DISK_GIB:
        return Row(ROW, SECTION, Status.WARN, value[:VALUE_CHARS], TARGET, evidence,
                   "`bash scripts/worktree-claim.sh clean --auto-safe --dry-run` names what it would free; run it "
                   "without `--dry-run`. Push or discard the work of the others, then "
                   "`bash scripts/worktree-claim.sh release <slot>`")
    if found.unread:
        return Row(ROW, SECTION, Status.UNMEASURED, value[:VALUE_CHARS], TARGET, evidence,
                   "`bash scripts/worktree-claim.sh clean --dry-run -- <slot>` reads one slot without a time limit")
    return Row(ROW, SECTION, Status.PASS, value[:VALUE_CHARS], TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    if os.environ.get("GITHUB_ACTIONS"):
        return [Row(ROW, SECTION, Status.NA, "a CI runner holds no claimed worktree", TARGET)]
    if not (ctx.scripts_dir / "worktree-claim.sh").exists():
        return [Row(ROW, SECTION, Status.NA, "this repository has no scripts/worktree-claim.sh", TARGET)]
    return guarded(ROW, SECTION, TARGET, lambda: stale_row(ctx))
