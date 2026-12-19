#!/usr/bin/env python3
"""The ledger of merges still owing a full Main CI VERDICT, and its discharge.

A focus-waiver merge owes a full Main CI run, and the run that discharges it
is dispatched in a BATCH (``main_ci_batch.py``). Between the merge and that
run's VERDICT, the SHA lives here: one 40-hex SHA per line, appended by
whoever merged, removed only by a COMPLETED, job-bearing run that PROVABLY
covers it.

DISCHARGE ON VERDICT, NEVER ON START. A run whose jobs have MATERIALISED has
merely started — the one-slot ``-full`` concurrency group cancels EXECUTING
runs, so a run that started can still verify nothing. Discharging at start
would delete a covered SHA from the only pending ledger the moment that run
began, and a later flush would report nothing pending while the merge stayed
genuinely unverified. So the ledger records "no run has reached a VERDICT on
this yet", and only two conclusions clear an entry:

  * ``success`` — verified GREEN;
  * ``failure`` — verified RED. Still a real verdict, so the SHA leaves the
    ledger; the caller reports it LOUDLY and exits non-zero, because an
    untested merge that sits red is a defect to fix at once.

``cancelled``, ``skipped``, ``timed_out``, an unfinished run, and any run with
``jobs == 0`` discharge NOTHING, however far they got.

Two further rules are load-bearing:

  * a run discharges the ledger PER SHA, BY ANCESTRY. It verifies its own head
    and that head's ancestors and NOTHING else, so an overlapping merge whose
    newer tip landed while this dispatch was starting SURVIVES instead of
    being declared verified by a run that predates it. "I could not check"
    (objects missing even after a fetch) is likewise KEPT, and named — never
    silently folded into "verified";
  * every read-modify-write happens under the host-wide lock
    (``main_ci_lock.py``) and lands via ``os.replace``. Without the lock,
    ``append_ledger``'s "read, test, append" interleaved with ``discharge``'s
    "read, filter, rewrite": a SHA appended after another process read the
    ledger but before it rewrote was ERASED, and that merge read as no longer
    pending with no run having ever contained it.

The slot-reading half is ``main_ci_slot.py``; the deciding half is
``main_ci_batch.py``, whose ``flush`` subcommand is the ONE caller of
:func:`discharge_verdicts` — the dispatch path deliberately has none. SHA
shape/existence classification is split into ``main_ci_ledger_resolve.py``.

Ported from the porting program's donor ``main_ci_ledger.py`` by Prompt 14 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.
The donor's ``reconcile-merges`` sweep, which ledgers merges made OUTSIDE
``dispatch-or-defer`` (a GitHub-UI merge), was ported after Prompt 14 as its own
change: ``main_ci_merge_reconcile.py`` and ``main_ci_batch_reconcile.py``.

Guard test: tests/test_main_ci_discharge.py
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_ledger_resolve import (  # noqa: E402,F401 — re-exported for main_ci_batch
    FetchOutcome,
    Resolvability,
    classify_resolvability,
    fetch_for_ancestry,
)
from main_ci_lock import batch_lock, slot_lock_dir, write_lines_atomically  # noqa: E402
from main_ci_slot import (  # noqa: E402
    VERDICT_CONCLUSIONS,
    Run,
    completed_rows,
    covers,
    log,
    to_run,
)

__all__ = [
    "Discharge",
    "Verified",
    "append_ledger",
    "classify_resolvability",
    "default_ledger_path",
    "discharge",
    "discharge_verdicts",
    "observe_discharges",
    "read_ledger",
    "refuse_orphans",
    "report_discharge",
    "verdict_run_of",
    "verdict_runs",
]

#: The ledger file's name inside ``main_ci.slot_lock_dir`` — the same
#: host-wide directory the slot lock lives in (see ``main_ci_lock.slot_lock_dir``).
LEDGER_FILE_NAME = "main-ci-batch-pending.txt"
#: Names the ledger file directly, overriding the config-derived default —
#: mirrors ``main_ci_lock.MAIN_CI_SLOT_LOCK`` so a test never touches an
#: operator's real ledger.
LEDGER_ENV = "MAIN_CI_BATCH_LEDGER"


def default_ledger_path(config_path: Path | None) -> Path:
    """``MAIN_CI_BATCH_LEDGER``, else ``<main_ci.slot_lock_dir>/main-ci-batch-pending.txt``."""
    raw = os.environ.get(LEDGER_ENV, "")
    if raw:
        return Path(raw).expanduser()
    if config_path is None:
        raise ValueError(
            f"no Main CI batch ledger is configured: pass the repository's .hstack.yaml (which "
            f"sets `main_ci.slot_lock_dir`) or set {LEDGER_ENV} to an absolute ledger file path."
        )
    return slot_lock_dir(config_path) / LEDGER_FILE_NAME


def read_ledger(path: Path) -> list[str]:
    """Every SHA still owing a VERDICT. Callers that then WRITE must hold the
    lock across both halves — see :func:`append_ledger` and :func:`discharge`."""
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def append_ledger(path: Path, sha: str) -> None:
    """Record ``sha`` as owing a verdict. Re-reads UNDER THE LOCK before
    appending, so a concurrent discharge can neither lose nor duplicate it."""
    with batch_lock():
        entries = read_ledger(path)
        if sha in entries:
            return
        write_lines_atomically(path, [*entries, sha])


@dataclasses.dataclass(frozen=True)
class Verified:
    """ONE ledger SHA and the COMPLETED run that reached a verdict on it."""

    sha: str
    run_id: int
    run_head: str
    #: ``success`` or ``failure`` — the only two members of ``VERDICT_CONCLUSIONS``.
    conclusion: str

    @property
    def red(self) -> bool:
        return self.conclusion == "failure"


@dataclasses.dataclass(frozen=True)
class Discharge:
    """What the COMPLETED runs PROVED about the ledger, SHA by SHA."""

    #: Covered by a run that reached a verdict — removed from the ledger.
    verified: tuple[Verified, ...]
    #: Everything still owing a verdict (``not_covered`` union ``unprovable``).
    kept: tuple[str, ...]
    #: Kept because the ancestry could not be RESOLVED against a candidate run,
    #: not because it was disproved.
    unprovable: tuple[str, ...]

    @property
    def red(self) -> tuple[Verified, ...]:
        """The SHAs a run verified RED. Discharged — and reported loudly."""
        return tuple(entry for entry in self.verified if entry.red)


def verdict_run_of(row: dict[str, object]) -> Run | None:
    """``row`` (a completed run with a verdict conclusion) as a :class:`Run`
    that genuinely VERIFIED something, or ``None`` having said why not."""
    run = to_run(row)
    if not run.executing:
        log(f"  {run.describe()} completed with NO jobs — it verified NOTHING; skipped.")
        return None
    if run.proved_nothing:
        log(
            f"  {run.describe()} — its lanes were all SKIPPED and the only failures were control "
            "jobs PROVEN to have died before the checkout, so it proves neither GREEN nor RED; skipped."
        )
        return None
    return run


def verdict_runs(pending: Sequence[str], repo_root: Path) -> list[Run]:
    """COMPLETED runs that reached a VERDICT and cover at least one ``pending``
    SHA, newest first. The job count is the expensive reading (one ``gh run
    view`` per run), so it is taken only for rows past the two cheap filters."""
    fetch_for_ancestry(repo_root, pending)
    candidates: list[Run] = []
    for row in completed_rows():
        head = str(row.get("headSha") or "")
        if str(row.get("conclusion") or "") not in VERDICT_CONCLUSIONS:
            continue
        if not any(covers(sha, head, repo_root) is True for sha in pending):
            continue
        run = verdict_run_of(row)
        if run is not None:
            candidates.append(run)
    return candidates


def _verdict_for(sha: str, runs: Sequence[Run], repo_root: Path) -> Verified | None:
    for run in runs:
        if covers(sha, run.head_sha, repo_root) is True:
            return Verified(sha, run.run_id, run.head_sha, run.conclusion)
    return None


def _verdicts(entries: Sequence[str], runs: Sequence[Run], repo_root: Path) -> Discharge:
    verified: list[Verified] = []
    kept: list[str] = []
    unprovable: list[str] = []
    for sha in entries:
        proven = _verdict_for(sha, runs, repo_root)
        if proven is not None:
            verified.append(proven)
            continue
        kept.append(sha)
        if any(covers(sha, run.head_sha, repo_root) is None for run in runs):
            unprovable.append(sha)
    return Discharge(tuple(verified), tuple(kept), tuple(unprovable))


#: In-process listeners handed every :class:`Discharge` as it is written. The
#: converger registers one per round (:func:`observe_discharges`) so a RED
#: verdict reaches its durable outcome from the discharge ITSELF — never inferred
#: from the flush's aggregate exit code, which a later dispatch failure in the
#: same flush overrides (review HIGH on #2305).
_OBSERVERS: list[Callable[[Discharge], None]] = []


@contextlib.contextmanager
def observe_discharges() -> Iterator[list[Discharge]]:
    """Collect every :class:`Discharge` written while the block runs."""
    seen: list[Discharge] = []
    observer = seen.append
    _OBSERVERS.append(observer)
    try:
        yield seen
    finally:
        _OBSERVERS.remove(observer)


def discharge(path: Path, runs: Sequence[Run], repo_root: Path) -> Discharge:
    """Drop ONLY the ledger SHAs a COMPLETED ``runs`` entry PROVABLY covers.

    A run that merely STARTED is not admissible here — ``runs`` must already
    be job-bearing and carry a ``VERDICT_CONCLUSIONS`` conclusion, see
    :func:`verdict_runs`. Read and rewrite happen inside ONE hold of the
    host-wide lock, so a concurrent append is either fully before this
    discharge (judged like any other entry) or fully after it (preserved).
    """
    with batch_lock():
        entries = read_ledger(path)
        if not entries:
            return Discharge((), (), ())
        fetch_for_ancestry(repo_root, [*(run.head_sha for run in runs), *entries])
        result = _verdicts(entries, runs, repo_root)
        write_lines_atomically(path, result.kept)
        for observer in tuple(_OBSERVERS):
            observer(result)
        return result


def discharge_verdicts(path: Path, pending: Sequence[str], repo_root: Path) -> Discharge:
    """THE discharge path — the only one. Called by ``main_ci_batch.cmd_flush``."""
    runs = verdict_runs(pending, repo_root)
    if not runs:
        log("  no COMPLETED run with a verdict covers any pending SHA — nothing discharged.")
        log("  (a run that merely STARTED proves nothing: it can still be cancelled mid-pytest.)")
        return Discharge((), tuple(pending), ())
    log(f"  {len(runs)} COMPLETED run(s) reached a verdict covering part of the ledger.")
    result = discharge(path, runs, repo_root)
    report_discharge(result, path)
    return result


def refuse_orphans(pending: Sequence[str], tip: str, repo_root: Path) -> bool:
    """Is any pending SHA one that a run on ``main`` would NOT cover?

    A ledger entry off the mainline makes "flushed" a lie: ``origin/main``
    carries real two-parent merges, so a waiver merge landing off the mainline
    would go unverified while HEAD looked green.
    """
    orphans = [sha for sha in pending if covers(sha, tip, repo_root) is not True]
    if not orphans:
        log(f"all {len(pending)} ledger SHA(s) are ancestors of origin/main {tip}.")
        return False
    log(f"ERROR — {len(orphans)} ledger SHA(s) are NOT ancestors of origin/main ({tip}):")
    for sha in orphans:
        log(f"  {sha}")
    log("  A batch run on main would NOT cover them. Refusing to flush; ledger untouched.")
    return True


def _describe_kept(sha: str, unprovable: Sequence[str]) -> str:
    if sha in unprovable:
        return "coverage UNPROVABLE locally (objects missing even after a fetch)"
    return "no COMPLETED run with a verdict covers it"


def report_discharge(result: Discharge, ledger: Path) -> None:
    """Say PER SHA which run verified it and with what conclusion."""
    for entry in result.verified:
        state = "RED (failure)" if entry.red else "GREEN (success)"
        log(f"  DISCHARGED {entry.sha} — VERIFIED {state} by run {entry.run_id} (head {entry.run_head}).")
    for sha in result.kept:
        log(f"  KEPT {sha} — {_describe_kept(sha, result.unprovable)}; it still owes a full verdict.")
    log(f"  ledger {ledger} now holds {len(result.kept)} pending SHA(s).")
    if result.kept:
        log("  Cover them once the slot frees: bash scripts/main-ci-batch-flush.sh")
    _report_red(result.red)


def _report_red(red: Sequence[Verified]) -> None:
    if not red:
        return
    for run_id in sorted({entry.run_id for entry in red}):
        covered = [entry.sha for entry in red if entry.run_id == run_id]
        log(
            f"ERROR main_ci_batch_verified_red — run {run_id} COMPLETED with conclusion FAILURE, "
            f"and it is the run that verified {len(covered)} waiver merge(s): {', '.join(covered)}."
        )
    log("  verified RED: fix or revert now. The focus waiver merged code whose test lanes never ran,")
    log("  and the merging agent OWNS the result. Reverts of merged work need the operator's")
    log("  explicit request; fixing forward does not.")
