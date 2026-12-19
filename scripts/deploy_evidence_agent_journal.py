"""Agent-pytest runs on the SHA that the gate cannot judge yet, or can no longer see (hstack#6321, hstack#6307).

``deploy_evidence_agent_pytest`` reads every agent-pytest run on the target SHA ``X``. Before this module:

- it listed only ``status=completed`` runs, so a run still running on ``X``, or a failed run re-queued for a retry
  (GitHub moves it back to queued or in progress), dropped out of the listing and the gate could clear ``X`` while
  that run was about to turn red (hstack#6321, hstack#6307 item 1);
- a red or unreadable run on ``X`` deleted with ``gh run delete`` left every listing, and nothing remembered it
  (hstack#6307 item 2).

THE RULE, fail closed:

1. **Every run on X counts.** The listing reads every status. A trusted run on ``X`` that is not completed keeps the
   gate unsatisfied for ``X``, named with its status (:func:`live_lines`), until it completes and is read.
2. **A deleted red still blocks.** Every red or unreadable run the gate reads on ``X`` is recorded in
   ``<state_dir>/agent-pytest-reds/<sha>.json`` (:func:`remember`). A recorded run that no longer appears in the
   listing still refuses ``X``, named (:func:`vanished`), until a complete all-green full run on ``X`` itself
   created after the run's last update. A journal that cannot be read is the gate's UNKNOWN, never empty.

The gate only gets stricter: with no agent-pytest run on ``X`` the journal stays empty and nothing changes.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_agent_lifetime import Unreadable, full_run_after, last_update, listing  # noqa: E402
from deploy_evidence_api import EvidenceUnavailableError, field_int  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_shards import ShardJob  # noqa: E402

JOURNAL_DIR = "agent-pytest-reds"
#: GitHub's run statuses before ``completed``, in the order a run moves through them; each is listed with no
#: ``created`` bound (hstack#6323 deferral). A run moving forward between two requests lands in a status not asked yet.
LIVE_STATUSES = ("requested", "queued", "waiting", "pending", "in_progress")
#: Passes over :data:`LIVE_STATUSES`, united: a run that moved backwards (a retry re-queued) between two requests of
#: one pass is seen by the next one.
LIVE_PASSES = 2


class PartialRead(EvidenceUnavailableError):
    """A read failed partway through the listing; ``evidence`` (an ``AgentEvidence``) holds what was read before it,
    so the gate journals its reds and unreadable runs before answering UNKNOWN: a red seen once is never forgotten."""

    def __init__(self, cause: EvidenceUnavailableError, evidence: object) -> None:
        super().__init__(str(cause))
        self.__cause__ = cause
        self.evidence = evidence


class PartialListing(EvidenceUnavailableError):
    """A status listing failed after earlier listings returned ``collected`` runs (hstack#6326 deferral): the caller
    turns the ones on its commit into a :class:`PartialRead`, so they are journaled before the gate answers UNKNOWN."""

    def __init__(self, cause: EvidenceUnavailableError, collected: list[dict[str, object]]) -> None:
        super().__init__(str(cause))
        self.__cause__ = cause
        self.collected = collected


def unread_rows(runs: Iterable[dict[str, object]], branch: str, cause: str) -> tuple[list[Unreadable],
                                                                                    tuple[tuple[int, datetime], ...]]:
    """The trusted ``runs`` (dispatched on ``branch``) as journal entries, each unreadable for ``cause``, plus their
    ``(id, updated_at)`` pairs: a listing that failed before they were read must not let their deletion clear a SHA."""
    stamps = tuple((field_int(run, "id", "an agent-pytest run"), last_update(run, "an agent-pytest run"))
                   for run in runs if run.get("head_branch") == branch)
    return [Unreadable(run_id, stamp, cause) for run_id, stamp in stamps], stamps


def with_live(config: EvidenceConfig, workflow: str, query: str, window: str) -> list[dict[str, object]] | None:
    """``workflow``'s runs matching ``query`` inside ``window`` (a ``created=>=`` bound), plus EVERY run not completed
    yet whatever its creation date, after them in GitHub's order; ``None`` without the workflow.

    Before this, the one bounded listing hid a live run (a retry re-queued long after its dispatch) created before
    the bound, so the gate could clear a commit while that run was about to turn red."""
    runs = listing(config, workflow, f"{query}&{window}")
    if runs is None:
        return None
    by_id = {run.get("id"): run for run in runs}
    for _pass in range(LIVE_PASSES):
        for status in LIVE_STATUSES:  # a live row replaces a completed one read earlier: the run was re-queued since
            try:
                rows = listing(config, workflow, f"{query}&status={status}")
                if rows is None:
                    raise EvidenceUnavailableError(f"{workflow} disappeared while its {status} runs were listed")
            except EvidenceUnavailableError as exc:
                raise PartialListing(exc, list(by_id.values())) from exc
            by_id.update((run.get("id"), run) for run in rows)
    return list(by_id.values())


def on_sha(listing: Iterable[dict[str, object]], sha: str, since: datetime, title_re: re.Pattern[str],
           *, unrendered: bool = True) -> list[dict[str, object]]:
    """The runs of ``listing`` that count for ``sha``: a rendered title naming it (a live run at any age, a completed
    one updated inside the window), and EVERY run not completed whose title is not rendered yet (hstack#6332): GitHub
    first shows a queued dispatch as ``Agent pytest``, so it may be testing ``sha``; it stays, pending, until it
    completes. Only a completed run, or a rendered title naming another SHA, is ignored. ``unrendered=False`` drops the
    unrendered ones: the journal records only runs proven to name ``sha`` (a title that later renders another SHA
    would read as a deleted run)."""
    kept = []
    for run in listing:
        live = run.get("status") != "completed"
        match = title_re.fullmatch(str(run.get("display_title") or ""))
        if match is None and live and unrendered or match and match["sha"] == sha and (
                live or last_update(run, "an agent-pytest run") >= since):
            kept.append(run)
    return kept


def live_lines(runs: Iterable[dict[str, object]], sha: str) -> list[str]:
    """One line per trusted run on ``sha`` that is not completed (a live run, or a red one re-queued for a retry)."""
    return [f"agent-pytest run {run.get('id')} on {sha[:12]} is {run.get('status')} (attempt "
            f"{run.get('run_attempt')}): a run on this commit is still running, so it is not judged until it "
            "completes" for run in runs if run.get("status") != "completed"]


def journal_path(config: EvidenceConfig, sha: str) -> Path:
    return config.state_path / JOURNAL_DIR / f"{sha}.json"


def load(config: EvidenceConfig, sha: str) -> list[Unreadable]:
    """The red or unreadable runs recorded for ``sha``; an unreadable journal raises (the gate's UNKNOWN)."""
    path = journal_path(config, sha)
    if not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise TypeError(f"expected a list of runs, got {type(rows).__name__}")
        return [Unreadable(int(row["run_id"]), datetime.fromisoformat(str(row["updated_at"])), str(row["why"]))
                for row in rows]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise EvidenceUnavailableError(f"the agent-pytest red journal {path} cannot be read ({exc}); it may hold a "
                                       "deleted red run on this commit") from exc


def remember(config: EvidenceConfig, sha: str, seen: Sequence[Unreadable]) -> list[Unreadable]:
    """Record ``seen`` beside what the journal holds (the latest update per run id); returns the whole journal."""
    merged = {item.run_id: item for item in load(config, sha)}
    for item in seen:
        known = merged.get(item.run_id)
        if known is None or item.updated_at > known.updated_at:
            merged[item.run_id] = item
    entries = sorted(merged.values(), key=lambda item: item.run_id)
    if seen:
        path = journal_path(config, sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps([{"run_id": item.run_id, "updated_at": item.updated_at.isoformat(),
                                    "why": item.why} for item in entries], indent=1), encoding="utf-8")
        tmp.replace(path)
    return entries


def vanished(entries: Sequence[Unreadable], listed: Iterable[int], sha: str, jobs: Sequence[ShardJob],
             since: datetime) -> list[str]:
    """One line per recorded run on ``sha`` (last updated inside the window) gone from the listing, uncleared."""
    present = set(listed)
    return [f"agent-pytest run {item.run_id} on {sha[:12]} was recorded red or unreadable ({item.why}) and is no "
            "longer listed (deleted?): it stays evidence against this commit until a later complete all-green full "
            "run on it" for item in entries
            if item.run_id not in present and item.updated_at >= since and not full_run_after(jobs, sha,
                                                                                              item.updated_at)]


def needs_full_walk(unreadable: Sequence[Unreadable], entries: Sequence[Unreadable],
                    listed: Iterable[tuple[int, datetime]], since: datetime) -> bool:
    """Whether a full run must clear something now: an unreadable run, or a recorded one gone from the listing that
    was last updated inside the window. An aged-out or still-listed entry alone keeps the early stop."""
    present = {run_id for run_id, _ in listed}
    return bool(unreadable) or any(item.run_id not in present and item.updated_at >= since for item in entries)


def window_start(config: EvidenceConfig, now: datetime) -> datetime:
    return now - timedelta(hours=config.proof_ttl_hours)
