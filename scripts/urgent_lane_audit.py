#!/usr/bin/env python3
"""What a lane merge leaves behind: its ``DANGER-LANE MERGE:`` comment and its post-merge review run.

Danger plan rows H2 and H3 (founders' decision 2026-12-17). ``scripts/urgent_lane.py settle`` runs
this from the trusted base tree right after a lane merge landed:

* :class:`ReviewDispatch` dispatches the Agent Review workflow (``merge.urgent_lane.review_workflow``,
  default ``agent-pr-review.yml``) on the merged PR, so the merged diff gets its review; the verdict
  names the PR head, which is the merged diff of a squash merge. The run is a ``review_dispatched``
  line of the lane ledger. A failed dispatch is named in the audit and dispatched again by
  ``scripts/urgent_lane_review.py tick``; every dispatch holds :func:`dispatch_lock`, so settle and
  that retry never both dispatch one merge;
* :func:`audit_body` is the PR comment, and it names that review run; :func:`followup_body` and
  :func:`decision_body` are the follow-up issue and the ``USER DECISION REQUIRED:`` the tick writes.

``urgent_lane_review.py`` reads the verdict afterwards: a HIGH or MEDIUM opens a follow-up and
starts a fixer, a DESIGN_CONFLICT closes the lane for the incident.
"""

from __future__ import annotations

import json
import sys
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import urgent_lane_facts as facts
import urgent_lane_ledger as ledger

if TYPE_CHECKING:
    from urgent_lane import Lane
    from urgent_lane_review import LaneMerge, Verdict

#: An answer of the dispatch API that names no run (older GitHub servers answer 204 with no body).
NO_RUN_NAMED = "run not named by GitHub"
#: GitHub refuses the run-details flag where it does not know it; the dispatch is then sent without it.
RUN_DETAILS_FLAG = "return_run_details"


def dispatch_argv(repo: str, workflow: str, branch: str, pr: int, *, details: bool) -> list[str]:
    """``gh api`` dispatching ``workflow`` on ``branch`` for PR ``pr`` (the workflow's ``pr_number`` input)."""
    argv = ["gh", "api", "-X", "POST", f"repos/{repo}/actions/workflows/{workflow}/dispatches",
            "-f", f"ref={branch}", "-f", f"inputs[pr_number]={pr}"]
    return [*argv, "-F", f"{RUN_DETAILS_FLAG}=true"] if details else argv


def dispatch_review(repo: str, workflow: str, branch: str, pr: int) -> tuple[str, str]:
    """Dispatch the review of PR ``pr``; ``(run id, run URL)``, both empty when GitHub names no run."""
    try:
        out = facts.run(dispatch_argv(repo, workflow, branch, pr, details=True))
    except facts.FactError as exc:
        if RUN_DETAILS_FLAG not in str(exc):
            raise
        out = facts.run(dispatch_argv(repo, workflow, branch, pr, details=False))
    data = json.loads(out) if out.strip() else {}
    if not isinstance(data, dict):
        raise facts.FactError(f"the dispatch of {workflow} for PR #{pr} answered {out[:200]!r}, not a JSON object")
    run_id, url = data.get("workflow_run_id"), data.get("html_url") or data.get("run_url")
    return (str(run_id) if run_id else "", str(url) if url else "")


def dispatch_lock(path: Path) -> AbstractContextManager[None]:
    """The ONE lock of every review dispatch of ``path``'s lane merges: settle, the tick's retry and ``dispatch --pr``.

    A lock of its own (``<ledger>.dispatch``), never the ledger's: the dispatch is a GitHub call, and lane
    reservations must not wait on it. The tick takes it inside its ``<ledger>.review`` lock; settle takes it alone.
    """
    return ledger.locked(path.with_name(path.name + ".dispatch"))


def dispatched(path: Path, reservation: str) -> dict[str, object] | None:
    """The ``review_dispatched`` line already recorded for the merge of ``reservation``, if any."""
    with ledger.locked(path):  # never a line half-written by a concurrent append
        events = ledger.read_events(path)
    lines = [event for event in events if event.get("event") == "review_dispatched" and event.get("id") == reservation]
    return lines[-1] if lines else None


@dataclass
class ReviewDispatch:
    """One dispatch of the post-merge review of a lane merge, and the audit line that names it."""

    repo: str
    pr: int
    branch: str
    workflow: str
    ledger: Path
    #: The merge's ledger fields, its reservation ``id`` included.
    fields: dict[str, object]
    line: str = field(default="the post-merge review was not dispatched")

    def dispatch(self, *, again: bool = False) -> None:
        """Dispatch under :func:`dispatch_lock`, record ``review_dispatched`` and set :attr:`line`; a failure is named
        there, then raised.

        The ledger is read again INSIDE the lock, so when settle and the tick's retry overlap, the second finds the
        first's ``review_dispatched`` line and does not dispatch again; ``again`` (``urgent_lane_review.py dispatch
        --pr``, by hand) dispatches anyway, still under the lock.
        """
        with dispatch_lock(self.ledger):
            done = None if again else self._recorded()
            if done is not None:
                self.line = f"post-merge Agent Review already dispatched: {done.get('run_url') or NO_RUN_NAMED}"
                return
            self._dispatch()

    def _recorded(self) -> dict[str, object] | None:
        """The dispatch already recorded for this merge; ``None`` when the ledger cannot be read, so a broken ledger
        never stops the review: a duplicate review costs less than none. The failed read is said on stderr here, since
        settle's own earlier read may have succeeded."""
        try:
            return dispatched(self.ledger, str(self.fields.get("id")))
        except (ledger.LedgerError, OSError) as exc:
            sys.stderr.write(f"urgent lane: cannot tell from {self.ledger} whether merge {self.fields.get('id')} already "
                             f"has its review ({type(exc).__name__}: {exc}); dispatching it, possibly a second time\n")
            return None

    def _dispatch(self) -> None:
        try:
            run_id, url = dispatch_review(self.repo, self.workflow, self.branch, self.pr)
        except (facts.FactError, OSError, ValueError) as exc:
            self.line = (f"the post-merge Agent Review dispatch of `{self.workflow}` FAILED ({type(exc).__name__}); "
                         "`python3 scripts/urgent_lane_review.py tick` dispatches it again")
            raise
        named = url or f"{NO_RUN_NAMED} (`{self.workflow}` on {self.branch})"
        self.line = (f"post-merge Agent Review of the merged diff dispatched: {named}. Each HIGH or MEDIUM opens a "
                     "follow-up and a fixer at once; a DESIGN_CONFLICT closes the lane for this incident")
        ledger.record(self.ledger, "review_dispatched",
                      {**self.fields, "workflow": self.workflow, "run_id": run_id, "run_url": url})


def audit_body(lane: Lane, checks: tuple[str, ...], review: str) -> str:
    """The ``DANGER-LANE MERGE:`` comment; it reads no ledger, so a broken ledger never stops it."""
    return "\n".join([
        f"DANGER-LANE MERGE: PR #{lane.pr} merged at head `{lane.head}` before its Agent Review verdict.",
        "", f"- Row: {json.dumps(lane.row)}", f"- Incident: {lane.incident}",
        f"- Incident cap: at most {ledger.MAX_MERGES_PER_INCIDENT} lane merges per incident, none after 24 h",
        f"- Gate: {' and '.join(checks)} green; verifier `{lane.knobs.verifier}` exited 0",
        f"- Review: the Agent Review verdict was pending at merge; {review}.", ""])


def followup_body(merge: LaneMerge, verdict: Verdict) -> str:
    return "\n".join([
        f"PR #{merge.pr} merged through the urgent lane at head `{merge.head}` before its Agent Review. Its "
        f"post-merge review found {verdict.high} HIGH and {verdict.medium} MEDIUM finding(s): {verdict.url}", "",
        "Fix every one of them now, in a new PR off the default branch. This is not a deferral: nothing here "
        "waits for a later round (danger plan row H3).", "",
        f"- Lane PR: https://github.com/{merge.repo}/pull/{merge.pr}", f"- Row: {merge.row}",
        f"- Incident: {merge.incident}", ""])


def decision_body(merge: LaneMerge, verdict: Verdict) -> str:
    return "\n".join([
        f"USER DECISION REQUIRED: the post-merge Agent Review of this urgent-lane merge (head `{merge.head}`) "
        f"found {verdict.design_conflict} DESIGN_CONFLICT finding(s): {verdict.url}", "",
        f"The urgent lane is CLOSED for incident {merge.incident} until a top-level `DECIDED:` comment on this "
        "PR, by a writer of the repository, answers it; until then every Danger PR of that incident takes the "
        "normal gate (danger plan row H3).",
        ""])
