#!/usr/bin/env python3
"""Reconcile merges made OUTSIDE the batch wrapper against the Main CI ledger.

The batch ledger (``main_ci_ledger.py``) exists so every merge whose test
lanes never ran is driven to a Main CI VERDICT. One path writes it:
``main_ci_batch.py dispatch-or-defer``, which a scripted merge calls. A merge
made from the GitHub UI never runs that script, so its obligation would be
silently dropped — nothing ledgers it, nothing converges it, and the merge
stays unverified with no error anywhere.

The obligation is created by the MERGE, not by the wrapper, so it has to be
recorded by something that sees every merge: a RECONCILIATION over ``gh pr
list --state merged``. This module is the deciding half — given the merged
PRs in a window, which merge SHAs OWE a Main CI verdict and are not yet
accounted for. The GitHub reads are injected callables, so the decision is
tested without a subprocess.

A merged PR OWES a verdict when its HEAD carries no successful test-aggregate
check-run. The names are :data:`DEFAULT_CI_CHECK_NAMES` — the same default
``guarded-gh-pr-merge.sh`` uses for its tests-green presence check — and
``MAIN_CI_RECONCILE_CI_CHECK_NAMES`` (comma-separated) overrides them. It is
ACCOUNTED FOR when its merge SHA is already ledgered, or a COMPLETED run with a
real verdict covers it (``main_ci_merge_coverage.py``).

A ``gh`` read failure for one PR is never read as "its tests passed": it is
logged naming the PR and the PR is treated as OWING a verdict — the same safe
direction as the ledger's "unprovable coverage is KEPT".

Split with ``main_ci_merge_listing.py`` (which PRs merged), ``main_ci_merge_
coverage.py`` (which merges a run already verified), ``main_ci_merge_hwm.py``
(the persisted high-water mark) and ``main_ci_batch_reconcile.py`` (the sweep
the CLI runs). Ported from the porting program's donor
``main_ci_merge_reconcile.py``.

Guard test: tests/test_main_ci_merge_reconcile.py
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_slot  # noqa: E402
from main_ci_gh import ProbeError  # noqa: E402
from main_ci_slot import log  # noqa: E402

#: The test-aggregate check-run names a PR's CI publishes — equal to
#: ``guarded-gh-pr-merge.sh``'s default tests-green presence names ("ci,CI gate").
DEFAULT_CI_CHECK_NAMES: tuple[str, ...] = ("ci", "CI gate")
CI_CHECK_NAMES_ENV = "MAIN_CI_RECONCILE_CI_CHECK_NAMES"
#: Only this conclusion means "the tests ran and passed"; neutral/skipped do not.
CI_SUCCESS_CONCLUSION = "success"


class MergeListError(RuntimeError):
    """Listing recently-merged PRs failed — the sweep could not run at all."""


class CheckReadError(RuntimeError):
    """One PR's check-run list could not be read — never read as a green run."""


@dataclasses.dataclass(frozen=True)
class MergedPR:
    """One PR merged into the Main CI branch, reduced to what reconciliation needs."""

    number: int
    #: The commit that landed on the branch — never the PR's own head.
    merge_sha: str
    #: The PR branch's head — what carries the test-aggregate check-run.
    head_sha: str
    merged_at: str


@dataclasses.dataclass(frozen=True)
class OwedMerge:
    """One merge SHA that still owes a Main CI verdict."""

    sha: str
    pr_number: int
    reason: str
    #: Owed only because its check-runs could not be READ — ledgered
    #: defensively, but the sweep that found it must not report success.
    unreadable: bool = False


def ci_check_names() -> tuple[str, ...]:
    """:data:`DEFAULT_CI_CHECK_NAMES`, or the comma-separated override in
    ``MAIN_CI_RECONCILE_CI_CHECK_NAMES``. An override naming nothing is
    refused: it would make every merge read as owing a verdict."""
    raw = os.environ.get(CI_CHECK_NAMES_ENV, "")
    if not raw:
        return DEFAULT_CI_CHECK_NAMES
    names = tuple(name.strip() for name in raw.split(",") if name.strip())
    if not names:
        raise SystemExit(f"main-ci-batch: {CI_CHECK_NAMES_ENV}={raw!r} names no check-run.")
    return names


def judge_pr(
    pr: MergedPR,
    ledgered: set[str],
    ci_passed: Callable[[MergedPR], bool],
    verdict_covers: Callable[[str], bool],
) -> OwedMerge | None:
    """ONE PR's verdict: ``None`` when accounted for, else why it is owed.

    Cheapest first: already ledgered; a successful test-aggregate check-run on
    its head; a completed Main CI run covering its merge SHA. An unreadable
    check list is the one place this fails LOUD — the PR is OWED, never dropped.
    """
    sha = pr.merge_sha
    if sha in ledgered:
        return None
    try:
        passed = ci_passed(pr)
    except CheckReadError as exc:
        log(f"ERROR — could not read the test-aggregate check-runs for PR #{pr.number} "
            f"(head {pr.head_sha}, merge {sha}): {exc}")
        log("  Treating this merge as OWING a Main CI verdict — an unreadable check list is never a green one.")
        return OwedMerge(sha, pr.number, f"CI status unreadable: {exc}", unreadable=True)
    if passed or verdict_covers(sha):
        return None
    return OwedMerge(
        sha, pr.number,
        f"no successful {'/'.join(ci_check_names())} check-run on its head, and no completed "
        "Main CI run has verified its merge SHA",
    )


def owed_merge_shas(
    merged_prs: Sequence[MergedPR],
    ledger: Sequence[str],
    ci_passed: Callable[[MergedPR], bool],
    verdict_covers: Callable[[str], bool],
) -> tuple[OwedMerge, ...]:
    """Which ``merged_prs`` owe a verdict and are not accounted for; each merge SHA judged once."""
    ledgered = set(ledger)
    seen: set[str] = set()
    owed: list[OwedMerge] = []
    for pr in merged_prs:
        if not pr.merge_sha or pr.merge_sha in seen:
            continue
        seen.add(pr.merge_sha)
        entry = judge_pr(pr, ledgered, ci_passed, verdict_covers)
        if entry is not None:
            owed.append(entry)
    return tuple(owed)


def oldest_first_unique(merged_prs: Sequence[MergedPR]) -> list[MergedPR]:
    """Oldest-first by ``merged_at`` (ties by number), each merge SHA once —
    the only order a high-water mark can advance in."""
    seen: set[str] = set()
    out: list[MergedPR] = []
    for pr in sorted(merged_prs, key=lambda pr: (pr.merged_at, pr.number)):
        if pr.merge_sha and pr.merge_sha not in seen:
            seen.add(pr.merge_sha)
            out.append(pr)
    return out


def _check_runs_pages(path: str, raw: str) -> list[object]:
    """``gh api ... --paginate --slurp`` as its PAGES. ``--paginate`` alone
    concatenates one JSON document per page, which one ``json.loads`` cannot
    parse; ``--slurp`` wraps them in one array. Unreadable fails LOUD."""
    try:
        pages: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CheckReadError(f"`gh api {path} --slurp` returned unparseable JSON: {exc}; got {raw[:300]!r}") from exc
    if not isinstance(pages, list):
        raise CheckReadError(f"`gh api {path} --slurp` did not return a JSON array of pages: {pages!r}")
    return pages


def _page_has_successful_ci(path: str, page: object, names: tuple[str, ...]) -> bool:
    runs = page.get("check_runs") if isinstance(page, dict) else None
    if not isinstance(runs, list):
        raise CheckReadError(f"`gh api {path} --slurp` returned a page with no check_runs list: {page!r}")
    return any(
        isinstance(entry, dict) and entry.get("name") in names and entry.get("conclusion") == CI_SUCCESS_CONCLUSION
        for entry in runs
    )


def default_ci_passed(pr: MergedPR) -> bool:
    """Does ``pr``'s head carry a successful test-aggregate check-run, across
    EVERY page of its check-runs? A read failure raises :class:`CheckReadError`."""
    path = f"repos/{{owner}}/{{repo}}/commits/{pr.head_sha}/check-runs"
    try:
        raw = main_ci_slot.gh(["api", path, "--paginate", "--slurp"])
    except ProbeError as exc:
        raise CheckReadError(f"`gh api {path} --paginate --slurp` failed: {exc}") from exc
    names = ci_check_names()
    return any(_page_has_successful_ci(path, page, names) for page in _check_runs_pages(path, raw))
