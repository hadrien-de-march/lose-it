#!/usr/bin/env python3
"""Shared pieces of the merge janitor's sweep: the outcome record and the subprocess seam.

Split out of lose-it's ``merge_ready_sweep.py`` (one 1188-line file)
so every module of the sweep stays under the fleet size caps. Every ``gh`` and
script call of the sweep goes through :func:`_run`, from the repository root,
so a test can stub the one seam. A ``gh`` call goes through :func:`_gh`, which asks
a dropped READ again and sends a write once.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import gh_read_retry
from _deferral_theme_sections import is_theme_tracker
from _own_pr_review_state_records import MAX_ROUNDS_AT_ONE_HEAD, last_round_is, rounds_at
from gh_quota_deferral import SPENT_EXIT, met_spent_bucket

REPO_ROOT = Path(__file__).resolve().parents[1]

_TEXT_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
               "{pullRequest(number:$number){body lastEditedAt}}}")

#: A 40-hex commit. Anything else is a bug in a caller, not a SHA.
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class Outcome:
    """What the sweep did to one PR, and why."""

    pr: int
    action: str
    detail: str

    def line(self) -> str:
        return f"  #{self.pr:<6} {self.action:<16} {self.detail}"


#: An ``errored`` PR whose read met a spent GitHub bucket: the next tick retries it.
QUOTA_SPENT = "quota_spent"
#: Per worker thread, whether its LAST call failed on a spent GitHub bucket. One thread drives one PR at a time.
_last_call = threading.local()


def _run(args: list[str], *, check: bool = False, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(args, cwd=REPO_ROOT, capture_output=True, text=True, check=check, timeout=timeout)
    _last_call.spent = met_spent_bucket(done)
    return done


def _answer(
    args: list[str], what: str, gh: Callable[[list[str]], subprocess.CompletedProcess[str]]
) -> dict[str, object]:
    """The JSON object one ``gh`` read printed. A failed read raises and names itself."""
    done = gh(args)
    if done.returncode != 0:
        raise RuntimeError(f"{what} failed (exit {done.returncode}): {done.stderr.strip()[:120]}")
    answer: dict[str, object] = json.loads(done.stdout)
    return answer


def pull_text(pr: int, gh: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> tuple[str, str | None]:
    """The current text of pull request *pr*, and when it was last edited (``None``: never). A failed read raises."""
    pull = _answer(["api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-F", f"number={pr}",
                    "-f", f"query={_TEXT_QUERY}", "--jq", ".data.repository.pullRequest"], f"text read of PR #{pr}", gh)
    edited = pull["lastEditedAt"]
    return str(pull["body"]), None if edited is None else str(edited)


def takes_another_round(
    pr: int, issue: int, head: str, state: str, gh: Callable[[list[str]], subprocess.CompletedProcess[str]]
) -> bool:
    """Whether tracker *issue* can record the newest findings of *pr* at *head*. A failed read raises.

    A theme tracker never rewrites a section, and a per-parent one stops at ``MAX_ROUNDS_AT_ONE_HEAD``. The TRACKER
    decides, not the repository's mode: the re-stamp refuses a theme tracker under a ``per_parent`` base.
    At the limit a retry still passes: its last round is this verdict, and only the cross-link post failed. That
    block is read with the re-stamp's own parser, so the two never disagree about what is recorded.
    """
    tracker = _answer(["issue", "view", str(issue), "--json", "title,body"], f"read of tracker #{issue}", gh)
    title, body = str(tracker["title"]), str(tracker["body"])
    if is_theme_tracker(title, body):
        return False
    if rounds_at(body, head) < MAX_ROUNDS_AT_ONE_HEAD:
        return True
    from deferral_restamp_verdict import PR_DATA_FIELDS, deferrable_payload, findings_block

    pull = _answer(["pr", "view", str(pr), "--json", PR_DATA_FIELDS], f"review read of PR #{pr}", gh)
    return last_round_is(body, head, findings_block(deferrable_payload(pull, state, pr), parent_pr=pr, head=head))


def stopped_by_spent_bucket() -> bool:
    """Whether this thread's last call failed on a spent bucket: what stopped the read that just errored."""
    return bool(getattr(_last_call, "spent", False))


def note_spent(said: str) -> None:
    """Judge a failed call that did not go through :func:`_run`, from the whole text its reader kept of it."""
    _last_call.spent = met_spent_bucket(subprocess.CompletedProcess([], 1, "", said))


def stop_if_spent(what: str) -> None:
    """End this PR's read when the call that just failed met a spent bucket: a later call that works would hide it."""
    if stopped_by_spent_bucket():
        raise RuntimeError(f"a GitHub bucket is spent: {what}")


def name_spent(outcomes: list[Outcome]) -> list[Outcome]:
    """``outcomes`` with each ``errored`` renamed :data:`QUOTA_SPENT` when a spent bucket stopped this PR's read."""
    if not stopped_by_spent_bucket():
        return outcomes
    return [replace(o, action=QUOTA_SPENT) if o.action == "errored" else o for o in outcomes]


def defer_if_spent(what: str) -> None:
    """End the pass with :data:`SPENT_EXIT` when the board-level call that just failed met a spent bucket."""
    if stopped_by_spent_bucket():
        print(f"merge-ready sweep: deferred, a GitHub bucket is spent: {what}", flush=True)
        raise SystemExit(SPENT_EXIT)


def spent_exit(outcomes: list[Outcome]) -> int:
    """The exit of a pass with no real failure: 75 when a spent bucket stopped any PR, else 0."""
    return SPENT_EXIT if any(o.action == QUOTA_SPENT for o in outcomes) else 0


def _report(outcomes: list[Outcome]) -> int:
    """Print the PR-ordered summary; 1 on a half-built deferral or a tool outage, 75 when only a spent bucket bit."""
    print("  decisions (PR order):")
    for outcome in sorted(outcomes, key=lambda o: o.pr):
        print("  " + outcome.line(), flush=True)
    merged = sum(1 for o in outcomes if o.action == "MERGED")
    failed = [o for o in outcomes if o.action in ("PARTIAL", "tool_error", "errored")]
    print(f"  -> {merged} merged, {len({o.pr for o in outcomes})} considered")
    return 1 if failed else spent_exit(outcomes)


def _gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    """One ``gh`` call; a READ that GitHub or the network dropped is asked again, a write never is."""
    argv = ["gh", *args]
    return gh_read_retry.ask(argv, lambda bound: _run(argv) if bound is None else _run(argv, timeout=bound))


def _last_nonempty_line(combined: str, *, max_len: int, skip: Callable[[str], bool] | None = None) -> str:
    """The LAST non-blank line of ``combined``, truncated to ``max_len``.

    A head-truncated blob hides the diagnostic on a multi-line traceback: the
    first line of ``Traceback (most recent call last):`` carries no cause, and
    the cause is always further down. The last line is the one line a
    traceback (and most CLI error output) guarantees carries the message.

    ``skip``, when given, drops lines the wrapper prints purely as EVIDENCE
    before picking the last one, so a trailing advisory line does not stand in
    for a reason that never printed. If every line is skippable, the unfiltered
    last line is still returned: some text beats ``"<silent>"``.
    """
    candidates = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    if skip is not None:
        filtered = [ln for ln in candidates if not skip(ln)]
        if filtered:
            candidates = filtered
    tail = candidates[-1:] or ["<silent>"]
    return tail[0][:max_len]
