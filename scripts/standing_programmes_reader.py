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

It also reads the MERGED pull requests that carry a ``Programme: <id>/<row>`` line (one ``gh pr list --state merged
--search`` call per repository, at most ``MERGED_LIMIT`` PRs, newest first): such a PR built that row, so a plan row
still reading ``todo`` or ``building`` is a stale record (a WARN naming the row and the PR), never a stall.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from standing_programmes_prs import (
    KNOB,
    MARKER,
    Evidence,
    EvidenceReader,
    HeaderError,
    NotFresh,
    Unreadable,
    instant,
    parse_listing,
    yaml_load,
)
from standing_programmes_prs import evidence_reader as builtin_reader

READER_TIMEOUT_SECONDS = 60
STATES = ("running", "finished", "failed")
MERGED_LIMIT = 500  # gh pages 100 PRs per GraphQL search call: at most 5 pages per repository
MERGED_SEARCH = "Programme in:body sort:created-desc"
PR_STATES = ("OPEN", "CLOSED", "MERGED")
STALE_ROW = "plan row stale"
MERGED_ARGV = ("gh", "pr", "list", "--state", "merged", "--search", MERGED_SEARCH, "--limit", str(MERGED_LIMIT),
               "--json", "number,body,state")
#: The ``--merged-prs-file`` help of both CLIs: the exact search a saved listing must come from.
MERGED_HELP = f"a saved listing of `{shlex.join(MERGED_ARGV)}`, read instead of that search"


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


def parse_merged(text: str, source: str) -> dict[int, str]:
    """``{number: body}`` of the MERGED PRs of a ``gh pr list --json number,body,state`` listing. A PR closed
    unmerged or still open never counts; an item without a known ``state`` is ``Unreadable``, never guessed."""
    listing = parse_listing(text, source)  # validates the JSON array, each number and body
    raw: object = json.loads(text)
    assert isinstance(raw, list)
    states = {item["number"]: item.get("state") for item in raw}
    unknown = sorted(number for number, state in states.items() if state not in PR_STATES)
    if unknown:
        raise Unreadable(f"{source}: PR(s) {unknown} carry no state among {list(PR_STATES)}: a listing of merged "
                         "PRs needs --json number,body,state")
    return {number: body for number, body in listing.items() if states[number] == "MERGED"}


def load_merged(path: Path) -> dict[int, str]:
    """The merged-PR listing a caller saved to ``path``."""
    try:
        return parse_merged(path.read_text(encoding="utf-8"), str(path))
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(f"{path}: cannot read the merged-PR listing: {exc}") from exc


def fetch_merged_prs(repo_root: Path) -> dict[int, str]:
    """The repository's merged PRs whose body mentions a programme, from ONE ``gh pr list`` search; any failure
    is ``Unreadable`` (the run reads UNREADABLE, never green)."""
    try:
        result = subprocess.run(list(MERGED_ARGV), cwd=repo_root, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise Unreadable(f"gh pr list --state merged cannot start: {exc}") from exc
    if result.returncode:
        raise Unreadable(f"gh pr list --state merged failed (exit {result.returncode}): {result.stderr.strip()}")
    return parse_merged(result.stdout, "gh pr list --state merged")


def merged_listing(repo_root: Path, saved: Path | None, search: bool) -> dict[int, str] | None:
    """The merged PRs a run grades with: the ``saved`` listing when given (never searched then), else the live
    search when ``search``, else ``None`` (not read)."""
    if saved is not None:
        return load_merged(saved)
    return fetch_merged_prs(repo_root) if search else None


def merged_rows(merged: Mapping[int, str], ident: str) -> dict[str, int]:
    """``{row: newest merged PR}`` for every whole line ``Programme: <ident>/<row>`` of a merged PR body; the id
    and the row match exactly, and a line naming only the programme names no row."""
    rows: dict[str, int] = {}
    for number, body in sorted(merged.items(), reverse=True):
        for line in body.splitlines():
            found = MARKER.fullmatch(line.rstrip())
            if found is not None and found["id"] == ident and found["row"]:
                rows.setdefault(found["row"], number)
    return rows


def merged_unbuilt(ident: str, rows: Sequence[tuple[str, str]], merged: Mapping[int, str] | None,
                   found: list[tuple[str, str]]) -> frozenset[str]:
    """The keys of the ``todo``/``building`` (key, state) rows a merged PR names, each with one WARN in ``found``;
    empty when the merged PRs were not read (``None``)."""
    built = merged_rows(merged, ident) if merged is not None else {}
    stale = [(key, built[key]) for key, state in rows if state in ("todo", "building") and key in built]
    found += [("WARN", f"{STALE_ROW}: {ident}/{key} merged as #{number}: record the row merged (pr: {number}) "
                       "in the plan") for key, number in stale]
    return frozenset(key for key, _ in stale)
