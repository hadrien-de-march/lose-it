#!/usr/bin/env python3
"""Name the module-level names a change leaves unused: one it adds that nothing reads, one whose last reader it removes.

    python3 scripts/unused_names.py --base origin/main

``scripts/pr_push_static_preflight.py`` runs it before a push. It judges the functions, classes and constants at the
top level of the Python files written in this repository, tests and migrations aside. A name counts as used when
another place reads it, imports it or holds it as a word: in a string, an export list, a workflow, a shell script, a
file of another language. Its own comments and docstrings are no use, and neither is a file that only defines the same
name, such as a copy. Of the documents (``.md``, ``.rst``, ``.txt``) only runbooks, commands and skills count: people
run what stands there. A name under a decorator that may register it is not judged (``REGISTERS_NOTHING`` lists the
decorators that do not), and neither is a ``pytest_*`` function: pytest looks its hooks up by name.

A name kept on purpose says who reads it on its own line: ``# used by: <who>``.

``quality.unused_names`` (``unused_names_config.py``), read from the BASE revision, decides what a finding does:
``warn`` (the default) prints it and passes, ``fail`` refuses. In ``warn`` a check that cannot answer (a git error,
``--seconds`` of processor time used up) passes with a warning; in ``fail`` it refuses, naming the cause.

Exit 0 pass, 1 refused, 2 no answer or an unreadable setting.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path
from function_size_cap_config import CONFIG_PATH, KnobError
from function_size_cap_git import GitError, _git, read_batch, read_revision_if_present, z_fields
from prose_ratchet import docstring
from regrowth_changes import NO_TEXT, written_here
from unused_names_config import FAIL, OFF, UnusedNamesPolicy, policy_from_config_text

NAME = "unused_names"
#: The most processor time the check may use, git's included: a busy host makes it wait, not give up.
SECONDS = 120.0
#: The longest a push waits for it on the clock. ``pr_push_static_preflight.py`` stops a check after 600 s.
CLOCK_SECONDS = 540.0
#: A whole word, as ``git grep -w`` cuts them: ``20bps`` is no use of ``bps``.
WORD = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*")
KEPT = re.compile(r"#.*\bused by: \S")
#: The start of a line that may define a module-level name, for ``git grep``: the first of several lines (one that ends
#: in a backslash, starts with a bracket or leaves one open), all that stands before the last ``=``, whatever the
#: targets look like, a function or a class, or a name with its type. The parser decides which it defines. The longest
#: form stands first: ``-E`` takes the longest match, ``-P`` the first one.
DEFINED = (r"^([^[:space:]#].*\\$|[[(].*|[A-Za-z_][A-Za-z0-9_.]*[[(][^])=]*$|[^[:space:]#].*=|"
           "(async +def|def|class) +[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]* *:)")
DOCUMENTS = (".md", ".rst", ".txt")
#: Files in which a line that starts with ``#`` is a comment; a template of one ends in a further suffix.
HASH_COMMENTS = frozenset({".sh", ".toml", ".yaml", ".yml"})
COMMENT_LINE = re.compile(r"^[ \t]*#.*$", re.MULTILINE)
#: A document whose path holds one of these is followed by hand or by an assistant, so a name in it has a reader.
FOLLOWED = re.compile(r"runbook|(?:^|/)(?:commands|skills)/", re.IGNORECASE)
RECORDS = ("changelog.d/",)
#: Folders whose files a migration tool loads and reads by fixed names (``revision``, ``upgrade``).
MIGRATIONS = frozenset({"migrations", "alembic"})
#: What a git built without Perl expressions says of ``-P``.
NO_PERL = "USE_LIBPCRE"
#: Folders in which :meth:`Repo.judged` judges nothing: the search for a lost name leaves them out.
NEVER_JUDGED = ("tests", *sorted(MIGRATIONS))
PYTEST_HOOK = "pytest_"
#: Decorators that change what they decorate and tell nobody about it.
REGISTERS_NOTHING = frozenset({"asynccontextmanager", "cache", "contextmanager", "dataclass", "final", "lru_cache",
                               "runtime_checkable", "total_ordering", "unique"})
#: Where a reader is looked for, one search after the other; :func:`is_reader` has the last word on each file.
SEARCHES = (("*.py",), (".", *(f":(exclude)*{suffix}" for suffix in (".py", *DOCUMENTS))),
            (":(icase)*runbook*", ":(icase)*commands/*", ":(icase)*skills/*", ":(exclude)*.py"))
#: Python files parsed before looking again at what is still open.
AT_ONCE = 20
ADDED, DROPPED = "nothing uses it", "its last use is gone"


class NoAnswer(Exception):
    """The time is used up."""


class Unused(NamedTuple):
    path: str
    line: int
    name: str
    why: str


class Source(NamedTuple):
    """One file: the names it defines at module level with their lines, and how often it reads each word."""

    defines: dict[str, int]
    reads: Counter[str]
    unparsed: str | None = None


def _may_register(decorator: ast.expr) -> bool:
    called = decorator.func if isinstance(decorator, ast.Call) else decorator
    return ast.unparse(called).rpartition(".")[2] not in REGISTERS_NOTHING


def _defined(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        hook = not isinstance(node, ast.ClassDef) and node.name.startswith(PYTEST_HOOK)
        return [] if hook or any(map(_may_register, node.decorator_list)) else [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [name for target in targets for name in _bound(target)]


def _bound(target: ast.expr) -> list[str]:
    """The names one target binds; what computes an attribute or a subscript binds none in the module."""
    if isinstance(target, ast.Tuple | ast.List):
        return [name for part in target.elts for name in _bound(part)]
    if isinstance(target, ast.Starred):
        return _bound(target.value)
    return [target.id] if isinstance(target, ast.Name) else []


def definitions(text: str, tree: ast.Module) -> dict[str, int]:
    """Module-level names and their lines, without those that may be registered, pytest hooks and those a ``used by``
    note keeps."""
    lines, found = text.split("\n"), {}
    for node in tree.body:
        names = _defined(node)
        if names and not KEPT.search(lines[node.lineno - 1]):
            found.update({name: node.lineno for name in names if not name.startswith("__") and name.strip("_")})
    return found


def _words(node: ast.AST) -> Iterable[str]:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        return (node.attr,)
    if isinstance(node, ast.alias):
        return (node.name.rpartition(".")[2],)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return WORD.findall(node.value)
    return ()


def source(text: str) -> Source:
    """What a Python file defines and reads; where it does not parse, it defines nothing and each word is a read."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as error:
        return Source({}, Counter(WORD.findall(text)), str(error))
    docs = {id(doc.value) for node in ast.walk(tree) if (doc := docstring(node)) is not None}
    return Source(definitions(text, tree),
                  Counter(word for node in ast.walk(tree) if id(node) not in docs for word in _words(node)))


def _one_of_several_lines(match: str) -> bool:
    """Whether the names of the definition behind this match of ``DEFINED`` may stand on other lines."""
    if match.startswith((")", "]", "}")) or match.endswith("\\"):
        return True
    left_open = sum(map(match.count, "([{")) > sum(map(match.count, ")]}"))
    return left_open and (match.startswith(("(", "[")) or "=" not in match)  # else the last ``=`` cut the value


def without_comment_lines(path: str, text: str) -> str:
    return text if HASH_COMMENTS.isdisjoint(PurePosixPath(path).suffixes) else COMMENT_LINE.sub("", text)


def is_reader(path: str, policy: UnusedNamesPolicy) -> bool:
    """Whether a name in this file has a reader there."""
    if path.startswith(RECORDS) or is_exempt_path(path, policy.not_readers):
        return False
    return PurePosixPath(path).suffix not in DOCUMENTS or bool(FOLLOWED.search(path))


def grep(repo: Path, head: str, *args: str) -> list[tuple[str, str]]:
    """``(path, matched text)`` of every match of ``git grep -o`` in ``head``; none is an answer, not an error."""
    done = subprocess.run(["git", "-C", str(repo), "grep", "-Ioz", *args], capture_output=True, check=False)
    if done.returncode not in (0, 1):
        raise GitError(f"`git grep` failed in {repo} (exit {done.returncode}): {done.stderr.decode(errors='replace')}")
    rows = (row.partition("\0") for row in done.stdout.decode(errors="replace").split("\n") if row)
    return [(path.removeprefix(f"{head}:"), match) for path, _nul, match in rows]


def search(repo: Path, head: str, pattern: str, where: Iterable[str], *, words: bool = False) -> list[tuple[str, str]]:
    """:func:`grep` of one pattern, of whole words with ``words``. Git's Perl expressions take a third of the processor
    time of its extended ones; a git that cannot use them is asked the slow way, and that call's error counts. Any other
    reason for the slow way is told."""
    bounded = f"(?<![A-Za-z0-9_])(?:{pattern})(?![A-Za-z0-9_])" if words else pattern
    try:
        return grep(repo, head, "-P", "-e", bounded, head, "--", *where)
    except GitError as error:
        slow = "-wE" if words else "-E"
        if NO_PERL not in str(error):
            print(f"{NAME}: {error}. Asked again with {slow}", file=sys.stderr)
        return grep(repo, head, slow, "-e", pattern, head, "--", *where)


class Repo:
    """One change of a repository, and what it needs of the files the change leaves alone."""

    def __init__(self, root: Path, base: str, head: str, policy: UnusedNamesPolicy) -> None:
        self.root, self.base, self.head, self.policy = root, base, head, policy
        self.ours = written_here(root, base, head)
        #: Each revision of a Python file that does not parse, and what the check did with it.
        self.unparsed: dict[tuple[str, str], str] = {}
        fields = z_fields(_git(root, "diff", "--raw", "--no-renames", "-z", base, head))
        # ``:<mode before> <mode after> ...``; a side that is absent, a symbolic link or a submodule has no text.
        modes = {path: meta.removeprefix(":").split(" ") for meta, path in zip(fields[::2], fields[1::2], strict=True)
                 if is_reader(path, policy) or self.judged(path)}
        # A word that stood in a comment only is no use that this change can lose.
        self.before = self.read(base, [path for path, mode in modes.items() if mode[0] not in NO_TEXT], comments=False)
        self.after = self.read(head, [path for path, mode in modes.items() if mode[1] not in NO_TEXT])

    def texts(self, ref: str, paths: list[str]) -> dict[str, str]:
        """What stands in each of these files at ``ref`` that is text."""
        names = {f"{ref}:{path}": path for path in paths}
        blobs = read_batch(self.root, list(names)) if names else {}
        return {names[name]: blob.decode(errors="replace") for name, blob in blobs.items() if b"\0" not in blob}

    def read(self, ref: str, paths: list[str], *, comments: bool = True) -> dict[str, Source]:
        """Each text file at ``ref``; one of another language defines nothing, and each of its words is a read, those of
        its comment lines only with ``comments``."""
        texts = self.texts(ref, paths)
        if not comments:
            texts = {path: without_comment_lines(path, text) for path, text in texts.items()}
        found = {path: source(text) if path.endswith(".py") else Source({}, Counter(WORD.findall(text)))
                 for path, text in texts.items()}
        self.unparsed |= {(ref, path): f"{path} does not parse, its names are not judged and each word in it counts as "
                          f"a use (at {ref[:12]}: {one.unparsed})" for path, one in found.items() if one.unparsed}
        return found

    def judged(self, path: str) -> bool:
        """A Python file written here that is no test, no migration and in no exempt folder."""
        return (path.endswith(".py") and not is_test_path(path) and MIGRATIONS.isdisjoint(PurePosixPath(path).parts)
                and not is_exempt_path(path, self.policy.exempt_paths) and self.ours(path))

    def reads(self, side: dict[str, Source]) -> set[str]:
        """Every word the readers among these files read."""
        return {word for path, one in side.items() if is_reader(path, self.policy) for word in one.reads}

    def dropped_reads(self) -> dict[str, set[str]]:
        """File -> names it may define that the changed files read before this change and no longer read."""
        lost = self.reads(self.before) - self.reads(self.after) - {"async", "def", "class"}
        dropped: dict[str, set[str]] = {}
        several: set[str] = set()
        where = ["*.py", *(f":(exclude,glob)**/{folder}/**" for folder in NEVER_JUDGED),
                 *(f":(exclude,literal){path}" for path in self.policy.exempt_paths if path.endswith("/"))]
        # One pattern for every definition: thousands of lost words in one pattern would be slow.
        for path, match in search(self.root, self.head, DEFINED, where) if lost else ():
            if _one_of_several_lines(match):
                several.add(path)
            elif (names := lost.intersection(WORD.findall(match))) and self.judged(path):
                dropped.setdefault(path, set()).update(names)
        # The names of a definition on several lines stand anywhere in its file, and most files hold none of the lost.
        for path, text in self.texts(self.head, sorted(filter(self.judged, several))).items():
            if names := lost.intersection(WORD.findall(text)):
                dropped.setdefault(path, set()).update(names)
        return dropped

    def candidates(self) -> Iterator[Unused]:
        """Names whose own file does not read them, and that this change added or stopped reading."""
        dropped = self.dropped_reads()
        others = self.read(self.head, sorted(dropped.keys() - self.after.keys()))
        known = {name for one in (*self.before.values(), *others.values()) for name in one.defines}
        for path in sorted(filter(self.judged, self.after.keys() | others.keys())):
            now = self.after.get(path) or others[path]
            was = self.before[path].reads if path in self.before else Counter()
            for name, line in now.defines.items():
                new = name not in known
                if not now.reads[name] and (new or was[name] or name in dropped.get(path, ())):
                    yield Unused(path, line, name, ADDED if new else DROPPED)

    def read_elsewhere(self, names: set[str]) -> set[str]:
        """Those of ``names`` that a file this change leaves alone reads. Python answers for nearly all of them, so
        the other files, data included, are searched only for the names it leaves open."""
        found: set[str] = set()
        apart = [f":(exclude){path}" for path in self.policy.not_readers]
        for where in SEARCHES:
            if left := names - found:
                found |= self._readers_in([*where, *apart], left)
        return found

    def _readers_in(self, where: list[str], names: set[str]) -> set[str]:
        # One pattern: git searches the whole tree again for each further ``-e``, minutes for forty common words.
        words = "|".join(sorted(names))
        holding: dict[str, set[str]] = {}
        for path, name in search(self.root, self.head, words, where, words=True):
            if path not in self.after and is_reader(path, self.policy):
                holding.setdefault(path, set()).add(name)
        found = {name for path, held in holding.items() if not path.endswith(".py") for name in held}
        python = [path for path in holding if path.endswith(".py")]
        for at in range(0, len(python), AT_ONCE):  # a common word stands in thousands
            some = self.read(self.head, [path for path in python[at:at + AT_ONCE] if holding[path] - found])
            found |= {name for path, one in some.items() for name in holding[path] if one.reads[name]}
        return found


def unused(root: Path, base: str, head: str, policy: UnusedNamesPolicy, notes: list[str]) -> list[Unused]:
    """Every name this change leaves unused, once: copies of one file share a finding, told at the shortest path.

    ``notes`` receives each file it read and Python cannot, changed or not.
    """
    repo = Repo(root, base, head, policy)
    read = repo.reads(repo.after)
    left = [item for item in repo.candidates() if item.name not in read]
    if left:
        read = repo.read_elsewhere({item.name for item in left})
    notes += repo.unparsed.values()
    told: dict[tuple[str, str], Unused] = {}
    for item in sorted(left, key=lambda item: (len(item.path), item.path)):
        if item.name not in read:
            told.setdefault((PurePosixPath(item.path).name, item.name), item)
    return sorted(told.values())


def _processor_seconds() -> float:
    """What this process used, and each command it started that has ended."""
    used = os.times()
    return used.user + used.system + used.children_user + used.children_system


@contextlib.contextmanager
def _deadline(seconds: float, clock_seconds: float) -> Iterator[None]:
    """Stops what runs inside, git included, after ``seconds`` of processor time or ``clock_seconds`` on the clock.

    It ends a wait and refuses no answer. Work that has ended keeps its result, even when its last command, whose time
    counts only once it has ended, takes the sum past ``seconds``.
    """
    started, until = _processor_seconds(), time.monotonic() + clock_seconds

    def look(_signal: int, _frame: FrameType | None) -> None:
        used, left = _processor_seconds() - started, until - time.monotonic()
        if used >= seconds:
            raise NoAnswer(f"no answer within {seconds:g} s of processor time")
        if left <= 0:
            raise NoAnswer(f"no answer within {clock_seconds:g} s on the clock ({used:.0f} s of processor time)")
        wait(seconds - used, left)

    def wait(processor: float, clock: float) -> None:
        signal.setitimer(signal.ITIMER_REAL, max(0.1, min(processor, clock)))  # 0 would switch the timer off

    before = signal.signal(signal.SIGALRM, look)
    wait(seconds, clock_seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def _report(found: list[Unused], mode: str, base: str) -> int:
    for item in found:
        print(f"{mode.upper()} {NAME} {item.path}:{item.line} {item.name}: {item.why}. Delete it, or say who reads it "
              "on its line: '# used by: <who>'")
    print(f"{NAME}: {len(found)} name(s) left unused since {base[:12]} (quality.unused_names.mode: {mode}).")
    return 1 if found and mode == FAIL else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Name the module-level names a change leaves unused.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base", required=True, help="judge what --head did since it left this revision")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--seconds", type=float, default=SECONDS, help=f"the most processor time ({SECONDS:.0f})")
    parser.add_argument("--clock-seconds", type=float, default=CLOCK_SECONDS,
                        help=f"the longest wait on the clock ({CLOCK_SECONDS:.0f})")
    args = parser.parse_args(argv)
    root, policy = args.repo_root.resolve(), UnusedNamesPolicy(mode=FAIL)  # strict until the setting is read
    notes: list[str] = []
    try:
        base = _git(root, "merge-base", args.base, args.head).strip()
        policy = policy_from_config_text(read_revision_if_present(root, base, CONFIG_PATH), f"{CONFIG_PATH} at {base}")
        if policy.mode == OFF:
            print(f"{NAME}: off (quality.unused_names.mode at {base[:12]}).")
            return 0
        with _deadline(args.seconds, args.clock_seconds):
            found = unused(root, base, args.head, policy, notes)
    except (GitError, KnobError, NoAnswer, OSError, ValueError) as error:
        if policy.mode == FAIL:
            print(f"{NAME}: {error}", file=sys.stderr)
            return 2
        print(f"WARN {NAME} not checked: {error}")
        return 0
    for note in notes:
        print(f"WARN {NAME} {note}")
    return _report(found, policy.mode, base)


if __name__ == "__main__":
    sys.exit(main())
