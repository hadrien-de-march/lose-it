#!/usr/bin/env python3
"""Which merge SHAs a COMPLETED Main CI run has already verified — at sweep scale.

The reconciliation sweep (``main_ci_batch_reconcile.py``) asks one question
for every merge in its window: does a completed, job-bearing run whose head
DESCENDS from this merge already exist? ``main_ci_ledger.verdict_runs``
answers it, but eagerly: one ``gh`` job read for every completed row that
covers ANY candidate, and up to three git calls per (row x candidate) pair.
The donor measured that at 50 rows x 318 merges in a 48 h window: well past
the sweep's own time budget on its own.

So this module answers the SAME question lazily and from fewer probes:

* :class:`AncestryCache` gives ``main_ci_slot_git.covers``' three-valued
  answers from ONE ``git rev-list <head>`` per run head (``sha`` is an
  ancestor-or-self of ``head`` exactly when it is in that listing — the
  definition ``merge-base --is-ancestor`` tests), and primes object existence
  for many SHAs with ONE ``git cat-file --batch-check``.
* :func:`make_verdict_covers` lists completed rows once, walks them newest
  first per asked SHA, stops at the first covering row that verified
  something (``main_ci_ledger.verdict_run_of``), and memoises each run's job
  read.

A git FAILURE raises ``GitProbeError`` and is never read as "not covering";
a missing object is ``None`` (unprovable), never ``False``.

Ported from the donor's ``main_ci_merge_reconcile.py`` (split on the
400-line cap) by the porting program in
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_merge_reconcile.py
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_ledger import verdict_run_of  # noqa: E402
from main_ci_ledger_resolve import fetch_for_ancestry  # noqa: E402
from main_ci_slot import VERDICT_CONCLUSIONS, completed_rows  # noqa: E402
from main_ci_slot_git import GitProbeError, covers, git, object_exists  # noqa: E402
from main_ci_slot_run import Run  # noqa: E402

_FULL_SHA_LEN = 40


class AncestryCache:
    """``covers`` with the SAME answers, memoised for a sweep over many SHAs."""

    def __init__(self) -> None:
        self._exists: dict[str, bool] = {}
        self._ancestors: dict[str, frozenset[str]] = {}

    def prime(self, repo_root: Path, revs: Sequence[str]) -> list[str]:
        """Answer existence for every full SHA in ``revs`` with ONE batch
        ``cat-file`` and return the MISSING ones. A non-zero exit is a git
        FAILURE (raised), never "missing"; a reply line this does not
        recognise leaves that rev to the per-rev ``object_exists`` probe."""
        wanted = sorted({rev for rev in revs if len(rev) == _FULL_SHA_LEN and rev not in self._exists})
        if not wanted:
            return []
        args = ["cat-file", "--batch-check=%(objectname) %(objecttype)"]
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            input="".join(f"{rev}^{{commit}}\n" for rev in wanted),
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            raise GitProbeError(args, proc.returncode, proc.stderr or "")
        missing: list[str] = []
        for rev, line in zip(wanted, proc.stdout.splitlines(), strict=False):
            fields = line.split()
            if fields == [rev, "commit"]:
                self._exists[rev] = True
            elif fields == [f"{rev}^{{commit}}", "missing"]:
                self._exists[rev] = False
                missing.append(rev)
        return missing

    def forget(self, revs: Sequence[str]) -> None:
        """Drop memoised existence answers (a fetch may have changed them)."""
        for rev in revs:
            self._exists.pop(rev, None)

    def _object_exists(self, repo_root: Path, rev: str) -> bool:
        if rev not in self._exists:
            self._exists[rev] = object_exists(repo_root, rev)
        return self._exists[rev]

    def _ancestors_of(self, repo_root: Path, head: str) -> frozenset[str]:
        if head not in self._ancestors:
            args = ["rev-list", head]
            proc = git(repo_root, args)
            if proc.returncode != 0:
                raise GitProbeError(args, proc.returncode, proc.stderr or "")
            self._ancestors[head] = frozenset(proc.stdout.split())
        return self._ancestors[head]

    def covers(self, sha: str, run_head: str, repo_root: Path) -> bool | None:
        if not sha or not run_head:
            return None
        if sha == run_head:
            return True
        if len(sha) != _FULL_SHA_LEN or len(run_head) != _FULL_SHA_LEN:
            return covers(sha, run_head, repo_root)
        for candidate in (sha, run_head):
            if not self._object_exists(repo_root, candidate):
                return None
        return sha in self._ancestors_of(repo_root, run_head)


def _primed_cache(repo_root: Path, candidate_shas: Sequence[str]) -> AncestryCache:
    """A cache with every candidate's existence known, fetching ``origin/main``
    first when any is missing — ``verdict_runs``' own fetch step."""
    cache = AncestryCache()
    missing = cache.prime(repo_root, candidate_shas)
    if missing:
        fetch_for_ancestry(repo_root, missing)
        cache.forget(missing)
        cache.prime(repo_root, missing)
    return cache


def make_verdict_covers(repo_root: Path, candidate_shas: Sequence[str]) -> Callable[[str], bool]:
    """A ``verdict_covers(sha)`` reader answered LAZILY per SHA, with the
    answer ``main_ci_ledger.verdict_runs`` would give. Raises ``ProbeError``
    when the completed-run listing itself cannot be read."""
    cache = _primed_cache(repo_root, candidate_shas)
    rows = [row for row in completed_rows() if str(row.get("conclusion") or "") in VERDICT_CONCLUSIONS]
    cache.prime(repo_root, [str(row.get("headSha") or "") for row in rows])
    verified: dict[int, Run | None] = {}

    def _verified(row: dict[str, object]) -> Run | None:
        run_id = int(str(row["databaseId"]))
        if run_id not in verified:
            verified[run_id] = verdict_run_of(row)
        return verified[run_id]

    def _covers(sha: str) -> bool:
        for row in rows:
            if cache.covers(sha, str(row.get("headSha") or ""), repo_root) is True and _verified(row) is not None:
                return True
        return False

    return _covers
