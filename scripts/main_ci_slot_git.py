#!/usr/bin/env python3
"""Does a Main CI run COVER a SHA? Local git ancestry for the ONE full-run slot.

A run speaks for its own head and that head's ancestors and nothing else, so
coverage is ``git merge-base --is-ancestor``. Coverage says WHICH SHAs a run
speaks for, never that it has spoken — its verdict is the other half, read from
``main_ci_slot``.

Three answers are kept apart and never collapsed into one another:

  * covered / not covered — ``--is-ancestor``'s two documented exits, 0 and 1,
    where a "not covered" also needs FULL history (a shallow boundary is a
    root to git, so a missing ancestry there is absent history, not proof);
  * UNPROVABLE (``None``) — an object PROVABLY missing locally, which is git's
    one exact missing-object fatal for that rev and nothing else on stderr;
  * git could not answer — any other exit or accompaniment (a broken alternate,
    corruption, permissions, an ownership check) raises :class:`GitProbeError`,
    never "missing" and never "not covering".

MEMOISED PROCESS-WIDE, definitive answers only. One ledger flush asks the same
``(sha, run_head)`` question from several call sites, once per pending SHA per
completed run (the donor measured a converger holding the host-wide lock 40+
minutes re-deriving identical answers, QuantTradingPoule#10926). Two commits
that both exist have a FIXED ancestry, so ``is_ancestor``'s True and its
full-history False are remembered — for full 40-hex SHAs only, never a ref
that can move — keyed by ``(repo_root, sha, run_head)`` so two checkouts never
answer for each other; ``object_exists`` remembers only
True — an absent object can be FETCHED later. A :class:`GitProbeError` and a
shallow-history "no" are never remembered. :func:`clear_probe_caches` resets
both, for a test that rewrites a repository in place.

Split from ``main_ci_slot.py`` (the ``gh`` half) so each stays under the size
cap. Ported from the porting program's donor by Prompt 13 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_slot_read.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

#: Every fetch that writes the shared remote-tracking refs runs through it (hstack#5742).
FETCH_HELPER = Path(__file__).resolve().parent / "git_fetch_locked.py"

#: The fatal ``git cat-file -e <rev>^{commit}`` prints for a rev that does not
#: resolve to a commit. It shares exit 128 with "not a git repository",
#: permission-denied and corruption, so only the exact stderr separates them.
_MISSING_OBJECT_MARKER = "Not a valid object name"

#: Only a full commit SHA names a FIXED commit: a ref (``origin/main``,
#: ``FETCH_HEAD``) or an abbreviation can move, so an answer about one is never remembered.
_FULL_SHA = re.compile(r"\A[0-9a-f]{40}\Z")
#: ``(repo_root, sha, run_head)`` -> a DEFINITIVE ``--is-ancestor`` answer.
_ANCESTRY_CACHE: dict[tuple[str, str, str], bool] = {}
#: ``(repo_root, rev)`` of every rev PROVEN to resolve to a commit.
_OBJECT_EXISTS_CACHE: set[tuple[str, str]] = set()


def clear_probe_caches() -> None:
    """Forget every memoised answer (a repository rewritten in place, a test)."""
    _ANCESTRY_CACHE.clear()
    _OBJECT_EXISTS_CACHE.clear()


class GitProbeError(RuntimeError):
    """A git call exited for a reason OTHER than the answer it exists to give."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        self.git_args = list(args)
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(
            f"`git {' '.join(self.git_args)}` exited {returncode} and could not answer: "
            f"{stderr.strip() or '<no stderr>'}"
        )


def git(repo_root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """``git -C <repo_root> <args>``; the caller classifies the exit."""
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)


def fetch_locked(repo_root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """``git -C <repo_root> fetch <args>`` under the clone's host fetch lock, retrying only a lost
    ref-lock race; git's own exit code and stderr otherwise (``git_fetch_locked.py``)."""
    return subprocess.run([sys.executable, str(FETCH_HELPER), "-C", str(repo_root), "fetch", *args],
                          capture_output=True, text=True)


def fetched_tip(repo_root: Path, branch: str) -> str:
    """``origin/<branch>`` as this checkout sees it, after a fetch."""
    fetch_args = ["fetch", "origin", branch]
    fetch = fetch_locked(repo_root, fetch_args[1:])
    if fetch.returncode != 0:
        raise GitProbeError(fetch_args, fetch.returncode, fetch.stderr or "")
    rev_args = ["rev-parse", "FETCH_HEAD"]
    rev = git(repo_root, rev_args)
    if rev.returncode != 0 or not rev.stdout.strip():
        raise GitProbeError(rev_args, rev.returncode, rev.stderr or "<no FETCH_HEAD>")
    return rev.stdout.strip()


def object_exists(repo_root: Path, rev: str) -> bool:
    """Does ``rev`` resolve to a commit? ``False`` = provably missing.

    Missing is ONE exact stderr line: git's own fatal for THIS rev and nothing
    else. Measured (git 2.x): a broken alternate prints its own errors before
    that same fatal, and a tree prints ``expected commit type`` before it, all
    with exit 128 — and with a broken alternate a PRESENT commit even exits 0
    beside its error. Any accompaniment is a store git could not read, so it
    raises :class:`GitProbeError` rather than reading as absence or presence.
    """
    key = (str(repo_root), rev)
    if key in _OBJECT_EXISTS_CACHE:
        return True
    args = ["cat-file", "-e", f"{rev}^{{commit}}"]
    proc = git(repo_root, args)
    lines = [line for line in (proc.stderr or "").splitlines() if line.strip()]
    if proc.returncode == 0 and not lines:
        if _FULL_SHA.fullmatch(rev):
            _OBJECT_EXISTS_CACHE.add(key)
        return True
    if proc.returncode == 128 and lines == [f"fatal: {_MISSING_OBJECT_MARKER} {rev}^{{commit}}"]:
        return False
    raise GitProbeError(args, proc.returncode, proc.stderr or "")


def is_ancestor(repo_root: Path, sha: str, run_head: str) -> bool:
    """``git merge-base --is-ancestor``: exit 0 is yes; exit 1 is no ONLY in full history.

    Git treats a shallow boundary as a root, so in a shallow repository exit 1
    may be history that is simply absent. Measured on a real parent/child pair
    with both objects present: once the child is marked shallow, the parent
    reads "not an ancestor". A negative answer there is unproven and raises; a
    positive one found a real path and stands. Any other exit raises too.
    """
    key = (str(repo_root), sha, run_head)
    if key in _ANCESTRY_CACHE:
        return _ANCESTRY_CACHE[key]
    args = ["merge-base", "--is-ancestor", sha, run_head]
    proc = git(repo_root, args)
    if (proc.stderr or "").strip():
        # The probe is SILENT when healthy: an answer given beside an error (a
        # broken alternate, a corrupt pack) is not an answer.
        raise GitProbeError(args, proc.returncode, proc.stderr)
    if proc.returncode == 0 or (proc.returncode == 1 and not _is_shallow(repo_root)):
        if _FULL_SHA.fullmatch(sha) and _FULL_SHA.fullmatch(run_head):
            _ANCESTRY_CACHE[key] = proc.returncode == 0
        return proc.returncode == 0
    if proc.returncode == 1:
        raise GitProbeError(
            args, 1,
            f"{repo_root} is a SHALLOW repository, so {sha} may be an ancestor of {run_head} beyond "
            f"the shallow boundary; fetch full history to answer",
        )
    raise GitProbeError(args, proc.returncode, proc.stderr or "")


def _is_shallow(repo_root: Path) -> bool:
    """``git rev-parse --is-shallow-repository``, read as exactly ``true`` or ``false``."""
    args = ["rev-parse", "--is-shallow-repository"]
    proc = git(repo_root, args)
    answer = proc.stdout.strip()
    if proc.returncode != 0 or (proc.stderr or "").strip() or answer not in ("true", "false"):
        raise GitProbeError(args, proc.returncode, proc.stderr or f"unexpected answer {answer!r}")
    return answer == "true"


def covers(sha: str, run_head: str, repo_root: Path) -> bool | None:
    """Is ``sha`` an ancestor of ``run_head``? ``None`` = unprovable locally.

    :class:`GitProbeError` is deliberately not caught: "git could not answer"
    must reach the caller's decision as a refusal, never as "unprovable".
    """
    if not sha or not run_head:
        return None
    if sha == run_head:
        # The ordinary case — a run stamped with the very tip being discharged —
        # needs no local objects.
        return True
    for candidate in (sha, run_head):
        if not object_exists(repo_root, candidate):
            return None
    return is_ancestor(repo_root, sha, run_head)
