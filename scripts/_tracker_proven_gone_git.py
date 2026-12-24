"""The git reads of ``tracker_proven_gone.py``: main's text files, a file at a commit, and the commit that removed a
finding's code. Read-only: the one write is a ``git fetch`` of a Source SHA the clone does not hold yet.

Every failed read raises :class:`GitReadError`. An absent file is told from an unreadable one by listing the commit's
tree, so a missing object or a cut history is never read as "gone"."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from _deferral_ledger_lines import squash
from _tracker_proven_gone_evidence import Corpus, Evidence, Removal

#: A larger file is listed as unsearched, never as absent.
MAX_BYTES = 8_000_000
#: Data formats that hold no source code: left out of the search without a word.
DATA_SUFFIXES = (".csv", ".gz", ".npz", ".xz", ".parquet", ".pkl", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf",
                 ".zip", ".feather", ".woff", ".woff2", ".ttf", ".wav", ".mp3", ".ogg", ".mp4", ".sqlite", ".db")
#: How alike two files must be for git to call a deletion a rename. Low on purpose: a doubt keeps the finding open.
RENAME_SIMILARITY = "-M30%"


class GitReadError(RuntimeError):
    """A git read failed; the message names the command."""


class GitRepo:
    """The clone at *root*, read at *ref* (``origin/main``)."""

    def __init__(self, root: Path, ref: str = "origin/main") -> None:
        self.root, self.ref = root, ref
        self._unfetched: dict[str, str] = {}
        self._shown: dict[tuple[str, str], str | None] = {}
        if self._git("rev-parse", "--is-shallow-repository").stdout.strip() != b"false":
            raise GitReadError(f"{root} is a shallow clone: the commit that removed a finding's code cannot be found; "
                               "check out the full history (fetch-depth: 0)")

    def _git(self, *args: str, ok: Sequence[int] = (0,), data: bytes | None = None,
             ) -> subprocess.CompletedProcess[bytes]:
        done = subprocess.run(["git", "-C", str(self.root), *args], input=data, capture_output=True, check=False)
        if done.returncode not in ok:
            raise GitReadError(f"git {' '.join(args[:4])} exited {done.returncode}: "
                               f"{done.stderr.decode('utf-8', 'replace').strip()}")
        return done

    def head(self) -> str:
        """The full sha *ref* points at."""
        return self._git("rev-parse", "--verify", f"{self.ref}^{{commit}}").stdout.decode().strip()

    def corpus(self, excluded: str) -> Corpus:
        """Every text file of *ref* but the ledgers under directory *excluded* (they quote the findings' code)."""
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
        return Corpus(files, tuple(sorted([*unsearched, *binary])))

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

    def _renamed_to(self, sha: str, path: str) -> str | None:
        """The new name commit *sha* gave *path*, by git's own rename detection, or ``None``."""
        out = self._git("diff-tree", "-r", "-z", "--no-commit-id", "--name-status", "--diff-filter=R", "-l0",
                        RENAME_SIMILARITY, f"{sha}^", sha).stdout.decode("utf-8", "replace").split("\0")
        pairs = zip(out[1::3], out[2::3], strict=False)  # each rename is `R<score>`, the old name, the new name
        return next((new for old, new in pairs if old == path), None)

    def removal(self, path: str, evidence: Sequence[Evidence], on_main: bool) -> Removal | str | None:
        """The main commit that deleted the cited file (*on_main* false) or removed one quoted piece from it, checked on
        the file before and after; a renamed file answers with a reason instead."""
        if not on_main:
            last = self._last("--", path)
            if last is None or self.show(last[0], path) is not None or self.show(f"{last[0]}^", path) is None:
                return None
            new = self._renamed_to(last[0], path)
            return f"`{path}` was renamed to `{new}`: its finding may live there" if new else Removal(*last)
        for item in evidence:
            last = self._last("-S", item.raw, "--", path)
            before = self.show(f"{last[0]}^", path) if last else None
            after = self.show(last[0], path) if last else None
            if last and before is not None and item.norm in squash(before) and item.norm not in squash(after or ""):
                return Removal(last[0], last[1], item.raw)
        return None
