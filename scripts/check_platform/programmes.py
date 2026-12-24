"""``programmes`` section: no operator-ruled plan stalls with nothing in flight.

OPERATOR RULING 2026-11-14 ~12:58 Paris ("Ruled programmes never stall"). The grade is
``scripts/check_standing_programmes.py``'s own verdict, fed the repository's open PRs
from the board's GitHub reader; nothing is re-derived here. ``quality`` runs the same
check ``--offline`` (headers only): a stall is a fact about the repository, not about
one PR's diff, so it is graded on this board rather than refusing unrelated merges.
A repository that does not ship the check reads NA.

ONE ROW PER PROGRAMME (OPERATOR 2026-12-09, QTP room: "unfinished program adds a warn to check-platform", "the same
for all hstack repos"): ``programme/<id>`` is WARN while the programme is open and moving, FAIL when stalled, NA when
done or paused, UNKNOWN for a header that cannot be read; ``programmes_goal`` is the goal count line of
``standing_programmes_kpi.py``. ``programmes_in_flight`` stays as the aggregate verdict of the check, unchanged.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from check_platform.context import TTL_LIVE_SECONDS, Context, guarded, run_command
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "programmes"
ROW = "programmes_in_flight"
SCRIPT = "check_standing_programmes.py"
KPI_SCRIPT = "standing_programmes_kpi.py"
GOAL_ROW = "programmes_goal"
PROGRAMME_ROW = "programme/"
PROGRAMME_TARGET = "every operator-ruled programme is done: an open one is a WARN, a stalled one a FAIL"
TARGET = "every open operator-ruled programme with unbuilt PRs has a PR open or an agent in flight (6 h)"
PAGE = 100
PREFIX = "check_standing_programmes: "


def open_prs(ctx: Context) -> list[object]:
    """Open PRs (number and body) of the repository; a full first page is refused rather than graded on a
    partial list. The bodies carry the ``Programme: <id>`` marker the check counts (hstack#4297)."""
    listing = ctx.gh.json(f"repos/{ctx.repo}/pulls?state=open&per_page={PAGE}", jq="[.[] | {number, body}]",
                          ttl=TTL_LIVE_SECONDS)
    if not isinstance(listing, list) or not all(isinstance(pr, dict) and isinstance(pr.get("number"), int)
                                                and not isinstance(pr.get("number"), bool) for pr in listing):
        raise MeasureError("gh api pulls", f"expected a JSON array of {{number, body}}, got {listing!r}")
    if len(listing) >= PAGE:
        raise MeasureError("gh api pulls", f"{len(listing)} open PRs fill one page; the list may be partial")
    return listing


def _row(ctx: Context) -> Row:
    script = ctx.scripts_dir / SCRIPT
    with tempfile.TemporaryDirectory(prefix="programmes-") as scratch:
        # A file, not argv: bodies add up past the 128 KiB cap Linux puts on one argument.
        listing = Path(scratch) / "open-prs.json"
        listing.write_text(json.dumps(open_prs(ctx)), encoding="utf-8")
        argv = [sys.executable, str(script), "--repo-root", str(ctx.repo_root),
                "--base-ref", f"origin/{ctx.evidence.branch}",
                "--open-prs-file", str(listing), "--now", ctx.now.isoformat()]
        proc = run_command(argv, cwd=ctx.repo_root)
    lines = [line.removeprefix(PREFIX) for line in (proc.stdout + proc.stderr).splitlines() if line.strip()]
    if proc.returncode == 0:
        return _passing_row(lines, str(script))
    if proc.returncode != 1:
        raise MeasureError(" ".join(argv[1:3]), f"exit {proc.returncode}: {' '.join(lines)[-VALUE_CHARS:]}")
    failures = "; ".join(line.removeprefix("FAIL ") for line in lines if line.startswith("FAIL "))
    return Row(ROW, SECTION, Status.FAIL, failures[:VALUE_CHARS], TARGET, (str(script),),
               action="launch the builder of each stalled programme's next PR now and stamp programme.in_flight, "
                      "or record the PR's real state (docs/standing-programmes.md)")


def _named(lines: list[str], level: str) -> list[str]:
    return [line.removeprefix(f"{level} ") for line in lines if line.startswith(f"{level} ")]


def _passing_row(lines: list[str], script: str) -> Row:
    """Exit 0: a WARN line (a programme left open with nothing to build) is a WARN row naming the plan, and the
    plans the check could not grade (NOHEADER) are named in the value rather than reduced to a count (hstack#4294).
    A PASS value names what keeps each programme in flight, the PR a body marker counted included (hstack#4297)."""
    summary = "; ".join(_named(lines[:-1], "OK")) or (lines[-1] if lines else "no output")
    warnings, unheaded = _named(lines, "WARN"), _named(lines, "NOHEADER")
    if warnings:
        return Row(ROW, SECTION, Status.WARN, "; ".join(warnings)[:VALUE_CHARS], TARGET, (script,),
                   action="set programme.status: done in each named plan, or add its next PR "
                          "(docs/standing-programmes.md)")
    ungraded = f"; not graded: {'; '.join(unheaded)}" if unheaded else ""
    malformed = _named(lines, "MALFORMED")
    ignored = f"; ignored: {'; '.join(malformed)}" if malformed else ""
    return Row(ROW, SECTION, Status.PASS, f"{summary}{ungraded}{ignored}"[:VALUE_CHARS], TARGET, (script,))


def _kpi_block(ctx: Context) -> dict[str, object] | None:
    """The KPI script's ``--json`` block over the same open PRs; ``None`` only when it is not shipped. Its exit 2 (an
    input it could not read) raises with its own diagnostic: it is a second process with its own reads, so the
    aggregate row may be green while this one failed (WealthVibeManager#173)."""
    script = ctx.scripts_dir / KPI_SCRIPT
    if not script.is_file():
        return None
    with tempfile.TemporaryDirectory(prefix="programmes-kpi-") as scratch:
        listing = Path(scratch) / "open-prs.json"
        listing.write_text(json.dumps(open_prs(ctx)), encoding="utf-8")
        argv = [sys.executable, str(script), "--repo-root", str(ctx.repo_root), "--base-ref",
                f"origin/{ctx.evidence.branch}", "--open-prs-file", str(listing), "--now", ctx.now.isoformat(),
                "--json"]
        proc = run_command(argv, cwd=ctx.repo_root)
    if proc.returncode == 2:
        said = " ".join((proc.stderr or proc.stdout).split())[-VALUE_CHARS:]
        raise MeasureError(" ".join(argv[1:3]), f"exit 2: {said or 'no diagnostic on stderr or stdout'}")
    try:
        block = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MeasureError(" ".join(argv[1:3]), f"exit {proc.returncode}, stdout is not JSON: {exc}") from exc
    if not isinstance(block, dict) or not isinstance(block.get("programmes"), list):
        raise MeasureError(" ".join(argv[1:3]), f"exit {proc.returncode}: no programmes list in {str(block)[:200]}")
    return block


def _programme_row(entry: dict[str, object]) -> Row:
    """One row per programme: open and moving WARN, stalled or failing FAIL, done or paused NA, unreadable UNKNOWN."""
    path, ident = str(entry["path"]), str(entry["id"])
    row_id, evidence = f"{PROGRAMME_ROW}{ident}", (path,)
    raw = entry.get("reasons")
    reasons = "; ".join(map(str, raw)) if isinstance(raw, list) else ""
    if not entry["readable"]:
        return Row(row_id, SECTION, Status.UNKNOWN, f"{path}: {reasons}"[:VALUE_CHARS], PROGRAMME_TARGET, evidence,
                   action=f"fix the programme header of {path} (docs/standing-programmes.md)")
    upcoming = entry.get("next")
    following = f"next {upcoming[0]} ({upcoming[1]})" if isinstance(upcoming, list) else "no unbuilt row"
    head = f"owner {entry.get('owner') or 'none declared'}; {entry['merged']}/{entry['total']} done; {following}"
    if entry["level"] in ("STALLED", "FAIL"):
        age = entry.get("age_hours")
        quiet = "" if not isinstance(age, (int, float)) else f"; quiet {age:.1f} h"
        return Row(row_id, SECTION, Status.FAIL, f"{head}{quiet}; {reasons}"[:VALUE_CHARS], PROGRAMME_TARGET,
                   evidence, action="launch the builder of the next row now and stamp programme.in_flight, or "
                                    "record the real state in the plan (docs/standing-programmes.md)")
    if entry["status"] != "open":
        return Row(row_id, SECTION, Status.NA, f"{head}; status {entry['status']}", PROGRAMME_TARGET, evidence)
    return Row(row_id, SECTION, Status.WARN, f"{head}; {reasons}"[:VALUE_CHARS], PROGRAMME_TARGET, evidence,
               action=f"keep the programme moving until {path} reads status done (an unfinished programme is a WARN)")


def _goal_row(block: dict[str, object]) -> Row:
    """The goal count line of the KPI block as one row: FAIL with a stall, WARN while any programme is open."""
    level, _, text = str(block["goal_line"]).partition(" ")
    status = {"FAIL": Status.FAIL, "WARN": Status.WARN, "OK": Status.PASS}.get(level)
    if status is None:
        raise MeasureError(KPI_SCRIPT, f"unknown goal line {block['goal_line']!r}")
    action = "" if status is Status.PASS else "finish or unstall the programmes named by the programme/<id> rows"
    return Row(GOAL_ROW, SECTION, status, text[:VALUE_CHARS], PROGRAMME_TARGET, (f"scripts/{KPI_SCRIPT}",),
               action=action)


def _programme_rows(ctx: Context) -> list[Row]:
    block = _kpi_block(ctx)
    if block is None:
        return []
    raw = block["programmes"]
    entries = [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []
    return [_goal_row(block), *(_programme_row(entry) for entry in entries)]


def collect(ctx: Context) -> list[Row]:
    if not (ctx.scripts_dir / SCRIPT).is_file():
        return [Row(ROW, SECTION, Status.NA, f"scripts/{SCRIPT} is not shipped in this repository", "no target")]
    return (guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
            + guarded(GOAL_ROW, SECTION, PROGRAMME_TARGET, lambda: _programme_rows(ctx)))
