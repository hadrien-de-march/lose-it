#!/usr/bin/env python3
"""Populate a claimed worktree with APFS copy-on-write clones, so a claim costs about zero real bytes (hstack#4843).

A plain ``git worktree add`` writes every file of the tree: 1.3-1.9 GB of real blocks per claim on a large
consumer, which kept builders queued behind the 20 GiB free-space floor for hours (measured 2026-11-24 at 15 GiB
free). On APFS, clonefile(2) makes a file that shares its blocks with the original until one of them is written.
So the claim clones the TRACKED files of the requested ref from a source working tree (the shared checkout),
rebuilds the new worktree's index from the ref, and lets git hash every file: only the paths whose bytes differ
(the source is dirty, or on another commit, or lacks the path) are written by ``git checkout-index``. The source's
state therefore never decides the result, only its cost: the tree is the one ``git worktree add`` writes at that
ref, and the helper refuses (exit 1) unless ``git diff-files`` then reports it clean and the index is the tree of
the worktree's HEAD (``git diff-index --cached HEAD``): the claim passes REF as the commit id HEAD was set from.

    worktree_clone_populate.py estimate SOURCE DEST_DIR REF   # prints the KiB a clone claim writes; exit 3 = no clone
    worktree_clone_populate.py populate SOURCE WORKTREE REF   # prints: cloned=<N> rewritten=<M> full_kib=<K>
    worktree_clone_populate.py checkout-kib REPO REF BLOCK    # KiB a FULL checkout of REF allocates, whole blocks

``estimate`` exits 3 with the reason on stderr when a clone cannot be used here (not macOS, no clonefile(2), or a
probe clone from SOURCE into DEST_DIR fails, e.g. another volume or a filesystem without clones): the caller then
writes a full checkout as before, and says so. Nothing in the source tree is ever written: git runs there with
GIT_OPTIONAL_LOCKS=0, and the probe clone lands in DEST_DIR.
"""
from __future__ import annotations

import ctypes
import errno
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

CLONE_NOFOLLOW = 0x0001
CLONE_NOOWNERCOPY = 0x0002
NO_CLONE_RC = 3
# UNVALIDATED: per-entry allowance for what a clone claim writes besides changed files (the index entry, its
# share of the directory records and of the worktree's git admin files); the claim prints the measured df delta.
METADATA_BYTES_PER_ENTRY = 512
METADATA_FLOOR_KIB = 16 * 1024

Clone = Callable[[str, str], int]
CAPABILITY_ERRNOS = frozenset({errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})
CONVERSION_ATTRS = ("text", "eol", "crlf", "ident", "working-tree-encoding")


class CloneUnavailable(Exception):
    """A clone cannot be used on this host or between these paths; the message says why."""


class PopulateError(Exception):
    """The worktree could not be brought to the ref; the message names the step and git's output."""


@dataclass(frozen=True)
class Entry:
    mode: str
    size: int
    path: str


def _git(cwd: str, *args: str, stdin: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    done = subprocess.run(["git", "-C", cwd, *args], input=stdin, capture_output=True, env=env, check=False)
    if done.returncode != 0:
        err = done.stderr.decode(errors="replace").strip()
        raise PopulateError(f"'git -C {cwd} {' '.join(args)}' exited {done.returncode}: {err}")
    return done.stdout


def tree_entries(repo: str, ref: str) -> list[Entry]:
    """Every entry of REF's tree, with the blob size (0 for a submodule)."""
    entries = []
    for record in _git(repo, "ls-tree", "-r", "-l", "-z", ref).split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, _kind, _sha, size = meta.split()
        entries.append(Entry(mode.decode(), int(size) if size.isdigit() else 0, os.fsdecode(path)))
    return entries


def libc_clone() -> Clone:
    """clonefile(2) from libc; raises CloneUnavailable off macOS or when the symbol is missing."""
    if sys.platform != "darwin":
        raise CloneUnavailable(f"the platform is {sys.platform}, not macOS (APFS clonefile)")
    try:
        function = ctypes.CDLL(None, use_errno=True).clonefile
    except AttributeError as exc:
        raise CloneUnavailable(f"libc has no clonefile(2): {exc}") from exc

    def clone(src: str, dst: str) -> int:
        if function(os.fsencode(src), os.fsencode(dst), CLONE_NOFOLLOW | CLONE_NOOWNERCOPY) == 0:
            return 0
        return ctypes.get_errno() or errno.EIO

    return clone


def _clonable(source: str, entry: Entry) -> bool:
    if entry.mode not in ("100644", "100755"):
        return False
    path = os.path.join(source, entry.path)
    return os.path.isfile(path) and not os.path.islink(path)


def probe(clone: Clone, source: str, dest_dir: str, entries: list[Entry]) -> None:
    """Clone one tracked file of SOURCE into DEST_DIR and remove it; raises CloneUnavailable when that fails."""
    sample = next((entry for entry in entries if _clonable(source, entry)), None)
    if sample is None:
        raise CloneUnavailable(f"{source} holds none of the ref's regular files to clone")
    target = os.path.join(dest_dir, f".hstack-clone-probe-{os.getpid()}")
    origin = os.path.join(source, sample.path)
    code = clone(origin, target)
    if code != 0:
        # Review round 3 of #5002: only a capability errno means "no clone here"; an I/O error is a failure.
        message = f"a probe clone from {origin} into {target} failed: errno {code} ({os.strerror(code)})"
        if code in CAPABILITY_ERRNOS:
            raise CloneUnavailable(message)
        raise PopulateError(message)
    os.unlink(target)


def differing_paths(source: str, ref: str) -> set[str]:
    """Paths whose bytes in SOURCE's working tree differ from REF (other commit, local edits, deletions)."""
    listing = _git(source, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", ref, "--")
    return {os.fsdecode(path) for path in listing.split(b"\0") if path}


def estimate_kib(source: str, ref: str, entries: list[Entry]) -> int:
    """KiB a clone claim writes: the blobs it must rewrite, plus the metadata allowance."""
    changed = differing_paths(source, ref)
    rewritten = sum(entry.size for entry in entries if entry.path in changed or not _clonable(source, entry))
    metadata_kib = max(METADATA_FLOOR_KIB, len(entries) * METADATA_BYTES_PER_ENTRY // 1024)
    return (rewritten + 1023) // 1024 + metadata_kib


def _checkout_umask() -> int:
    """The process umask, which a plain checkout applies to every file it creates (read without changing it)."""
    current = os.umask(0)
    os.umask(current)
    return current


def _clone_one(clone: Clone, source: str, target: str, entry: Entry, umask: int) -> None:
    """Clone one regular file, then give it the mode a plain checkout creates (hstack#4845).

    clonefile(2) copies the source's permission bits, which git does not track: a tracked 100644 file chmodded
    to 0600 in the source would land at 0600 where ``git worktree add`` writes 0666 & ~umask. Any clone error
    stops the populate naming the path and errno: a file that vanished from the source is no success either.
    """
    origin = os.path.join(source, entry.path)
    code = clone(origin, target)
    if code != 0:
        raise PopulateError(f"clonefile {origin} to {target} failed: errno {code} ({os.strerror(code)})")
    os.chmod(target, (0o777 if entry.mode == "100755" else 0o666) & ~umask)


def clone_tree(clone: Clone, source: str, worktree: str, entries: list[Entry]) -> int:
    """Clone each regular file of ENTRIES from SOURCE into WORKTREE; returns how many were cloned."""
    made: set[str] = set()
    cloned = 0
    umask = _checkout_umask()
    for entry in entries:
        target = os.path.join(worktree, entry.path)
        parent = os.path.dirname(target)
        if parent not in made:
            os.makedirs(parent, exist_ok=True)
            made.add(parent)
        if entry.mode == "160000":
            os.makedirs(target, exist_ok=True)
        if not _clonable(source, entry):
            continue
        _clone_one(clone, source, target, entry, umask)
        cloned += 1
    return cloned


def settle_index(worktree: str, ref: str) -> int:
    """Index WORKTREE at REF, rewrite the paths whose bytes differ, and prove the tree clean; returns how many."""
    _git(worktree, "read-tree", ref)
    require_index_at_head(worktree, ref)  # before anything is rewritten
    _git(worktree, "update-index", "-q", "--refresh")
    stale = _git(worktree, "diff-files", "--name-only", "-z")
    count = len([path for path in stale.split(b"\0") if path])
    if count:
        _git(worktree, "checkout-index", "-f", "-z", "--stdin", stdin=stale)
        _git(worktree, "update-index", "-q", "--refresh")
    left = _git(worktree, "diff-files", "--name-only")
    if left.strip():
        raise PopulateError(f"after the rewrite, git diff-files still lists: {left.decode(errors='replace')[:400]}")
    return count


def require_index_at_head(worktree: str, ref: str) -> None:
    """Refuse an index that is not the tree of WORKTREE's HEAD: its paths would read as staged changes.

    The index is built from REF while ``git worktree add`` set HEAD: when they name two commits (a ref read twice
    while a fetch moved it, or a reused branch behind it), the newer commit's files showed as staged under the older
    HEAD (measured 2026-12-05). The claim passes one commit id for both; this proves it held.
    """
    staged = _git(worktree, "diff-index", "--cached", "--name-only", "-z", "HEAD")
    paths = [os.fsdecode(path) for path in staged.split(b"\0") if path]
    if paths:
        shown = ", ".join(paths[:20]) + (f" and {len(paths) - 20} more" if len(paths) > 20 else "")
        raise PopulateError(f"the index built from {ref} differs from the HEAD of {worktree} at {len(paths)} "
                            f"path(s), which would read as staged changes: {shown}")


def populate(clone: Clone, source: str, worktree: str, ref: str) -> str:
    entries = tree_entries(worktree, ref)
    cloned = clone_tree(clone, source, worktree, entries)
    rewritten = settle_index(worktree, ref)
    full_kib = (sum(entry.size for entry in entries) + 1023) // 1024
    return f"cloned={cloned} rewritten={rewritten} full_kib={full_kib}"


def _attributes(repo: str, ref: str, paths: list[str]) -> dict[str, dict[str, str]]:
    """The checkout attributes of PATHS as REF's .gitattributes set them."""
    names = ("filter", *CONVERSION_ATTRS)
    stdin = b"".join(os.fsencode(path) + b"\0" for path in paths)
    fields = _git(repo, "check-attr", f"--source={ref}", "-z", "--stdin", *names, stdin=stdin).split(b"\0")
    found: dict[str, dict[str, str]] = {}
    for index in range(0, len(fields) - 2, 3):
        path, name, value = (os.fsdecode(field) for field in fields[index:index + 3])
        found.setdefault(path, {})[name] = value
    return found


def _converted_bytes(repo: str, ref: str, path: str) -> int:
    env = {**os.environ, "GIT_ATTR_SOURCE": ref, "GIT_OPTIONAL_LOCKS": "0"}
    done = subprocess.run(["git", "-C", repo, "cat-file", "--filters", f"{ref}:{path}"],
                          capture_output=True, env=env, check=False)
    if done.returncode != 0:
        reason = done.stderr.decode(errors="replace").strip()
        raise PopulateError(f"cannot size {path} at {ref} in {repo}: cat-file exited {done.returncode}: {reason}")
    return len(done.stdout)


def _global_conversion(repo: str) -> bool:
    """Whether config converts every text file on checkout (core.autocrlf enabled, or core.eol=crlf).

    hstack#5038: git itself canonicalises core.autocrlf (``on``, ``1`` and ``yes`` all read ``true``), so no list
    of boolean spellings is kept here.
    """
    autocrlf = _checkout_config(repo, "core.autocrlf", "--type=bool-or-str")
    eol = _checkout_config(repo, "core.eol")
    return autocrlf == b"true" or (autocrlf != b"input" and eol == b"crlf")


def _checkout_config(repo: str, key: str, *options: str) -> bytes:
    """KEY's effective value in REPO, lowercased; empty when unset. A config git cannot read refuses the sizing."""
    done = subprocess.run(["git", "-C", repo, "config", *options, "--get", key], capture_output=True, check=False)
    if done.returncode == 1 and not done.stderr:
        return b""
    if done.returncode != 0:
        reason = done.stderr.decode(errors="replace").strip()
        raise PopulateError(f"cannot read {key} in {repo}: git config exited {done.returncode}: {reason}")
    return done.stdout.strip().lower()


def _converts(found: dict[str, str]) -> bool:
    return any(found.get(name, "unspecified") not in ("unspecified", "unset") for name in CONVERSION_ATTRS)


def checkout_kib(repo: str, ref: str, block: int) -> int:
    """KiB a full checkout of REF writes, each file after checkout conversion rounded to whole BLOCK bytes.

    Review round 3 of #5002: blob sizes undercount a file git converts (eol=crlf), so such files are sized by
    ``git cat-file --filters``. An external filter is refused rather than run during admission. A block size
    that is not positive is refused (hstack#5038), never replaced by a default.
    """
    if block <= 0:
        raise PopulateError(f"cannot size {ref} in {repo}: the block size must be positive, got {block}")
    entries = [entry for entry in tree_entries(repo, ref) if entry.mode in ("100644", "100755", "120000")]
    attrs = _attributes(repo, ref, [entry.path for entry in entries]) if entries else {}
    convert_all = _global_conversion(repo)
    total = 0
    for entry in entries:
        found = attrs.get(entry.path, {})
        if found.get("filter", "unspecified") not in ("unspecified", "unset"):
            raise PopulateError(f"cannot size {entry.path} at {ref} in {repo}: a checkout filter is configured")
        converts = entry.mode != "120000" and (convert_all or _converts(found))
        size = _converted_bytes(repo, ref, entry.path) if converts else entry.size
        total += (size + block - 1) // block * block
    return (total + 1023) // 1024


def _estimate(source: str, dest_dir: str, ref: str, make_clone: Callable[[], Clone]) -> str:
    clone = make_clone()  # off macOS this refuses before the tree is listed
    entries = tree_entries(source, ref)
    probe(clone, source, dest_dir, entries)
    return str(estimate_kib(source, ref, entries))


def main(argv: list[str], *, make_clone: Callable[[], Clone] = libc_clone) -> int:
    if len(argv) != 4 or argv[0] not in ("estimate", "populate", "checkout-kib"):
        print("usage: worktree_clone_populate.py estimate SOURCE DEST_DIR REF | populate SOURCE WORKTREE REF"
              " | checkout-kib REPO REF BLOCK", file=sys.stderr)
        return 2
    command, source, target, ref = argv
    try:
        if command == "checkout-kib":
            print(checkout_kib(source, target, int(ref)))
        elif command == "estimate":
            print(_estimate(source, target, ref, make_clone))
        else:
            print(populate(make_clone(), source, target, ref))
    except CloneUnavailable as exc:
        print(f"worktree_clone_populate: no copy-on-write clone: {exc}", file=sys.stderr)
        return NO_CLONE_RC
    except (PopulateError, OSError, ValueError) as exc:
        print(f"worktree_clone_populate: {command} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
