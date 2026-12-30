#!/usr/bin/env python3
"""Diff-scoped ratchets over the lines a change ADDS: a silent failure, a partial write, a stale snapshot or clock.

Four defects come back week after week, one site at a time. Each has a rule here, and each rule reads added
lines only: untouched code is never reported, and neither is a block that only moved.

* ``silent_failure`` (C6): a ``subprocess.run`` nobody checks, an ``except`` that tells nobody, ``|| true`` or
  ``2>/dev/null`` in a shell script. ``scripts/added_line_silent_failure.py``; excused by ``# why: <reason>``.
* ``partial_write`` (C5): a truncating write of a state, cache or spool file another process reads.
  ``scripts/added_line_partial_write.py``; excused by ``# single-writer: <reason>``. Use ``scripts/atomic_write.py``.
* ``stale_input`` (C4): a scheduler, tick or janitor that reads a JSON snapshot without checking its age.
  ``scripts/added_line_stale_input.py``; excused by ``# fresh-read: <reason>``. Use ``scripts/fresh_read.py``.
* ``load_time_clock``: a test file that reads the clock while it loads, long before its tests run.
  ``scripts/added_line_load_time_clock.py``; excused by ``# clock-at-load: <reason>``.

``quality.added_line_rules`` of ``.hstack.yaml`` sets each rule to ``fail``, ``warn`` (the default) or ``off`` and names
the files read (``scripts/added_line_config.py``). It is read from the BASE revision, so a change cannot relax its own
gate. Fixtures, symbolic links and byte-exact hstack renders are never judged; ``load_time_clock`` alone judges test
files.

Usage
    python3 scripts/check_added_lines.py --base origin/main                  # HEAD, from where it left main
    python3 scripts/check_added_lines.py --base origin/main --working-tree   # the same, uncommitted edits included
    python3 scripts/check_added_lines.py --merge-commit HEAD                 # CI: the PR merge commit

``scripts/added_line_replay.py`` measures how many known review findings the rules catch.

Exit codes: 0 no finding of a ``fail`` rule (``warn`` findings are printed), 1 at least one, 2 usage / git / config
error, or a changed Python file that cannot be parsed (it is named, never read as clean; a test file that cannot be
parsed is left to pytest).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import added_line_load_time_clock
import added_line_partial_write
import added_line_silent_failure
import added_line_stale_input
from added_line_config import (
    FAIL,
    KEY,
    LOAD_TIME_CLOCK,
    PARTIAL_WRITE,
    SILENT_FAILURE,
    STALE_INPUT,
    AddedLinePolicy,
    policy_from_config_text,
)
from added_line_diff import Finding, judged_paths, judged_test_files, merge_base, read_change, read_texts
from function_size_cap import is_test_path
from function_size_cap_config import CONFIG_PATH, KnobError
from function_size_cap_git import WORKING_TREE, GitError, read_revision_if_present
from function_size_cap_ledger import verified_managed_paths

NAME = "check_added_lines"


class UnreadableSource(Exception):
    """A changed Python file that does not parse: nothing can be said about its added lines."""


@dataclass(frozen=True)
class Span:
    """The two revisions compared."""

    base: str
    head: str


def _parse(path: str, text: str) -> ast.Module | None:
    """The tree of a Python file; ``None`` for a shell script."""
    if not path.endswith(".py"):
        return None
    try:
        return ast.parse(text, filename=path)
    except (SyntaxError, ValueError) as error:
        raise UnreadableSource(f"{path} does not parse ({error}); its added lines cannot be read") from error


def clock_findings(path: str, text: str, added: set[int]) -> Iterator[Finding]:
    """What ``load_time_clock`` says of one test file. One that does not parse is a fixture, or red in its own lane."""
    try:
        tree = ast.parse(text, filename=path)
    except (SyntaxError, ValueError):  # why: pytest names a broken test file; a fixture may be broken on purpose
        return
    yield from added_line_load_time_clock.findings(path, text, added, tree)


def file_findings(path: str, text: str, added: set[int], policy: AddedLinePolicy) -> Iterator[Finding]:
    """What the active rules say of one file."""
    if is_test_path(path):
        yield from clock_findings(path, text, added)
        return
    tree, active = _parse(path, text), policy.active()
    if SILENT_FAILURE in active:
        yield from added_line_silent_failure.findings(path, text, added, tree)
    if tree is None:
        return
    if PARTIAL_WRITE in active:
        yield from added_line_partial_write.findings(path, text, added, tree, policy.shared_roots)
    if STALE_INPUT in active:
        yield from added_line_stale_input.findings(path, text, added, tree)


def scan(repo_root: Path, span: Span, policy: AddedLinePolicy, notes: list[str]) -> list[Finding]:
    """Every finding on a line the span adds, reported at the first line of the construct it adds."""
    change = read_change(repo_root, span.base, span.head, policy.exempt_paths)
    paths = judged_paths(list(change.added), policy.paths, policy.exempt_paths)
    if LOAD_TIME_CLOCK in policy.active():
        paths += judged_test_files(list(change.added), policy.exempt_paths)
    managed = verified_managed_paths(repo_root, span.base, span.head, required=False, notes=notes, paths=paths)
    texts = read_texts(repo_root, span.head, [path for path in paths if path not in managed])
    found: list[Finding] = []
    for path, text in texts.items():
        lines, added = text.split("\n"), change.added[path]
        for finding in file_findings(path, text, added, policy):
            block = [n for n in range(finding.line, finding.end_line + 1) if lines[n - 1].strip()]
            moved = added.issuperset(block) and change.take_moved([lines[n - 1] for n in block])
            if not moved:
                found.append(replace(finding, line=min(added.intersection(range(finding.line, finding.end_line + 1)))))
    return sorted(found, key=lambda f: (f.path, f.line, f.rule))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Refuse four recurring defects on the lines a change adds.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="judge what --head added since it left this revision (their merge base)")
    where.add_argument("--merge-commit", help="compare this merge commit with its first parent (CI)")
    head = parser.add_mutually_exclusive_group()
    head.add_argument("--head", default="HEAD", help="the revision judged with --base (default HEAD)")
    head.add_argument("--working-tree", action="store_true", help="judge the tracked files as they are on disk")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    parser.add_argument("--json", action="store_true", help="print the findings as JSON on stdout, the rest on stderr")
    return parser


def _span(args: argparse.Namespace, repo_root: Path) -> Span:
    if args.merge_commit:
        return Span(f"{args.merge_commit}^1", args.merge_commit)
    head = WORKING_TREE if args.working_tree else args.head
    return Span(merge_base(repo_root, args.base, head), head)


def _report(found: list[Finding], policy: AddedLinePolicy, base: str, as_json: bool) -> int:
    """Print each finding under its rule's mode; 1 when a rule set to ``fail`` has one."""
    out = sys.stderr if as_json else sys.stdout
    if as_json:
        print(json.dumps([{**asdict(finding), "mode": policy.modes[finding.rule]} for finding in found], indent=2))
    for finding in found:
        print(f"{policy.modes[finding.rule].upper()} {finding.rule} {finding.message()}", file=out)
    failed = sum(policy.modes[finding.rule] == FAIL for finding in found)
    modes = ", ".join(f"{rule} {mode}" for rule, mode in policy.modes.items())
    summary = f"{len(found)} finding(s) on the lines added over {base[:12]}, {failed} of them failing ({modes})"
    print(f"{NAME}: {summary}.", file=out)
    if found and not failed and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=Added lines::{summary}; see this step's log", file=out)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    repo_root = args.repo_root.resolve()
    notes: list[str] = []
    try:
        span = _span(args, repo_root)
        config = read_revision_if_present(repo_root, span.base, CONFIG_PATH)
        policy = policy_from_config_text(config, f"{CONFIG_PATH} at {span.base}")
        if not policy.active():
            if args.json:
                print("[]")
            out = sys.stderr if args.json else sys.stdout
            print(f"{NAME}: off (every rule of {KEY} is off at {span.base}).", file=out)
            return 0
        found = scan(repo_root, span, policy, notes)
    except (GitError, KnobError, UnreadableSource) as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        return 2
    for note in notes:
        print(f"{NAME}: note: {note}", file=sys.stderr)
    return _report(found, policy, span.base, args.json)


if __name__ == "__main__":
    sys.exit(main())
