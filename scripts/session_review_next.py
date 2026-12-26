"""What the session does next, in the words the commands of session_review.py print (docs/session-review.md)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from session_review_extract import AGENT_TYPE
from session_review_git import neutral_repo, pinned_diff
from session_review_lend import after_lent
from session_review_quick import AFTERWARDS
from session_review_reach import ChosenTests, tests_to_run
from session_review_ready import own_route
from session_review_run import Run
from session_review_worktree import Here, Refused, settings_at, tests_first

ME = "python3 scripts/session_review.py"
#: What is said of the tests under ``fast_platform``, unless the change touches a path of ``tests_first_paths``.
TESTS_AFTER = "under `fast_platform` the tests of this change run after its merge"
#: A test run waits for a runner first; past this the command is stopped and says so.
TESTS_SECONDS = 2 * 3600


def tests_text(tests: ChosenTests, ready: bool, run_id: str, lent: bool = False, first: bool = True) -> str:
    """The server test run that a verdict without a HIGH needs beside it, and the changed tests it does not cover.
    *first* says whether the tests come before the merge: if not, no run is asked for."""
    names = "".join(f"  {path}\n" for path in tests.not_run)
    alone = (f"No server run covers {len(tests.not_run)} changed test files. Run them yourself and write the result "
             f"into the pull request:\n{names}\n" if names else "")
    if not first:
        return f"No test run is needed beside this review: {TESTS_AFTER}.\n\n{alone}"
    if not tests.files:
        return alone
    when = ("Start this now, beside the reviewer" if ready else
            "This commit is not on GitHub yet, and the run needs it there. Once it is pushed, start this")
    if lent:  # the command tests the head of the checkout it is started in
        when = "Ask the pull request's own session to start this in its checkout, on this machine"
    over = (f"{len(tests.left_out)} more test files name this change and are not asked for: over the limit of one run, "
            "or not in named_tests. The brief's OMITTED files name them.\n" if tests.left_out else "")
    return ("A verdict without a HIGH decides only beside a green server test run of exactly this commit, finished "
            f"before the review job reads it. {when} ({len(tests.files)} test files):\n  {ME} tests {run_id}\n{over}\n"
            f"{alone}")


def run_tests(run: Run, here: Here) -> int:
    """Start the server test run of a review's own test files, chosen again from its commits; the script's exit code."""
    if here.head != run.head:
        raise Refused(f"review {run.run_id} is of {run.head[:12]} and this checkout is at {here.head[:12]}")
    with neutral_repo(here.root) as repo:
        diff = pinned_diff(repo, run.base, run.head)
    settings = settings_at(here)
    if not tests_first(here, diff, settings):
        print(f"Review {run.run_id} needs no test run: {TESTS_AFTER}.")
        return 0
    own = own_route(here.root)
    if own and here.remote_head != here.head:
        raise Refused(f"{here.head[:12]} is not on GitHub yet: push first, then run this again")
    files = tests_to_run(here.root, diff, settings.named_tests, settings.always_tests)
    if not files:
        print(f"No test file names the change of review {run.run_id}: it needs no test run.")
        return 0
    route = ["scripts/remote-tests.sh"] if own else ["scripts/gated-pytest.sh", "--remote"]
    print(f"{len(files)} test files of review {run.run_id}: bash {' '.join(route)} ...", flush=True)
    return subprocess.run(["bash", *route, *files], cwd=here.root, check=False, timeout=TESTS_SECONDS).returncode


def _after_own(run: Run) -> str:
    return ("Its evidence is sent by itself when it ends, and the review job reads the result. An edit of the title or "
            "text of the pull request after this voids the review.\n"
            f"{AFTERWARDS}\n"
            "If the launch answers that the agent type is not found, run the abandon command and push; the server "
            "reviews. An open session loads a new type late: look again in half an hour, and only then restart it.\n"
            f"  {ME} abandon {run.run_id} --reason type-missing")


def launch_text(run: Run, tests: str = "", number: int = 0, first: bool = True) -> str:
    """What the session does next: the exact call, the tests, and the way out when the agent type is not loaded.
    *number* is the pull request a lent review is for, *first* whether its tests come before the merge."""
    call = {"subagent_type": AGENT_TYPE, "model": "opus", "effort": "medium",
            "description": f"Session review {run.run_id}", "prompt": run.prompt}
    return (f"Review {run.run_id} is ready. Make this Agent call once, unchanged, from the main session, and send the "
            f"agent no message:\n\n{json.dumps(call, indent=1, ensure_ascii=False)}\n\n{tests}"
            f"{after_lent(number, run.run_id, first) if number else _after_own(run)}")


def given_up(run: Run, reason: str, unsent: str) -> str:
    """What giving a review up costs. A reviewer that never started costs nothing."""
    then = "push, and the server reviews"
    if run.lent:
        then = ("nothing was read, so it costs the change nothing" if reason else
                "the change now needs two reviews, by two other sessions or one beside its owner's")
    return f"Review {run.run_id} is given up; {then}.{unsent}"


def command_line() -> argparse.ArgumentParser:
    """The commands of ``session_review.py``."""
    parser = argparse.ArgumentParser(description="Have your own pull request reviewed by the pinned agent, then push")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("prepare", help="record a start, write the brief, print the agent call")
    start.add_argument("--title", help="the title of the pull request the first push will open")
    start.add_argument("--body-file", type=Path, help="its body")
    start.add_argument("--anyway", action="store_true",
                       help="start even when a review machine is free")
    start.add_argument("--reason", default="", help="why this branch needs a third review or a later one")
    start.add_argument("--lent", type=int, metavar="PR", help="review this pull request of another session")
    push = commands.add_parser("pushed", help="record that this session pushed the branch")
    push.add_argument("--porcelain-file", type=Path, help="git's report of the push (pr-push.sh gives it)")
    push.add_argument("--refs-before-file", type=Path, help="the refs before the push (pr-push.sh gives it)")
    push.add_argument("--head", default="", help="an earlier head of this branch, 12 characters or more")
    commands.add_parser("tests", help="start the server test run a review needs").add_argument("run_id")
    commands.add_parser("submit", help="send a finished review by hand").add_argument("run_id")
    leave = commands.add_parser("abandon", help="give a review up")
    leave.add_argument("run_id")
    leave.add_argument("--reason", choices=("type-missing",), default="", help="the session has no such agent type")
    commands.add_parser("push-ready", help="exit 4 while this branch has an unsent review")
    return parser
