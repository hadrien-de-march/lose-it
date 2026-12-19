#!/usr/bin/env python3
"""Lane-selection engine: changed files + ``ci_lanes`` declarations -> which CI lanes run.

Usage (the rendered ``select-lanes`` step; changed paths on stdin)::

    printf '%s\\n' "$changed" | python3 scripts/ci_lane_select.py \\
        --lanes-json "$lanes_file" --event pull_request \\
        --gate-file .github/workflows/ci.yml --gate-file .hstack.yaml \\
        --github-output "$out_file"

``--lanes-json`` is the ``ci_lanes`` block ``hstack sync`` rendered into the
workflow (``hstack.ci_lanes.lanes_json``). ``--full-run REASON`` selects every
lane when no diff could be resolved; without it an empty diff is REFUSED. A
changed ``--gate-file`` selects every lane. The decision itself, the dialect and
the donor are documented in ``ci_lane_select_rules.py``; the output contract in
``ci_lane_select_report.py``.

Exit codes: 0 a selection was made; 2 refused (unreadable declarations, an empty
diff without ``--full-run``). A refusal is never read as "no lane runs" — the
rendered step fails, and the CI gate fails with it.

Guard test: tests/test_ci_lane_select.py
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from ci_lane_select_report import github_output, human_log  # noqa: E402
from ci_lane_select_rules import LaneDecision, LaneSpecError, decide, load_lanes  # noqa: E402
from ci_test_impact import FULL_SHARDS_TOKEN, FullShardsFallbackError, Roots, select_impacted_tests  # noqa: E402
from main_ci_policy import read_paths, selects  # noqa: E402

EXIT_SELECTED = 0
EXIT_REFUSED = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Select the CI lanes a diff needs, from ci_lanes.")
    parser.add_argument("--lanes-json", required=True, type=Path, help="the rendered ci_lanes JSON file")
    parser.add_argument("--event", required=True, help="github.event_name, printed in the log")
    parser.add_argument("--full-run", default="", metavar="REASON", help="select every lane, for REASON")
    parser.add_argument(
        "--gate-file", action="append", default=[], metavar="PATH", help="a changed PATH selects every lane"
    )
    framing = parser.add_mutually_exclusive_group()
    framing.add_argument("--nul", action="store_true", help="stdin paths are NUL-separated (`git diff -z`)")
    framing.add_argument(
        "--json-lines", action="store_true", help="stdin is one JSON string per line (`gh --jq '.[].filename | @json'`)"
    )
    parser.add_argument("--github-output", type=Path, help="append the output lines to this file")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="checkout the impact closure reads")
    parser.add_argument("--package-root", default="src", help="repo.python_package_root (impact lanes)")
    parser.add_argument("--test-root", action="append", default=None, help="test root (default: tests)")
    return parser


def read_changed(data: bytes, *, nul: bool, json_lines: bool) -> list[str]:
    """The changed paths on stdin, framed so that NO filename can be misread.

    Newline-joined text is ambiguous: git QUOTES an unusual name (``"src/caf\\303\\251.py"``)
    and a name holding a newline splits in two, so either would match no lane and
    skip it silently. ``--nul`` (``git diff -z``) and ``--json-lines`` (the files
    API as JSON strings) carry every name exactly; a line that is not a JSON
    string is refused, never guessed at.
    """

    if not json_lines:
        return read_paths(data, nul=nul)
    paths: list[str] = []
    # Records end at LF ONLY. ``str.splitlines`` would also split at U+0085,
    # U+2028 and U+2029, which JSON carries unescaped inside a string, so a
    # filename holding one would be cut in half (review HIGH, #2208 round 4).
    for number, line in enumerate(data.decode("utf-8", "surrogateescape").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            value: object = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LaneSpecError(f"changed-files line {number} is not JSON ({exc}): {line[:120]!r}") from exc
        if not isinstance(value, str) or not value:
            raise LaneSpecError(f"changed-files line {number} is not a non-empty JSON string: {line[:120]!r}")
        paths.append(value)
    return paths


def select(args: argparse.Namespace, changed: Sequence[str]) -> tuple[LaneDecision, ...]:
    """Load the declarations named by ``args`` and decide over ``changed``."""

    lanes = load_lanes(args.lanes_json)
    return decide(lanes, changed, gate_files=frozenset(args.gate_file), full_run_reason=args.full_run.strip())


def impact_tests(args: argparse.Namespace, decisions: Sequence[LaneDecision], changed: Sequence[str]) -> dict[str, str]:
    """``lane_<lane>_tests`` per impact lane: its closure, ``FULL_SHARDS`` when unsound, "" when unselected."""

    roots = Roots(import_roots=(args.package_root, "."), test_roots=tuple(args.test_root or ("tests",)))
    answers: dict[str, str] = {}
    for decision in (d for d in decisions if d.lane.impact):
        mine = [path for path in changed if selects(decision.lane.paths, path)]
        if not decision.selected:
            answers[decision.lane.name] = ""
            continue
        try:
            if not mine or args.full_run.strip() or any(path in args.gate_file for path in changed):
                raise FullShardsFallbackError(decision.why)
            tests = select_impacted_tests(args.repo_root.resolve(), mine, roots)
            spaced = next((test for test in tests if any(char.isspace() for char in test)), None)
            if spaced is not None:
                # The output is space-separated and one line; a path holding
                # whitespace cannot be carried whole (review HIGH on #2261 r7).
                raise FullShardsFallbackError(f"{spaced!r} holds whitespace the lane_<lane>_tests format cannot carry")
        except FullShardsFallbackError as exc:
            print(f"ci-lane-select: {decision.lane.name} impact -> {FULL_SHARDS_TOKEN}: {exc}", file=sys.stderr)
            answers[decision.lane.name] = FULL_SHARDS_TOKEN
            continue
        answers[decision.lane.name] = " ".join(tests)
    return answers


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        data = b"" if args.full_run.strip() else sys.stdin.buffer.read()
        changed = read_changed(data, nul=args.nul, json_lines=args.json_lines)
        decisions = select(args, changed)
    except LaneSpecError as exc:
        print(f"ci-lane-select: REFUSED ({args.event}) -- {exc}", file=sys.stderr)
        return EXIT_REFUSED
    print(f"ci-lane-select: event={args.event}")
    sys.stdout.write(human_log(decisions, changed))
    output = github_output(decisions, impact_tests(args, decisions, changed))
    sys.stdout.write(output)
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(output)
    return EXIT_SELECTED


if __name__ == "__main__":
    raise SystemExit(main())
