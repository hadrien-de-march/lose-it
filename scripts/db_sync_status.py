"""The status file: what this host last did, and what it may do next.

Its own module because `db-sync-agent.py` crossed the 400-line cap, and along a
real seam — everything here is about PERSISTENCE. The tick loop decides; this
decides nothing and only carries the decision across runs.

That boundary is load-bearing rather than tidy. The budget and the backoff live
ONLY here between runs, so a read that silently yields nothing hands a metered
host a fresh allowance and an immediate re-seed. Every failure to read is
therefore a refusal, never a default — including valid JSON of the wrong shape,
which is the same integrity loss as a truncated file and used to be treated as
"no prior state".
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from db_sync_config import DatasetConfig
from db_sync_plan import Backoff, Budget


def status_path(env: dict[str, str] | None = None) -> Path:
    source = env if env is not None else dict(os.environ)
    root = source.get("HSTACK_DB_SYNC_STATE_DIR", "~/.hstack/db-sync")
    return Path(root).expanduser() / "status.json"


def _read_state(path: Path) -> dict[str, object]:
    """Backoff and budget survive across ticks, so they are read back.

    A missing or unreadable file is an empty state, NOT a failure: the first tick
    on a new host has no file, and refusing there would mean the agent could
    never start. A file that exists and is corrupt is different and says so.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise SystemExit(
            f"db-sync-agent: {path} exists but could not be read ({error}); refusing to run "
            f"with an unknown backoff and budget, which would let a metered host re-seed."
        ) from error
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise SystemExit(
            f"db-sync-agent: {path} is not valid JSON ({error}); repair or remove it "
            f"deliberately rather than having this agent overwrite the only record of what "
            f"it last did."
        ) from error
    if not isinstance(parsed, dict):
        raise SystemExit(
            f"db-sync-agent: {path} parsed as {type(parsed).__name__}, not an object; this file "
            f"records the budget and backoff, so starting from nothing would let a metered host "
            f"immediately re-seed. Repair or remove it deliberately."
        )
    return parsed


def _prior(state: dict[str, object], dataset: str) -> dict[str, object]:
    datasets = state.get("datasets")
    if not isinstance(datasets, dict):
        return {}
    entry = datasets.get(dataset)
    return entry if isinstance(entry, dict) else {}


def _as_float(value: object, default: float = 0.0) -> float:
    return float(value) if isinstance(value, (int, float)) else default


def _as_int(value: object, default: int = 0) -> int:
    return int(value) if isinstance(value, (int, float)) else default


def _restore(entry: dict[str, object], config: DatasetConfig) -> tuple[Budget, Backoff]:
    budget = Budget(
        config.budget_bytes_per_hour,
        _as_int(entry.get("budget_spent_bytes")),
        _as_float(entry.get("budget_window_started")),
    )
    backoff = Backoff(
        _as_float(entry.get("backoff_seconds")),
        _as_float(entry.get("next_attempt_at")),
        _as_int(entry.get("consecutive_failures")),
    )
    return budget, backoff


def _carry(budget: Budget, backoff: Backoff) -> dict[str, object]:
    return {
        "budget_spent_bytes": budget.spent_bytes,
        "budget_window_started": budget.window_started,
        "budget_limit_bytes_per_hour": budget.limit_bytes_per_hour,
        "backoff_seconds": backoff.delay_seconds,
        "next_attempt_at": backoff.next_attempt_at,
        "consecutive_failures": backoff.consecutive_failures,
    }


def _skip_state(backoff: Backoff, budget: Budget, prior: dict[str, object]) -> dict[str, object]:
    """A skip is only `idle` when nothing is pending.

    A dataset that is backing off is backing off BECAUSE something failed, and
    the next tick used to overwrite its entry with a clean `idle` — so it left
    `degraded`, the process exited 0, and the unresolved failure became invisible
    on exactly the ticks where it was still true. The error and stderr are
    carried forward verbatim until an attempt actually succeeds.
    """
    carried = _carry(budget, backoff)
    error = prior.get("error")
    if backoff.consecutive_failures and isinstance(error, str) and error:
        stderr = prior.get("stderr", "")
        return {
            "state": "degraded",
            "error": error,
            "stderr": stderr if isinstance(stderr, str) else "",
            **carried,
        }
    return {"state": "idle", **carried}


def _report_degraded(document: dict[str, object], degraded: list[object], path: Path) -> None:
    """Say what broke, on stderr, always.

    The exit code alone tells a scheduler that something failed and nothing about
    which dataset or why, and the status file is read only by someone who already
    suspects a problem. This used to print nothing unless `--print-status` was
    passed, which made the quiet failure the default.
    """
    datasets = document.get("datasets")
    for name in degraded:
        entry = datasets.get(name) if isinstance(datasets, dict) else None
        detail = entry.get("error", "no error recorded") if isinstance(entry, dict) else "unknown"
        stderr = entry.get("stderr", "") if isinstance(entry, dict) else ""
        print(f"db-sync-agent: {name} is DEGRADED: {detail}", file=sys.stderr)
        if isinstance(stderr, str) and stderr.strip():
            print(f"db-sync-agent: {name} reported: {stderr.strip()}", file=sys.stderr)
    print(f"db-sync-agent: full status in {path}", file=sys.stderr)


def write_status(path: Path, document: dict[str, object]) -> None:
    """Replaced by a rename, so a reader never sees half a status.

    Staged under a UNIQUE name: the fixed `.json.new` was shared by a manual run
    overlapping a scheduled tick, so two writers interleaved into one file and
    either one rename failed after the tick's work was done or malformed JSON
    became `status.json`, which every later tick then refused (round 9 of
    hstack#1774, the same class as round 8's staging). Removed on any failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".new")
    staged = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
