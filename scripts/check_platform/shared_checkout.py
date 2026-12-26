"""The repository's shared checkout and its registered worktrees, for the rows about what is left on this host.

The board usually runs from a worktree, while the rows of ``hygiene``, ``agent_stalls`` and ``scheduled_jobs`` ask about
the checkout every worktree shares. Git names it itself: the first entry of ``git worktree list`` is the main one. Every
call here only reads.
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping
from pathlib import Path

from check_platform.context import Context, run_command
from check_platform.rows import MeasureError


def git(root: Path, *args: str) -> str:
    """``git -C <root> <args>``'s output; a refusal raises, naming the call and what git said."""
    proc = run_command(["git", "-C", str(root), *args], timeout=60.0)
    if proc.returncode != 0:
        raise MeasureError(f"git -C {root} {' '.join(args)}", (proc.stderr or proc.stdout).strip()[-300:])
    return proc.stdout


def registered(root: Path) -> list[Mapping[str, str]]:
    """One mapping per worktree git registers, the main one first; ``locked`` is a key of a locked one."""
    entries: list[Mapping[str, str]] = []
    for block in git(root, "worktree", "list", "--porcelain").split("\n\n"):
        entry = {key: value for key, _, value in (line.partition(" ") for line in block.splitlines()) if key}
        if "worktree" in entry:
            entries.append(entry)
    if not entries:
        raise MeasureError(f"git -C {root} worktree list --porcelain", "it names no worktree")
    return entries


def listed(folder: Path, pattern: str) -> list[Path]:
    """The entries of ``folder`` named like ``pattern``, sorted; none when it does not exist. ``Path.glob`` answers
    none for a folder it may not read as well, so a refused read would look like an empty folder: here it raises."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise MeasureError(f"list {folder}", f"{type(exc).__name__}: {exc}") from exc
    return [folder / name for name in sorted(names) if fnmatch.fnmatchcase(name, pattern)]


def main_root(ctx: Context) -> Path:
    """The main checkout of the repository the board runs in."""
    return Path(registered(ctx.repo_root)[0]["worktree"])
