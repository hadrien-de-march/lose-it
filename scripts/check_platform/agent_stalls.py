"""``host`` rows ``agent_stalls/<session>``: the subagents the stream watchdog killed in 24 h, each with its cause.

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``agent_stalls`` section. A
subagent that ends its turn while a command it started still runs is killed 600 s later ("Agent stalled: no progress for
600s"), and its work so far is paid for twice. At least 14 died that way in two repositories on 2026-12-07.

Local files only: the main transcripts ``~/.claude/projects/<folder>/<session>.jsonl`` written in the last 24 h, of the
folders Claude Code names after this repository's registered worktrees (the shared checkout included; every character of
the path outside ``[A-Za-z0-9]`` becomes ``-``). A session started in a worktree that git no longer registers is not
seen. One stall is the parent's ``enqueue`` record of a failed ``<task-notification>``: the same notification is copied
into later records, and only the enqueue counts. The cause comes from the subagent's transcript
(:mod:`agent_stalls_causes`).

One row per session with a stall, one row for all the others:

* WARN on 1 or 2 stalls in 24 h; FAIL on 3 or more, or on any in the last hour;
* UNKNOWN when the session's transcript, or a folder of them, cannot be read. A cause that cannot be read
  is said beside its stall;
* ``agent_stalls``: PASS with the number of sessions read that have no stall; NA when none was written in 24 h, or on a
  host without ``~/.claude/projects``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.agent_stalls_causes import NOTIFICATION, TASK_ID, cause_at, records
from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row
from check_platform.shared_checkout import listed, registered

SECTION: Final = "host"
PLACE: Final = 210
ROW: Final = "agent_stalls"
WINDOW: Final = timedelta(hours=24)
RECENT: Final = timedelta(hours=1)
FAIL_COUNT: Final = 3
SHOWN: Final = 3
ID_CHARS: Final = 8
MARKER: Final = b"Agent stalled: no progress for"
SUMMARY: Final = re.compile(r'<summary>Agent "(?P<what>[^\n]*)" failed: Agent stalled: no progress for [0-9]+s')
TARGET: Final = (f"no subagent killed by the stream watchdog in 24 h; WARN 1-{FAIL_COUNT - 1}, FAIL {FAIL_COUNT}+ or "
                 "any in the last hour")
ACTION: Final = ("resume or relaunch each agent from its progress file, and brief the next ones on their waits: "
                 "foreground chunks of at most 150 s, and never end a turn while a command the agent started runs")


@dataclass(frozen=True)
class Stall:
    task: str
    at: datetime
    what: str


def session_files(ctx: Context, projects: Path) -> tuple[list[Path], list[Row]]:
    """The main transcripts of this repository's sessions written in the last :data:`WINDOW`, and one UNKNOWN row per
    folder or transcript that cannot be read: it hides no stall of another one."""
    names = {re.sub(r"[^A-Za-z0-9]", "-", entry["worktree"]) for entry in registered(ctx.repo_root)}
    since = (ctx.now - WINDOW).timestamp()
    files: list[Path] = []
    unread: list[Row] = []
    for name in sorted(names):
        try:
            paths = listed(projects / name, "*.jsonl")
        except MeasureError as exc:
            unread.append(unknown_row(f"{ROW}/{name}", SECTION, TARGET, exc))
            continue
        for path in paths:
            try:
                files += [path] if path.stat().st_mtime >= since else []
            except OSError as exc:
                unread.append(unknown_row(f"{ROW}/{path.stem}@{name}", SECTION, TARGET, exc))
    return files, unread


def _reported(record: dict[str, object], where: str) -> list[Stall]:
    """The stalls one ``enqueue`` record of the parent reports, at that record's instant."""
    content, stamp = record.get("content"), record.get("timestamp")
    if not isinstance(content, str) or not isinstance(stamp, str):
        raise MeasureError(where, f"an enqueue record without a text or a timestamp ({stamp!r})")
    found = []
    for note in NOTIFICATION.findall(content):
        task, summary = TASK_ID.search(note), SUMMARY.search(note)
        if task is not None and summary is not None and "<status>failed</status>" in note:
            try:
                found.append(Stall(task.group(1), parse_instant(stamp), summary["what"]))
            except ValueError as exc:
                raise MeasureError(where, f"timestamp {stamp!r}: {exc}") from exc
    return found


def read_stalls(path: Path, since: datetime) -> list[Stall]:
    """The distinct stalls of one session after ``since``, newest first. A resumed agent can stall again: its second
    stall is another instant, so it counts too."""
    found: dict[tuple[str, datetime], Stall] = {}
    for number, record in records(path, MARKER):
        if record.get("type") == "queue-operation" and record.get("operation") == "enqueue":
            for stall in _reported(record, f"read {path} line {number}"):
                found.setdefault((stall.task, stall.at), stall)
    return sorted((stall for stall in found.values() if stall.at >= since), key=lambda stall: stall.at, reverse=True)


def _said(ctx: Context, folder: Path, stall: Stall) -> str:
    try:
        cause = cause_at(folder / f"agent-{stall.task}.jsonl", stall.at).text()
    except MeasureError as exc:
        cause = f"cause not read: {exc.detail}"
    return f'{ctx.when(stall.at)} "{stall.what[:60]}": {cause}'


def _row_id(path: Path, files: Sequence[Path]) -> str:
    """The session's first characters. One session can write in two folders (resumed from another worktree): both
    rows then name their folder, since the archive refuses a board with one id twice."""
    short = path.stem[:ID_CHARS]
    twin = sum(other.stem[:ID_CHARS] == short for other in files) > 1
    return f"{ROW}/{path.stem}@{path.parent.name}" if twin else f"{ROW}/{short}"


def _session_row(ctx: Context, row_id: str, path: Path, stalls: Sequence[Stall]) -> Row:
    failed = len(stalls) >= FAIL_COUNT or ctx.now - stalls[0].at <= RECENT
    shown = "; ".join(_said(ctx, path.with_suffix("") / "subagents", stall) for stall in stalls[:SHOWN])
    more = f"; +{len(stalls) - SHOWN} older" if len(stalls) > SHOWN else ""
    return Row(row_id, SECTION, Status.FAIL if failed else Status.WARN,
               f"{len(stalls)} stall(s) in 24 h{more}; newest first: {shown}"[:VALUE_CHARS], TARGET, (str(path),),
               ACTION)


def _rows(ctx: Context) -> list[Row]:
    projects = ctx.home / ".claude" / "projects"
    if not listed(projects.parent, projects.name):
        return [Row(ROW, SECTION, Status.NA, f"{projects} does not exist: no session runs on this host", TARGET)]
    listed(projects, "*")  # raises, so UNKNOWN, when a file stands in its place or nobody may read it
    (files, rows), quiet = session_files(ctx, projects), 0
    for path in files:
        try:
            stalls = read_stalls(path, ctx.now - WINDOW)
        except MeasureError as exc:
            rows.append(unknown_row(_row_id(path, files), SECTION, TARGET, exc))
            continue
        quiet += not stalls
        rows += [_session_row(ctx, _row_id(path, files), path, stalls)] if stalls else []
    if not files and not rows:
        return [Row(ROW, SECTION, Status.NA, "no session of this repository wrote on this host in 24 h", TARGET)]
    if quiet:
        rows.insert(0, Row(ROW, SECTION, Status.PASS, f"{quiet} of {len(files)} session(s) without a stall in 24 h",
                           TARGET))
    return rows


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _rows(ctx))
