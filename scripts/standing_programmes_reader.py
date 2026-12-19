"""A consumer-declared evidence reader for an ``operational`` plan row (hstack#6208).

Some programmes take their next step as a long job outside the repository (a research run), so neither a run
record's commit (``path``) nor a workflow's last success (``workflow``) tells whether the programme is moving.
A plan row names a reader and a pattern::

    evidence: {reader: research_jobs, match: "instant-gotobi*", max_age_hours: 12}

and the consumer's ``.hstack.yaml`` declares the reader as a command::

    standing_programmes:
      evidence_readers:
        research_jobs: "python3 scripts/research_jobs_latest.py"

The check runs the command from the repository root with the plan's ``match`` as its one extra argument, and
the command prints ONE JSON line, the newest matching job::

    {"state": "running" | "finished" | "failed", "at": "<ISO instant with UTC offset>", "id": "<job id>"}

``running`` is fresh now (``at`` is not needed); ``finished`` is fresh while ``at`` is within ``max_age_hours``;
``failed`` is never fresh (``NotFresh``, the programme reads stalled). A reader that is not declared, cannot
start, exits non-zero, times out, prints no JSON line, or prints an unknown state or an unreadable ``at`` is
``Unreadable``: the check FAILs naming the reader and the cause, and the row never counts as in flight.
Nothing here names a consumer or a job system.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from standing_programmes_prs import (
    KNOB,
    Evidence,
    EvidenceReader,
    HeaderError,
    NotFresh,
    Unreadable,
    instant,
    yaml_load,
)
from standing_programmes_prs import evidence_reader as builtin_reader

READER_TIMEOUT_SECONDS = 60
STATES = ("running", "finished", "failed")


def evidence_commands(config_text: str, source: str) -> dict[str, str]:
    """``standing_programmes.evidence_readers`` of a config text (name to command); absent is empty."""
    raw = yaml_load(config_text, source) if config_text.strip() else {}
    block = raw.get(KNOB) if isinstance(raw, dict) else None
    if not isinstance(block, dict) or "evidence_readers" not in block:
        return {}  # only an omitted key declares nothing: an explicit null is refused below (hstack#6139 #6209)
    readers = block["evidence_readers"]
    if not isinstance(readers, dict) or not all(
            isinstance(name, str) and name and isinstance(cmd, str) and cmd.strip() for name, cmd in readers.items()):
        raise Unreadable(f"{source}: {KNOB}.evidence_readers must map a reader name to a non-empty command string; "
                         f"got {readers!r}")
    return {name: cmd for name, cmd in readers.items()}


def _run(evidence: Evidence, command: str, repo_root: Path) -> str:
    try:
        argv = [*shlex.split(command), evidence.target]
        result = subprocess.run(argv, cwd=repo_root, capture_output=True, text=True, check=False,
                                timeout=READER_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise Unreadable(f"reader command {command!r} timed out after {READER_TIMEOUT_SECONDS} s") from exc
    except (OSError, ValueError) as exc:
        raise Unreadable(f"reader command {command!r} cannot start: {exc}") from exc
    if result.returncode:
        raise Unreadable(f"reader command {command!r} exited {result.returncode}: "
                         f"{result.stderr.strip()[:300]}")
    return result.stdout  # raw: _record counts its lines


def _record(evidence: Evidence, command: str, out: str) -> dict[str, object]:
    """The one-line job record ``out`` holds, with a known state and a non-empty string ``id``; else Unreadable.
    Only the line's own final newline may follow it: a blank line before or after it is a second line."""
    lines = out.removesuffix("\n").split("\n")
    if len(lines) != 1:
        raise Unreadable(f"reader command {command!r} must print exactly one JSON line; got {len(lines)} lines "
                         f"({out[:80]!r})")
    try:
        record: object = json.loads(out)
    except ValueError as exc:
        raise Unreadable(f"reader command {command!r} printed no JSON line ({out[:80]!r}): {exc}") from exc
    if not isinstance(record, dict) or record.get("state") not in STATES:
        raise Unreadable(f"reader command {command!r} must print an object whose state is one of "
                         f"{list(STATES)}; got {out[:120]!r}")
    ident = record.get("id")
    if not isinstance(ident, str) or not ident.strip():
        raise Unreadable(f"reader command {command!r} must print a non-empty string 'id' for the job; "
                         f"got {ident!r}")
    return record


def read_command(evidence: Evidence, commands: dict[str, str], repo_root: Path, now: datetime | None) -> datetime:
    """The instant a declared reader measures for ``evidence``: ``now`` while a job runs, a finished job's ``at``;
    ``NotFresh`` for a failed one; ``Unreadable`` for any reader that cannot answer."""
    command = commands.get(evidence.reader)
    if command is None:
        raise Unreadable(f"no command is declared for it in {KNOB}.evidence_readers of the "
                         f".hstack.yaml (declared: {sorted(commands) or 'none'})")
    record = _record(evidence, command, _run(evidence, command, repo_root))
    state, ident = record["state"], str(record["id"])
    if state == "failed":
        raise NotFresh(f"newest matching job {ident} failed")
    if state == "running":
        return now or datetime.now(UTC)
    stamp = record.get("at")
    return instant(stamp if isinstance(stamp, str) else "", f"reader {evidence.reader!r} printed no 'at' for "
                      f"the finished job {ident}")


def reader_evidence(where: str, value: dict[object, object]) -> Evidence:
    """A row's ``evidence`` naming a ``reader``: exactly ``reader``, ``match``, ``max_age_hours``."""
    if set(map(str, value)) != {"reader", "match", "max_age_hours"}:
        raise HeaderError(f"{where}.evidence with a reader needs exactly reader, match and max_age_hours, got keys "
                          f"{sorted(map(str, value))}")
    name, match, hours = value["reader"], value["match"], value["max_age_hours"]
    for field, text in (("reader", name), ("match", match)):
        if not isinstance(text, str) or not text.strip():
            raise HeaderError(f"{where}.evidence.{field} must be a non-empty string, got {text!r}")
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours < float("inf"):
        raise HeaderError(f"{where}.evidence.max_age_hours must be a positive number of hours, got {hours!r}")
    return Evidence("reader", str(match).strip(), timedelta(hours=hours), str(name).strip())


def evidence_reader(repo_root: Path, ref: str | None, commands: Mapping[str, str] | None = None,
                    now: datetime | None = None) -> EvidenceReader:
    """``standing_programmes_prs.evidence_reader`` that also reads the declared ``commands`` (reader evidence)."""
    builtin = builtin_reader(repo_root, ref)

    def read(evidence: Evidence) -> datetime:
        if evidence.source == "reader":
            return read_command(evidence, dict(commands or {}), repo_root, now)
        return builtin(evidence)
    return read
