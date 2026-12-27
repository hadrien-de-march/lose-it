"""The entries of the worktree salvage stores and what each one records (``scripts/salvage_retention.py``).

Three kinds of entry, each written by another tool and read here only:

- ``salvage``: ``<salvage root>/<date>/<tree>/`` (scripts/gc_worktree_salvage.sh, the reclaim tick's opt-in
  SALVAGE-REMOVE step, hstack#4655): ``manifest.json`` (head commit, branch, the bytes of each patch, the untracked
  count), ``diff.patch``, ``staged.patch``, ``untracked.lst``, ``untracked.tar``, ``ignored.lst``;
  ``SALVAGE-FAILED`` when the salvage failed and the tree was kept;
- ``preserved``: ``<pool>/.incidents/preserved/<slot>-<stamp>/`` (hstack's worktree-claim preserve, hstack#3341):
  ``PRESERVED.txt`` (repo, branch, head, the files saved), ``tracked.patch``, ``staged.patch``, ``commits.bundle``,
  ``worktree.tar.gz``;
- ``mirror``: ``<pool>/.incidents/<slot>-<stamp>-<pid>-<n>/``, a whole worktree frozen at an incident, with
  ``.git.incident-snapshot``. Measured 2026-12-08 on the reference consumer's pool: almost all of its bytes are APFS
  clones of the checkout (~135 MiB of their own in ~7.9 GiB allocated), its uncommitted state cannot be proven from
  what it records, and its files are read by name (``rsync`` restores), so it is reported and left to its owner, the
  incidents TTL reaper (scripts/gc-stale-incidents.sh).

Every entry is flat: the payload files sit at its top level, so nothing here walks a tree (an entry holding a
directory is kept, named: nothing judged what is in it). A store or an entry that cannot be listed is a PROBLEM,
named, never an empty store.

Each store has ONE retention trash, made by this tool only where its removals rename into it: the salvage root's
``.salvage-retention-trash`` and, in an incidents pool, ``preserved/.salvage-retention-trash`` (the only part of a
pool this tool removes from, and the part the incidents reaper never touches). It is never searched for anywhere
else, never inside a mirror, and a trash path that is not a real directory (a symlink) is refused, loudly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SALVAGE, PRESERVED, MIRROR, UNKNOWN = "salvage", "preserved", "mirror", "unknown"
NOTE = "SALVAGE-RETENTION.json"  # this tool's own record in an entry; never counted in the entry's age
TMP_MARK = ".salvage-retention-tmp."
TRASH = ".salvage-retention-trash"
PRESERVED_DIR = "preserved"  # a pool's preserves (hstack#3341); scripts/gc-stale-incidents.sh never touches it
INCIDENTS_STORE = "incidents"  # the store kind of a pool's .incidents (the salvage root's is SALVAGE)
# The payload files each kind may have compressed: only files the writer names as payload, never a record another
# tool reads (manifest.json, PRESERVED.txt, SALVAGE-FAILED) and never an archive that is compressed already.
PAYLOAD = {SALVAGE: ("diff.patch", "staged.patch", "untracked.tar", "untracked.lst", "ignored.lst"),
           PRESERVED: ("tracked.patch", "staged.patch")}
KEEP_MARKER = re.compile(r"^\.[A-Za-z0-9_-]+-keep$")
SHA = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class Provenance:
    """What an entry records. ``problem`` names why it cannot be read; ``payload_empty`` is None when unprovable."""

    repo: Path | None
    head: str | None
    branch: str | None
    payload_empty: bool | None
    failed_record: bool = False
    problem: str | None = None


@dataclass(frozen=True)
class FileInfo:
    name: str
    size: int
    mtime_ns: int
    ino: int
    nlink: int
    regular: bool


def walk_problem(path: Path) -> str | None:
    """Why ``path`` cannot be walked as a store (a failed stat, a file where a directory is configured), else None;
    FileNotFoundError when it is simply missing, which the caller reports as an absent store."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        raise
    except OSError as exc:
        return f"cannot stat {path}: {exc}"
    if not stat.S_ISDIR(mode):
        return f"{path}: expected a store directory, found mode {stat.filemode(mode)}"
    return None


@dataclass(frozen=True)
class Entry:
    path: Path
    kind: str
    files: tuple[FileInfo, ...]
    subdirs: tuple[str, ...] = ()

    def newest_mtime(self) -> float | None:
        """The newest top-level file's mtime in seconds, this tool's own note and temps excluded."""
        stamps = [f.mtime_ns for f in self.files if f.name != NOTE and TMP_MARK not in f.name]
        return max(stamps) / 1e9 if stamps else None

    def has(self, name: str) -> bool:
        return any(f.name == name for f in self.files)

    def size_of(self, name: str) -> int | None:
        return next((f.size for f in self.files if f.name == name and f.regular), None)


def _dirs(path: Path) -> list[Path]:
    """The non-hidden directories directly under ``path`` (never through a link), sorted; OSError propagates."""
    with os.scandir(path) as it:
        return sorted(Path(e.path) for e in it if not e.name.startswith(".") and e.is_dir(follow_symlinks=False))


def entry_paths(store: Path, store_kind: str) -> list[tuple[Path, str]]:
    """(entry, kind) of every entry of a store; OSError when the store cannot be listed."""
    if store_kind == SALVAGE:
        return [(entry, SALVAGE) for day in _dirs(store) for entry in _dirs(day)]
    found: list[tuple[Path, str]] = []
    for child in _dirs(store):
        if child.name == PRESERVED_DIR:
            found += [(entry, PRESERVED) for entry in _dirs(child)]
        else:
            found.append((child, MIRROR if (child / ".git.incident-snapshot").is_file() else UNKNOWN))
    return found


def read_entry(path: Path, kind: str) -> Entry:
    """The entry's top-level files and directories (lstat, never followed); OSError when it cannot be listed."""
    files, subdirs = [], []
    with os.scandir(path) as it:
        for item in it:
            st = item.stat(follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                subdirs.append(item.name)
                continue
            files.append(FileInfo(item.name, st.st_size, st.st_mtime_ns, st.st_ino, st.st_nlink,
                                  stat.S_ISREG(st.st_mode)))
    return Entry(path, kind, tuple(sorted(files, key=lambda f: f.name)), tuple(sorted(subdirs)))


def trash_of(store: Path, store_kind: str) -> Path:
    """The store's one retention trash (module text): never a path inside an entry or a mirror."""
    return (store / PRESERVED_DIR if store_kind == INCIDENTS_STORE else store) / TRASH


def _open_trash(trash: Path, create: bool) -> int | None:
    """An O_NOFOLLOW descriptor of the trash (made when ``create``); None when absent; OSError on anything not a real
    directory at the trash or its parent (a symlink there would point the removal somewhere else)."""
    for path in (trash.parent, trash):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            if path != trash or not create:
                return None
            trash.mkdir(mode=0o700)
            mode = trash.lstat().st_mode
        if not stat.S_ISDIR(mode):
            raise OSError(f"refusing the retention trash {trash}: {path} is not a real directory (a symlink?)")
    return os.open(trash, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def remove_into_trash(entry: Path, trash: Path) -> None:
    """Rename ``entry`` into the trash in one step, then remove it there, both relative to the trash's descriptor."""
    fd = _open_trash(trash, create=True)
    if fd is None:
        raise OSError(f"the retention trash {trash} could not be made: its parent is gone")
    try:
        name = f"{entry.parent.name}--{entry.name}.{os.getpid()}"
        os.rename(entry, name, dst_dir_fd=fd)
        shutil.rmtree(name, dir_fd=fd)
    finally:
        os.close(fd)


def empty_trash(trash: Path, alive: Callable[[int], bool]) -> list[str]:
    """Finish the removals a killed run left in the trash (writer pid dead); return what is left there and why."""
    fd = _open_trash(trash, create=False)
    if fd is None:
        return []
    left = []
    try:
        with os.scandir(fd) as it:
            items = [(item.name, item.is_dir(follow_symlinks=False)) for item in it]
        for name, is_dir in items:
            pid = name.rpartition(".")[2]
            if not is_dir:
                left.append(f"{trash / name}: not a directory this tool renamed in; left for a person")
            elif pid.isdigit() and not alive(int(pid)):
                shutil.rmtree(name, dir_fd=fd)
    finally:
        os.close(fd)
    return left


def keep_marker(entry: Entry) -> str | None:
    return next((f.name for f in entry.files if KEEP_MARKER.match(f.name)), None)


def _key_values(text: str) -> dict[str, str]:
    """``key: value`` lines up to the first blank line."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            break
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip()
    return out


def _head_or_problem(head: object, where: str) -> str | None:
    return None if isinstance(head, str) and SHA.match(head) else f"{where}: head {head!r} is not a 40-hex commit"


def _owner_problem(manifest: dict[str, object], repo: Path | None) -> str | None:
    """A shared commit is not ownership: only the manifest's own checkout may judge the head."""
    owner = manifest.get("repo_root")
    if repo is None or not isinstance(owner, str) or not Path(owner).is_absolute():
        return "manifest.json has no verifiable repository owner"
    try:
        same = Path(owner).samefile(repo)
    except OSError:
        same = False
    return None if same else f"manifest.json belongs to {owner}, tick checkout is {repo}"


def _payload_problem(entry: Entry, manifest: dict[str, object]) -> str | None:
    """Why the folder contradicts a manifest that records an empty patch or no untracked file, or None. The file is the
    work, not the record. ``untracked.tar`` is not judged by its size: an empty archive has bytes too."""
    for key, name in (("diff_bytes", "diff.patch"), ("staged_bytes", "staged.patch"),
                      ("untracked_files", "untracked.lst")):
        if manifest.get(key) == 0 and (entry.has(f"{name}.gz") or entry.size_of(name)):
            return f"manifest.json records {key} 0, but {name} holds bytes"
    return None


def salvage_provenance(entry: Entry, repo: Path | None) -> Provenance:
    """manifest.json of a salvage entry; the repo is the one the salvage-remove sweep ran for (``--repo-root``)."""
    failed = entry.has("SALVAGE-FAILED")
    try:
        manifest = json.loads((entry.path / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Provenance(None, None, None, None, failed, f"manifest.json unreadable: {exc}")
    if not isinstance(manifest, dict):
        return Provenance(None, None, None, None, failed, "manifest.json unreadable: not an object")
    head, branch = manifest.get("head_commit"), manifest.get("branch")
    problem = (_owner_problem(manifest, repo) or _head_or_problem(head, "manifest.json")
               or _payload_problem(entry, manifest))
    counts = [manifest.get(key) for key in ("diff_bytes", "staged_bytes", "untracked_files")]
    empty = all(c == 0 for c in counts) if all(type(c) is int for c in counts) else None  # `false` is no count
    return Provenance(repo, head if problem is None else None, branch if isinstance(branch, str) else None,
                      empty, failed, problem)


def preserved_provenance(entry: Entry) -> Provenance:
    """PRESERVED.txt of a preserved entry: its repo, branch and head; empty only with no file saved and no patch."""
    try:
        fields = _key_values((entry.path / "PRESERVED.txt").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Provenance(None, None, None, None, False, f"PRESERVED.txt unreadable: {exc}")
    repo = Path(fields["repo"]) if fields.get("repo") else None
    problem = _head_or_problem(fields.get("head"), "PRESERVED.txt") or (None if repo else "PRESERVED.txt names no repo")
    # A patch this tool compressed was at least MIN_FILE_BYTES, so its .gz alone proves it was not empty.
    patches = [1 if entry.has(f"{name}.gz") else entry.size_of(name) for name in PAYLOAD[PRESERVED]]
    files = fields.get("files", "")
    empty = None if None in patches or not files.isdigit() else (files == "0" and not any(patches))
    return Provenance(repo, fields.get("head") if problem is None else None,
                      fields.get("branch") or None, empty, False, problem)


def provenance(entry: Entry, repo: Path | None) -> Provenance:
    if entry.kind == SALVAGE:
        return salvage_provenance(entry, repo)
    if entry.kind == PRESERVED:
        return preserved_provenance(entry)
    return Provenance(None, None, None, None, False, f"a {entry.kind} entry: its uncommitted payload cannot be proven")
