"""Would the shard walk behind a kept green verdict still go the same way? Asked of GitHub at every reuse.

The walk (``deploy_evidence_shards.read_producer_jobs``) is decided by four things: the run listings it goes through,
newest first; the jobs of those runs, which change only with a run's attempt or status once the run has ended (a green
beside a run that has not is never kept: :func:`unfinished`); Git facts named by full SHAs, which never change; and the
clock. The clock is the kept verdict's own expiry
(``deploy_evidence_kept_verdict.proofs_end``). This module reads the listings again, from the oldest run the walk went
through, and names the first difference that could matter:

* a run the walk went through is gone from the listing;
* a run is new, was re-run, or changed its status, conclusion or name, and it is on the commit or on an ANCESTOR of it.
  The same on a commit the target does not contain changes nothing, since the walk skips such a run;
* an agent-pytest run that may test the commit was dispatched since, or a red one is in this machine's journal. Only a
  verdict without any such run is ever kept. With the agent-pytest switch off neither is asked, as in the walk.

An answer that cannot be read raises, and the caller then walks: nothing is ever kept because a check failed.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_agent_journal as journal  # noqa: E402
import deploy_evidence_agent_lifetime as lifetime  # noqa: E402
import deploy_evidence_agent_pytest as agent  # noqa: E402
from deploy_evidence_ancestor import CompareCache, contains  # noqa: E402
from deploy_evidence_api import workflow_runs  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_walk import dispatched_for, identity  # noqa: E402

Rows = list[dict[str, object]]
#: Most other commits with new or changed runs compared with the target in one check (one request each, the first time
#: only: ``deploy_evidence_etag`` keeps the compare of two full SHAs). Past it the walk is the cheaper answer.
MAX_COMPARED_HEADS = 20


@dataclass(frozen=True)
class Walked:
    """What one walk went through, as the kept verdict stores it."""

    #: ``{workflow: its runs}``, each as ``deploy_evidence_walk.identity`` gives it; an entry for every source read.
    listed: dict[str, Rows]
    #: The ``created`` bound for a source in which the walk found no run: the start of the proof window.
    window: str
    #: The ``created`` bound of the agent-pytest runs to look for: before the walk's start, whatever the local clock.
    agent_since: str


def difference(config: EvidenceConfig, sha: str, walked: Walked) -> str:
    """The first change since the walk that could change its answer, or ``""``."""
    if found := _recorded(config, sha):
        return found
    compared: CompareCache = {}
    for workflow, rows in walked.listed.items():
        if found := _runs_differ(config, sha, workflow, rows, walked.window, compared):
            return found
    # Again after the last listing: another pass can have recorded a red since, and its run can be deleted by now.
    return _agent_run_since(config, sha, walked.agent_since) or _recorded(config, sha)


def _recorded(config: EvidenceConfig, sha: str) -> str:
    if agent.enabled() and journal.load(config, sha):
        return "a red or unreadable agent-pytest run is recorded for this commit"
    return ""


def unfinished(config: EvidenceConfig, sha: str, listed: dict[str, Rows]) -> str:
    """The first run of a walk that had not ended and tests the commit or an ancestor of it, or ``""``.

    Its shards end one by one while its own row stays the same: :func:`difference` would not see one turn red."""
    compared: CompareCache = {}
    for workflow, rows in listed.items():
        live = [row for row in rows if row["status"] != "completed"]
        if named := _dispatched(config, sha, workflow, live):
            return f"{named} has not ended, a shard of it can still turn red"
        heads = {str(row["head_sha"]): row["id"] for row in live}
        if len(heads.keys() | compared.keys()) > MAX_COMPARED_HEADS:
            return f"runs on more than {MAX_COMPARED_HEADS} commits have not ended"
        for head, run_id in heads.items():
            if head == sha or contains(config, head, sha, compared):
                return f"{workflow} run {run_id} has not ended, a shard of it can still turn red"
    return ""


def _dispatched(config: EvidenceConfig, sha: str, workflow: str, rows: Rows) -> str:
    """The first of ``rows`` that was dispatched for the commit while the branch was at another one, or ``""``. Its
    ``head_sha`` says nothing about what it tested."""
    return next((f"{workflow} run {row['id']}, dispatched for this commit from {str(row['head_sha'])[:12]},"
                 for row in rows if dispatched_for(row, workflow, config, sha)), "")


def _runs_differ(config: EvidenceConfig, sha: str, workflow: str, rows: Rows, window: str,
                 compared: CompareCache) -> str:
    since = min((str(row["created_at"]) for row in rows), default=window)
    now = [identity(run) for run in workflow_runs(config.repo, workflow, f"branch={config.branch}&created=>={since}",
                                                  login=config.github_login)]
    then = {row["id"]: row for row in rows}
    if gone := sorted(str(run_id) for run_id in then.keys() - {row["id"] for row in now}):
        return f"{workflow} run {gone[0]} is no longer listed"
    changed = [row for row in now if then.get(row["id"]) != row]
    if named := _dispatched(config, sha, workflow, changed):
        return f"{named} is new or changed"
    heads = {str(row["head_sha"]): row["id"] for row in changed}
    if sha in heads:
        return f"{workflow} run {heads[sha]} on this commit is new or changed"
    if len(heads.keys() | compared.keys()) > MAX_COMPARED_HEADS:
        return f"runs on more than {MAX_COMPARED_HEADS} other commits are new or changed"
    for head, run_id in heads.items():
        if contains(config, head, sha, compared):
            return f"{workflow} run {run_id} on the ancestor {head[:12]} is new or changed"
    return ""


def _agent_run_since(config: EvidenceConfig, sha: str, since: str) -> str:
    if not agent.enabled():
        return ""
    rows = lifetime.listing(config, agent.WORKFLOW, f"event=workflow_dispatch&created=>={since}")
    found = journal.on_sha(rows or (), sha, datetime.fromisoformat(since.replace("Z", "+00:00")), agent.TITLE_RE)
    return f"agent-pytest run {found[0].get('id')} may test this commit" if found else ""
