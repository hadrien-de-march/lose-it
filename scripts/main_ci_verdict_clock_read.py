"""Measure the verdict clock (``main_ci_verdict_clock``) for ``main_ci_supersede_runs.sh``.

Usage: ``main_ci_verdict_clock_read.py <owner/repo> <default-branch>`` with the WHOLE run history on stdin: in the
shortened list a verdict of one line hides the last one of the other. Prints one JSON object: ``waiting_since`` (line
to epoch), ``cancelled`` (run ids) and ``unread`` (run id to cause; such a run is left as it is).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_run_cancelled import cancelled_and_waiting
from main_ci_supersede_model import MainCiRun
from main_ci_supersede_parse import _payload_from_stdin, _parse_runs
from main_ci_verdict_clock import begun_with_a_successor, waiting_since
from pytest_freshness_gh import GhRunner, WatchdogInputError, default_gh


def measured(runs: Sequence[MainCiRun], repo: str, gh: GhRunner) -> dict[str, object]:
    cancelled: list[int] = []
    unread: dict[str, str] = {}
    for run in begun_with_a_successor(runs):
        try:
            if cancelled_and_waiting(repo, run.run_id, gh):
                cancelled.append(run.run_id)
        except WatchdogInputError as exc:
            unread[str(run.run_id)] = " ".join(str(exc).split())
    return {"waiting_since": waiting_since(runs), "cancelled": cancelled, "unread": unread}


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2 or not all(argv):
        print(f"main_ci_verdict_clock_read: expected <owner/repo> <default-branch>, got {list(argv)!r}", file=sys.stderr)
        return 1
    repo, branch = argv
    runs = [run for run in _parse_runs(_payload_from_stdin()) if run.head_branch == branch]
    print(json.dumps(measured(runs, repo, default_gh)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
