#!/usr/bin/env python3
"""Hourly re-verification of the exact, deterministic cancel refusal pair (#4232).

This is temporary, attempt-scoped state, never the operator's allowlist. After
both refusals, one run GET per hour suffices while its state is unchanged. A
changed run returns to ci-heartbeat-probes.sh's complete cancellation guards.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

BACKOFF_SECONDS = 3600
COMPLETED_REFUSAL = "Cannot cancel a workflow run that is completed"
# GitHub changed the wording of the 409 for a run that is not queued: old "has not yet queued",
# now "has not been queued yet". Every site matches both through this one pattern.
NOT_QUEUED_PATTERN = r"has not (?:yet queued|been queued yet)"
ATTEMPTS_BEFORE_HOURLY = 3
ATTEMPT_STATE_TTL_SECONDS = 24 * 3600
ERROR_SUFFIX = r"\.?(?: \(https?://[^\s()]+\))?(?: \(HTTP [0-9]{3}\))?\s*$"
RUN_FIELDS = ("id", "run_attempt", "status", "run_started_at", "updated_at", "head_sha")


def completed_refusal(error: str) -> bool:
    """Only this cancel refusal licenses probing the force-cancel response."""
    return any(re.search(re.escape(COMPLETED_REFUSAL) + ERROR_SUFFIX, line) for line in error.splitlines())


def exact_refusal_pair(cancel_error: str, force_error: str) -> bool:
    """Call only after BOTH commands failed; HTTP 409 must accompany the second message."""
    return completed_refusal(cancel_error) and any(
        re.search(NOT_QUEUED_PATTERN + ERROR_SUFFIX, line, re.IGNORECASE)
        and re.search(r"\bHTTP 409\b", line)
        for line in force_error.splitlines()
    )


def not_queued_refusal(text: str) -> bool:
    """True when any line carries either wording of the not-queued 409."""
    return re.search(NOT_QUEUED_PATTERN, text, re.IGNORECASE) is not None


def _attempts_path(directory: Path, run_id: int) -> Path:
    return directory / f"{run_id}.attempts.json"


def _read_attempts(path: Path) -> tuple[int, int] | None:
    """(attempts, last_attempt) of one record; None when missing; an unreadable record is never reset."""
    try:
        state = json.loads(path.read_text())
        return int(state["attempts"]), int(state["last_attempt"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"cannot read cancel attempts at {path}: {exc}") from exc


def cancel_gate(directory: Path, run_id: int, now: int) -> bool:
    """True when a cancel may be issued: under 3 failed tries, or an hour since the last one."""
    path = _attempts_path(directory, run_id)
    record = _read_attempts(path)
    if record is None:
        return True
    attempts, last = record
    if now < last or now - last >= ATTEMPT_STATE_TTL_SECONDS:
        path.unlink(missing_ok=True)
        return True
    return attempts < ATTEMPTS_BEFORE_HOURLY or now - last >= BACKOFF_SECONDS


def cancel_failed(directory: Path, run_id: int, now: int) -> None:
    """Count one failed cancel; the third and later ones are then retried once an hour."""
    path = _attempts_path(directory, run_id)
    record = _read_attempts(path)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"attempts": (record[0] if record else 0) + 1, "last_attempt": now}
    with tempfile.NamedTemporaryFile("w", dir=directory, prefix=".tmp-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(payload, handle)
            handle.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def expire_attempts(directory: Path, now: int) -> list[str]:
    """Drop every record older than 24 h, whether or not its run is still queued; return the faults."""
    faults: list[str] = []
    try:
        paths = sorted(path for path in directory.iterdir() if path.name.endswith(".attempts.json"))
    except FileNotFoundError:
        return faults
    except OSError as exc:
        return [f"cannot list cancel attempts in {directory}: {exc}"]
    for path in paths:
        try:
            record = _read_attempts(path)
            if record is not None and (now < record[1] or now - record[1] >= ATTEMPT_STATE_TTL_SECONDS):
                path.unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            faults.append(str(exc))
    return faults


def run_signature(run: dict[str, object]) -> dict[str, object]:
    """Keep identity and transition fields, excluding changing URLs and other metadata."""
    for key in ("id", "run_attempt"):
        value = run.get(key)
        if type(value) is not int or value < 1:
            raise ValueError(f"run {key} must be a positive integer: {value!r}")
    if not isinstance(run.get("status"), str) or not isinstance(run.get("run_started_at"), str):
        raise ValueError("run must carry status and run_started_at strings")
    return {key: run.get(key) for key in RUN_FIELDS}


def record_refusal(directory: Path, repo: str, run: dict[str, object], now_epoch: int) -> None:
    """Atomically persist a proven pair (or its unchanged hourly readback)."""
    signature = run_signature(run)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{signature['id']}.json"
    payload = {"repo": repo, "run": signature, "checked_at": now_epoch}
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(payload, handle)
            handle.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def fetch_run(repo: str, run_id: int) -> dict[str, object]:
    """One bounded GET, using the heartbeat's process-local GH_TOKEN."""
    command = ["gh", "api", f"repos/{repo}/actions/runs/{run_id}"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=25, check=False)
    if result.returncode:
        raise ValueError(f"run {run_id} GET failed (rc={result.returncode}): {result.stderr.strip()}")
    run = json.loads(result.stdout)
    if not isinstance(run, dict):
        raise ValueError(f"run {run_id} GET returned a non-object")
    return run


def _read_record(path: Path) -> dict[str, object] | None:
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or type(record.get("checked_at")) is not int:
        raise ValueError(f"{path}: invalid backoff record")
    run = record.get("run")
    if not isinstance(run, dict):
        raise ValueError(f"{path}: invalid run in backoff record")
    run_signature(run)
    return record


def _backed_off(
    path: Path, repo: str, run_id: int, attempt: int | None, now: int,
    probe: Callable[[str, int], dict[str, object]], messages: list[str],
) -> bool:
    record = _read_record(path)
    if record is None:
        return False
    run, checked = record["run"], record["checked_at"]
    assert isinstance(run, dict) and isinstance(checked, int)
    if record.get("repo") != repo or run["id"] != run_id or run["run_attempt"] != attempt or now < checked:
        path.unlink()
        return False
    if now - checked < BACKOFF_SECONDS:
        return True
    fresh = run_signature(probe(repo, run_id))
    if fresh != run:
        path.unlink()
        return False
    record_refusal(path.parent, repo, fresh, now)
    messages.append(backoff_message(run_id))
    return True


def backoff_message(run_id: int) -> str:
    """One loud diagnostic at entry and at each unchanged hourly readback."""
    return (f"ZOMBIE run {run_id}: cancel refused as completed AND force-cancel HTTP 409 "
            "has not been queued yet; backing off for 3600s, re-verifying hourly until "
            "GitHub changes the run or an operator allowlists it; NOT auto-allowlisted")


def filter_zombies(
    zombies: list[tuple[int, int | None]], directory: Path, repo: str, now_epoch: int,
    *, probe: Callable[[str, int], dict[str, object]] = fetch_run,
) -> tuple[list[tuple[int, int | None]], list[str]]:
    """Suppress only known unchanged refusals; faults stay loud and retry normally."""
    pending: list[tuple[int, int | None]] = []
    messages: list[str] = []
    for run_id, attempt in zombies:
        path = directory / f"{run_id}.json"
        try:
            if _backed_off(path, repo, run_id, attempt, now_epoch, probe, messages):
                continue
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            messages.append(f"ZOMBIE run {run_id}: backoff FAILED at {path}: {exc}; retrying normal guards")
            try:
                path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                messages.append(f"ZOMBIE run {run_id}: cannot remove faulty backoff {path}: {cleanup_error}")
        pending.append((run_id, attempt))
    return pending, messages


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    completed = commands.add_parser("completed")
    completed.add_argument("cancel_error")
    record = commands.add_parser("record")
    record.add_argument("directory", type=Path)
    record.add_argument("repo")
    record.add_argument("run_json", type=Path)
    record.add_argument("cancel_error")
    record.add_argument("force_error")
    gate = commands.add_parser("cancel-gate")
    gate.add_argument("directory", type=Path)
    gate.add_argument("run_id", type=int)
    failed = commands.add_parser("cancel-failed")
    failed.add_argument("directory", type=Path)
    failed.add_argument("run_id", type=int)
    expired = commands.add_parser("cancel-expire")
    expired.add_argument("directory", type=Path)
    cleared = commands.add_parser("cancel-clear")
    cleared.add_argument("directory", type=Path)
    cleared.add_argument("run_id", type=int)
    return parser


def _attempt_command(args: argparse.Namespace) -> int:
    """Exit 0 go, 1 wait (cancel-gate only), 2 a state fault (named on stderr, never a reset)."""
    now = int(time.time())
    try:
        if args.command == "cancel-gate":
            return 0 if cancel_gate(args.directory, args.run_id, now) else 1
        if args.command == "cancel-failed":
            cancel_failed(args.directory, args.run_id, now)
        elif args.command == "cancel-expire":
            faults = expire_attempts(args.directory, now)
            if faults:
                print("; ".join(faults), file=sys.stderr)
                return 2
        else:
            _attempts_path(args.directory, args.run_id).unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        print(f"{args.command} failed for {args.directory}: {exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str]) -> int:
    """Recognize a failed cancel or record the two failures and guarded run snapshot."""
    args = _parser().parse_args(argv)
    if args.command == "completed":
        return 0 if completed_refusal(args.cancel_error) else 1
    if args.command.startswith("cancel-"):
        return _attempt_command(args)
    if not exact_refusal_pair(args.cancel_error, args.force_error):
        return 1
    try:
        run = json.loads(args.run_json.read_text())
        if not isinstance(run, dict):
            raise ValueError(f"{args.run_json}: expected run object")
        record_refusal(args.directory, args.repo, run, int(time.time()))
        print(backoff_message(run["id"]))
    except (OSError, ValueError) as exc:
        print(f"zombie backoff record FAILED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
