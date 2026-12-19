#!/usr/bin/env python3
"""Has a holder's worktree been WRITTEN TO since a nudge went out?

Statting only the worktree root is wrong in the one direction that costs
somebody their work: a directory's mtime changes when an entry is CREATED or
REMOVED, not when an existing file is EDITED. This module walks the tree,
bounded and fail-closed — exhausting the budget or hitting an unreadable
entry returns an error rather than the newest mtime reached so far, because a
partial maximum is indistinguishable from a real one.

It also folds in two things the file walk alone cannot see: a file deleted
directly under the root (only the root's own mtime records that), and a
commit made locally without a push (only the resolved `.git` directory
records that — a linked worktree's `.git` is a POINTER FILE, not a
directory, so it is resolved explicitly rather than assumed).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from pr_ownership_signals import Age, Worktree

#: Directories never worth walking for editor activity: build output and
#: dependency trees churn for reasons that are not a human at a keyboard.
_WALK_SKIP = frozenset(
    {".git", ".venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
)

#: Entries to stat before giving up and reporting the answer as UNKNOWN.
_WALK_BUDGET = 20000

#: The few `.git` files that record a COMMIT, relative to the resolved
#: GITDIR (not the worktree root — a linked worktree's `.git` is a pointer).
_GIT_ACTIVITY_MARKERS = ("index", "HEAD", "logs/HEAD", "COMMIT_EDITMSG", "MERGE_HEAD")

#: How far the worktree's clock may lag GitHub's before a real post-nudge
#: edit would be read as quiet. `posted` is GitHub's SERVER timestamp at
#: second resolution; the walk's epoch is the LOCAL filesystem's — comparing
#: them strictly makes an edit made seconds after the nudge look like an edit
#: made before it whenever the worktree host lags.
_CLOCK_SKEW_SLACK_SECONDS = 120.0


@dataclass(frozen=True)
class Newest:
    """The newest write under a tree, or why that could not be established.

    ``epoch`` and ``error`` are never both set: a caller must be able to tell
    "measured, and it is old" from "could not measure".
    """

    epoch: float | None = None
    error: str | None = None
    missing: bool = False
    path: str | None = None


def _entry_stamp(entry: os.DirEntry[str], stack: list[Path]) -> float | str:
    """One entry's mtime — for DIRECTORIES too — or an error string.

    A directory's mtime means an entry was created or removed under it. When
    a holder DELETES a file, the parent directory's mtime is the ONLY record
    of it, so directory stamps are never skipped.
    """
    try:
        if entry.is_dir(follow_symlinks=False) and entry.name not in _WALK_SKIP:
            stack.append(Path(entry.path))
        return entry.stat(follow_symlinks=False).st_mtime
    except OSError as exc:
        return f"stat {entry.path}: {exc}"


def _scan(current: Path, root: Path) -> list[os.DirEntry[str]] | Newest:
    """One directory's entries, or the Newest that ends the walk.

    A subdirectory vanishing mid-walk is activity, observed live — not
    silence — so it ends the walk with an error rather than being skipped.
    The ROOT vanishing is different: there is nothing left to measure.
    """
    try:
        return list(os.scandir(current))
    except FileNotFoundError as exc:
        if current == root:
            return Newest(error=str(exc), missing=True)
        return Newest(
            error=(
                f"{current} vanished during the walk — a live deletion, so "
                "the holder is active. Refusing rather than treating an "
                "observed removal as silence."
            )
        )
    except OSError as exc:
        return Newest(error=f"scandir {current}: {exc}")


def _root_seed(root: Path) -> float | Newest:
    try:
        return root.stat().st_mtime
    except FileNotFoundError as exc:
        return Newest(error=str(exc), missing=True)
    except OSError as exc:
        return Newest(error=f"stat {root}: {exc}")


def _quiet_stat(path: Path) -> float | str | None:
    """mtime, None if genuinely ABSENT, or an error string if UNREADABLE.

    ``MERGE_HEAD`` exists only mid-merge and ``COMMIT_EDITMSG`` only after a
    commit, so ENOENT is the ordinary case. A permission or I/O error is not
    that, and must never collapse into "no git activity".
    """
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"stat {path}: {exc}"


def _git_dir(root: Path) -> Path | str | None:
    """The real gitdir for ``root`` — resolving the LINKED-WORKTREE pointer.

    ``git worktree add`` does not create a ``.git`` DIRECTORY; it writes a
    ``.git`` FILE containing ``gitdir: /path/to/main/.git/worktrees/<name>``,
    and the index/HEAD/logs live at that path. ``None`` means NO ``.git`` at
    all; a pointer file that names no gitdir is an error string, because
    reading it as absent would silently drop the commit-activity probe.
    """
    candidate = root / ".git"
    try:
        if candidate.is_dir():
            return candidate
        text = candidate.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"read {candidate}: {exc}"
    for line in text.splitlines():
        if line.startswith("gitdir:") and line[len("gitdir:") :].strip():
            pointed = Path(line[len("gitdir:") :].strip())
            return pointed if pointed.is_absolute() else (root / pointed)
    return (
        f"{candidate} is a FILE but names no gitdir (expected a "
        f"'gitdir: <path>' line, read {text[:80]!r}), so local commit activity "
        "is UNKNOWN rather than absent. Repair it with `git worktree repair`."
    )


def _git_activity_stamp(root: Path) -> tuple[float, str] | str | None:
    """Newest commit-activity mtime in ``root``'s gitdir, or None."""
    gitdir = _git_dir(root)
    if isinstance(gitdir, str):
        return gitdir
    if gitdir is None:
        return None
    best: tuple[float, str] | None = None
    for marker in _GIT_ACTIVITY_MARKERS:
        path = gitdir / marker
        stamp = _quiet_stat(path)
        if isinstance(stamp, str):
            return stamp
        if stamp is not None and (best is None or stamp > best[0]):
            best = (stamp, str(path))
    return best


def _walk_seed(root: Path) -> tuple[float, str] | Newest:
    """Where the walk starts: the root's own mtime, raised by `.git` activity."""
    seed = _root_seed(root)
    if isinstance(seed, Newest):
        return seed
    best = (seed, str(root))
    git_stamp = _git_activity_stamp(root)
    if isinstance(git_stamp, str):
        return Newest(error=git_stamp)
    if git_stamp is not None and git_stamp[0] > best[0]:
        best = git_stamp
    return best


def _walk_tree(root: Path, ceiling: int, newest: float, newest_path: str) -> Newest:
    """The bounded walk itself, starting from an already-seeded maximum."""
    seen = 0
    stack = [root]
    while stack:
        entries = _scan(stack.pop(), root)
        if isinstance(entries, Newest):
            return entries
        for entry in entries:
            seen += 1
            if seen > ceiling:
                return Newest(
                    error=(
                        f"walk of {root} passed {ceiling} entries; the newest "
                        "write is UNKNOWN rather than partially measured"
                    )
                )
            stamp = _entry_stamp(entry, stack)
            if isinstance(stamp, str):
                return Newest(error=stamp)
            if stamp > newest:
                newest, newest_path = stamp, entry.path
    return Newest(epoch=newest, path=newest_path)


def newest_mtime_epoch(root: Path, budget: int | None = None) -> Newest:
    """Newest mtime ANYWHERE under ``root`` — not the root's own.

    Bounded and fail-closed: exhausting the budget or hitting an unreadable
    entry returns an error rather than the newest mtime reached so far.
    """
    ceiling = _WALK_BUDGET if budget is None else budget
    start = _walk_seed(root)
    if isinstance(start, Newest):
        return start
    newest, newest_path = start
    return _walk_tree(root, ceiling, newest, newest_path)


def write_age(path: Path, now: float) -> Age:
    """How long since the newest write ANYWHERE under ``path`` — for reports.

    The same bounded walk the takeover checks use, so a report can never call
    a tree idle that the takeover check would read as freshly edited (a root
    stat misses an edit to an existing nested file). A measurement error is
    carried into ``Age.error`` and gone-ness into ``Age.missing``, never
    flattened into an age.
    """
    newest = newest_mtime_epoch(path)
    if newest.epoch is None:
        return Age(seconds=None, error=newest.error, missing=newest.missing)
    return Age(seconds=max(0.0, now - newest.epoch))


def local_blind_spot(holders: list[Worktree], accept: bool) -> str | None:
    """No worktree HERE is not evidence of no worktree ANYWHERE.

    ``git worktree list`` enumerates only the CURRENT clone. An absent probe
    is UNKNOWN, and unknown is not free — so an empty holder list REFUSES by
    default. The escape hatch, ``--accept-remote-blindspot``, must be argued
    for explicitly: only a human can know the holder is not at another
    machine.
    """
    if holders or accept:
        return None
    return (
        "no worktree in THIS clone holds the branch, and `git worktree list` "
        "cannot see another machine. The local-edit probe therefore did not "
        "run, so a holder editing elsewhere would be invisible — refusing "
        "rather than reading an absent probe as silence. If you know the "
        "holder is not working on another machine, say so explicitly with "
        "--accept-remote-blindspot."
    )


def worktree_touch_since(holders: list[Worktree], posted: float, now: float) -> str | None:
    """Anything written under a holder's worktree since the nudge.

    An UNREADABLE or UNFINISHED measurement refuses too: an unanswerable
    question never reads as 'free'.
    """
    floor = posted - _CLOCK_SKEW_SLACK_SECONDS
    for holder in holders:
        newest = newest_mtime_epoch(holder.path)
        if newest.missing:
            return (
                f"{holder.path} is listed as a worktree for this branch but is "
                f"GONE ({newest.error}). Whether the holder removed it, or it "
                "vanished under the check, is UNKNOWN — and unknown is not free."
            )
        if newest.error is not None:
            return (
                f"cannot establish the newest write under {holder.path} "
                f"({newest.error}), so whether it is being edited is UNKNOWN. "
                "Unknown is not free."
            )
        if newest.epoch is not None and newest.epoch >= floor:
            return (
                f"{holder.path} was written after the nudge "
                f"({int((now - newest.epoch) // 60)}m ago, {newest.path}). "
                "Somebody is in there."
            )
    return None
