"""The board's archive: immutable completed readings and a locked, validated append-only index.

``scripts/check-platform --archive`` publishes one completed reading per run under ``<state_dir>/archive/``:
the full board document in ``runs/<name>.json`` and one summary line in ``history.jsonl`` (row id to status, the
totals, the flags). ``--kpi`` answers from it alone (``check_platform.kpi``). Ported from a consumer's reference
implementation (the reference-port programme, row a30).

A damaged index is refused, never read past: totals that disagree with the row statuses, a duplicate identity or a
snapshot that disagrees with its summary is a named error, because a history that cannot be proven is no history.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from check_platform.context import parse_instant, run_command
from check_platform.rows import Status, displayed_grades

ARCHIVE_DIR = "archive"
HISTORY = "history.jsonl"
SCHEMA_VERSION = 1
SHA = re.compile(r"[0-9a-f]{40}\Z")
STATUSES = tuple(status.value for status in Status)  # every grade the history accepts, DANGER included


def directory(state_dir: Path) -> Path:
    """Where the archive lives: beside the board's cache, in its own directory."""
    return state_dir / ARCHIVE_DIR


def _check_counts(row: dict[str, Any]) -> None:
    states, totals = row["row_statuses"], row["totals"]
    if not isinstance(states, dict) or not states or any(not isinstance(key, str) or not key for key in states):
        raise ValueError("history has invalid row ids")
    if any(status not in STATUSES for status in states.values()):
        raise ValueError("history has an unknown row status")
    grades = displayed_grades(states.values())
    actual = {status: list(states.values()).count(status) for status in grades}
    if totals != {**actual, "total": len(states)}:
        raise ValueError("history counts disagree with row_statuses")


def validate_summary(row: Any) -> dict[str, Any]:
    """One ``history.jsonl`` line, or a named :class:`ValueError`: a legacy or damaged line is never guessed at."""
    if not isinstance(row, dict) or row.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"history summary requires schema_version {SCHEMA_VERSION}")
    parse_instant(row["timestamp"])
    if not isinstance(row["repo"], str) or not SHA.fullmatch(row["collector_sha"]):
        raise ValueError("history has an invalid repo or collector_sha")
    _check_counts(row)
    flags = row["flags"]
    if (not isinstance(flags, dict) or any(type(flags[key]) is not bool for key in ("live", "offline"))
            or not isinstance(flags["sections"], list)):
        raise ValueError("history flags are malformed")
    name = row["archive"]
    if not isinstance(name, str) or Path(name).name != name or not name.endswith(".json"):
        raise ValueError("history archive is not a basename")
    return row


def read_history(archive_dir: Path) -> list[dict[str, Any]]:
    """Every summary, oldest first; no index yet is an empty history."""
    path = archive_dir / HISTORY
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for number, line in enumerate(lines, 1):
        try:
            rows.append(validate_summary(json.loads(line)))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path}:{number}: malformed history: {exc}") from exc
    names = [row["archive"] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: duplicate archive identities")
    return sorted(rows, key=lambda row: parse_instant(row["timestamp"]))


def readings_of(archive_dir: Path, repo: str) -> list[dict[str, Any]]:
    """The summaries of ``repo``'s readings only, oldest first."""
    return [row for row in read_history(archive_dir) if str(row["repo"]).lower() == repo.lower()]


def collector_sha(repo_root: Path) -> str:
    """The exact commit of the board that measured, never a guessed one."""
    result = run_command(["git", "rev-parse", "HEAD"], cwd=repo_root)
    sha = result.stdout.strip()
    if result.returncode or not SHA.fullmatch(sha):
        raise ValueError(f"cannot archive without the board's own commit: `git rev-parse HEAD` in {repo_root} exited "
                         f"{result.returncode} ({result.stderr.strip() or sha!r})")
    return sha


def _summary(payload: dict[str, Any], name: str, completed: datetime) -> dict[str, Any]:
    states = {row["id"]: row["status"] for row in payload["rows"]}
    if len(states) != len(payload["rows"]):
        raise ValueError("cannot archive duplicate row ids")
    return validate_summary({
        "schema_version": SCHEMA_VERSION, "timestamp": completed.isoformat(), "repo": payload["repo"],
        "collector_sha": payload["collector_sha"],
        "flags": {"live": payload["live"], "offline": payload["offline"], "sections": payload["sections"]},
        "totals": payload["totals"], "row_statuses": states, "archive": name})


def _exclusive_json(path: Path, payload: dict[str, Any]) -> None:
    """Publish complete bytes atomically; the hard link refuses an existing identity."""
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def write_archive(archive_dir: Path, payload: dict[str, Any], completed: datetime) -> Path:
    """Publish ``payload`` (the ``--json`` document plus ``collector_sha``) as one completed reading."""
    if completed.tzinfo is None:
        raise ValueError("an archive completion time needs a time zone")
    completed = completed.astimezone(UTC)
    name = f"{completed:%Y%m%dT%H%M%S.%fZ}-{payload['collector_sha'][:12]}.json"
    summary = _summary(payload, name, completed)
    runs = archive_dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    with (archive_dir / "archive.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if any(row["archive"] == name for row in read_history(archive_dir)):
            raise FileExistsError(f"archive collision: {runs / name}")
        _exclusive_json(runs / name, {**payload, "completed": True, "completed_at": completed.isoformat(),
                                      "archive_name": name})
        with (archive_dir / HISTORY).open("a", encoding="utf-8") as index:
            index.write(json.dumps(summary, separators=(",", ":")) + "\n")
            index.flush()
            os.fsync(index.fileno())
    return runs / name


def read_snapshot(archive_dir: Path, summary: dict[str, Any]) -> dict[str, Any]:
    """The full reading a summary names, refused unless it is the same completed reading."""
    path = archive_dir / "runs" / summary["archive"]
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("archive_name") != summary["archive"]:
        raise ValueError(f"{path}: archive identity does not match the snapshot")
    if payload.get("completed") is not True or payload.get("completed_at") != summary["timestamp"]:
        raise ValueError(f"{path}: no matching completed snapshot")
    if _summary(payload, summary["archive"], parse_instant(summary["timestamp"])) != summary:
        raise ValueError(f"{path}: snapshot and history disagree")
    return payload
