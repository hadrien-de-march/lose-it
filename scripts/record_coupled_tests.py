#!/usr/bin/env python3
"""Run the guard tests coupled to the record files a pull request changes, inside the ``quality`` job.

WHY: under the base ``fast_platform`` rule no pytest lane runs on a pull request. A PR that changes a template, a
rendered JSON or a list file without following its guard test merges green, and ``main`` goes red in the next full
run. This runs those few guards, and only those, before the merge. Port of lose-it's
``scripts/record_coupled_tests.py``; what QTP keeps as tables in its script is ``quality.record_coupled_tests`` in
``.hstack.yaml`` here (``scripts/record_coupled_config.py`` documents the block).

SELECTION. The change is ``base..head``, both sides of a rename and deletions included. A coupling is selected by a
changed file that is one of its test files, its ``record``, a match of its ``inputs`` (less ``exclude``), or a path
its record names under ``record_keys``. A coupling the change itself adds or edits is selected too, so a new entry
proves its tests run. Nothing selected means no test process at all.

THE BASE STILL COUNTS. The list is the head's plus every base coupling the head no longer declares, so a PR cannot
drop a coupling and break its record in one go. The base's copy only loses the tests the PR deletes or renames. Once
the base declares a coupling, ``pytest_args`` are the base's too, so a PR cannot deselect the guards it owes. When a
selected guard is one the base declares, ``python`` and ``workdir`` are the base's as well: a PR cannot point an owed
guard at a program that runs no test. A PR that moves the environment therefore lands apart from a record change.

REFUSED, exit 2, whatever the change touches: a head coupling whose test file is not tracked (a record with no
guard), whose input matches no tracked file its ``exclude`` leaves (a stale entry), or whose record lacks a declared
key. Also refused: a selection over ``MAX_GUARD_FILES`` test files, which the base's and the head's lists can reach
together.

THE CHANGE'S OWN TESTS, with ``--changed-tests``. After the guards, the test files the change adds or edits run too,
each in its own pytest process, smallest file first, so a slow file cannot keep the others from running. They share
the guards' ``TIMEOUT_SECONDS`` and take at most ``MAX_CHANGED_FILES`` files. A failed one fails the step, and stops
at its first failed test: a slow test after it could otherwise spend the time and hide the failure. One that
did not run (over the file limit, out of time, no test collected) does not: it is named with its reason in the log
and in the job summary.

THE TESTS OF THE CHANGED CODE, with ``--source-tests SECONDS`` beside it. Last, the test files that name a changed
code file run in the same way for at most SECONDS, inside the same ``TIMEOUT_SECONDS``; ``record_coupled_files.py``
has the choice, the order and the time. The choice starts when the guards have run; one that takes over SECONDS is
given up and said.
``--durations`` names the duration table of the suite shards, when there is one.
``--optional-until EPOCH`` ends both optional parts at that time when it comes before the step's: a job on a slow box
has then spent its time on its other steps. The guards keep all of ``TIMEOUT_SECONDS``.

Usage
=====
    python3 scripts/record_coupled_tests.py --merge-commit HEAD           # CI: the PR merge commit
    python3 scripts/record_coupled_tests.py --base origin/main --list     # print the selection, run nothing

Exit codes: 0 no selected guard, no changed test file and no test of the changed code failed; 1 one failed, or the
selection or a guard ran out of time; 2 usage, git, configuration or interpreter error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from functools import cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import CONFIG_PATH, KnobError
from function_size_cap_git import (
    GitError,
    _git,
    paths_in_revision,
    read_revision,
    z_fields,
)
from record_coupled_config import (
    KEY,
    MAX_GUARD_FILES,
    Coupling,
    RecordCoupledPolicy,
    policy_from_config_text,
)
from record_coupled_files import (
    NAME,
    UNMEASURED_PART,
    Batch,
    SourceTests,
    changed_test_files,
    run_batch,
    source_tests,
)

#: Seconds the selection, the selected guards and the change's own test files may take together. ``quality`` is graded
#: on its wall time; a guard needing more belongs in a pytest lane.
TIMEOUT_SECONDS = 120
#: Test files of the change ``--changed-tests`` runs at most: the guards' own limit.
MAX_CHANGED_FILES = MAX_GUARD_FILES


@cache
def _pattern(entry: str) -> re.Pattern[str]:
    """``entry`` (exact path, ``dir/``, ``*`` within a segment, ``**/`` across directories) as a full-match regex."""
    out = ""
    for token in re.split(r"(\*\*/|\*+)", entry):
        if token == "**/":
            out += r"(?:[^/]+/)*"
        elif token.startswith("*"):
            out += r"[^/]*" if token == "*" else r".*"
        else:
            out += re.escape(token)
    return re.compile(out + (".+" if entry.endswith("/") else ""), re.DOTALL)


def matches(path: str, entries: Iterable[str]) -> bool:
    return any(_pattern(entry).fullmatch(path) for entry in entries)


def record_paths(coupling: Coupling, text: str) -> set[str]:
    """The repo-relative paths the coupling's record names under its ``record_keys``."""
    if not coupling.record_keys:
        return set()
    try:
        record = json.loads(text)
    except json.JSONDecodeError as error:
        raise KnobError(f"{coupling.record} is not JSON, so its {KEY} record_keys cannot be read: {error}") from error
    paths: set[str] = set()
    for key, prefix in coupling.record_keys:
        value = record.get(key) if isinstance(record, dict) else None
        if not isinstance(value, (dict, list)) or not value or not all(isinstance(name, str) for name in value):
            raise KnobError(f"{coupling.record} has no non-empty list or mapping of paths under {key!r}, so the inputs "
                            f"of {', '.join(coupling.tests)} would silently shrink")
        paths.update(f"{prefix}{name}" for name in value)
    return paths


def selecting_files(coupling: Coupling, named: set[str], changed: list[str]) -> list[str]:
    """The changed files that select ``coupling``; ``named`` holds the paths its record names."""
    own = {*coupling.test_files, *named, *([coupling.record] if coupling.record else [])}
    return [path for path in changed
            if path in own or (matches(path, coupling.inputs) and not matches(path, coupling.exclude))]


def check_declared(couplings: Iterable[Coupling], tracked: frozenset[str]) -> None:
    """Refuse a coupling that guards nothing: an absent test file or record, or an input that no tracked file
    can select it by (no match, or every match excluded)."""
    problems: list[str] = []
    for coupling in couplings:
        guarded = coupling.record or ", ".join(coupling.inputs)
        problems += [f"{guarded}: its guard test {name} is not a tracked file"
                     for name in coupling.test_files if name not in tracked]
        if coupling.record and coupling.record not in tracked:
            problems.append(f"{coupling.record}: the record of {', '.join(coupling.tests)} is not a tracked file")
        problems += [f"{entry}: an input of {', '.join(coupling.tests)} matches no tracked file"
                     f"{f' that `exclude` {list(coupling.exclude)} leaves' if coupling.exclude else ''}"
                     for entry in coupling.inputs
                     if not any(matches(path, [entry]) and not matches(path, coupling.exclude) for path in tracked)]
    if problems:
        raise KnobError(f"{CONFIG_PATH} {KEY} is out of date:\n  " + "\n  ".join(problems))


def _exists(repo_root: Path, revision: str, test: str) -> bool:
    """Whether ``file.py::Class::test_name`` is still defined at ``revision``."""
    name, *parts = test.split("::")
    text = _text(repo_root, revision, name)
    return all(
        re.search(rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(part)}\b", text, re.MULTILINE) for part in parts)


def _dropped(repo_root: Path, base: RecordCoupledPolicy, head: RecordCoupledPolicy, revision: str,
             tracked: frozenset[str]) -> list[Coupling]:
    """The base couplings the head no longer declares, less the tests the change deletes or renames."""
    kept: list[Coupling] = []
    for coupling in base.couplings:
        if coupling in head.couplings:
            continue
        tests = tuple(test for test in coupling.tests
                      if test.partition("::")[0] in tracked and _exists(repo_root, revision, test))
        if tests:
            kept.append(replace(coupling, tests=tests))
    return kept


def _run_policy(base: RecordCoupledPolicy, head: RecordCoupledPolicy, selected: Iterable[str]) -> RecordCoupledPolicy:
    """How to run ``selected``: the base decides for a guard it declares, so a PR cannot neuter one it owes."""
    files = sorted({test.partition("::")[0] for test in selected})
    if len(files) > MAX_GUARD_FILES:
        raise KnobError(f"{CONFIG_PATH} {KEY}: the base's and the head's couplings select {len(files)} guard test "
                        f"files together, over the {MAX_GUARD_FILES} the quality job may run: {', '.join(files)}")
    owed = {test for coupling in base.couplings for test in coupling.tests}
    environment = base if owed.intersection(selected) else head
    return replace(head, python=environment.python, workdir=environment.workdir,
                   pytest_args=(base if base.couplings else head).pytest_args)


def select(repo_root: Path, base: str, head: str) -> tuple[RecordCoupledPolicy, dict[str, list[str]]]:
    """The policy to run with, and each selected test with the changed files that select it."""
    policies = {rev: policy_from_config_text(_text(repo_root, rev, CONFIG_PATH), f"{CONFIG_PATH} at {rev}")
                for rev in (base, head)}
    tracked = paths_in_revision(repo_root, head)
    check_declared(policies[head].couplings, tracked)
    changed = z_fields(_git(repo_root, "diff", "-z", "--name-only", "--no-renames", base, head))
    pairs = [(head, coupling) for coupling in policies[head].couplings]
    pairs += [(base, coupling) for coupling in _dropped(repo_root, policies[base], policies[head], head, tracked)]
    selected: dict[str, list[str]] = {}
    for revision, coupling in pairs:
        text = _text(repo_root, revision, coupling.record) if coupling.record and coupling.record_keys else ""
        hits = selecting_files(coupling, record_paths(coupling, text), changed)
        if revision == head and coupling not in policies[base].couplings:
            hits.append(f"{CONFIG_PATH} (this change declares the coupling)")
        for test in coupling.tests if hits else ():
            selected[test] = sorted({*selected.get(test, []), *hits})
    return _run_policy(policies[base], policies[head], selected), selected


def _text(repo_root: Path, revision: str, path: str) -> str:
    """``path`` at ``revision``; empty when that revision has no such file."""
    return read_revision(repo_root, revision, path) if path in paths_in_revision(repo_root, revision) else ""


def _node(repo_root: Path, workdir: Path, test: str) -> str:
    """``test`` as pytest reads it from ``workdir``. The base's ``workdir`` may run a test the head declares under
    another one, so the path is computed (``../tests/test_a.py``), never a prefix cut off. A name that starts with
    ``-`` or ``@`` there would be an option or a file of arguments to pytest, so it gets a leading ``./``.
    Refused: a name that is not one file, such as a tracked link to a directory, which pytest would collect whole."""
    name, separator, parts = test.partition("::")
    if not (repo_root / name).is_file():
        raise KnobError(f"{KEY}: the guard test {name} is not a regular file in the checkout, so it cannot run alone")
    path = os.path.relpath(repo_root / name, workdir)
    return f"{'./' if path.startswith(('-', '@')) else ''}{path}{separator}{parts}"


def _pytest(repo_root: Path, policy: RecordCoupledPolicy, tests: list[str], args: argparse.Namespace,
            seconds: float, *, maxfail: int = 0) -> int | None:
    """The exit code of one pytest process over ``tests``, from the policy's ``workdir``; ``None`` when it was stopped
    after ``seconds``, with every process it started. It ends at failure ``maxfail`` (0: never). The caller's
    ``--python`` replaces the policy's, and ``--basetemp`` keeps two runs on one host apart."""
    workdir = repo_root / policy.workdir
    python = args.python.absolute() if args.python else workdir / policy.python
    if not python.is_file():
        named = "--python" if args.python else f"{KEY}.python is {policy.python!r}, but"
        raise KnobError(f"{named} {python} does not exist, so the selected tests "
                        "cannot run; build that environment before this step or correct the path")
    argv = [str(python), "-m", "pytest", "-q", f"--maxfail={maxfail}", "-p", "no:cacheprovider", *policy.pytest_args,
            *([f"--basetemp={args.basetemp.absolute()}"] if args.basetemp else []),
            *(_node(repo_root, workdir, test) for test in tests)]
    # An inherited PYTEST_ADDOPTS (`-k`, `--deselect`) could narrow a guard to nothing and still exit 0.
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    process = subprocess.Popen(argv, cwd=workdir, env=env, start_new_session=True)
    try:
        return process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return None
    finally:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def run_tests(repo_root: Path, policy: RecordCoupledPolicy, tests: list[str], args: argparse.Namespace,
              deadline: float) -> int:
    """Run the guards ``tests`` in one pytest process until ``deadline``; 0 only when every one passed."""
    started = time.monotonic()
    code = _pytest(repo_root, policy, tests, args, deadline - started)
    if code is None:
        print(f"{NAME}: selecting and running the guards took over {args.timeout} s: they were stopped",
              file=sys.stderr)
        return 1
    print(f"{NAME}: pytest exit {code} in {time.monotonic() - started:.1f} s", file=sys.stderr)
    return 0 if code == 0 else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the guard tests coupled to the record files a change touches.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="compare --head (default HEAD) against this revision")
    where.add_argument("--merge-commit", help="compare this merge commit with its first parent (CI)")
    parser.add_argument("--head", default="HEAD", help="the revision judged with --base; it must be checked out to run")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS,
                        help="seconds for the selection and all the tests together")
    parser.add_argument("--python", type=Path, help=f"interpreter with pytest, in place of {KEY}.python")
    parser.add_argument("--basetemp", type=Path, help="pytest --basetemp: a folder of this run, which pytest empties")
    parser.add_argument("--changed-tests", action="store_true",
                        help="also run the test files the change adds or edits")
    parser.add_argument("--source-tests", type=int, default=0, metavar="SECONDS",
                        help="with --changed-tests: then run the tests that name the changed code, for at most SECONDS")
    parser.add_argument("--optional-until", type=float, default=float("inf"), metavar="EPOCH",
                        help="no optional test (--changed-tests, --source-tests) runs after this epoch time")
    parser.add_argument("--durations", type=Path, help="the duration table of the suite shards, to order those tests")
    parser.add_argument("--list", action="store_true", help="print the selected tests and run nothing")
    return parser


class SelectionTimeout(Exception):
    """The selection spent the step's whole time. Not a ``TimeoutError``, which an ``except OSError`` would take."""


@contextmanager
def _selection_limit(seconds: float) -> Iterator[None]:
    """Raise :class:`SelectionTimeout` in the block after ``seconds``, also inside a git call, which is then killed."""
    def expired(_signum: int, _frame: object) -> None:
        raise SelectionTimeout

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, max(seconds, 1e-6))  # 0 would mean no limit
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _batches(own: list[str], code_tests: SourceTests, args: argparse.Namespace, deadline: float,
             bound: str) -> Iterator[Batch]:
    """The change's own files until the time kept for the tests of its code, then those tests for their share.
    The second share starts when it is asked for, after the first batch has run."""
    kept = code_tests.reserve(args.source_tests)
    less = f" less the {kept:.0f} s kept for the tests of the changed code" if kept else ""
    yield Batch("changed test files", "Changed tests", tuple(own), deadline - kept,
                f"{bound}{less}", "the change adds or edits no test file outside its guards",
                limit=MAX_CHANGED_FILES)
    if args.source_tests:
        now = time.monotonic()
        share = max(0.0, min(deadline - now, args.source_tests))
        yield Batch("tests of the changed code", "Tests of the changed code", code_tests.files, now + share,
                    f"the {share:.0f} s for the tests of the changed code", code_tests.why_empty,
                    unmeasured=args.source_tests * UNMEASURED_PART, seconds=code_tests.seconds,
                    notes=code_tests.notes)


def _code_tests(repo_root: Path, base: str, head: str, running: list[str], args: argparse.Namespace,
                deadline: float, bound: str) -> SourceTests:
    """The tests of the changed code; none when no time is left to choose them, or choosing takes over their share."""
    if not args.source_tests:
        return SourceTests()
    limit = min(deadline - time.monotonic(), args.source_tests)
    if limit <= 0:
        return SourceTests(why_empty=f"{bound} were spent before they could be chosen")
    try:
        with _selection_limit(limit):
            return source_tests(repo_root, base, head, running, args.durations)
    except SelectionTimeout:
        return SourceTests(why_empty=f"choosing them took over {limit:.0f} s")


def _run_guards(repo_root: Path, policy: RecordCoupledPolicy, guards: list[str], args: argparse.Namespace,
                deadline: float) -> int:
    if guards:
        return run_tests(repo_root, policy, guards, args, deadline)
    print(f"{NAME}: the change touches no record-coupled file; nothing to run as a guard", file=sys.stderr)
    return 0


def _run_all(repo_root: Path, base: str, head: str, args: argparse.Namespace) -> int:
    """Select, then list or run: the guards, the change's own test files, then the tests of its code."""
    deadline, left = time.monotonic() + args.timeout, args.optional_until - time.time()
    optional, bound = min((deadline, f"the step's {args.timeout} s"),
                          (time.monotonic() + left, f"the {max(0.0, left):.0f} s the job had left"))
    try:
        with _selection_limit(args.timeout):
            policy, selected = select(repo_root, base, head)
            own = changed_test_files(repo_root, base, head, selected) if args.changed_tests else []
    except SelectionTimeout:
        print(f"{NAME}: selecting the tests took over {args.timeout} s: none was started", file=sys.stderr)
        return 1
    for test, hits in selected.items():
        more = f" and {len(hits) - 5} more" if len(hits) > 5 else ""
        print(f"{NAME}: {test} selected by {', '.join(hits[:5])}{more}", file=sys.stderr, flush=True)
    code = 0 if args.list else _run_guards(repo_root, policy, list(selected), args, deadline)
    # Chosen after the guards ran: the choice may take its whole share, and that time is not the guards'.
    code_tests = _code_tests(repo_root, base, head, [*selected, *own], args, optional, bound)
    if args.list:
        print("\n".join([*selected, *own[:MAX_CHANGED_FILES], *code_tests.files]))
        return 0
    for batch in _batches(own, code_tests, args, optional, bound) if args.changed_tests else ():
        code = max(code, run_batch(
            batch, lambda name, seconds: _pytest(repo_root, policy, [name], args, seconds, maxfail=1)))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.source_tests and not (args.changed_tests and 0 < args.source_tests < args.timeout):
        parser.error(f"--source-tests {args.source_tests} needs --changed-tests, and must be over 0 and under the "
                     f"{args.timeout} s of --timeout")
    base, head = (f"{args.merge_commit}^1", args.merge_commit) if args.merge_commit else (args.base, args.head)
    try:
        return _run_all(args.repo_root.resolve(), base, head, args)
    except (GitError, KnobError) as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
