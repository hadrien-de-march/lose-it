"""Agent-pytest evidence that cannot be read is evidence AGAINST the commit (hstack#6306).

``deploy_evidence_agent_pytest`` reads each agent-pytest run on the target SHA ``X`` through its sealed artifact.
Before hstack#6306 a run whose artifact could not be read "counted nothing", so a red run stopped blocking ``X`` the
day its artifact expired (3 days) inside a longer proof window, and the gate could clear ``X`` with no newer green.

THE RULE (rule 1b of ``deploy_evidence_agent_pytest``): a trusted run on ``X`` inside the proof window whose result
cannot be read (artifact expired, missing or unsealed, a crash, the client not installed, or a re-run whose upload
replaced an earlier attempt's result) may have been red. It refuses ``X`` and is named (:func:`unreadable_reds`)
until a complete, all-green full run on ``X`` itself created after the run's LAST update (:func:`last_update`: a
re-run's hidden attempt may have failed long after the first dispatch); no agent-pytest green clears it, since its
files are unknown. The listing also keeps reading a workflow whose file left the default branch
(:func:`listing`), so its reds never vanish with the file.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_api import (  # noqa: E402
    EvidenceUnavailableError,
    as_list,
    as_mapping,
    field_int,
    field_text,
    gh_api,
    workflow_runs,
)
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_shards import ShardJob  # noqa: E402

#: GitHub re-runs a workflow run up to 30 days after its dispatch, and lets that attempt queue and execute for up to
#: 35 more days (the workflow run limit) before its result lands: the listing reaches the sum back before the proof
#: window and keeps the runs whose last update falls inside it (``deploy_evidence_agent_pytest._runs_on``).
RERUN_DAYS = 30
MAX_RUN_DAYS = 35
LOOKBACK_DAYS = RERUN_DAYS + MAX_RUN_DAYS


@dataclass(frozen=True)
class Unreadable:
    """A run on ``X`` whose result cannot be read: evidence against ``X``."""

    run_id: int
    #: The run's last update (``updated_at``): no attempt of it can have failed later.
    updated_at: datetime
    why: str


def unreadable_reds(unreadable: Sequence[Unreadable], sha: str, jobs: Sequence[ShardJob]) -> list[str]:
    """One line per unreadable run on ``sha`` that no later complete all-green full run on ``sha`` cleared."""
    return [f"agent-pytest run {item.run_id} on {sha[:12]} is UNREADABLE ({item.why}): it may be red, so it is "
            "evidence against this commit until a later complete all-green full run on it (no agent-pytest green "
            "clears it)" for item in unreadable if not full_run_after(jobs, sha, item.updated_at)]


def full_run_after(jobs: Sequence[ShardJob], sha: str, after: datetime) -> bool:
    """Whether one producer run on ``sha`` itself, created after ``after``, ran the whole matrix all green."""
    per_run: dict[int, list[ShardJob]] = {}
    for job in jobs:
        per_run.setdefault(job.run_id, []).append(job)
    return any(group[0].run_created_at > after and all(
        job.head_sha == sha and job.complete and job.counts and job.conclusion == "success" for job in group)
        for group in per_run.values())


def listing(config: EvidenceConfig, workflow: str, query: str) -> list[dict[str, object]] | None:
    """``workflow``'s runs matching ``query``; ``None`` only when the repository has no such workflow at all.

    A workflow file deleted from the default branch 404s by name, but its runs (and their reds) are still listed by
    its id, so a 404 looks the id up before reading the source as absent."""
    try:
        return workflow_runs(config.repo, workflow, query, login=config.github_login)
    except EvidenceUnavailableError as exc:
        if "HTTP 404" not in str(exc):
            raise
    path = f".github/workflows/{workflow}"
    answer = as_mapping(gh_api(f"repos/{config.repo}/actions/workflows?per_page=100", login=config.github_login),
                        "the workflows listing")
    rows = [as_mapping(row, "a workflow") for row in as_list(answer.get("workflows"), "workflows")]
    if field_int(answer, "total_count", "the workflows listing") > len(rows):
        raise EvidenceUnavailableError(f"{config.repo}: more than {len(rows)} workflows; {path} cannot be looked up")
    ids = [field_int(row, "id", "a workflow") for row in rows if row.get("path") == path]
    if not ids:
        return None
    return [run for found in ids for run in workflow_runs(config.repo, str(found), query, login=config.github_login)]


def last_update(run: dict[str, object], what: str) -> datetime:
    """The run's ``updated_at``, never its ``created_at``: every attempt of a completed run, re-runs included, ended
    by then. A run without one is unreadable GitHub data (the gate's UNKNOWN), never dated by its dispatch."""
    text = field_text(run, "updated_at", f"{what} {run.get('id')}", optional=True)
    if not text:
        raise EvidenceUnavailableError(f"{what} {run.get('id')} has no updated_at, so no full run can be shown to "
                                       "follow its last attempt")
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def earlier_attempts(run: dict[str, object]) -> list[str]:
    """Why a re-run hides its earlier attempts: the upload overwrites one artifact name per run."""
    attempt = run.get("run_attempt")
    if isinstance(attempt, int) and attempt > 1:
        return [f"attempt {attempt}'s upload replaced the result of its earlier attempts"]
    return []
