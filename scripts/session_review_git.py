"""The pinned diff of a session review, with the same bytes on every machine (docs/session-review.md).

A reviewed change is described by git's own output, and that output depends on configuration: a user's diff options, a
clone's own settings, attributes files, a checkout's state. Everything here runs in a scratch bare repository that holds
no object and no setting of its own and borrows the objects of the source: no global, system or clone configuration, no
attributes file and no replacement object applies, so a Mac and a CI box print the same bytes for the same two commits.

The scratch repository never fetches: every blob of the change and of the head must be in the source already.
Python 3.8 and the standard library only: the review job runs this file too.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

DIFF_CONFIG = ("-c", "core.quotePath=true", "-c", "diff.algorithm=myers", "-c", "diff.renames=false")
DIFF_FLAGS = ("--full-index", "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")
GIT_TIMEOUT_SECONDS = 300
HEADER = "diff --git "
LINK, TEXT_BYTES = "120000", 1024 * 1024


#: Every rule by which a brief leaves something out, with the words of its line in INDEX.txt. A new limit, skip or cut
#: gets a rule here and reports to ``Left``; tests/test_session_review/test_session_review_left_out.py has one row for each. The change
#: itself is never cut: the diff is whole, and a changed file that git shows only as binary refuses the brief.
LEFT_OUT = {
    "copy": "changed files not shown, since a file that is shown has the identical change",
    "no text": "changed files with no text at the head: removed, binary, a link or a submodule",
    "no room": "changed files not shown in full at the head, for lack of room; the diff has their whole change",
    "no calls": "changed files whose calls are not followed: neither Python nor shell",
    "name skipped": "changed names whose uses are not searched: short, special or a test's",
    "names over": "changed names whose uses are not searched: over the limit",
    "uses over": "changed names with more uses than listed",
    "uses dropped": "changed names whose uses are not listed, for lack of room",
    "line cut": "uses shown as a part of a long line",
    "call skipped": "called names not searched: short, or a method of a built-in type",
    "calls over": "called names not searched: over the limit",
    "undefined": "called names with no definition found in the files that did not change",
    "many ways": "called names defined in too many ways to show",
    "body": "function bodies not shown, for lack of room",
    "module": "modules beside a changed file that added lines call, not shown whole, for lack of room",
    "large": "files at the head not searched for uses and definitions: too large",
    "binary": "files at the head not searched: binary",
    "link": "files at the head not searched: a link or a submodule",
    "rules": "blocks of the review rules left out, since they are written for another reviewer",
    "common": "names in so many test files that a test is chosen only when it names the folder too",
    "tests over": "test files that name a changed file and are not asked for: over the limit, or not in named_tests",
    "test not run": "changed test not run by the proof: the server's command does not run it, so its owner does",
}
#: The rules about every file at the head, and how many names each of them lists: a repository may hold thousands.
_WHOLE_HEAD, NAMES_LISTED = ("large", "binary", "link"), 50


class Left:
    """What a brief leaves out: the names under each rule of ``LEFT_OUT``."""

    def __init__(self, other: Left | None = None) -> None:
        self.names: dict[str, dict[str, None]] = {rule: dict(other.names[rule]) if other else {} for rule in LEFT_OUT}

    def add(self, rule: str, *names: str) -> None:
        """Note *names* under *rule*, each once."""
        self.names[rule].update(dict.fromkeys(name.replace("\n", "<U+000A>") for name in names))

    def counts(self) -> list[str]:
        """One line for every rule, also when nothing was left out by it."""
        return [f"{words}: {len(self.names[rule])}" for rule, words in LEFT_OUT.items()]

    def text(self) -> str:
        """The names, under the line of their rule."""
        parts = []
        for line, (rule, every) in zip(self.counts(), self.names.items()):  # noqa: B905 -- Python 3.8, same rules
            names = list(every)[:NAMES_LISTED if rule in _WHOLE_HEAD else None]
            more = [f"({len(every) - len(names)} more)"] if len(names) < len(every) else []
            parts += [f"{line}\n", *(f"  {name}\n" for name in [*names, *more])] if every else []
        return "".join(parts) or "none\n"


class GitReadError(RuntimeError):
    """A git command failed or answered in a shape this module does not know."""


@dataclass(frozen=True)
class Change:
    """One changed file; renames are off, so a rename is a removed file and an added one."""

    path: str
    status: str
    old_mode: str
    new_mode: str
    old_blob: str
    new_blob: str
    diff: str
    added: int
    removed: int

    @property
    def key(self) -> tuple[str, str, str, str]:
        """Two files with the same key went from the same content to the same content."""
        return self.old_mode, self.new_mode, self.old_blob, self.new_blob


@dataclass(frozen=True)
class PinnedDiff:
    """The whole diff between two commits, file by file."""

    base: str
    head: str
    patch_id: str
    changes: tuple[Change, ...]

    def copies(self) -> dict[str, tuple[str, ...]]:
        """Each file to show, with the other paths that got the identical change."""
        first: dict[tuple[str, str, str, str], str] = {}
        also: dict[str, list[str]] = {}
        for change in self.changes:
            shown = first.setdefault(change.key, change.path)
            also.setdefault(shown, [])
            if shown != change.path:
                also[shown].append(change.path)
        return {path: tuple(paths) for path, paths in also.items()}

    def shown(self) -> tuple[Change, ...]:
        """The changes with every identical copy after the first left out."""
        keep = self.copies()
        return tuple(change for change in self.changes if change.path in keep)

    @property
    def kept_bytes(self) -> int:
        """The size to judge: the diff without its identical copies."""
        return sum(len(change.diff.encode("utf-8")) for change in self.shown())


def clean_env() -> dict[str, str]:
    """The environment of every git call: none of the caller's git variables, and no configuration file."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               LC_ALL="C", LANGUAGE="C", TZ="UTC")
    return env


def run_git(where: Path, args: tuple[str, ...], stdin: bytes = b"", ok: tuple[int, ...] = (0,)) -> bytes:
    """git's stdout in *where*; an exit code outside *ok* raises with git's own words."""
    command = ["git", "-C", str(where), "-c", "core.attributesFile=/dev/null", *args]
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, env=clean_env(), check=False,
                              timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitReadError(f"git {' '.join(args[:6])} did not run: {error}") from error
    if done.returncode not in ok:
        said = done.stderr.decode("utf-8", "replace").strip()[:500]
        raise GitReadError(f"git {' '.join(args[:6])} exited {done.returncode}: {said}")
    return done.stdout


@dataclass(frozen=True)
class Neutral:
    """The scratch repository."""

    path: Path

    def git(self, *args: str, stdin: bytes = b"", ok: tuple[int, ...] = (0,)) -> bytes:
        """git's stdout in the scratch repository."""
        return run_git(self.path, args, stdin, ok)


def _object_folders(source: Path) -> list[str]:
    """The object store of *source* and every store it borrows from, as absolute paths."""
    common = run_git(source, ("rev-parse", "--git-common-dir")).decode("utf-8", "surrogateescape").strip()
    pending, found = [(source / common / "objects").resolve()], []
    while pending:
        folder = pending.pop(0)
        if str(folder) in found:
            continue
        found.append(str(folder))
        listed = folder / "info" / "alternates"
        if listed.is_file():
            names = listed.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
            pending += [(folder / name).resolve() for name in names if name and not name.startswith("#")]
    return found


@contextmanager
def neutral_repo(source: Path) -> Iterator[Neutral]:
    """A scratch bare repository over the objects of *source*, removed at the end."""
    folders = _object_folders(source)
    with tempfile.TemporaryDirectory(prefix="session-review-") as scratch:
        template, bare = Path(scratch) / "template", Path(scratch) / "bare"
        template.mkdir()
        run_git(Path(scratch), ("init", "--quiet", "--bare", f"--template={template}", str(bare)))
        (bare / "objects" / "info").mkdir(parents=True, exist_ok=True)
        text = "".join(f"{folder}\n" for folder in folders)
        (bare / "objects" / "info" / "alternates").write_text(text, encoding="utf-8", errors="surrogateescape")
        yield Neutral(bare)


def _parts(diff: str) -> dict[str, str]:
    """Each file's own part of the diff by its header line; a changed file type has two parts under one header."""
    parts: dict[str, list[str]] = {}
    header = ""
    for line in diff.split("\n"):
        if line.startswith(HEADER):  # a content line always starts with a blank, a sign or a backslash
            header = line
        if header:
            parts.setdefault(header, []).append(f"{line}\n")
        elif line:
            raise GitReadError(f"the diff starts with an unknown line: {line[:80]!r}")
    return {name: "".join(lines) for name, lines in parts.items()}


def _counts(part: str) -> tuple[int, int]:
    added = removed = 0
    in_hunk = False
    for line in part.split("\n"):
        if line.startswith("@@ "):
            in_hunk = True
        elif line.startswith(HEADER):
            in_hunk = False
        elif in_hunk:
            added, removed = added + line.startswith("+"), removed + line.startswith("-")
    return added, removed


def _raw_entries(repo: Neutral, base: str, head: str) -> list[tuple[list[str], str]]:
    raw = repo.git(*DIFF_CONFIG, "diff", "--raw", "-z", "--no-abbrev", base, head).decode("utf-8", "surrogateescape")
    fields = raw.split("\0")[:-1]
    if len(fields) % 2:
        raise GitReadError("git diff --raw gave an odd number of fields")
    return [(fields[at].lstrip(":").split(" "), fields[at + 1]) for at in range(0, len(fields), 2)]


def _patch_id(repo: Neutral, diff: bytes) -> str:
    said = repo.git("patch-id", "--stable", stdin=diff).decode("ascii", "replace").split()
    if not said or len(said[0]) != 40:
        raise GitReadError("git patch-id names no patch for this diff (nothing but modes or empty files changed)")
    return said[0]


def pinned_diff(repo: Neutral, base: str, head: str) -> PinnedDiff:
    """The diff between two full commit ids; an empty one raises, since there is nothing to review."""
    raw = repo.git(*DIFF_CONFIG, "diff", *DIFF_FLAGS, base, head)
    text = raw.decode("utf-8", "backslashreplace")
    entries, parts = _raw_entries(repo, base, head), list(_parts(text[:-1] if text.endswith("\n") else text).values())
    if not entries:
        raise GitReadError(f"nothing changed between {base[:12]} and {head[:12]}")
    if len(parts) != len(entries):
        raise GitReadError(f"the diff has {len(parts)} files and git names {len(entries)}")
    changes = []
    for (facts, path), part in zip(entries, parts):  # noqa: B905 -- Python 3.8, and the lengths are compared above
        old_mode, new_mode, old_blob, new_blob, status = facts
        shown = path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
        changes.append(Change(shown, status[:1], old_mode, new_mode, old_blob, new_blob, part, *_counts(part)))
    return PinnedDiff(base, head, _patch_id(repo, raw), tuple(changes))


def blob(repo: Neutral, commit: str, path: str) -> bytes | None:
    """The content of *path* at *commit*, None when it is not there; a symbolic link gives its target's name."""
    said = repo.git("cat-file", "--batch-check", stdin=f"{commit}:{path}\n".encode("utf-8", "surrogateescape"))
    fields = said.decode("utf-8", "replace").split()
    if len(fields) != 3 or fields[1] != "blob" or not fields[2].isdecimal():  # git repeats an absent path, blanks too
        return None
    return repo.git("cat-file", "blob", fields[0])


def _batch(repo: Neutral, blobs: list[str]) -> Iterator[bytes]:
    """The contents of *blobs*, in order."""
    answer, at = repo.git("cat-file", "--batch", stdin="".join(f"{name}\n" for name in blobs).encode()), 0
    for name in blobs:
        end = answer.index(b"\n", at)
        facts = answer[at:end].split()
        if len(facts) != 3 or facts[0].decode() != name:
            raise GitReadError(f"git has no object {name}: {answer[at:end][:80]!r}")
        size = int(facts[2])
        yield answer[end + 1:end + 1 + size]
        at = end + size + 2


def _files(repo: Neutral, commit: str, left: Left) -> Iterator[tuple[str, str, int]]:
    """Path, blob and size of every file of *commit* that is no link and no submodule, in path order."""
    listed = repo.git("ls-tree", "-r", "-z", "-l", commit).decode("utf-8", "backslashreplace")
    for entry in listed.split("\0")[:-1]:
        facts, path = entry.split("\t", 1)
        mode, kind, name, size = facts.split()
        if kind == "blob" and mode != LINK:
            yield path, name, int(size)
        else:
            left.add("link", path)


def text_files(repo: Neutral, commit: str, wanted: Callable[[str], bool] = lambda path: True,
               limit: int | None = TEXT_BYTES, left: Left | None = None) -> Iterator[tuple[tuple[str, ...], bytes]]:
    """Each distinct text file of *commit* up to *limit* bytes with every wanted path that holds it, in path order.

    What is not read goes to *left*.
    """
    left = left or Left()
    paths: dict[str, list[str]] = {}
    sizes: dict[str, int] = {}
    for path, name, size in _files(repo, commit, left):
        if limit is not None and size > limit:
            left.add("large", path)
        elif wanted(path):
            paths.setdefault(name, []).append(path)
            sizes[name] = size
    group: list[str] = []
    held = 0
    for name in [*paths, ""]:
        full = len(group) >= 500 or held > 32 * TEXT_BYTES
        if group and (full or not name):
            for one, content in zip(group, _batch(repo, group)):  # noqa: B905 -- Python 3.8, one content per name
                if b"\0" in content:
                    left.add("binary", *paths[one])
                else:
                    yield tuple(paths[one]), content
            group, held = [], 0
        group.append(name)
        held += sizes.get(name, 0)


def merge_base(source: Path, main: str, head: str) -> str:
    """The commit both histories share."""
    return run_git(source, ("merge-base", main, head)).decode("ascii").strip()
