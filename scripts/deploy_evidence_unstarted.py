"""A run that GitHub took in and never started is not live: it proves nothing and holds nothing back.

GitHub starts some runs late and some never. A run it never starts reads ``queued`` for weeks and cannot be cancelled.
In a listing it looks like a run that waits for a busy machine; only its jobs tell the two apart: it has none. Taken
for a live producer run, it keeps the gate and the proof refresher from ever sending another one; taken for a live
quality run, its commit is waited for until the time is up, at every call.

So a run that reads ``queued``, and on which nothing changed for :data:`UNSTARTED_AFTER` since it was created, is asked
for its jobs, one read. A run held by its concurrency group reads ``pending`` and a re-queued one has a later update:
both stay live without a question. An answer that cannot be read is the caller's UNKNOWN, never "not started".

Ported from the reference consumer's ``pytest_proof_refresher_gh.not_started`` (qtp-reference-2026-12/n91).
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_api import EvidenceUnavailableError, as_mapping, field_int, field_text, gh_api  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402

#: UNVALIDATED: of 160 runs of the reference consumer on 29 December 2026 three started late, after 18, 19 and 45 min.
#: One that starts after this hour runs beside the run sent meanwhile: machine time, never a wrong proof.
UNSTARTED_AFTER: Final = timedelta(hours=1)


def without_unstarted(config: EvidenceConfig, runs: Iterable[dict[str, object]],
                      now: datetime) -> list[dict[str, object]]:
    """``runs`` without those that GitHub never started; each one left out is named on stderr."""
    return [run for run in runs if not _never_started(config, run, now)]


def untouched(run: dict[str, object], now: datetime) -> bool:
    """Whether ``run`` reads ``queued`` and GitHub changed nothing on it for the hour since it was created. With no job
    either, it was never started; a caller that has read the run's jobs asks only this."""
    if run.get("status") != "queued":
        return False
    run_id = field_int(run, "id", "a queued run")
    created, updated = _instant(run, "created_at", run_id), _instant(run, "updated_at", run_id)
    return updated <= created and now - created > UNSTARTED_AFTER


def _never_started(config: EvidenceConfig, run: dict[str, object], now: datetime) -> bool:
    if not untouched(run, now):
        return False
    run_id = field_int(run, "id", "a queued run")
    path = f"repos/{config.repo}/actions/runs/{run_id}/jobs?per_page=1"
    if field_int(as_mapping(gh_api(path, login=config.github_login), path), "total_count", path):
        return False
    print(f"deploy-evidence: run {run_id} is left out: queued since {run['created_at']} and still without a job, so "
          "GitHub never started it", file=sys.stderr)
    return True


def _instant(run: dict[str, object], key: str, run_id: int) -> datetime:
    text = str(field_text(run, key, f"queued run {run_id}"))
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EvidenceUnavailableError(f"queued run {run_id}: {key} {text!r} is not an ISO 8601 time") from exc
