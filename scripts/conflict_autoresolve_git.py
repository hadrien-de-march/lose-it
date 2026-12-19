"""Git reads for ``conflict_autoresolve``: the conflicts of a merge, their blobs, and the base's `.hstack.yaml`.

Ported from lose-it ``scripts/conflict_autoresolve_git.py`` (origin/main d793aac). The donor's alembic
single-head check is the opt-in ``conflict_autoresolve_alembic.py`` (plan row b3c).

Everything here reads objects; nothing moves a ref or touches a working tree. ``git merge-tree --write-tree``
computes the merge exactly as ``git merge`` would and prints the merged tree plus each conflicted path's index
stages (1 base, 2 ours = the PR, 3 theirs = main) and git's own CONFLICT messages.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

#: The conflict kinds a registry rule can decide. Every other kind (modify/delete, rename/*, file/directory,
#: submodule, binary) is the owner's, whatever the path.
DECIDABLE_KINDS: Final = frozenset({"content", "add/add"})
REGULAR_FILE_MODE: Final = "100644"
_MESSAGE: Final = re.compile(r"^CONFLICT \(([^)]+)\)")


class GitUnreadableError(RuntimeError):
    """A git read failed; the plan is unknown, which is never the same as clean."""


def git(repo: Path, *args: str, input_text: str | None = None) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False,
                          input=input_text)
    if proc.returncode != 0:
        raise GitUnreadableError(f"git {' '.join(args[:4])} in {repo} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc.stdout


@dataclass(frozen=True)
class Conflict:
    path: str
    stages: dict[int, str] = field(default_factory=dict)
    modes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class MergeReading:
    tree: str
    conflicts: tuple[Conflict, ...]
    kinds: tuple[tuple[str, str], ...]


def _stage_lines(lines: list[str]) -> dict[str, Conflict]:
    found: dict[str, Conflict] = {}
    for line in lines:
        meta, path = line.split("\t", 1)
        mode, oid, stage = meta.split(" ")
        old = found.get(path, Conflict(path))
        found[path] = Conflict(path, {**old.stages, int(stage): oid}, old.modes | {mode})
    return found


def read_merge(repo: Path, ours: str, theirs: str) -> MergeReading:
    """``git merge-tree`` of the PR head (ours) and main (theirs); exit 1 means conflicts, not a failure."""
    proc = subprocess.run(["git", "-C", str(repo), "-c", "core.quotePath=false", "merge-tree", "--write-tree",
                           ours, theirs], capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 1):
        raise GitUnreadableError(f"git merge-tree {ours} {theirs} exited {proc.returncode}: {proc.stderr.strip()}")
    tree, _, rest = proc.stdout.partition("\n")
    info, _, messages = rest.partition("\n\n")
    stages = _stage_lines([line for line in info.splitlines() if line])
    kinds = tuple((match.group(1), line) for line in messages.splitlines() if (match := _MESSAGE.match(line)))
    if proc.returncode == 1 and not stages:
        raise GitUnreadableError(f"git merge-tree {ours} {theirs} reported a conflict but listed no conflicted path")
    return MergeReading(tree.strip(), tuple(stages[path] for path in sorted(stages)), kinds)


def blob(repo: Path, oid: str) -> str:
    try:
        return git(repo, "cat-file", "blob", oid)
    except UnicodeDecodeError as exc:
        raise GitUnreadableError(f"blob {oid} is not UTF-8 text") from exc


def file_at(repo: Path, commit: str, path: str) -> str | None:
    """The text of ``path`` at ``commit``, or ``None`` when that commit's tree READS and has no such file."""
    if not git(repo, "ls-tree", commit, "--", path).strip():
        return None
    return blob(repo, f"{commit}:{path}")
