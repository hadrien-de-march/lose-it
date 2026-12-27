#!/usr/bin/env python3
"""Revert proof: does each test a pull request adds or changes FAIL once its source is put back to the merge base?

A test that still passes there does not guard the change it names. ``.github/workflows/revert-proof.yml`` runs this on
the CI servers and shows the verdict as a warning; it never refuses a merge.

  revert_proof.py plan --base <ref> --out-dir <dir>   what there is to prove; a pull request with nothing to prove
                                                      gets its ``skip`` verdict here, before any setup
  revert_proof.py run --base <ref> --out-dir <dir>    both runs and the verdict

Both take ``--head`` (default HEAD), ``--test-roots`` and ``--workdir``; ``run`` also takes ``--command`` and
``--pytest-args`` (JSON lists), ``--time-cap`` (seconds, both runs together) and ``--max-tests``. A verdict is written
to the folder as ``verdict.txt`` (warn, pass, skip, not-measured), ``headline.txt``, ``summary.md`` and
``report.json``. ``plan`` also writes ``needed=true|false`` to ``$GITHUB_OUTPUT``.

``run`` puts the source files back in the checkout it runs in, so it refuses outside GitHub Actions. Exit 0 with a
verdict written, ``not-measured`` with its reason included; 2 on a usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _revert_proof_plan import Layout, Plan, RevertProofError, build, git  # noqa: E402
from _revert_proof_report import (  # noqa: E402
    NOT_MEASURED,
    SKIP,
    Report,
    headline,
    judge,
    skip_reason,
    summary_markdown,
)
from _revert_proof_run import PASSED, Runner, RunResult, run_reverted, run_tests, stopped_by_signals  # noqa: E402

DEFAULT_TIME_CAP_SECONDS = 600
DEFAULT_MAX_TESTS = 120


def prove(repo: Path, plan: Plan, runner: Runner, time_cap: float, max_tests: int) -> Report:
    """Run at most ``max_tests`` of the plan's tests on the head, then those that passed on the reverted source."""
    deadline = time.monotonic() + time_cap
    left_out = tuple(test.nodeid for test in plan.tests[max_tests:])
    plan = replace(plan, tests=plan.tests[:max_tests])
    head = run_tests(repo, plan.tests, runner, deadline - time.monotonic())
    passing = tuple(test for test in plan.tests if head.outcomes.get(test.nodeid) == PASSED)
    reverted: RunResult | None = None
    if passing:
        reverted = run_reverted(repo, plan, passing, runner, deadline - time.monotonic())
    return judge(plan, head, reverted, left_out + plan.other_tests)


def write_verdict(out_dir: Path, report: Report) -> None:
    """The verdict's four files; ``verdict.txt`` comes last, so its presence means the others are complete."""
    out_dir.mkdir(parents=True, exist_ok=True)
    line = headline(report)
    (out_dir / "report.json").write_text(json.dumps(report.as_json(), indent=2) + "\n", encoding="utf-8")
    (out_dir / "summary.md").write_text(summary_markdown(report), encoding="utf-8")
    (out_dir / "headline.txt").write_text(line + "\n", encoding="utf-8")
    (out_dir / "verdict.txt").write_text(report.verdict + "\n", encoding="utf-8")
    print(f"revert-proof: {line}")


def _plan(args: argparse.Namespace) -> tuple[Path, Plan]:
    """The repository's root and the plan of ``args.head`` against ``args.base``."""
    repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    return repo, build(repo, Layout(tuple(args.test_roots), args.workdir), args.base, args.head)


def _skipped(plan: Plan) -> Report | None:
    reason = skip_reason(plan)
    if not reason:
        return None
    return Report(SKIP, reason, reverted=tuple(change.path for change in plan.sources), not_run=plan.other_tests)


def cmd_plan(args: argparse.Namespace) -> Report | None:
    _, plan = _plan(args)
    print(f"revert-proof: {len(plan.tests)} new or changed test(s), {len(plan.sources)} source file(s) to put back to "
          f"{plan.base}")
    return _skipped(plan)


def cmd_run(args: argparse.Namespace) -> Report | None:
    repo, plan = _plan(args)
    runner = Runner(tuple(args.command), tuple(args.pytest_args), args.workdir)
    with stopped_by_signals():
        return _skipped(plan) or prove(repo, plan, runner, args.time_cap, args.max_tests)


def _json_list(text: str) -> list[str]:
    value = json.loads(text)
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise argparse.ArgumentTypeError(f"not a JSON list of strings: {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    for name, handler in (("plan", cmd_plan), ("run", cmd_run)):
        mode = sub.add_parser(name)
        mode.set_defaults(handler=handler)
        mode.add_argument("--base", required=True, help="the base branch's ref; the merge base is computed")
        mode.add_argument("--head", default="HEAD")
        mode.add_argument("--out-dir", required=True, type=Path)
        mode.add_argument("--test-roots", type=_json_list, default=["tests"])
        mode.add_argument("--workdir", default=".", help="where pytest starts, from the repository root")
        if name == "run":
            mode.add_argument("--command", type=_json_list, required=True, help="the pytest argv prefix")
            mode.add_argument("--pytest-args", type=_json_list, default=[])
            mode.add_argument("--time-cap", type=float, default=DEFAULT_TIME_CAP_SECONDS)
            mode.add_argument("--max-tests", type=int, default=DEFAULT_MAX_TESTS)
    return parser


def _needed(value: bool) -> None:
    """Tell the workflow whether the setup and the ``run`` step are needed."""
    target = os.environ.get("GITHUB_OUTPUT", "")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"needed={'true' if value else 'false'}\n")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.mode == "run" and os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error("`run` puts source files back in this checkout: it runs in GitHub Actions only "
                     "(GITHUB_ACTIONS is not `true`)")
    try:
        report = args.handler(args)
    except RevertProofError as exc:
        report = Report(NOT_MEASURED, str(exc))
    if report is not None:
        write_verdict(args.out_dir, report)
    if args.mode == "plan":
        _needed(report is None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
