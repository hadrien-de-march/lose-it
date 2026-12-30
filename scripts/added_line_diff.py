"""The lines a change adds, the lines it removes, and the text of the files it adds them to.

``check_added_lines.py`` judges ADDED lines only. This module asks git for them once per run: one ``git diff``, one
tree listing and one ``git cat-file --batch``. A git failure raises :class:`GitError` naming the command and its
stderr: a gate that cannot read the diff says so, it never reports a clean run.

A line that only MOVED is not new. A function that goes from one module to another, or a block indented under a new
``try``, reads as added in a diff; :meth:`Change.take_moved` recognises the same consecutive lines among the removed
ones, and one removed block excuses one added block.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path
from function_size_cap_git import WORKING_TREE, GitError, _git
from function_size_cap_tree import read_blobs, tree_entries

PYTHON_SUFFIXES = (".py",)
SHELL_SUFFIXES = (".sh", ".bash")
CODE_SUFFIXES = PYTHON_SUFFIXES + SHELL_SUFFIXES
HUNK_RE = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
#: A user's own diff settings (a colour, a prefix, an external tool) must not change what is parsed below.
DIFF_ARGS = ("-c", "core.quotePath=false", "diff", "--unified=0", "--inter-hunk-context=0", "--no-color",
             "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--diff-filter=ACDMRT", "-M")


@dataclass(frozen=True)
class Finding:
    """One construct a rule refuses: its line span, what is wrong and what to do about it."""

    rule: str
    path: str
    line: int
    end_line: int
    what: str
    remedy: str

    def message(self) -> str:
        return f"{self.path}:{self.line}: {self.what}. Remedy: {self.remedy}."


@dataclass
class Change:
    """What one diff adds, per file, and the runs of consecutive lines it removes (stripped, blank lines left out)."""

    added: dict[str, set[int]] = field(default_factory=dict)
    removed: list[list[str | None]] = field(default_factory=list)

    def take_moved(self, lines: Sequence[str]) -> bool:
        """The non-blank *lines* were removed elsewhere, together and in order; that block then excuses no other."""
        wanted: list[str | None] = [line.strip() for line in lines if line.strip()]
        for block in self.removed if wanted else ():
            for at in range(len(block) - len(wanted) + 1):
                if block[at:at + len(wanted)] == wanted:
                    block[at:at + len(wanted)] = [None] * len(wanted)
                    return True
        return False


def _file_name(row: str) -> str:
    """The path a ``--- a/x`` or ``+++ b/x`` header names; empty for ``/dev/null``."""
    name = row[4:].rstrip("\t")
    if name.startswith('"'):
        raise GitError(f"git quoted the path {name}: a file name with a control character, a quote or a backslash "
                       "cannot be matched to its lines; rename the file")
    return "" if name == "/dev/null" else name[2:]


def _hunks(diff: str) -> Iterator[tuple[str, str, int, list[str], list[str]]]:
    """``(old path, new path, first new line, removed lines, added lines)`` of every hunk of a ``--unified=0`` diff.

    A hunk is read by its declared line counts, so a removed ``-- a/x`` line or an added ``++ b/x`` one is never taken
    for a file header."""
    rows = iter(diff.split("\n"))
    old = new = ""
    for row in rows:
        if row.startswith("--- "):
            old = _file_name(row)
        elif row.startswith("+++ "):
            new = _file_name(row)
        elif hunk := HUNK_RE.match(row):
            gone, start, count = int(hunk[1] or "1"), int(hunk[2]), int(hunk[3] or "1")
            taken: dict[str, list[str]] = {"-": [], "+": []}
            while len(taken["-"]) < gone or len(taken["+"]) < count:
                line = next(rows)
                if not line.startswith("\\"):  # git's "no newline at end of file" note
                    taken[line[:1]].append(line[1:])
            yield old, new, start, taken["-"], taken["+"]


def _diff(repo_root: Path, base: str, head: str) -> str:
    """The diff as text. Bytes are split by git's own newline alone: a stray carriage return is no line end."""
    revisions = [base] if head == WORKING_TREE else [base, head]
    argv = ["git", "-C", str(repo_root), *DIFF_ARGS, *revisions, "--", *(f"*{suffix}" for suffix in CODE_SUFFIXES)]
    completed = subprocess.run(argv, capture_output=True, check=False)
    if completed.returncode != 0:
        raise GitError(f"`{' '.join(argv)}` exited {completed.returncode}: "
                       f"{completed.stderr.decode(errors='replace').strip() or '<no stderr>'}")
    return completed.stdout.decode("utf-8", errors="replace")


def read_change(repo_root: Path, base: str, head: str, exempt_paths: tuple[str, ...] = ()) -> Change:
    """Every added line number and every removed run between two revisions, over all code files.

    The whole tree is read, not only the judged folders, so a file moved into one is seen as moved. A generated copy
    (``exempt_paths``) lends no removed line: it would excuse the same block twice."""
    change = Change()
    for old, new, start, removed, added in _hunks(_diff(repo_root, base, head)):
        if added:
            change.added.setdefault(new, set()).update(range(start, start + len(added)))
        if removed and not is_exempt_path(old, exempt_paths):
            change.removed.append([line.strip() for line in removed if line.strip()])
    return change


def merge_base(repo_root: Path, base: str, head: str) -> str:
    return _git(repo_root, "merge-base", base, "HEAD" if head == WORKING_TREE else head).strip()


def _rank(path: str, paths: Sequence[str]) -> int | None:
    """The position of the first entry of *paths* that holds *path*; ``None`` when none does."""
    return next((i for i, entry in enumerate(paths) if path == entry or entry.endswith("/") and path.startswith(entry)),
                None)


def judged_paths(changed: Sequence[str], paths: Sequence[str], exempt_paths: tuple[str, ...]) -> list[str]:
    """The changed code files a rule reads, those under an earlier entry of *paths* first; test files never."""
    ranked = [(_rank(path, paths), path) for path in changed
              if path.endswith(CODE_SUFFIXES) and not is_test_path(path) and not is_exempt_path(path, exempt_paths)]
    return [path for rank, path in sorted((r, p) for r, p in ranked if r is not None)]


def judged_test_files(changed: Sequence[str], exempt_paths: tuple[str, ...]) -> list[str]:
    """The changed Python test files, wherever they are."""
    return sorted(path for path in changed if path.endswith(".py") and is_test_path(path)
                  and not is_exempt_path(path, exempt_paths))


def read_texts(repo_root: Path, head: str, paths: Sequence[str]) -> dict[str, str]:
    """The text of each regular file of *paths* at *head*, in that order; a symbolic link is left out, and so is a file
    with the text of an earlier one (a committed copy), a test file only for another test file."""
    if head == WORKING_TREE:
        raw = {path: (repo_root / path).read_bytes() for path in paths if not (repo_root / path).is_symlink()}
    else:
        ids = {path: object_id for _mode, object_id, path in tree_entries(repo_root, head)}
        wanted = [path for path in paths if path in ids]
        blobs = read_blobs(repo_root, [ids[path] for path in wanted]) if wanted else {}
        raw = {path: blobs[ids[path]] for path in wanted}
    texts: dict[str, str] = {}
    seen: set[tuple[bool, bytes]] = set()
    for path, content in raw.items():
        if (key := (is_test_path(path), content)) not in seen:
            seen.add(key)
            texts[path] = _decoded(path, content)
    return texts


def _decoded(path: str, content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GitError(f"{path} is not valid UTF-8 ({error}); its added lines cannot be read") from error
