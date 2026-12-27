"""The git reads of ``tracker_proven_gone.py``: main's text files, a file at a commit, and the commit that removed a
finding's code. Read-only: the one write is a ``git fetch`` of a Source SHA the clone does not hold yet.

Every failed read raises :class:`GitReadError`. An absent file is told from an unreadable one by listing the commit's
tree, so a missing object or a cut history is never read as "gone"."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from _deferral_ledger_lines import squash
from _tracker_proven_gone_evidence import Corpus, Evidence, Removal

#: A larger file is listed as unsearched, never as absent.
MAX_BYTES = 8_000_000
#: Formats that are not text: left out of the search without a word. A ``.csv`` is text, and quoted code may move there.
DATA_SUFFIXES = (".gz", ".npz", ".xz", ".parquet", ".pkl", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf",
                 ".zip", ".feather", ".woff", ".woff2", ".ttf", ".wav", ".mp3", ".ogg", ".mp4", ".sqlite", ".db")
#: The longest one git read may take.
GIT_TIMEOUT_SECONDS = 600
#: How alike two files must be for git to call a deletion a rename. Low on purpose: a doubt keeps the finding open.
RENAME_SIMILARITY = "-M30%"
#: The added files compared with one file in one git call: a limit on the length of the command.
FILES_PER_CALL = 500
#: The pairs of versions one search for copies compares (3 million took 35 s); a longer history proves nothing.
MAX_PAIRS = 10_000_000
#: ``(mode, blob)``: one version of a file.
Version = tuple[str, str]


class GitReadError(RuntimeError):
    """A git read failed; the message names the command."""


def run_git(root: Path, *args: str, ok: Sequence[int] = (0,), data: bytes | None = None,
            env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """One git command in *root*; an exit code not in *ok* and a missing answer raise :class:`GitReadError`."""
    try:
        done = subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True, check=False,
                              timeout=GIT_TIMEOUT_SECONDS, env=env)
    except subprocess.TimeoutExpired as error:
        raise GitReadError(f"git {' '.join(args[:4])} gave no answer within {GIT_TIMEOUT_SECONDS} s") from error
    if done.returncode not in ok:
        raise GitReadError(f"git {' '.join(args[:4])} exited {done.returncode}: "
                           f"{done.stderr.decode('utf-8', 'replace').strip()}")
    return done


class Renames:
    """The files git takes for renamed between two commits of the clone at *root*."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._read: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self._added: dict[tuple[str, str], list[str]] = {}

    def between(self, before: str, after: str) -> list[tuple[str, str]]:
        """Each ``(old name, new name)``, read once."""
        if (before, after) not in self._read:
            self._read[before, after] = self._pairs(before, after)
        return self._read[before, after]

    def new_name(self, before: str, after: str, path: str) -> str | None:
        """A file added between the two commits that looks like *path*, or ``None``. *path* is compared alone:
        :meth:`between` gives an added file to the closest of ALL deleted ones, which would hide it from the others."""
        added = self._added_files(before, after)
        for start in range(0, len(added), FILES_PER_CALL):
            found = self._pairs(before, after, path, *added[start:start + FILES_PER_CALL])
            if found:
                return found[0][1]
        return None

    def _added_files(self, before: str, after: str) -> list[str]:
        if (before, after) not in self._added:
            out = run_git(self.root, "diff-tree", "-r", "-z", "--no-commit-id", "--name-only", "--no-renames",
                          "--diff-filter=A", before, after).stdout
            self._added[before, after] = [os.fsdecode(name) for name in out.split(b"\0") if name]
        return self._added[before, after]

    def _pairs(self, before: str, after: str, *only: str) -> list[tuple[str, str]]:
        """Each ``(old name, new name)``, among the files *only* when there are any."""
        out = run_git(self.root, "--literal-pathspecs", "diff-tree", "-r", "-z", "--no-commit-id", "--name-status",
                      "--diff-filter=R", "-l0", RENAME_SIMILARITY, before, after, "--", *only).stdout
        # each rename is `R<score>`, the old name, the new name
        fields = out.decode("utf-8", "replace").split("\0")
        return list(zip(fields[1::3], fields[2::3], strict=False))


class Copies:
    """The files added to *ref* after a commit, in every version they had there: one that was rewritten since it was
    copied looks like nothing at the end. The range is read once per commit, whatever its length."""

    def __init__(self, root: Path, ref: str) -> None:
        self.root, self.ref = root, ref
        self._ranges: dict[str, tuple[dict[str, Version], list[tuple[Version, str]]]] = {}

    def look_alike(self, path: str, since: str, apart_from: str) -> str | None:
        """The added file that looked, at some commit, like a version *path* had from *since* on, or ``None``; files
        under the folder *apart_from* do not count. Raises ``OverflowError`` past :data:`MAX_PAIRS`."""
        before, changes = self._range(since)
        if path not in before:
            raise GitReadError(f"commit {since} holds no file {path} to compare with")
        originals = {version for version, name in changes if name == path} | {before[path]}
        added = {version: name for version, name in changes
                 if name not in before and not name.startswith(f"{apart_from}/")}
        pairs = len(originals) * len(added)
        if pairs > MAX_PAIRS:
            raise OverflowError(f"{pairs} pairs of file versions to compare, more than the {MAX_PAIRS} allowed")
        return self._alike(originals, added) if added else None

    def _range(self, since: str) -> tuple[dict[str, Version], list[tuple[Version, str]]]:
        """``(the files of *since*, each version a file got on the way to *ref*)``, on merged branches too; a merge is
        read against its first parent. *since* may stand on a branch, so what *ref* had of its own where the branch
        left it, and what differs at the end, are read too."""
        if since not in self._ranges:
            listed = run_git(self.root, "ls-tree", "-r", "-z", since).stdout.split(b"\0")
            rows = ((meta.decode().split(), os.fsdecode(name)) for meta, _tab, name in
                    (entry.partition(b"\t") for entry in listed if entry))
            before = {name: (meta[0], meta[2]) for meta, name in rows}
            raw = ("--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=d")
            steps = run_git(self.root, "log", "--diff-merges=first-parent", "--format=", *raw,
                            f"{since}..{self.ref}").stdout
            bases = run_git(self.root, "merge-base", "--all", since, self.ref, ok=(0, 1)).stdout.decode().split()
            trees = [*(base for base in bases if base != since), self.ref]
            apart = [run_git(self.root, "diff-tree", "-r", *raw, since, tree).stdout for tree in trees]
            self._ranges[since] = before, [found for raws in (steps, *apart) for found in _versions(raws)]
        return self._ranges[since]

    def _alike(self, originals: Collection[Version], added: Mapping[Version, str]) -> str | None:
        """Git's own rename detection between a tree of *originals* and one of *added*, both written to a folder that
        goes with the call: the clone gets no object."""
        objects = (self.root / os.fsdecode(run_git(self.root, "rev-parse", "--git-path", "objects").stdout).strip())
        known = [str(objects.resolve()), os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "")]
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "GIT_OBJECT_DIRECTORY": scratch,
                   "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.pathsep.join(filter(None, known))}
            trees = [run_git(self.root, "mktree", "-z", env=env, data="".join(
                f"{mode} blob {blob}\t{side}{number}\0" for number, (mode, blob) in enumerate(versions)).encode(),
                             ).stdout.decode().strip() for side, versions in (("o", originals), ("a", added))]
            found = run_git(self.root, "diff-tree", "-r", "-z", "--name-status", "--diff-filter=R", "-l0",
                            RENAME_SIMILARITY, *trees, env=env).stdout.decode().split("\0")
        return list(added.values())[int(found[2][1:])] if len(found) > 2 else None


def _versions(raw: bytes) -> list[tuple[Version, str]]:
    """Each ``((mode, blob), name)`` that ``--raw -z`` output *raw* gives a file; a submodule is no file."""
    fields = [field for field in raw.split(b"\0") if field]
    if len(fields) % 2 or any(not meta.startswith(b":") for meta in fields[::2]):
        raise GitReadError(f"git printed changes this reader does not know: {raw[:200]!r}")
    rows = ((meta.decode().split(), os.fsdecode(name)) for meta, name in zip(fields[::2], fields[1::2], strict=True))
    return [((meta[1], meta[3]), name) for meta, name in rows if meta[1] != "160000"]


class GitRepo:
    """The clone at *root*, read at *ref* (``origin/main``)."""

    def __init__(self, root: Path, ref: str = "origin/main") -> None:
        self.root, self.ref = root, ref
        self._unfetched: dict[str, str] = {}
        self._shown: dict[tuple[str, str], str | None] = {}
        self.renames, self.copies = Renames(root), Copies(root, ref)
        if self._git("rev-parse", "--is-shallow-repository").stdout.strip() != b"false":
            raise GitReadError(f"{root} is a shallow clone: the commit that removed a finding's code cannot be found; "
                               "check out the full history (fetch-depth: 0)")

    def _git(self, *args: str, ok: Sequence[int] = (0,), data: bytes | None = None,
             ) -> subprocess.CompletedProcess[bytes]:
        return run_git(self.root, *args, ok=ok, data=data)

    def head(self) -> str:
        """The full sha *ref* points at."""
        return self._git("rev-parse", "--verify", f"{self.ref}^{{commit}}").stdout.decode().strip()

    def corpus(self, excluded: str, lane_roots: Sequence[str] = ()) -> Corpus:
        """Every text file of *ref* but the ledgers under directory *excluded* (they quote the findings' code);
        *lane_roots* go into the result as they are."""
        wanted: list[tuple[str, str]] = []
        unsearched: list[str] = []
        for entry in filter(None, self._git("ls-tree", "-r", "-l", "-z", self.ref).stdout.decode("utf-8").split("\0")):
            meta, path = entry.split("\t", 1)
            _mode, kind, blob, size = meta.split()
            if kind != "blob" or path.startswith(excluded) or path.lower().endswith(DATA_SUFFIXES):
                continue
            if not size.isdigit():  # git prints BAD for an object it cannot read
                raise GitReadError(f"git ls-tree could not read {path} ({blob}) at {self.ref}: size {size}")
            if int(size) > MAX_BYTES:
                unsearched.append(path)
            else:
                wanted.append((blob, path))
        files, binary = self._blobs(wanted)
        return Corpus(files, tuple(sorted([*unsearched, *binary])), lane_roots)

    def _blobs(self, wanted: Sequence[tuple[str, str]]) -> tuple[dict[str, str], list[str]]:
        """``({path: text}, the paths that are not text)`` of the *wanted* ``(blob, path)`` pairs, all or a refusal."""
        out = self._git("cat-file", "--batch", data="".join(f"{blob}\n" for blob, _ in wanted).encode()).stdout
        files: dict[str, str] = {}
        binary: list[str] = []
        position = 0
        for blob, path in wanted:
            end = out.find(b"\n", position)
            header = out[position:end].split() if end >= 0 else []
            if len(header) != 3 or header[1] != b"blob":
                raise GitReadError(f"git cat-file could not read {path} ({blob}) at {self.ref}")
            size = int(header[2])
            body = out[end + 1: end + 1 + size]
            position = end + size + 2
            if b"\0" in body:
                binary.append(path)
            else:
                files[path] = body.decode("utf-8", "replace")
        return files, binary

    def show(self, sha: str, path: str) -> str | None:
        """*path* at *sha*, each read once; ``None`` when that commit holds no such file."""
        if (sha, path) not in self._shown:
            listed = self._git("ls-tree", "-z", sha, "--", path).stdout
            self._shown[sha, path] = self._git("cat-file", "blob", f"{sha}:{path}").stdout.decode(
                "utf-8", "replace") if listed else None
        return self._shown[sha, path]

    def source(self, sha: str, path: str) -> str | None:
        """*path* at a section's Source SHA, ``None`` when that commit holds no such file. A commit the clone lacks is
        fetched from origin, once: a refused fetch raises with git's own words, for every finding that needs it."""
        if sha not in self._unfetched:
            self._unfetched[sha] = ""
            if self._git("cat-file", "-e", f"{sha}^{{commit}}", ok=(0, 1, 128)).returncode != 0:
                try:
                    self._git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", sha)
                except GitReadError as exc:
                    self._unfetched[sha] = f"Source SHA {sha}: {exc}"
        if self._unfetched[sha]:
            raise GitReadError(self._unfetched[sha])
        return self.show(sha, path)

    def _last(self, *args: str) -> tuple[str, str] | None:
        """The last commit of *ref* that ``git log`` *args* selects, and its subject."""
        line = self._git("log", self.ref, "-1", "--format=%H%x09%s", *args).stdout.decode("utf-8", "replace").strip()
        sha, tab, subject = line.partition("\t")
        return (sha, subject) if tab else None

    def removal(self, path: str, evidence: Sequence[Evidence], on_main: bool) -> Removal | str | None:
        """The main commit that deleted the cited file (*on_main* false) or removed one quoted piece from it, checked on
        the file before and after; a renamed file answers with a reason instead."""
        if not on_main:
            last = self._last("--", path)
            if last is None or self.show(last[0], path) is not None or self.show(f"{last[0]}^", path) is None:
                return None
            new = self.renames.new_name(f"{last[0]}^", last[0], path)
            return f"`{path}` was renamed to `{new}`: its finding may live there" if new else Removal(*last)
        for item in evidence:
            last = self._last("-S", item.raw, "--", path)
            before = self.show(f"{last[0]}^", path) if last else None
            after = self.show(last[0], path) if last else None
            if last and before is not None and item.norm in squash(before) and item.norm not in squash(after or ""):
                return Removal(last[0], last[1], item.raw)
        return None
