"""Which live Main CI DISPATCH runs a newer live run on a descendant commit supersedes.

OPERATOR RULING 2026-09-28 (answered interactively): a green Main CI run on a
descendant ``main`` commit discharges the verification its ancestors' waived
merges owe. Every focus-aware merge dispatches one Main CI run for its merge
SHA, and the canonical ``main-ci.yml`` keys concurrency on that SHA, so a merge
train stacks one queued full run per merge on the single heavy listener. The
newest of them re-tests every ancestor's code anyway, so the older ones only
delay the verdict that matters.

The rule ``main_ci_supersede.decide`` applies through this module:

* The SUPERSEDER is the newest LIVE ``workflow_dispatch``/``schedule`` run on
  the default branch whose verified SHA is known. It is never a candidate, so
  the newest verification run is never cancelled. A ``push`` run is never a
  superseder: under ``main_ci.mode_select`` it selects ``skip`` and stamps no
  verdict, so it discharges nothing.
* A CANDIDATE is an older live ``workflow_dispatch`` run whose verified SHA is
  PROVEN a strict ancestor of the superseder's verified SHA. ``schedule`` runs
  are never candidates.
* Ancestry comes from the caller (``main_ci_supersede_runs.sh`` asks the
  compare API for each pair ``ancestry_pairs`` names). No proof, an equal SHA,
  a diverged or behind answer, or a failed compare call all KEEP the run, and
  the reason is logged.

The verified SHA is the one in the run name (``Main CI — <event> on <sha>``),
NOT the run's ``head_sha``: a dispatch run's ``head_sha`` is whatever ``main``
was when it was dispatched, which can be newer than the merge it verifies.

Trade-off the operator accepted: when the descendant run goes red, the failure
must be bisected across every merge it covered, because the cancelled ancestor
runs no longer give a per-merge verdict.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Sequence
from typing import Protocol

#: Events whose runs are full verifications (a verdict a descendant can carry).
VERIFICATION_EVENTS = frozenset({"workflow_dispatch", "schedule"})
#: The only event this module ever nominates for cancellation.
DISPATCH_EVENT = "workflow_dispatch"
_LIVE_EXCLUDED = "completed"
_TITLE_SHA_RE = re.compile(r" on ([0-9a-f]{40})$")
#: The run name of a ``quality_only`` dispatch (``main_ci.quality_steps``); see ``verified_sha``.
QUALITY_ONLY_TITLE_PREFIX = "Main CI — quality on "
DELTA_TITLE_PREFIX = "Main CI — delta on "
#: The run-name mark of a full run whose suite is a CALLED workflow (``main_ci.full_suite_workflow``,
#: hstack#2890), e.g. ``Main CI — workflow_dispatch (fan-out) on <sha>``. See :func:`fans_out`.
FAN_OUT_TITLE_MARK = " (fan-out) on "


@dataclasses.dataclass(frozen=True)
class Ancestry:
    """What the compare API said about ``run.verified_sha`` vs ``of_sha``.

    ``strict`` is True only for a proven strict ancestor, False for a proven
    non-ancestor (identical, behind, diverged), None when the probe failed.
    """

    of_sha: str
    strict: bool | None
    error: str = ""


class DispatchRun(Protocol):
    """The fields of ``main_ci_supersede.MainCiRun`` this module reads."""

    @property
    def run_id(self) -> int: ...

    @property
    def head_branch(self) -> str: ...

    @property
    def event(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def created_epoch(self) -> int: ...

    @property
    def verified_sha(self) -> str | None: ...

    @property
    def ancestry(self) -> Ancestry | None: ...


def verified_sha(event: str, head_sha: str, display_title: str | None) -> str | None:
    """The SHA a run verifies: the run-name's, else ``head_sha`` for non-dispatch runs.

    A dispatch run's ``head_sha`` is the branch tip at dispatch time, not the
    merge it verifies, so a dispatch run without a parseable name has NO known
    verified SHA (it can then neither supersede nor be superseded).
    """
    if (display_title or "").startswith((QUALITY_ONLY_TITLE_PREFIX, DELTA_TITLE_PREFIX)):
        # A quality-only or delta-request run proves NO full gate from its title: it must neither discharge an
        # ancestor's full verification nor be retired by a newer one (it is a
        # deploy's exact-SHA proof, usually of an OLDER commit than main's tip).
        return None
    match = _TITLE_SHA_RE.search(display_title or "")
    if match is not None:
        return match.group(1)
    return None if event == DISPATCH_EVENT else head_sha


def fans_out(event: str, display_title: str | None) -> bool:
    """Whether a verification run's name declares that its suite fans out to a called workflow.

    Such a run, once started, holds capacity paid per started hour (one throwaway
    box per shard): preempting it discards that spend and frees nothing a newer
    run could use, because full runs single-file through one FIFO group. So the
    canceller never preempts it; a QUEUED one is still a free reap.
    """
    return event in VERIFICATION_EVENTS and FAN_OUT_TITLE_MARK in (display_title or "")


def _live_on(runs: Sequence[DispatchRun], main_branch: str) -> list[DispatchRun]:
    return [r for r in runs if r.head_branch == main_branch and r.status != _LIVE_EXCLUDED]


def superseder(runs: Sequence[DispatchRun], main_branch: str) -> DispatchRun | None:
    """The newest live verification run with a known verified SHA, or None."""
    eligible = [r for r in _live_on(runs, main_branch) if r.event in VERIFICATION_EVENTS and r.verified_sha]
    return max(eligible, key=lambda r: (r.created_epoch, r.run_id), default=None)


def _older_dispatch(runs: Sequence[DispatchRun], main_branch: str, newest: DispatchRun) -> list[DispatchRun]:
    return [
        r
        for r in _live_on(runs, main_branch)
        if r.event == DISPATCH_EVENT
        and r.run_id != newest.run_id
        and (r.created_epoch, r.run_id) < (newest.created_epoch, newest.run_id)
    ]


def ancestry_pairs(runs: Sequence[DispatchRun], main_branch: str) -> list[tuple[int, str, str]]:
    """``(run_id, base_sha, head_sha)`` for every ancestry proof the decision needs.

    Pairs are skipped when the verified SHAs are equal (never a strict ancestor)
    or the older run's SHA is unknown (kept without asking).
    """
    newest = superseder(runs, main_branch)
    if newest is None or newest.verified_sha is None:
        return []
    return [
        (r.run_id, r.verified_sha, newest.verified_sha)
        for r in _older_dispatch(runs, main_branch, newest)
        if r.verified_sha is not None and r.verified_sha != newest.verified_sha
    ]


def _keep_reason(run: DispatchRun, newest_sha: str) -> str | None:
    """Why ``run`` is kept, or None when its strict ancestry is proven."""
    if run.verified_sha is None:
        return "its run name carries no verified SHA, so its ancestry is unknown"
    if run.verified_sha == newest_sha:
        return "it verifies the same SHA as the newest run (not a strict ancestor)"
    proof = run.ancestry
    if proof is None or proof.of_sha != newest_sha:
        return f"no ancestry proof against {newest_sha[:9]} was supplied"
    if proof.strict is None:
        return f"the ancestry probe failed ({proof.error or 'no diagnostic'})"
    if not proof.strict:
        return f"{run.verified_sha[:9]} is not a strict ancestor of {newest_sha[:9]}"
    return None


def superseded_dispatch(
    runs: Sequence[DispatchRun], main_branch: str, log: Callable[[str], None]
) -> dict[int, str]:
    """Map each cancellable dispatch run id to its log-ready reason; log every keep."""
    newest = superseder(runs, main_branch)
    if newest is None or newest.verified_sha is None:
        return {}
    newest_sha = newest.verified_sha
    out: dict[int, str] = {}
    for run in _older_dispatch(runs, main_branch, newest):
        keep = _keep_reason(run, newest_sha)
        if keep is not None:
            log(f"keep: dispatch run {run.run_id} — {keep}")
            continue
        out[run.run_id] = (
            f"dispatch run verifying {(run.verified_sha or '')[:9]} superseded by run {newest.run_id} "
            f"verifying descendant {newest_sha[:9]}"
        )
    return out
