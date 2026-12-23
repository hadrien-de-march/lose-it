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
guard), whose input matches no tracked file (a stale entry), or whose record lacks a declared key. Also refused: a
selection over ``MAX_GUARD_FILES`` test files, which the base's and the head's lists can reach together.

Usage
=====
    python3 scripts/record_coupled_tests.py --merge-commit HEAD           # CI: the PR merge commit
    python3 scripts/record_coupled_tests.py --base origin/main --list     # print the selection, run nothing

Exit codes: 0 nothing selected, or every selected guard passed; 1 a guard failed or ran out of time; 2 usage, git,
configuration or interpreter error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import replace
from functools import cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import CONFIG_PATH, KnobError  # noqa: E402 — sys.path bootstrap must precede the import
from function_size_cap_git import (  # noqa: E402 — same bootstrap
    GitError,
    _git,
    paths_in_revision,
    read_revision,
    z_fields,
)
from record_coupled_config import (  # noqa: E402 — same bootstrap
    KEY,
    MAX_GUARD_FILES,
    Coupling,
    RecordCoupledPolicy,
    policy_from_config_text,
)

NAME = "record_coupled_tests"
#: Seconds the selected guards may take together. ``quality`` is graded on its wall time; a guard needing more
#: belongs in a pytest lane.
TIMEOUT_SECONDS = 120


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
    """Refuse a coupling that guards nothing: an absent test file or record, or an input no tracked file matches."""
    problems: list[str] = []
    for coupling in couplings:
        guarded = coupling.record or ", ".join(coupling.inputs)
        problems += [f"{guarded}: its guard test {name} is not a tracked file"
                     for name in coupling.test_files if name not in tracked]
        if coupling.record and coupling.record not in tracked:
            problems.append(f"{coupling.record}: the record of {', '.join(coupling.tests)} is not a tracked file")
        problems += [f"{entry}: an input of {', '.join(coupling.tests)} matches no tracked file"
                     for entry in coupling.inputs if not any(_pattern(entry).fullmatch(path) for path in tracked)]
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


def run_tests(repo_root: Path, policy: RecordCoupledPolicy, tests: list[str], timeout: int) -> int:
    """Run ``tests`` in one pytest process from the policy's ``workdir``; 0 only when every one passed."""
    workdir = repo_root / policy.workdir
    python = workdir / policy.python
    if not python.is_file():
        raise KnobError(f"{KEY}.python is {policy.python!r}, but {python} does not exist, so the selected guard tests "
                        "cannot run; build that environment before this step or correct the knob")
    prefix = "" if policy.workdir == "." else f"{policy.workdir}/"
    argv = [str(python), "-m", "pytest", "-q", "--maxfail=0", "-p", "no:cacheprovider", *policy.pytest_args,
            *(test.removeprefix(prefix) for test in tests)]
    # An inherited PYTEST_ADDOPTS (`-k`, `--deselect`) could narrow a guard to nothing and still exit 0.
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    started = time.monotonic()
    try:
        code = subprocess.run(argv, cwd=workdir, env=env, check=False, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        print(f"{NAME}: the selected guards took over {timeout} s and were stopped", file=sys.stderr)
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
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS, help="seconds for all guards together")
    parser.add_argument("--list", action="store_true", help="print the selected tests and run nothing")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    base, head = (f"{args.merge_commit}^1", args.merge_commit) if args.merge_commit else (args.base, args.head)
    repo_root = args.repo_root.resolve()
    try:
        policy, selected = select(repo_root, base, head)
        for test, hits in selected.items():
            more = f" and {len(hits) - 5} more" if len(hits) > 5 else ""
            print(f"{NAME}: {test} selected by {', '.join(hits[:5])}{more}", file=sys.stderr, flush=True)
        if args.list:
            print("\n".join(selected))
            return 0
        if not selected:
            print(f"{NAME}: the change touches no record-coupled file; nothing to run", file=sys.stderr)
            return 0
        return run_tests(repo_root, policy, list(selected), args.timeout)
    except (GitError, KnobError) as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
