#!/usr/bin/env python3
"""The base the static preflight measures against: the PR's own base, held in a PER-WORKTREE ref.

Ported from lose-it `scripts/pr_push_preflight_base.py` (origin/main 704a013), narrowed to what the
preflight needs. The pushed branch is the worktree's current branch; its open PR's base comes from REST
`pulls?head=<owner>:<branch>&state=open` (ETag-cached, :mod:`_gh_rest_etag_cache`), else the base the branch declares
(`git config branch.<branch>.hstack-pr-base`), else `main`. REST, not `gh pr list --head`: on 2026-12-15 GitHub's
GraphQL burst limit refused gh's `PullRequestList` query, so every push failed "cannot establish the PR base", while
REST kept answering and 4,583 of 5,000 GraphQL points were left (hstack#6502, item 4).

The base lands in ONE fixed ref, `refs/worktree/hstack-preflight-base`, never in `refs/remotes/origin/<base>`.
Every linked worktree shares one ref store, so two agents pushing at once both took `refs/remotes/origin/main.lock`
and the loser's push was refused ("cannot lock ref"). `refs/worktree/*` is private to each worktree
(git-worktree(1)), and `--refmap=` stops git's opportunistic update of the shared remote-tracking ref, so no other
process holds the ref this fetch writes. A worktree therefore never measures against another one's base.

The ref then moves back to the commit where HEAD left that base. CI judges the merge of the branch with its base, so
what the base changed since is never the branch's own; measured against the base's tip, a test patch the base had just
dropped read as added by every older branch, and each of those pushes was refused (2026-12-23).

A base that cannot be read or fetched (no `gh`, offline, a deleted base) is NEVER a silent pass: the answer is
`origin/main`, the preflight's old behaviour, with a WARNING naming the cause on stderr.

When the network or a GitHub limit is the cause (:class:`BaseUnanswered`), the fetch is tried again, and `origin/main`
then stands in. A check that PASSES against it is taken: a branch adds no less to `main` than to its own base. One that
FAILS may only see what the real base already holds: the preflight exits :data:`NOT_JUDGED`, `pr-push.sh` 75 (retry).
"""

from __future__ import annotations

import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from _gh_rest_etag_cache import RestUnavailable, Runner, get_all

REMOTE = "origin"
DEFAULT_BASE = "origin/main"
FALLBACK_BRANCH = "main"
#: Private to each worktree (git-worktree(1)); ONE fixed name so a deleted base never blocks a later one.
WORKTREE_REF = "refs/worktree/hstack-preflight-base"
#: `git config branch.<branch>.<this>`: the base a branch with no open PR yet declares.
DECLARED_BASE_KEY = "hstack-pr-base"
GH_TIMEOUT_SECONDS = 60
FETCH_TIMEOUT_SECONDS = 120
#: The waits before a fetch the network dropped is tried again; short, because the push holds a place of the push lane.
FETCH_RETRY_SECONDS = (5.0, 15.0)
#: The preflight's exit when its only failures were measured against a stand-in base.
NOT_JUDGED = 6
#: Lowercased words of a network that did not answer (curl, git, gh), of GitHub's limits and of the gh quota floor. A
#: refusal (auth, another HTTP status, a deleted branch) carries none of them.
UNANSWERED_MARKERS = (
    "timeoutexpired", "could not resolve host", "connection timed out", "operation timed out", "connection reset",
    "connection refused", "network is unreachable", "the remote end hung up unexpectedly", "early eof", "i/o timeout",
    "tls handshake timeout", "rate limit", "hstack/gh: quota floor",
)


class BaseUnreadable(RuntimeError):
    """The PR base could not be read or fetched; the message names the step and the cause."""


class BaseUnanswered(BaseUnreadable):
    """The network or a GitHub limit gave no answer: it says nothing about the push."""


@dataclass(frozen=True)
class PushBase:
    """What the preflight measures against; ``unanswered`` says why ``ref`` only stands in for the PR's base."""

    ref: str
    unanswered: str = ""


def _unreadable(message: str) -> BaseUnreadable:
    lowered = message.lower()
    return (BaseUnanswered if any(marker in lowered for marker in UNANSWERED_MARKERS) else BaseUnreadable)(message)


def _run(argv: list[str], repo_root: Path, timeout: int) -> str:
    try:
        proc = subprocess.run(argv, cwd=str(repo_root), capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _unreadable(f"`{' '.join(argv[:3])}` could not run: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise _unreadable(f"`{' '.join(argv[:3])}` exited {proc.returncode}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def current_branch(repo_root: Path) -> str:
    """The checked-out branch; a detached HEAD is unreadable (there is no PR to name)."""
    return _run(["git", "symbolic-ref", "--short", "HEAD"], repo_root, FETCH_TIMEOUT_SECONDS)


def _gh_in(repo_root: Path) -> Runner:
    """A ``gh`` runner in *repo_root*, where gh fills ``{owner}``/``{repo}`` from the checkout's remote."""
    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(argv, cwd=str(repo_root), capture_output=True, text=True, check=False,
                                  timeout=GH_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RestUnavailable(f"`{' '.join(argv[:3])}` could not run: {type(exc).__name__}: {exc}") from exc
    return run


def open_pulls(repo_root: Path, branch: str) -> list[object]:
    """The open PRs whose head is *branch* of this repository's owner, over REST; a failed read is BaseUnreadable."""
    head = urllib.parse.quote(branch, safe="")
    try:
        return get_all(f"repos/{{owner}}/{{repo}}/pulls?head={{owner}}:{head}&state=open", run=_gh_in(repo_root))
    except RestUnavailable as exc:
        raise _unreadable(f"the open PR of branch {branch!r} could not be read over REST: {exc}") from exc


def _row_base(row: object) -> str:
    base = row.get("base") if isinstance(row, dict) else None
    ref = base.get("ref") if isinstance(base, dict) else None
    if not isinstance(ref, str) or not ref:
        raise BaseUnreadable(f"an open PR row carries no base.ref: {str(row)[:200]}")
    return ref


def base_branch(repo_root: Path, branch: str, local: str = "") -> str:
    """The base branch name of `branch`'s PR: the open PR's, else the declared one, else `main`.

    `local` is the checked-out branch when the push sends it under another name: its declaration counts after
    `branch`'s own."""
    bases = sorted({_row_base(row) for row in open_pulls(repo_root, branch)})
    if len(bases) > 1:
        raise BaseUnreadable(f"branch {branch!r} has open PRs with different bases {bases}")
    if bases:
        return bases[0]
    for name in filter(None, (branch, local)):
        probe = subprocess.run(["git", "config", "--get", f"branch.{name}.{DECLARED_BASE_KEY}"], cwd=str(repo_root),
                               capture_output=True, text=True, check=False)
        if probe.returncode not in (0, 1):  # 1 is git's answer for a key that is not set
            raise BaseUnreadable(f"`git config --get branch.{name}.{DECLARED_BASE_KEY}` exited {probe.returncode} in "
                                 f"{repo_root}: {probe.stderr.strip()}")
        if probe.stdout.strip():
            return probe.stdout.strip()
    return FALLBACK_BRANCH


def fetch_base(repo_root: Path, base: str) -> str:
    """Fetch `origin/<base>` fresh into the worktree-private ref and return that ref's name."""
    _run(["git", "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", REMOTE,
          f"+refs/heads/{base}:{WORKTREE_REF}"], repo_root, FETCH_TIMEOUT_SECONDS)
    return WORKTREE_REF


def _to_fork_point(repo_root: Path, ref: str) -> str:
    """Move the worktree-private `ref` back to the commit where HEAD left it; with none, its tip and a WARNING."""
    try:
        fork = _run(["git", "merge-base", ref, "HEAD"], repo_root, FETCH_TIMEOUT_SECONDS)
        _run(["git", "update-ref", ref, fork], repo_root, FETCH_TIMEOUT_SECONDS)
    except BaseUnreadable as exc:
        print(f"static-preflight: WARNING no commit where HEAD left its base could be read ({exc}); measuring against "
              "the base's newest commit", file=sys.stderr)
    return ref


def _fetch_patiently(repo_root: Path, base: str, sleep: Callable[[float], None]) -> str:
    """:func:`fetch_base`, tried again after each :data:`FETCH_RETRY_SECONDS` wait while the network gives no answer."""
    for wait in FETCH_RETRY_SECONDS:
        try:
            return fetch_base(repo_root, base)
        except BaseUnanswered as exc:
            print(f"static-preflight: WARNING the PR base was not fetched ({exc}); trying again in {wait:.0f} s",
                  file=sys.stderr)
            sleep(wait)
    return fetch_base(repo_root, base)


def resolve_push_base(repo_root: Path, sleep: Callable[[float], None] = time.sleep) -> PushBase:
    """:func:`resolve_base` with a patient fetch; :attr:`PushBase.unanswered` is set when the network or a GitHub limit
    hid the base."""
    try:
        base = base_branch(repo_root, current_branch(repo_root))
        return PushBase(_to_fork_point(repo_root, _fetch_patiently(repo_root, base, sleep)))
    except (BaseUnreadable, ValueError) as exc:
        print(f"static-preflight: WARNING the PR base could not be read ({exc}); measuring against {DEFAULT_BASE}",
              file=sys.stderr)
        return PushBase(DEFAULT_BASE, str(exc) if isinstance(exc, BaseUnanswered) else "")


def preflight_exit(base: PushBase, failed: list[str], silent: list[str], measured: Collection[str]) -> int:
    """The preflight's exit: 0, 1 (refused), or :data:`NOT_JUDGED` when only a stand-in base made it fail."""
    if failed and not silent and base.unanswered and set(failed) <= set(measured):
        print(f"static-preflight: NOT JUDGED: {', '.join(failed)} failed against {base.ref}, which only stands in for "
              f"the PR base nobody could read ({base.unanswered}); push again once it can be read")
        return NOT_JUDGED
    return 1 if failed or silent else 0


def resolve_base(repo_root: Path) -> str:
    """The ref the preflight measures against: where HEAD left its PR's base, or `origin/main` with a WARNING."""
    try:
        return _to_fork_point(repo_root, fetch_base(repo_root, base_branch(repo_root, current_branch(repo_root))))
    except (BaseUnreadable, ValueError) as exc:
        print(f"static-preflight: WARNING the PR base could not be read ({exc}); measuring against {DEFAULT_BASE}",
              file=sys.stderr)
        return DEFAULT_BASE
