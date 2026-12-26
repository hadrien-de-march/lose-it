"""The test files ``record_coupled_tests.py`` runs one by one after the guards: the change's own, then its code's.

THE CHANGE'S OWN: every test file it adds or edits, smallest first.

ITS CODE'S, with ``--source-tests SECONDS``: every test file whose text names a changed file that is not a text page,
by the rule the session review asks its server run by (``session_review_reach.tests_naming``). A test that only reaches
the file through another one is not looked for. A root file that more than ``COMMON`` test files name chooses none:
its name says nothing about which of them depends on it. The files run in the order that fits the most of them in the
time: those with a known duration first, shortest first, then the others by size. One known to need more than the
time left is not started, and one with no known duration is stopped after a third of the share, so that it leaves
time for the next.

THE TIME. The code's tests get at most their own share, and that share is kept free for them while the change's own
tests run, but never more of it than their known durations need and ``SLACK_SECONDS``. The step's limit does not move.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import KnobError  # noqa: E402 — sys.path bootstrap must precede the import
from function_size_cap_git import GitError, _git, z_fields  # noqa: E402 — same bootstrap

NAME = "record_coupled_tests"
#: A file pytest collects by default, under a ``tests/`` directory.
TEST_FILE = re.compile(r"(?:.*/)?tests/(?:.*/)?(?:test_[^/]*|[^/]*_test)\.py")
#: pytest's exit code when it collected no test.
NO_TEST_COLLECTED = 5
#: A change to one of these runs no code. ``page.md.j2`` is a template, so it is not one of them.
TEXT_SUFFIXES = frozenset({".adoc", ".md", ".rst", ".txt"})
#: What one pytest process adds to the measured seconds of its tests: its start and the collection.
START_SECONDS = 2.0
#: Kept free beyond the known durations: stopping the file before them takes part of the kept time, and without this
#: the longest of them would never start.
SLACK_SECONDS = 2.0
#: The part of the share one file with no known duration may take: a slow one would hide the files after it.
UNMEASURED_PART = 1 / 3
#: Rows of one kind the report prints; it counts the rest.
MOST_ROWS = 20
#: Runs one test file for at most the seconds given; its exit code, or ``None`` when it was stopped.
Run = Callable[[str, float], "int | None"]


@dataclass(frozen=True)
class SourceTests:
    """The test files of the changed code, in the order to run them, and what the choice cannot say in that list."""

    files: tuple[str, ...] = ()
    #: Known seconds of a file, its process start included.
    seconds: Mapping[str, float] = field(default_factory=dict)
    notes: tuple[str, ...] = ()
    #: Said when ``files`` is empty.
    why_empty: str = "the change touches no code file"

    def reserve(self, share: float) -> float:
        """The part of ``share`` to keep free: all of it when a file that may start has no known duration."""
        kept = 0.0
        for name in self.files:
            if name not in self.seconds:
                return share
            if kept + self.seconds[name] <= share:
                kept += self.seconds[name]
        return min(share, kept + SLACK_SECONDS) if kept else 0.0


@dataclass(frozen=True)
class Batch:
    """Files to run one by one until ``until``. ``what`` names them in the report and ``warning`` in the annotation;
    ``bound`` names their time."""

    what: str
    warning: str
    files: tuple[str, ...]
    until: float
    bound: str
    empty: str
    limit: int | None = None
    #: The most seconds one file absent from ``seconds`` gets; ``None`` for all that are left.
    unmeasured: float | None = None
    seconds: Mapping[str, float] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


def changed_test_files(repo_root: Path, base: str, head: str, guards: Iterable[str]) -> list[str]:
    """The test files the change adds or edits, smallest first, less those selected whole as a guard. A deleted file
    and the old side of a rename are not in the head, so they are not here."""
    changed = z_fields(_git(repo_root, "diff", "-z", "--name-only", "--no-renames", "--diff-filter=d", base, head))
    whole = set(guards)
    return sorted((path for path in changed if TEST_FILE.fullmatch(path) and path not in whole),
                  key=lambda path: _by_size(repo_root, path))


def _by_size(repo_root: Path, path: str) -> tuple[int, str]:
    return (repo_root / path).lstat().st_size, path


def is_code(path: str) -> bool:
    """Whether a change to ``path`` can break a test that names it. A test file can: others import its helpers."""
    return PurePosixPath(path).suffix not in TEXT_SUFFIXES


def known_seconds(table: Path | None) -> dict[str, float]:
    """Each file's measured seconds in the duration table of the suite shards, the largest over its lanes; none when
    there is no such table. A table of another shape is refused: it would read as "nothing measured"."""
    if table is None or not table.is_file():
        return {}
    seconds: dict[str, float] = {}
    try:
        for lane in json.loads(table.read_text(encoding="utf-8"))["lanes"].values():
            for path, (total, _heaviest) in lane["files"].items():
                seconds[path] = max(seconds.get(path, 0.0), float(total))
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise KnobError(f"{table} is not a duration table of the suite shards: {type(error).__name__}: {error}"
                        ) from error
    return seconds


def source_tests(repo_root: Path, base: str, head: str, running: Collection[str], table: Path | None) -> SourceTests:
    """The test files that name the code the change touches, less those ``running`` already."""
    # Imported here: a repository that does not ask for these tests needs no session review module.
    from session_review_git import GitReadError, neutral_repo
    from session_review_reach import COMMON, tests_naming

    changed = z_fields(_git(repo_root, "diff", "-z", "--name-only", "--no-renames", base, head))
    code = [path for path in changed if is_code(path)]
    if not code:
        return SourceTests()
    try:
        with neutral_repo(repo_root) as repo:
            named, common = tests_naming(repo, _git(repo_root, "rev-parse", f"{head}^{{commit}}").strip(), code)
    except GitReadError as error:
        raise GitError(f"the tests of the changed code cannot be chosen: {error}") from error
    vague = [path for path in code if "/" not in path and path in common]
    unnamed = [path for path in code
               if not named[path] and not TEST_FILE.fullmatch(path) and os.path.lexists(repo_root / path)]
    chosen = set().union(*(named[path] for path in code if path not in vague)) - set(running)
    measured = known_seconds(table)
    seconds = {name: measured[name] + START_SECONDS for name in chosen if name in measured}
    order = sorted(chosen, key=lambda name: (name not in seconds, seconds.get(name, 0.0), _by_size(repo_root, name)))
    notes = [f"no test names {_some(unnamed)}"] if unnamed else []
    notes += [f"over {COMMON} test files name {path}: none was chosen for it" for path in vague]
    notes += [f"no duration table at {table}: the files run by size"] if table and not table.is_file() else []
    return SourceTests(tuple(order), seconds, tuple(notes), "no further test names the code files it changes")


def _some(names: list[str]) -> str:
    more = f" and {len(names) - MOST_ROWS} more" if len(names) > MOST_ROWS else ""
    return f"{', '.join(names[:MOST_ROWS])}{more}"


def run_batch(batch: Batch, run: Run) -> int:
    """Run the files of ``batch`` one by one until its time ends; report each, 1 when one failed."""
    ran: list[str] = []
    limit = len(batch.files) if batch.limit is None else batch.limit
    left = [f"{name}: over the limit of {limit} files" for name in batch.files[limit:]]
    failed = False
    for name in batch.files[:limit]:
        started = time.monotonic()
        rest, needs = batch.until - started, batch.seconds.get(name, 0.0)
        if rest <= 0:
            left.append(f"{name}: not started, {batch.bound} were spent")
            continue
        if needs > rest:
            left.append(f"{name}: not started, it is known to need {needs:.0f} s and {rest:.0f} s of {batch.bound} "
                        "were left")
            continue
        capped = batch.unmeasured is not None and name not in batch.seconds and batch.unmeasured < rest
        code = run(name, batch.unmeasured if capped and batch.unmeasured is not None else rest)
        took = f"{time.monotonic() - started:.1f} s"
        if code is None:
            why = "the most a file with no known duration gets" if capped else f"{batch.bound} were spent"
            left.append(f"{name}: stopped unfinished after {took}, {why}")
        elif code == NO_TEST_COLLECTED:
            left.append(f"{name}: pytest collected no test to run here")
        else:
            failed = failed or code != 0
            ran.append(f"{name}: {'passed' if code == 0 else f'FAILED (pytest exit {code})'} in {took}")
    _report(batch, ran, left)
    return 1 if failed else 0


def _report(batch: Batch, ran: list[str], left: list[str]) -> None:
    """Say what ran and what did not, in the log and, on GitHub, in the job summary and as a warning."""
    title = f"{batch.what}: " + (f"{len(ran)} ran, {len(left)} not run" if ran or left
                                 else f"none ran, {batch.empty}")
    hidden = [f"{len(left) - MOST_ROWS} more NOT RUN"] if len(left) > MOST_ROWS else []
    rows = [*(f"ran {row}" for row in ran), *(f"NOT RUN {row}" for row in left[:MOST_ROWS]), *hidden, *batch.notes]
    print("\n".join(f"{NAME}: {row}" for row in (title, *rows)), file=sys.stderr, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as out:
            out.write("\n".join([f"### {title}", "", *(f"- {row}" for row in rows), "", ""]))
        if left:
            print(f"::warning title={batch.warning} not run::{'; '.join([*left[:MOST_ROWS], *hidden])}",
                  flush=True)
