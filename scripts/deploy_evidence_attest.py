#!/usr/bin/env python3
"""Deploy attestations: what the evidence gate proved on ONE SHA, how long the check took, sealed by sha256.

Every gate run (green or not) writes ``<state_dir>/attestations/<sha>-<stamp>.json``
and appends the same record to ``<state_dir>/attestations.jsonl``. The record
carries the SHA, the verdict, the exact-SHA quality proof (run and job URLs),
each shard's proof URL, the deploy-focus-quality window state, and the check's
``started_at``/``finished_at``/``duration_seconds`` against
``phase0_budget_seconds``. ``sha256`` is computed over the canonical JSON of
every other field, so an edited record no longer verifies.

``--report [--since 7d]`` reads the ledger and prints one line per check (Paris
time), the verdict, the duration against the budget, and whether the seal
verifies. The seal is checked FIRST on every record, whatever its age; it
exits 1 on any broken seal, on a malformed sealed record in range, or when
a sealed SATISFIED check in range blew the budget.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_config import CONFIG_PATH, EvidenceConfig, load  # noqa: E402

SCHEMA = 1
PARIS = ZoneInfo("Europe/Paris")


def seal(record: dict[str, object]) -> str:
    body = {key: value for key, value in record.items() if key != "sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build(sha: str, verdict: str, parts: dict[str, object], started: datetime, finished: datetime,
          budget_seconds: int) -> dict[str, object]:
    """The sealed attestation record; ``parts`` holds the quality, shards and window blocks."""

    duration = round((finished - started).total_seconds(), 1)
    record: dict[str, object] = {
        "schema": SCHEMA, "sha": sha, "verdict": verdict, **parts,
        "check": {"started_at": started.isoformat(timespec="seconds"),
                  "finished_at": finished.isoformat(timespec="seconds"), "duration_seconds": duration,
                  "budget_seconds": budget_seconds, "within_budget": duration <= budget_seconds},
    }
    record["sha256"] = seal(record)
    return record


def write(config: EvidenceConfig, record: dict[str, object], finished: datetime) -> Path:
    """Persist ``record`` as its own file and as one ledger line; returns the file."""

    root = config.state_path
    folder = root / "attestations"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{record['sha']}-{finished.astimezone(UTC):%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with (root / "attestations.jsonl").open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(record, sort_keys=True) + "\n")
    return path


def _since(text: str) -> timedelta:
    unit = {"h": 3600, "d": 86400}.get(text[-1:])
    if unit is None or not text[:-1].isdigit():
        raise argparse.ArgumentTypeError(f"--since must look like 7d or 12h, got {text!r}")
    return timedelta(seconds=int(text[:-1]) * unit)


def _record(line: str) -> dict[str, object]:
    """One ledger line; a line that is not a JSON object becomes a record the report names MALFORMED."""

    try:
        value: object = json.loads(line)
    except json.JSONDecodeError:
        return {"sha": f"<unparsable ledger line {line[:40]!r}>"}
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {"sha": "<non-object>"}


def _finished(record: dict[str, object]) -> datetime | None:
    """The record's ``check.finished_at``, or ``None`` when it is unreadable. Call ONLY on a sealed record."""

    check = record.get("check")
    if not isinstance(check, dict):
        return None
    try:
        return datetime.fromisoformat(str(check["finished_at"]))
    except (KeyError, ValueError):
        return None


def _sealed_line(record: dict[str, object], finished: datetime) -> tuple[str, bool]:
    """The line of a SEALED record and whether it is bad (a SATISFIED check over budget)."""

    check = record["check"]
    assert isinstance(check, dict)
    bad = record.get("verdict") == "SATISFIED" and check.get("within_budget") is not True
    return (f"{finished.astimezone(PARIS):%Y-%m-%d %H:%M} Paris  {str(record.get('sha'))[:12]}  "
            f"{record.get('verdict')}  {check.get('duration_seconds')}s/{check.get('budget_seconds')}s  "
            f"seal=ok{'  <-- OVER BUDGET' if bad else ''}"), bad


def report_lines(records: list[dict[str, object]], now: datetime, since: timedelta) -> tuple[list[str], bool]:
    """``(lines, ok)``. The SEAL is verified FIRST, for every record: no field of an unsealed record (its
    verdict, its timestamps, its budget flag) decides anything, so a broken seal fails the report whatever
    the record claims and whatever its age. Sealed records outside ``since`` are skipped; a sealed record
    with an unreadable timestamp, or a sealed SATISFIED check over budget, fails the report too."""

    lines, ok = [], True
    for record in records:
        if record.get("sha256") != seal(record):
            lines.append(f"BROKEN SEAL on the record for {str(record.get('sha'))[:40]}: edited or malformed")
            ok = False
            continue
        finished = _finished(record)
        if finished is None:
            lines.append(f"MALFORMED sealed record for {record.get('sha')}: no readable check.finished_at")
            ok = False
            continue
        if finished < now - since:
            continue
        line, bad = _sealed_line(record, finished)
        lines.append(line)
        ok = ok and not bad
    return lines, ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report the deploy attestation ledger.")
    parser.add_argument("--report", action="store_true", required=True)
    parser.add_argument("--since", type=_since, default=timedelta(days=7))
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    args = parser.parse_args(argv)
    ledger = load(args.config).state_path / "attestations.jsonl"
    if not ledger.exists():
        print(f"deploy-evidence: no attestation ledger at {ledger}; no deploy check has run on this host")
        return 0
    records = [_record(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    lines, ok = report_lines(records, datetime.now(UTC), args.since)
    print("\n".join(lines) or "deploy-evidence: no check in range")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
