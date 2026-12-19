"""Refuse the static preflight in a SPARSE worktree whose cone lacks a directory a check reads (hstack#4490).

A sparse claim (`worktree-claim.sh claim --sparse`, hstack#4477) checks out only the `worktrees.sparse_dirs`
cone plus the root files. A configured preflight check that reads a directory outside the cone then fails with
its OWN error (a missing path, an empty scope), which says nothing about the cone, or reports its script as
"not in this repository" and is skipped. Measured on QTP#20332: the agent fell back to a plain `git push` and
lost the push record. So, before any check runs, this resolves the paths each check declares it reads and
refuses, naming the check, the directory, the cone and the two fixes.

WHAT COUNTS AS SPARSE: `git config --get core.sparseCheckout` reads `true`, the same reading
`worktree-claim-sparse.sh` (`_sparse_slot_mode`) uses to export HSTACK_WORKTREE_CHECKOUT=sparse. A full
checkout never reaches the path test, so its preflight is unchanged.

WHAT COUNTS AS OUTSIDE THE CONE: a path git tracks with the skip-worktree bit (`git ls-files -t` tag `S`) and
that is absent from disk. Git's own index answers, so the cone rules are never re-implemented here. A tracked
symlink that IS on disk is followed to its target (hstack's `scripts/*.py` link into `templates/scripts/`), so a
dangling link is caught too. A declared path git does not track resolves to nothing, and that check runs as
before (for an absent script: the SKIP line naming it). No check is skipped by this module: it refuses or it
stays silent.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

#: How many symlink hops are followed from one declared path (a loop or a long chain stops there).
MAX_LINK_HOPS = 8
_SYMLINK_MODE = "120000"


class ConeUnreadableError(RuntimeError):
    """A git read the cone test needs failed; the preflight refuses rather than guess the tree is full."""


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=False)


def is_sparse(repo_root: Path) -> bool:
    """True when `core.sparseCheckout` reads `true`; exit 1 (unset) is the full-tree default, above 1 raises."""
    proc = _git(repo_root, "config", "--get", "core.sparseCheckout")
    if proc.returncode > 1:
        raise ConeUnreadableError(
            f"'git -C {repo_root} config --get core.sparseCheckout' exited {proc.returncode}: {proc.stderr.strip()}"
        )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def cone(repo_root: Path) -> list[str]:
    """The directories `git sparse-checkout list` names (root files are always in a cone)."""
    proc = _git(repo_root, "sparse-checkout", "list")
    if proc.returncode != 0:
        raise ConeUnreadableError(
            f"'git -C {repo_root} sparse-checkout list' exited {proc.returncode}: {proc.stderr.strip()}"
        )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _index_entries(repo_root: Path, pathspec: str) -> list[tuple[str, str, str]]:
    """(tag, mode, path) of every tracked entry `pathspec` matches; a glob or a directory matches what is under it."""
    proc = _git(repo_root, "ls-files", "-t", "-s", "-z", "--", pathspec)
    if proc.returncode != 0:
        raise ConeUnreadableError(
            f"'git -C {repo_root} ls-files -t -s -- {pathspec}' exited {proc.returncode}: {proc.stderr.strip()}"
        )
    entries = []
    for record in filter(None, proc.stdout.split("\0")):
        meta, _, path = record.partition("\t")
        tag, mode = meta.split(" ")[:2]
        entries.append((tag, mode, path))
    return entries


def _link_target(repo_root: Path, path: str) -> str | None:
    """The repository-relative target of the on-disk symlink `path`, or None when it leaves the repository."""
    joined = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(repo_root / path)))
    if os.path.isabs(joined) or joined == ".." or joined.startswith("../"):
        return None
    return joined


def missing_files(repo_root: Path, declared: Iterable[str]) -> list[str]:
    """Tracked files a check reads through `declared` that this sparse tree did not check out, sorted."""
    missing: set[str] = set()
    pending = [(f":(glob){spec}", 0) for spec in declared]
    while pending:
        pathspec, hops = pending.pop()
        for tag, mode, path in _index_entries(repo_root, pathspec):
            on_disk = os.path.lexists(repo_root / path)
            if tag == "S" and not on_disk:
                missing.add(path)
            elif mode == _SYMLINK_MODE and on_disk and hops < MAX_LINK_HOPS:
                target = _link_target(repo_root, path)
                if target is not None:
                    pending.append((f":(literal){target}", hops + 1))
    return sorted(missing)


def missing_directories(files: Sequence[str]) -> list[str]:
    """The parent directory of each missing file, the `worktrees.sparse_dirs` entry that brings it back.

    A cone directory brings back everything below it, so a directory under another one listed is dropped.
    """
    parents = {PurePosixPath(path).parent for path in files}
    nested = {p for p in parents for other in parents if other != PurePosixPath(".") and other in p.parents}
    return sorted(str(p) for p in parents - nested)


def refusal(files: Sequence[str], cone_dirs: Sequence[str]) -> str:
    """The FAIL detail for a check whose `files` are missing: what is missing, the cone, and the two fixes."""
    directories = missing_directories(files)
    named = ", ".join(directories)
    shown = ", ".join(cone_dirs) if cone_dirs else "(root files only)"
    return (
        f"this SPARSE worktree did not check out {named}, which the check reads (e.g. {files[0]}); "
        "refused before any check ran: the check would fail on its own missing-path error or judge less than CI\n"
        f"      cone: {shown}\n"
        f"      fix: add {named} to worktrees.sparse_dirs in .hstack.yaml (a cone must hold every directory the "
        "pr_push.static_preflight checks read), or claim a full tree with `worktree-claim.sh claim <agent> --full`\n"
        f"      this tree only: git sparse-checkout add {' '.join(directories)}"
    )


def refusals(repo_root: Path, reads_by_check: Sequence[tuple[str, tuple[str, ...]]]) -> list[tuple[str, str]]:
    """(check, detail) for every check whose declared paths lie outside the cone; [] in a full checkout."""
    if not is_sparse(repo_root):
        return []
    cone_dirs = cone(repo_root)
    found = []
    for check, declared in reads_by_check:
        files = missing_files(repo_root, declared)
        if files:
            found.append((check, refusal(files, cone_dirs)))
    return found


def refuse_outside_cone(repo_root: Path, reads_by_check: Sequence[tuple[str, tuple[str, ...]]]) -> bool:
    """Print one `static-preflight: FAIL` line per check reading outside the cone; True refuses the push."""
    try:
        found = refusals(repo_root, reads_by_check)
    except ConeUnreadableError as exc:
        found = [("sparse-cone", f"cannot tell which paths this sparse worktree checked out: {exc}")]
    for check, detail in found:
        print(f"static-preflight: FAIL {check} — {detail}")
    if found:
        print(f"static-preflight: REFUSED before running any check: {', '.join(c for c, _ in found)} (sparse cone)")
    return bool(found)
