#!/usr/bin/env python3
"""Wait, failing loud, until a PR's merge gate has an answer for ONE exact head.

Usage::

    python3 scripts/wait_pr_gate.py <pr> [--repo OWNER/NAME] [--head SHA]
                                         [--interval 120] [--deadline-min 240] [--json]

One canonical waiter in place of hand-written loops (a loop that missed a terminal review state, one that
matched the wrong check as the review, and one whose ``gh ... 2>/dev/null`` hid every failure each stalled a
PR for hours in the reference consumer, 2026-11-25).

The gate has answered when the classifier's review state for the head (``own_pr_review_state.py``) is not
``no_review`` AND every check row the merge gate judges (``tests_green_predicate``: twins superseded, the
review row exempt) is COMPLETED, whatever its conclusion. The caller then reads the verdict and runs
``pr-merge-preflight.sh``; this waiter never decides to merge. Answer: one line, ``<state> head=<sha>
checks=<n> not_green=<names|->``, or one JSON object with ``--json``.

Exit codes (each pinned by ``tests/test_wait_pr_gate.py``):

* 0: the gate answered for the head.
* 2: bad arguments, no GitHub account pin, a PR that is not OPEN (at once, never retried), an unknown
  classifier state, or 3 failed polls in a row, the first read of the head included when ``--head`` is not
  given (an unreadable GitHub answer is never a pass).
* 3: the deadline passed first, also in the middle of a read (the read is stopped, and an answer that comes
  after the deadline is not used) or while the account is pinned (that lookup has its own timeout of a few
  seconds, so it ends by itself); the last observation is printed.
* 4: ``HEAD MOVED <old> -> <new>``: the answer would belong to another head, so none is given.

The repository is the ``origin`` remote of this checkout unless ``--repo`` says otherwise; the GitHub account
is pinned with ``codex_own_pr._gh_account.pin_gh_token`` (the owner's mapped account), never the ambient one.
Reads are at least 60 s apart (``--interval`` below that is refused). Read-only: it never comments, pushes,
reruns or merges.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import wait_pr_gate_reads as reads
from wait_pr_gate_reads import (
    Context,
    DeadlineExceededError,
    HeadMovedError,
    PollError,
    PrNotOpenError,
    Runner,
    TimedRunner,
    UnknownStateError,
)

WAITING_STATE = "no_review"
MIN_INTERVAL_S = 60.0
MAX_CONSECUTIVE_ERRORS = 3
EXIT_OK = 0
EXIT_ERROR = 2
EXIT_DEADLINE = 3
EXIT_HEAD_MOVED = 4


@dataclass(frozen=True)
class Observation:
    """What one poll saw for the head being waited on."""

    state: str
    head: str
    checks: int
    running: tuple[str, ...]
    not_green: tuple[str, ...]
    dirty: bool = False

    def is_final(self) -> bool:
        """A verdict exists (or the head conflicts and GitHub runs nothing) and no gate row is still running."""
        if self.running or self.state == WAITING_STATE:
            return False
        return self.dirty or self.checks > 0

    def line(self) -> str:
        pending = f" running={','.join(self.running)}" if self.running else ""
        return (
            f"{self.state} head={self.head} checks={self.checks} not_green={','.join(self.not_green) or '-'}{pending}"
        )

    def as_json(self, pr: int, repo: str) -> str:
        payload: dict[str, object] = {"pr": pr, "repo": repo, "state": self.state, "head": self.head}
        payload["checks"] = self.checks
        payload.update({"running": list(self.running), "not_green": list(self.not_green)})
        return json.dumps(payload, sort_keys=True)


def observe_rows(rollup: list[object]) -> tuple[int, tuple[str, ...], tuple[str, ...]]:
    """(rows judged, names still running, names completed but not green), by the merge gate's own row rules."""
    gate = reads.predicate()
    rows = [r for r in gate.rollup_rows(rollup) if not gate.is_review_exempt(r["name"], r["typename"])]
    judged = gate.supersede_completed_twins(rows)
    running = tuple(sorted(r["name"] for r in judged if r["status"] != "COMPLETED"))
    red = tuple(sorted(r["name"] for r in judged if r["status"] == "COMPLETED" and not gate.is_green(r)))
    return len(judged), running, red


def poll_once(ctx: Context, dirty_state: str) -> Observation:
    """One observation; the head and the PR state are read before and after the classifier, so every part is the
    head's, and a PR merged or closed meanwhile raises PrNotOpenError instead of answering."""
    first = reads.read_pr(ctx)
    if first.head != ctx.head:
        raise HeadMovedError(ctx.head, first.head)
    state = reads.read_review_state(ctx)
    after = reads.read_head(ctx)
    if after != ctx.head:
        raise HeadMovedError(ctx.head, after)
    checks, running, red = observe_rows(first.rollup)
    return Observation(state, ctx.head, checks, running, red, dirty=state == dirty_state)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("pr", type=int, help="PR number")
    parser.add_argument("--repo", default=None, help="OWNER/NAME; default: origin of this repository")
    parser.add_argument("--head", default=None, help="40-hex head SHA to wait on; default: the first PR head read")
    parser.add_argument("--interval", type=float, default=120.0, help="seconds between polls (min 60, default 120)")
    parser.add_argument("--deadline-min", type=float, default=240.0, help="minutes before exit 3 (default 240)")
    parser.add_argument("--json", action="store_true", dest="json_output", help="final answer as one JSON object")
    return parser


def _context(args: argparse.Namespace, runner: Runner, states: tuple[str, ...]) -> Context:
    """Resolve the repository and check ``--head`` (absent: an empty head, which the first poll reads); raises
    PollError naming what could not be resolved."""
    repo = args.repo or reads.resolve_repo(runner)
    if args.head is not None and not reads.SHA_RE.match(args.head):
        raise PollError(f"--head {args.head!r} is not a 40-hex lowercase SHA")
    return Context(args.pr, repo, args.head or "", runner, states)


@dataclass
class _Progress:
    head: str = ""
    errors: int = 0
    last: Observation | None = None


def _step(ctx: Context, args: argparse.Namespace, progress: _Progress, dirty_state: str) -> int | None:
    """One poll: the exit code when the wait is over, None to keep waiting."""
    try:
        # The head is read once: every later poll is held to the first one GitHub gave.
        progress.head = progress.head or ctx.head or reads.read_head(ctx)
        obs = poll_once(replace(ctx, head=progress.head), dirty_state)
    except HeadMovedError as exc:
        sys.stdout.write(f"{exc}\n")
        return EXIT_HEAD_MOVED
    except PrNotOpenError as exc:
        sys.stderr.write(f"wait_pr_gate: {exc}\n")
        return EXIT_ERROR
    except UnknownStateError as exc:
        sys.stderr.write(f"wait_pr_gate: PR #{ctx.pr}: {exc}; update this waiter's caller, not a subset\n")
        return EXIT_ERROR
    except PollError as exc:
        progress.errors += 1
        sys.stderr.write(f"wait_pr_gate: PR #{ctx.pr}: poll error {progress.errors}/{MAX_CONSECUTIVE_ERRORS}: {exc}\n")
        return EXIT_ERROR if progress.errors >= MAX_CONSECUTIVE_ERRORS else None
    progress.errors = 0
    if progress.last is None or obs.line() != progress.last.line():
        sys.stderr.write(f"wait_pr_gate: {obs.line()}\n")
    progress.last = obs
    if not obs.is_final():
        return None
    sys.stdout.write((obs.as_json(ctx.pr, ctx.repo) if args.json_output else obs.line()) + "\n")
    return EXIT_OK


def _deadline_exit(args: argparse.Namespace, last: Observation | None) -> int:
    """Exit 3 with one summary on both streams: stdout is the answer, stderr says why the command failed."""
    seen = last.line() if last is not None else "nothing observed"
    summary = f"DEADLINE after {args.deadline_min:g} min on PR #{args.pr}: last observed {seen}\n"
    sys.stdout.write(summary)
    sys.stderr.write(f"wait_pr_gate: {summary}")
    return EXIT_DEADLINE


def wait(
    ctx: Context,
    args: argparse.Namespace,
    dirty_state: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    deadline: float,
) -> int:
    """Poll until the gate answers, the head moves, reads keep failing or ``deadline`` (on ``clock``) passes."""
    progress = _Progress()
    while clock() < deadline:
        try:
            code = _step(ctx, args, progress, dirty_state)
        except DeadlineExceededError as exc:
            sys.stderr.write(f"wait_pr_gate: PR #{ctx.pr}: {exc}\n")
            break
        if code is not None:
            return code
        remaining = deadline - clock()
        if remaining > 0:
            sleep(min(args.interval, remaining))
    return _deadline_exit(args, progress.last)


def _pin_account() -> str | None:
    """Pin GH_TOKEN to the repo owner's account; the refusal text when it cannot, else None."""
    sys.path.insert(0, str(reads.SCRIPT_DIR))
    from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token

    try:
        pin_gh_token("wait for a PR merge gate", repo_root=str(reads.REPO_ROOT))
    except GhAccountPinError as exc:
        return str(exc)
    return None


def _pin_exit(args: argparse.Namespace, refusal: str | None, *, late: bool) -> int | None:
    """The exit code when the account pin ends the wait (the deadline passed, or it was refused), else None."""
    if late:
        cause = f": {refusal}" if refusal is not None else ""
        sys.stderr.write(f"wait_pr_gate: PR #{args.pr}: the deadline passed while pinning the GitHub account{cause}\n")
        return _deadline_exit(args, None)
    if refusal is not None:
        sys.stderr.write(f"wait_pr_gate: PR #{args.pr}: cannot pin the GitHub account: {refusal}\n")
        return EXIT_ERROR
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: TimedRunner = reads.default_runner,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    pin: Callable[[], str | None] = _pin_account,
) -> int:
    args = _parser().parse_args(argv)
    if args.interval < MIN_INTERVAL_S or args.deadline_min <= 0:
        sys.stderr.write(
            f"wait_pr_gate: --interval must be at least {MIN_INTERVAL_S:g} s and --deadline-min positive\n"
        )
        return EXIT_ERROR
    deadline = clock() + args.deadline_min * 60.0
    unpinned = _pin_exit(args, pin(), late=clock() >= deadline)
    if unpinned is not None:
        return unpinned
    states, dirty_state = reads.classifier_names()
    try:
        ctx = _context(args, reads.bounded(runner, deadline, clock), states)
    except DeadlineExceededError as exc:
        sys.stderr.write(f"wait_pr_gate: PR #{args.pr}: {exc}\n")
        return _deadline_exit(args, None)
    except PollError as exc:
        sys.stderr.write(f"wait_pr_gate: PR #{args.pr}: cannot start: {exc}\n")
        return EXIT_ERROR
    return wait(ctx, args, dirty_state, sleep, clock, deadline)


if __name__ == "__main__":
    raise SystemExit(main())
