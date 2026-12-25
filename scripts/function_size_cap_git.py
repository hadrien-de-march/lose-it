"""Git reads for ``check_function_size_cap.py``: revisions, renames, symlinks.

Split out of the gate by RESPONSIBILITY so neither module reaches the 400-line
file cap: this module knows how to ask git about two revisions and nothing about
what a cap is. ``check_function_size_cap.py`` re-imports every public name, so
callers that reach them through the gate keep working.

Every path list is read NUL-delimited (``-z``). Git's default output QUOTES any
path holding a non-ASCII byte, a tab, a newline or a quote (``pkg/café.py``
prints as ``"pkg/caf\\303\\251.py"``), and a quoted name fails the ``.py``
suffix test — so a newline-split reader silently exempts such a file from both
caps. ``-z`` emits every path verbatim and is the only unambiguous form.

Every git failure raises :class:`GitError` naming the command and its stderr: a
gate that cannot read the diff must say so, never report a clean run.
"""

from __future__ import annotations

import io
import subprocess
from collections.abc import Iterable
from pathlib import Path

#: Sentinel for the WORKING TREE: read the head revision of a file from disk
#: rather than from git, so the gate is useful before anything is committed.
WORKING_TREE = ":working-tree:"

#: ``git ls-tree`` mode of a symbolic link. A tracked symlink's blob is its
#: TARGET PATH, not Python source; measuring it would fail to parse, and the
#: file it points at is measured under its own path anyway.
SYMLINK_MODE = "120000"


class GitError(RuntimeError):
    """A git command this gate depends on failed. Never swallowed: a gate that
    cannot read the diff must say so, not report a clean run."""


def _git(repo_root: Path, *args: str) -> str:
    """Run a git command, failing LOUD with the exact command and stderr."""
    completed = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise GitError(
            f"`git {' '.join(args)}` failed in {repo_root} "
            f"(exit {completed.returncode}): {completed.stderr.strip() or '<no stderr>'}"
        )
    return completed.stdout


def z_fields(output: str) -> list[str]:
    """The NUL-separated fields of a ``-z`` listing, without the trailing terminator."""
    fields = output.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    return fields


def paths_in_revision(repo_root: Path, revision: str) -> frozenset[str]:
    """Every path present at ``revision``, read in ONE call.

    Asked as a set rather than per file so that "the file is new" and "git
    itself failed" stay distinguishable without a second subprocess per path:
    an unresolvable revision raises here, once, instead of being mistaken for
    absence on every file in the diff.

    ``ls-tree`` rather than ``cat-file -e``: a missing PATH and a bad REVISION
    both exit 128 from ``cat-file``, so the two cannot be told apart there.
    """
    if revision == WORKING_TREE:
        raise GitError("the working tree is not a revision; read it from disk instead")
    return frozenset(z_fields(_git(repo_root, "ls-tree", "-r", "-z", "--name-only", revision)))


def symlinks_in_revision(repo_root: Path, revision: str) -> frozenset[str]:
    """Every path ``revision`` records as a symbolic link."""
    if revision == WORKING_TREE:
        raise GitError("the working tree is not a revision; ask the filesystem instead")
    links: set[str] = set()
    for entry in z_fields(_git(repo_root, "ls-tree", "-r", "-z", revision)):
        meta, _tab, path = entry.partition("\t")
        if path and meta.split(" ")[0] == SYMLINK_MODE:
            links.add(path)
    return frozenset(links)


def source_paths_in_revision(repo_root: Path, revision: str) -> frozenset[str]:
    """Every path of ``revision`` that is not a symbolic link, from ONE listing."""
    if revision == WORKING_TREE:
        raise GitError("the working tree is not a revision; read it from disk instead")
    paths: set[str] = set()
    for entry in z_fields(_git(repo_root, "ls-tree", "-r", "-z", revision)):
        meta, _tab, path = entry.partition("\t")
        if path and meta.split(" ")[0] != SYMLINK_MODE:
            paths.add(path)
    return frozenset(paths)


def read_batch(repo_root: Path, names: list[str]) -> dict[str, bytes]:
    """The content of every blob in ``names`` (object ids, or ``revision:path``), in ONE ``git cat-file --batch``."""
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "--batch"],
        input="".join(f"{name}\n" for name in names).encode(),
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise GitError(f"`git cat-file --batch` failed in {repo_root}: {completed.stderr.decode().strip()}")
    blobs: dict[str, bytes] = {}
    data, offset = completed.stdout, 0
    for name in names:
        header_end = data.find(b"\n", offset)
        header = data[offset:header_end].decode().rsplit(" ", 2) if header_end >= 0 else []
        if len(header) != 3 or header[1] != "blob" or not header[2].isdigit():
            raise GitError(f"`git cat-file --batch` could not read {name} in {repo_root}: {header!r}")
        start, size = header_end + 1, int(header[2])
        if len(data) < start + size + 1:
            raise GitError(f"`git cat-file --batch` stopped inside {name} in {repo_root}")
        blobs[name] = data[start : start + size]
        offset = start + size + 1
    return blobs


def read_revisions(repo_root: Path, revision: str, paths: Iterable[str]) -> dict[str, str]:
    """``path -> text`` at ``revision``: what :func:`read_revision` gives for each path, in ONE git call for all.

    One ``git show`` for each file made a push wait 1 to 2 seconds a file on a busy host (2026-12-23). The caller has
    already proved that every path exists. A path holding a newline cannot be named on the batch's input, so it is read
    alone. The text goes through the same decoding as :func:`_git`: locale encoding, ``\\r\\n`` read as ``\\n``.
    """
    wanted = list(dict.fromkeys(paths))
    alone = [path for path in wanted if revision == WORKING_TREE or "\n" in path]
    names = {f"{revision}:{path}": path for path in wanted if path not in alone}
    texts = {path: read_revision(repo_root, revision, path) for path in alone}
    if names:
        blobs = read_batch(repo_root, list(names))
        texts.update({names[name]: io.TextIOWrapper(io.BytesIO(blob)).read() for name, blob in blobs.items()})
    return texts


def read_revision(repo_root: Path, revision: str, path: str) -> str:
    """The text of ``path`` at ``revision``. The caller has already proved it exists."""
    if revision == WORKING_TREE:
        return (repo_root / path).read_text(encoding="utf-8")
    return _git(repo_root, "show", f"{revision}:{path}")


def read_revision_if_present(repo_root: Path, revision: str, path: str) -> str:
    """The text of ``path`` at ``revision``, or ``""`` when that revision has no such file."""
    return read_revision(repo_root, revision, path) if path in paths_in_revision(repo_root, revision) else ""


def _untracked_files(repo_root: Path) -> list[str]:
    """Untracked, non-ignored paths in the working tree."""
    return z_fields(_git(repo_root, "ls-files", "-z", "--others", "--exclude-standard"))


def changed_paths(repo_root: Path, base: str, head: str) -> list[str]:
    """Paths added, modified, renamed or TYPE-CHANGED between ``base`` and ``head``.

    Renames report the NEW path. ``T`` is included because replacing a tracked
    symlink with a regular file introduces source that no other status names.
    """
    args = ["diff", "-z", "--name-only", "--diff-filter=AMRT", "-M", base]
    if head != WORKING_TREE:
        args.append(head)
    return z_fields(_git(repo_root, *args))


def rename_sources(repo_root: Path, base: str, head: str) -> dict[str, str]:
    """New path -> the path that same content had at ``base``, for renames only.

    ``--name-only`` collapses a rename to its NEW path, and that path does not
    exist at ``base``. Looking the base text up under it therefore MISSES, and
    the file reads as freshly added: a pure ``git mv`` of a module holding an
    over-cap function would fail a gate whose own docstring promises the
    opposite ("a pure rename introduces no new unit").

    ``--name-status -M`` is the only diff form that carries the OLD path, so
    the rename pairs are read here and the base lookup is keyed on the source.
    Under ``-z`` each record is a status field followed by one path, or by two
    (source, destination) for a rename or copy.
    """
    args = ["diff", "-z", "--name-status", "-M", base]
    if head != WORKING_TREE:
        args.append(head)
    fields = z_fields(_git(repo_root, *args))
    sources: dict[str, str] = {}
    index = 0
    while index < len(fields):
        status = fields[index]
        width = 2 if status[:1] in ("R", "C") else 1
        if index + width >= len(fields):
            raise GitError(
                f"git reported a {status!r} record this parser cannot read — expected {width} "
                f"path(s) after it, got {fields[index + 1:]!r}. Refusing rather than dropping it, "
                "which would silently re-introduce the false 'newly added' verdict."
            )
        if status.startswith("R"):
            sources[fields[index + 2]] = fields[index + 1]
        index += 1 + width
    return sources
