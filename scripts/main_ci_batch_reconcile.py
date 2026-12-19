#!/usr/bin/env python3
"""The merge-reconciliation SWEEPS the batch CLI runs (``reconcile-merges``).

A merge made from the GitHub UI never runs ``dispatch-or-defer``, so its Main
CI obligation would never reach the batch ledger. Two sweeps close that hole,
both deciding with ``main_ci_merge_reconcile.judge_pr`` and both only ever
WRITING THE LEDGER — they dispatch nothing; the existing flush/converger
discharges what they ledger:

* :func:`account_for_ui_merges` — a short fixed window (default 3 h) swept at
  the START of every ``dispatch-or-defer``, inside the same lock hold. It is a
  SWEEP, never a precondition: a failure is logged LOUDLY and swallowed, so it
  can never stop the calling merge's own SHA from being ledgered.
* :func:`account_for_ui_merges_incremental` — the standalone
  ``reconcile-merges`` subcommand (meant for a periodic tick), bounded by a
  persisted high-water mark (``main_ci_merge_hwm.py``) and advanced PR BY PR,
  oldest first, so a killed run keeps its progress. It asks the three
  "accounted for" questions cheapest first — already ledgered, covered by a
  completed run (answered locally, ``main_ci_merge_coverage.py``), then a
  successful test-aggregate check-run (one ``gh api`` read) — because the
  donor measured 294 of 311 merges lacking a green aggregate check while
  nearly all were covered.

Ported from the donor's ``main_ci_batch.py`` reconcile half by the porting
program in
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_merge_reconcile.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_batch  # noqa: E402
from main_ci_gh import ProbeError  # noqa: E402
from main_ci_ledger import read_ledger  # noqa: E402
from main_ci_merge_coverage import make_verdict_covers  # noqa: E402
from main_ci_merge_hwm import (  # noqa: E402
    HighWaterMark,
    HighWaterMarkError,
    iso_timestamp,
    read_high_water_mark,
    reconcile_window,
)
from main_ci_merge_listing import list_recently_merged, list_recently_merged_since  # noqa: E402
from main_ci_merge_reconcile import (  # noqa: E402
    MergedPR,
    MergeListError,
    OwedMerge,
    default_ci_passed,
    judge_pr,
    oldest_first_unique,
    owed_merge_shas,
)
from main_ci_slot import log  # noqa: E402
from main_ci_slot_git import GitProbeError  # noqa: E402

_RETRY = "    python3 scripts/main_ci_batch_cli.py reconcile-merges"


def never_covers(_sha: str) -> bool:
    """A ``verdict_covers`` that answers "not covered" — for an empty window,
    and for ``judge_pr`` once coverage has already been asked and answered."""
    return False


class CoverageReader:
    """``verdict_covers(sha)``, plus whether it is DEGRADED: built from a failed
    run listing, so it covers nothing and every merge is ledgered defensively."""

    def __init__(self, covers: Callable[[str], bool], *, degraded: bool) -> None:
        self._covers = covers
        self.degraded = degraded

    def __call__(self, sha: str) -> bool:
        return self._covers(sha)


def reconcile_verdict_covers(repo_root: Path, candidates: Sequence[str]) -> CoverageReader:
    """The coverage reader, or — when the completed-run listing is unreadable —
    a DEGRADED one that covers NOTHING, having said so: every un-accounted SHA
    is then ledgered defensively rather than risk skipping one."""
    if not candidates:
        return CoverageReader(never_covers, degraded=False)
    try:
        return CoverageReader(make_verdict_covers(repo_root, candidates), degraded=False)
    except ProbeError as exc:
        log(f"ERROR — could not read completed Main CI runs to check merge coverage: {exc}")
        log("  Ledgering every un-accounted merge SHA defensively rather than risking a skip.")
        return CoverageReader(never_covers, degraded=True)


def read_failed(reader: CoverageReader, owed: Sequence[OwedMerge]) -> bool:
    """Did a READ fail during the sweep (the run listing, or any check-run list)?

    Defensive ledgering keeps every such merge safe, but the sweep must not
    then report success: a degraded read that exits 0 is a failure nobody
    sees (review MEDIUM on #2307)."""
    unreadable = [entry.pr_number for entry in owed if entry.unreadable]
    if not reader.degraded and not unreadable:
        return False
    log("ERROR — the sweep ledgered defensively because a read failed (see above); it reports NOT fully")
    log(f"  accounted so the failure is visible. Unreadable check-runs: {unreadable or 'none'}.")
    return True


def record_owed(owed: Sequence[OwedMerge], ledger: Path) -> tuple[int, tuple[OwedMerge, ...]]:
    """Ledger every OWED merge; return ``(recorded, entries whose write FAILED)``
    so "nothing was owed" is never confused with "owed but unrecordable"."""
    recorded = 0
    failed: list[OwedMerge] = []
    for entry in owed:
        log(f"reconcile-merges: merge PR #{entry.pr_number} ({entry.sha}) owes a Main CI verdict — {entry.reason}.")
        if main_ci_batch._record(entry.sha, ledger):
            recorded += 1
        else:
            failed.append(entry)
    return recorded, tuple(failed)


def report_record_outcome(recorded: int, failed: Sequence[OwedMerge]) -> None:
    if failed:
        log(f"ERROR — {len(failed)} owed merge SHA(s) could NOT be recorded in the ledger:")
        for entry in failed:
            log(f"  PR #{entry.pr_number} ({entry.sha}) — still UNTRACKED for verification")
        return
    if recorded:
        log(f"reconcile-merges: ledgered {recorded} previously-unaccounted merge SHA(s).")
    else:
        log("reconcile-merges: every merge in the window is already accounted for.")


def account_for_ui_merges(ledger: Path, repo_root: Path, since_hours: int) -> tuple[int, bool]:
    """Sweep the last ``since_hours`` and ledger every owed, un-accounted merge.

    Returns ``(newly ledgered, fully accounted for)``. NEVER raises for a
    listing, ``gh`` or git failure: ``dispatch-or-defer`` runs this BEFORE
    ledgering its own merge, and an escaping probe error used to skip that
    ledgering entirely (review HIGH on #2307). It is logged and the sweep
    reports ``False``.
    """
    log(f"reconcile-merges: sweeping PRs merged in the last {since_hours}h.")
    try:
        merged = list_recently_merged(since_hours)
    except MergeListError as exc:
        log(f"ERROR — could not list PRs merged in the last {since_hours}h: {exc}")
        log("  Merges in this window may be missing their Main CI mitigation. Retry:")
        log(_RETRY)
        return 0, False
    if not merged:
        log(f"reconcile-merges: no PRs merged in the last {since_hours}h.")
        return 0, True
    try:
        return _ledger_owed(merged, ledger, repo_root)
    except (GitProbeError, ProbeError) as exc:
        log(f"ERROR — judging the merges of the last {since_hours}h failed: {exc}")
        log("  Merges in this window may be missing their Main CI mitigation. Retry:")
        log(_RETRY)
        return 0, False


def _ledger_owed(merged: Sequence[MergedPR], ledger: Path, repo_root: Path) -> tuple[int, bool]:
    pending = read_ledger(ledger)
    candidates = [pr.merge_sha for pr in merged if pr.merge_sha and pr.merge_sha not in pending]
    reader = reconcile_verdict_covers(repo_root, candidates)
    owed = owed_merge_shas(merged, pending, default_ci_passed, reader)
    recorded, failed = record_owed(owed, ledger)
    report_record_outcome(recorded, failed)
    return recorded, not failed and not read_failed(reader, owed)


def load_reconcile_window(hwm_path: Path, since_hours: int) -> tuple[dt.datetime | None, dt.datetime] | None:
    """``(mark, floor)``, or ``None`` having refused an unreadable mark — never
    read as "no mark, sweep everything"."""
    try:
        hwm = read_high_water_mark(hwm_path)
    except HighWaterMarkError as exc:
        log(f"ERROR — {exc}")
        log(f"  Refusing to guess a window: fix or remove {hwm_path} once you know why it is unreadable")
        log(f"  (removing it re-sweeps the full {since_hours}h), then:")
        log(_RETRY)
        return None
    floor = reconcile_window(since_hours, hwm)
    if hwm is None:
        log(f"reconcile-merges: no high-water mark at {hwm_path} — first run, sweeping {since_hours}h.")
    else:
        log(f"reconcile-merges: high-water mark {hwm_path} = {iso_timestamp(hwm)}; "
            f"sweeping merges since {iso_timestamp(floor)}.")
    return hwm, floor


def _list_merged_since_or_none(floor: dt.datetime) -> list[MergedPR] | None:
    try:
        return list_recently_merged_since(floor)
    except MergeListError as exc:
        log(f"ERROR — could not list PRs merged since {iso_timestamp(floor)}: {exc}")
        log("  Merges in this window may be missing their Main CI mitigation. Retry:")
        log(_RETRY)
        return None


def sweep_ordered_merges(
    ordered: Sequence[MergedPR],
    ledgered: set[str],
    verdict_covers: Callable[[str], bool],
    ledger: Path,
    mark: HighWaterMark,
) -> tuple[int, list[OwedMerge], list[OwedMerge]]:
    """Judge and ledger each PR oldest first, advancing ``mark`` past each one
    settled — and stopping it for good (never skipping a hole) at the first PR
    it cannot account for. Returns ``(recorded, write failures, every owed)``."""
    recorded = 0
    failed: list[OwedMerge] = []
    owed_all: list[OwedMerge] = []
    advancing = True
    for pr in ordered:
        owed: OwedMerge | None = None
        if pr.merge_sha not in ledgered and not verdict_covers(pr.merge_sha):
            # Coverage is answered (no), so judge_pr is left only the check-run read.
            owed = judge_pr(pr, ledgered, default_ci_passed, never_covers)
        if owed is not None:
            owed_all.append(owed)
            count, write_failed = record_owed((owed,), ledger)
            recorded += count
            failed.extend(write_failed)
            if write_failed:
                advancing = False
            else:
                ledgered.add(owed.sha)
        if advancing:
            advancing = mark.advance(pr)
    return recorded, failed, owed_all


def account_for_ui_merges_incremental(
    ledger: Path, hwm_path: Path, repo_root: Path, since_hours: int
) -> tuple[int, bool]:
    """The ``reconcile-merges`` sweep: same decision, bounded by the persisted
    mark. ``fully accounted for`` is ``False`` whenever the mark stopped short
    for ANY reason — a write failure or an unparseable ``mergedAt`` alike."""
    window = load_reconcile_window(hwm_path, since_hours)
    if window is None:
        return 0, False
    hwm, floor = window
    merged = _list_merged_since_or_none(floor)
    if merged is None:
        return 0, False
    if not merged:
        log(f"reconcile-merges: no PRs merged since {iso_timestamp(floor)}.")
        return 0, True
    ordered = oldest_first_unique(merged)
    ledgered = set(read_ledger(ledger))
    unledgered = [pr.merge_sha for pr in ordered if pr.merge_sha not in ledgered]
    log(f"reconcile-merges: {len(ordered)} merge(s) in the window, {len(unledgered)} not yet ledgered.")
    reader = reconcile_verdict_covers(repo_root, unledgered)
    mark = HighWaterMark(hwm_path, hwm)
    recorded, failed, owed = sweep_ordered_merges(ordered, ledgered, reader, ledger, mark)
    report_record_outcome(recorded, failed)
    if mark.current is not None:
        log(f"reconcile-merges: high-water mark {hwm_path} is at {iso_timestamp(mark.current)}.")
    degraded = read_failed(reader, owed)
    return recorded, not failed and not degraded and not mark.write_failed and mark.stalled_on is None


def cmd_reconcile_merges(args: argparse.Namespace) -> int:
    """Ledger every un-accounted merge SHA in the window; dispatch NOTHING."""
    _recorded, ok = account_for_ui_merges_incremental(args.ledger, args.hwm, args.repo_root, args.since_hours)
    return main_ci_batch.RC_OK if ok else main_ci_batch.RC_UNACCOUNTED
