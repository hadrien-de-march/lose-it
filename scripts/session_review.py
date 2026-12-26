#!/usr/bin/env python3
"""A session has its own pull request reviewed by one pinned agent before it pushes (docs/session-review.md).

    python3 scripts/session_review.py prepare [--title T --body-file F] [--anyway] [--reason R]
    python3 scripts/session_review.py prepare --lent PR [--anyway]
    python3 scripts/session_review.py tests <run-id>
    python3 scripts/session_review.py pushed [--head SHA]
    python3 scripts/session_review.py submit <run-id>
    python3 scripts/session_review.py abandon <run-id> [--reason type-missing]
    python3 scripts/session_review.py push-ready

``prepare`` records a start on GitHub, writes the brief of the committed head and prints the one agent call to make.
``tests`` starts the server test run that a verdict without a HIGH needs beside it, with exactly its test files. Under
``fast_platform`` most changes need none: their tests run after the merge, and ``prepare`` says which case it is.
The stop hook sends the evidence when that agent ends; the review job on the server checks it and gives the verdict.
Whatever cannot be done here ends the same way: push, and the server reviews as it does without this script.
``--lent`` reviews the pull request of another session, for the rules that ask for a server reviewer. ``pushed``
records that this session pushed the branch: ``pr-push.sh`` runs it; by hand it is for a push made without it, also
for an earlier head (``--head``).

Exit codes: 0 done, or nothing to do (``review.session.mode`` is off); 2 refused, the message says what to do;
4 (``push-ready``) the branch has a review that is neither sent nor given up; 75 use the server: just push.
``tests`` ends with the exit code of the test script.
"""

from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from session_review_age import restart_notice, session_started  # noqa: E402
from session_review_brief import (  # noqa: E402
    BriefInput,
    Earlier,
    Material,
    body_sha256,
    earlier_findings,
    read_material,
    write_up,
)
from session_review_budget import reason_to_wait, server_is_free  # noqa: E402
from session_review_comments import Told, server_severe, verdict_comments  # noqa: E402
from session_review_extract import AGENT_TYPE, LogNotComplete, SecretFound  # noqa: E402
from session_review_git import PinnedDiff  # noqa: E402
from session_review_kept import kept_pages  # noqa: E402
from session_review_lend import Known, Pull, Theirs, read_theirs, refuse_open, their_pull  # noqa: E402
from session_review_next import ME, command_line, given_up, launch_text, run_tests, tests_text  # noqa: E402
from session_review_policy import Settings, refused_paths  # noqa: E402
from session_review_pushes import moved_heads, pushed_before, record_push  # noqa: E402
from session_review_quick import check_rounds, readable_change, refuse_absent_tests, say  # noqa: E402
from session_review_ready import missing_pieces, own_route  # noqa: E402
from session_review_records import (  # noqa: E402
    Api,
    Records,
    day_anchor,
    end_text,
    pages,
    post_status,
    read_records,
    start_text,
)
from session_review_run import (  # noqa: E402
    ABANDONED,
    BRIEF_SECONDS,
    OPEN,
    UNREADABLE,
    Run,
    every_run,
    finish,
    load,
    one_writer,
    open_runs,
    root,
    save,
    sweep,
    write_brief,
)
from session_review_submit import TWO_REVIEWERS, pinned_api, reviewer_logs, submit  # noqa: E402
from session_review_unposted import round_notice, same_patch_problem, unposted  # noqa: E402
from session_review_worktree import (  # noqa: E402
    CONFIG,
    SESSION_ENV,
    Here,
    Refused,
    checkout_root,
    fetch_main,
    here_now,
    local_settings,
    main_text,
    owner_problem,
    repo_name,
    settings_at,
    tests_first,
)

DONE, REFUSED, UNSENT, USE_SERVER = 0, 2, 4, 75
RULES_PATH, AGENT_PATH = "scripts/agent-review-prompt.md", f".claude/agents/{AGENT_TYPE}.md"


Waits = Callable[[Settings, Path, bool], str]


class UseServer(RuntimeError):
    """No session review now: the message says why, and the push is reviewed by the server."""


def refuse_incomplete(here: Here) -> None:
    """Refuse a checkout in which no session review can count yet, with what it lacks."""
    lacks = missing_pieces(here.root, main_text(here, CONFIG)) if settings_at(here).mode != "off" else []
    if lacks:
        raise UseServer(f"this repository lacks what a session review needs: {'; '.join(lacks)}")


def read_pull(api: Api, here: Here, title: str | None, body: str | None) -> Pull:
    """The branch's open pull request, or the title and body the first push will open it with."""
    owner = here.repo.partition("/")[0]
    found = pages(api, f"repos/{here.repo}/pulls?state=open&head={owner}:{quote(here.branch)}")
    if not found:
        if not title or body is None:
            raise Refused("this branch has no open pull request: give --title and --body-file, exactly as you will "
                          "open it")
        return Pull(title, body)
    live = found[0]
    comments = tuple(pages(api, f"repos/{here.repo}/issues/{live['number']}/comments"))
    return Pull(title or str(live.get("title") or ""), str(live.get("body") or "") if body is None else body, comments)


def check_change(diff: PinnedDiff, settings: Settings, lent: bool = False) -> None:
    """Refuse a change that only the server may review, or that is too large."""
    kept = refused_paths(diff.changes, settings, lent)
    if kept:
        more = f" and {len(kept) - 5} more" if len(kept) > 5 else ""
        who = ("a founder decides on these files, by one click" if lent else
               "sessions that lend a review decide on these files" if settings.lent else
               "the server reviews these files itself")
        raise UseServer(f"{who}: {', '.join(kept[:5])}{more}")
    if diff.kept_bytes > settings.max_diff_bytes:
        raise UseServer(f"the diff is {diff.kept_bytes} bytes, over {settings.max_diff_bytes}")


def check_verdicts(head: str, comments: tuple[dict[str, object], ...]) -> None:
    """Refuse a pull request on which its own session may not decide any more, before the brief and the tests cost."""
    if server_severe(verdict_comments(Told(0, head, comments, Records()))):
        raise UseServer("a server reviewer found a HIGH or a design conflict on this pull request: another session "
                        "that lends its review can say that a HIGH is repaired, and a founder decides a design "
                        "conflict")


def tracker_findings(body: str) -> tuple[Earlier, ...]:
    """The findings of the trackers the text says it repairs, in a repository whose review script grades them."""
    if not Path(__file__).with_name("session_review_originals.py").is_file():
        return ()
    from session_review_originals import originals  # type: ignore[import-not-found]

    return tuple(originals(body))


def check_runs(here: Here, body: str, lent: bool = False) -> None:
    """Refuse a second review while one is open, and of a head and body already reviewed. A lender answers for its own
    reviews only: the owner's and another lender's stand beside it."""
    for run in open_runs(here.repo, here.branch, here.session_id if lent else ""):
        raise Refused(f"review {run.run_id} of this branch is not finished: wait for its agent, then `{ME} submit "
                      f"{run.run_id}` or `{ME} abandon {run.run_id}`")
    for run in every_run():
        same = (run.repo, run.head, run.body_sha256, run.lent) == (here.repo, here.head, body_sha256(body), lent)
        same = same and (not lent or (run.session_id == here.session_id and run.state != UNREADABLE))
        if same and run.state != ABANDONED:
            raise Refused(f"this head and body already had review {run.run_id}; the worst verdict counts, so push")


def _start(api: Api, here: Here, pull: Pull, material: Material, server_free: bool, lent: bool, reason: str) -> Run:
    """One start on GitHub and its run here, unless another command started one meanwhile."""
    patch_id, tests = material.diff.patch_id, material.tests
    anchor = day_anchor(api, here.repo, datetime.now(timezone.utc).date())  # noqa: UP017 -- Python 3.9 and later
    text = start_text(here.head, patch_id, here.branch, here.session_id, secrets.token_hex(4), server_free, lent,
                      reason)
    with one_writer():
        check_runs(here, pull.body, lent)
        run_id = str(post_status(api, here.repo, anchor, text))
        return save(Run(run_id, here.repo, here.head, here.base, here.branch, here.session_id, patch_id,
                        body_sha256(pull.body), "", anchor, server_free, time.time(), OPEN, tests.common,
                        tests.left_out, lent))


def _may_start(here: Here, api: Api, settings: Settings, anyway: bool, waits: Waits, lent: bool) -> bool:
    """Raise unless a review may start now; whether a review machine is free all the same. The week that counts is
    this session's, also for a review it lends; a free machine without a reviewer is why that one was asked for."""
    why = waits(settings, root(), anyway)
    free = not why and not lent and server_is_free(api, here.repo)
    if why or (free and not anyway):
        raise UseServer(why or "a server is free, so the push is reviewed at once (--anyway starts one all the same)")
    return free


def _pull_to_review(here: Here, api: Api, settings: Settings, title: str | None, body: str | None,
                    theirs: Theirs | None = None) -> tuple[Pull, PinnedDiff, Known | None]:
    """The pull request and its diff, once everything that can refuse it within seconds has agreed; with *theirs*, its
    pushes and records too."""
    if theirs and not settings.lent:
        raise Refused("a review by another session does not count here (review.session.lent is off on main)")
    problem = "" if theirs else owner_problem(here)
    if problem:
        raise Refused(problem)
    diff = readable_change(here.root, here.base, here.head)
    check_change(diff, settings, theirs is not None)
    if tests_first(here, diff, settings):
        refuse_absent_tests(here.root, diff, settings.always_tests, theirs is not None)
    say("reading the pull request and its comments")
    pull, known = read_theirs(api, theirs) if theirs else (read_pull(api, here, title, body), None)
    check_runs(here, pull.body, theirs is not None)
    if not theirs:
        check_verdicts(here.head, pull.comments)
    return pull, diff, known


def _what_was_found(here: Here, api: Api, pull: Pull, diff: PinnedDiff, theirs: Theirs | None,
                    known: Known | None) -> tuple[Earlier, ...]:
    """The earlier findings this review has to grade; raises when one of them would keep it from counting."""
    records = read_records(api, here.repo, time.time(), read=known.read if known else kept_pages)
    before = unposted(api, here.repo, records, here.head, diff.patch_id, here.branch,
                      known.change.commits if known else None)
    if problem := same_patch_problem(before):
        raise Refused(problem)
    earlier = (*earlier_findings(pull.comments, here.head, theirs is not None), *before.findings)
    if theirs and known:
        refuse_open(api, theirs, pull, known, diff, earlier)
    return (*earlier, *tracker_findings(pull.body))


def prepare(here: Here, api: Api, title: str | None, body: str | None, anyway: bool,
            waits: Waits = reason_to_wait, theirs: Theirs | None = None, reason: str = "") -> str:
    """Start one review of the committed head, or of the pull request *theirs*; the text to print."""
    settings, lent = settings_at(here), theirs is not None
    if settings.mode == "off":
        return "Session reviews are off in this repository (review.session.mode on main): just push."
    with one_writer():
        sweep(time.time())
    pull, diff, known = _pull_to_review(here, api, settings, title, body, theirs)
    rounds = "" if lent else check_rounds(api, here, reason)
    say("asking whether a review may start now")
    free = _may_start(here, api, settings, anyway, waits, lent)
    say("reading earlier reviews of this branch")
    earlier = _what_was_found(here, api, pull, diff, theirs, known)
    say("reading the whole repository for the brief: some minutes on a busy machine")
    material = read_material(here.root, here.base, here.head, settings.named_tests, settings.always_tests)
    want = BriefInput(here.repo, "0", here.base, here.head, pull.title, pull.body, main_text(here, RULES_PATH), earlier,
                      lent)
    agent_file = main_text(here, AGENT_PATH)
    write_up(material, want)  # what can fail fails here, before anything is recorded
    run = _start(api, here, pull, material, free, lent, reason)
    brief = write_up(material, replace(want, run_id=run.run_id))
    run = save(replace(run, brief_sha256=brief.sha256))
    write_brief(run, brief, agent_file)
    wait, ready = tests_first(here, diff, settings), here.remote_head == here.head or not own_route(here.root)
    tests = tests_text(material.tests, ready, run.run_id, lent, wait)
    first = restart_notice(here.root, session_started()) + round_notice(earlier, lent) + rounds
    return first + launch_text(run, tests, theirs.number if theirs else 0, wait)


def abandon(run: Run, api: Api, reason: str) -> str:
    """Give a run up, on the record; the answer of a reviewer that already ended is sent instead."""
    if run.state != OPEN:
        raise Refused(f"review {run.run_id} is already {run.state}")
    if run.lent and os.environ.get(SESSION_ENV) != run.session_id:
        raise Refused(f"session {run.session_id[:8]} lends review {run.run_id}: only that session gives it up")
    logs, unknown = reviewer_logs(run)
    unsent = f" Not readable, so not known to be of this review: {'; '.join(unknown)}." if unknown else ""
    if reason and unknown:
        raise Refused(f"whether the agent of review {run.run_id} started is not known.{unsent}")
    if logs and reason:
        raise Refused(f"the agent of review {run.run_id} did start ({logs[0].name}): the reason {reason} is not true")
    if len(logs) > 1:
        logs, unsent = [], f" {TWO_REVIEWERS}{unsent}"
    for log in logs:
        try:
            submit(run, log, api)
        except (LogNotComplete, SecretFound, ValueError) as error:
            unsent += f" Its agent's answer was not sent: {error}."
            continue
        return f"The agent of review {run.run_id} had answered: its evidence is sent, the run is not given up."
    with one_writer():
        now = load(run.run_id)
        if now.state != OPEN:
            raise Refused(f"review {run.run_id} is already {now.state}")
        post_status(api, run.repo, run.anchor, end_text(run.run_id, reason))
        finish(now, ABANDONED)
    return given_up(run, reason, unsent)


def submit_by_hand(run: Run, api: Api) -> str:
    """The backup of the stop hook."""
    logs, unknown = reviewer_logs(run)
    if not logs:
        more = f" (not readable: {'; '.join(unknown)})" if unknown else ""
        raise Refused(f"no agent of review {run.run_id} is on this machine{more}: launch it, or `{ME} abandon "
                      f"{run.run_id}`")
    return f"The evidence of review {run.run_id} is sent.\n{submit(run, logs[-1], api)}"


def push_ready(repo: str, branch: str, now: float) -> tuple[int, str]:
    """Whether the branch may be pushed: a review under a day old is finished or given up first."""
    waiting = [run for run in open_runs(repo, branch) if now - run.created < BRIEF_SECONDS]
    if not waiting:
        return DONE, ""
    run_id = waiting[-1].run_id
    return UNSENT, (f"review {run_id} of branch {branch} has no result on GitHub yet. When its agent has ended: "
                    f"`{ME} submit {run_id}`. To push without it: `{ME} abandon {run_id}`.")


def pushed(connect: Callable[[str], Api], porcelain: Path | None = None, before: Path | None = None,
           start: Path | None = None, head: str = "") -> str:
    """Record the session of a push: of the one ``pr-push.sh`` just made, or of a head that is on GitHub.

    Nothing is recorded while reviews are not lent: a repository that never asked for them gets no new records. By hand
    the setting is read from main as GitHub has it now.
    """
    root, reported = checkout_root(start), porcelain is not None and before is not None
    if not reported:
        fetch_main(root)
    settings = local_settings(root)
    if settings.mode == "off" or not settings.lent:
        return "" if reported else "Reviews by another session are off here (review.session.lent): nothing to record."
    here = here_now(fetch=False, start=start)
    api = connect(here.repo)
    heads = moved_heads(here, porcelain, before) if porcelain and before else pushed_before(here, api, head)
    return record_push(here, api, heads, reported)


def _lend(args: argparse.Namespace) -> str:
    if args.title or args.body_file:
        raise Refused("--lent reads the title and the body of the pull request itself")
    api = pinned_api(repo_name(checkout_root()))
    theirs = their_pull(api, args.lent)
    refuse_incomplete(theirs.here)
    return prepare(theirs.here, api, None, None, args.anyway, theirs=theirs)


def _answer(args: argparse.Namespace) -> tuple[int, str]:
    if args.command == "pushed":
        return DONE, pushed(pinned_api, args.porcelain_file, args.refs_before_file, head=args.head)
    if args.command == "prepare" and args.lent is not None:
        return DONE, _lend(args)
    if args.command == "push-ready":
        here = here_now(fetch=False)
        return push_ready(here.repo, here.branch, time.time())
    if args.command == "prepare":
        here = here_now()
        if args.body_file and not args.body_file.is_file():
            raise Refused(f"--body-file {args.body_file} is not a file")
        body = args.body_file.read_text(encoding="utf-8") if args.body_file else None
        refuse_incomplete(here)
        return DONE, prepare(here, pinned_api(here.repo), args.title, body, args.anyway, reason=args.reason)
    run = load(args.run_id)
    if args.command == "tests":
        return run_tests(run, here_now()), ""
    api = pinned_api(run.repo)
    return DONE, abandon(run, api, args.reason) if args.command == "abandon" else submit_by_hand(run, api)


def main(argv: list[str] | None = None) -> int:
    """The command line; see the exit codes above. Whatever stops ``prepare`` means the server reviews."""
    args = command_line().parse_args(argv)
    try:
        code, text = _answer(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        if args.command == "prepare" and not isinstance(error, Refused):
            said = "no review is lent now" if args.lent is not None else "use the server, just push"
            print(f"session-review: {said}: {error}", file=sys.stderr)
            return USE_SERVER
        print(f"session-review: refused: {error}", file=sys.stderr)
        return REFUSED
    if text:
        print(text, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
