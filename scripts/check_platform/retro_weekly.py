"""Section ``retro``, row ``retro_weekly``: is the retrospective run every week, and are its applied findings judged?

ONE row (qtp-reference-2026-12/a36), FAIL on either half:

* **The last retrospective** is the newest of (a) a committed report, ``<retro.reports_dir>/<YYYY-MM-DD>*.md`` whose
  first line opens ``# Retrospective`` (what ``scripts/retrospective report`` writes; a measurement note in that folder
  has another title and does not count), read from the checkout's HEAD through git, so an uncommitted draft does not
  count, and dated at the start of its day; and (b) this repository's newest completed weekly run, a line of
  ``runs.jsonl`` in ``retro.weekly.out_dir`` (``retro.weekly``), whose report must exist with that title. Older than
  the period (``retro.weekly.window_days`` plus :data:`GRACE_DAYS`) is FAIL. None at all is FAIL once the ledger holds a
  finding, and UNMEASURED before: a repository that only received the files has not stopped anything.
* **The applied findings**: the next retrospective re-measures every applied finding and moves it to ``verified`` or
  back to ``open``. One still ``applied`` past its due day (its metric's ``by``, and at least one period after it was
  applied) is owed that verdict: FAIL.

A ledger that does not load, a git read that fails, a report dated ahead, a completion line that does not parse or is
dated in the future, and a newest run whose report is missing raise, so the guarded builder turns them into UNKNOWN: an
unreadable input never reads PASS. NA where the ``retro`` template group is not rendered.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

from check_platform.context import Context, guarded, parse_instant, run_command
from check_platform.rows import MeasureError, Row, Status

if TYPE_CHECKING:  # the retro group is optional: only ``collect`` finds out whether it is there
    from retro.config import RetroConfig
    from retro.schema import Finding

SECTION: Final = "retro"
PLACE: Final = 10
ROW: Final = "retro_weekly"
#: Days a weekly run may be late before the row says so. UNVALIDATED: one day.
GRACE_DAYS: Final = 1
REPORT_TITLE: Final = "# Retrospective"
DATED_NAME: Final = re.compile(r"^(\d{4}-\d{2}-\d{2})")
EVIDENCE_CAP: Final = 15
TARGET: Final = ("a committed `# Retrospective` report or a completed weekly run within the weekly period, and no "
                 "applied finding past its due day still waiting for its verdict (verified or reopened)")
ACTION_STALE: Final = ("run `bash scripts/retrospective-weekly.sh` now, then record its findings and commit its report "
                       "(docs/retrospective.md, \"The weekly run\"); a person loads the weekly schedule from "
                       "scripts/launchd/retrospective-weekly.plist.template")
ACTION_START: Final = ("nothing has stopped here, the retrospective was never started: run "
                       "`bash scripts/retrospective-weekly.sh` once, then let a person load the weekly schedule "
                       "(docs/retrospective.md, \"The weekly run\"); or turn templates.retro off")
ACTION_OWED: Final = ("for a finding with a metric, `scripts/retrospective findings measure <id> --value <v> --note "
                      "'<command>'`; for one without, check its evidence (docs/retrospective.md section 7); then "
                      "`scripts/retrospective findings set-status <id> <verified|open> --note '<evidence>'`")


@dataclass(frozen=True)
class Retro:
    """One retrospective: when it counts from, where it is, and what it is."""

    when: datetime
    where: str
    label: str


def _git(repo_root: Path, *args: str) -> str:
    """One git read of the checkout; a non-zero exit raises naming the command and git's stderr."""
    done = run_command(["git", *args], cwd=repo_root)
    if done.returncode:
        raise MeasureError(f"git {' '.join(args)}", f"exited {done.returncode} in {repo_root}: {done.stderr.strip()}")
    return done.stdout


def _names(repo_root: Path, revision: str, folder: str) -> list[str]:
    """The files directly in ``folder`` at ``revision``; none when the revision has no such folder."""
    listed = _git(repo_root, "ls-tree", "--full-tree", "--name-only", "-z", revision, "--", f"{folder.rstrip('/')}/")
    return [name for name in listed.split("\0") if name]


def committed(ctx: Context, folder: str) -> Retro | None:
    """The newest report committed at the checkout's HEAD, dated at 00:00 of its file name's day.

    Names and titles come from ONE revision, never from the working tree or the index: a report that
    ``scripts/retrospective report`` wrote and nobody committed yet does not count.
    """
    zone = ZoneInfo(ctx.board.timezone)
    revision = _git(ctx.repo_root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    for path in sorted(_names(ctx.repo_root, revision, folder), key=lambda one: one.rsplit("/", 1)[-1], reverse=True):
        match = DATED_NAME.match(path.rsplit("/", 1)[-1])
        if not match or not path.endswith(".md"):
            continue
        if not _git(ctx.repo_root, "show", f"{revision}:{path}").startswith(REPORT_TITLE):
            continue
        when = datetime.combine(date.fromisoformat(match[1]), time(0), zone)
        if when - ctx.now > timedelta(days=1):  # a day ahead is another time zone's today
            raise MeasureError(f"git show HEAD:{path}", f"the report is dated in the future ({match[1]})")
        return Retro(when, path, f"the report of {match[1]}")
    return None


def _titled(path: Path) -> bool:
    with path.open(encoding="utf-8") as handle:
        return handle.readline().startswith(REPORT_TITLE)


@dataclass(frozen=True)
class Run:
    """One completion line: when the run ended, its report, the checkout it read, and which line it is."""

    when: datetime
    report: Path
    repo_root: Path
    what: str


def _run_of(ctx: Context, line: str, runs: Path, number: int) -> Run:
    command, what = f"read {runs}", f"{runs.name} line {number}"
    try:
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("not a JSON object")
        run = Run(parse_instant(str(entry["completed_at"])), Path(str(entry["report"])),
                  Path(str(entry["repo_root"])), what)
    except (ValueError, KeyError) as exc:
        raise MeasureError(command, f"{what} is unreadable: {type(exc).__name__}: {exc}") from exc
    if run.when > datetime.now(UTC):  # not ctx.now: the board runs for minutes, and a run may end meanwhile
        raise MeasureError(command, f"{what} is dated in the future ({run.when.isoformat()})")
    return run


def _git_dir(checkout: Path) -> str:
    """The git directory that a clone and its worktrees share."""
    return _git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()


def _own(ctx: Context, roots: set[Path]) -> set[Path]:
    """The checkouts among ``roots`` that belong to this repository's clone. ``retro.weekly.out_dir`` has one default
    for every repository of a host, so another one's run may be in the same file."""
    here = _git_dir(ctx.repo_root)
    return {root for root in roots if (root / ".git").exists() and _git_dir(root) == here}


def weekly_run(ctx: Context, config: RetroConfig) -> tuple[Retro | None, int]:
    """This repository's newest completed weekly run on this host, and how many lines are not its own. Only the newest
    run's report is opened: an older one may have been cleaned away."""
    from retro.weekly import RUNS_NAME, weekly_dir  # the optional retro group

    runs = weekly_dir(ctx.home, config) / RUNS_NAME
    if not runs.exists():
        return None, 0
    lines = runs.read_text(encoding="utf-8").splitlines()
    every = [_run_of(ctx, line, runs, number) for number, line in enumerate(lines, 1) if line.strip()]
    roots = _own(ctx, {run.repo_root for run in every})
    own = [run for run in every if run.repo_root in roots]
    if not own:
        return None, len(every)
    last = max(own, key=lambda run: run.when)
    if not last.report.is_file() or not _titled(last.report):
        raise MeasureError(f"read {runs}", f"{last.what} names {last.report}, which is missing or not a "
                                           f"`{REPORT_TITLE}` report")
    return (Retro(last.when, str(last.report), f"the weekly run completed {ctx.when(last.when)}"),
            len(every) - len(own))


def due_day(finding: Finding, period: timedelta) -> date:
    """The day an applied finding's verdict is owed: a period after it was applied, and not before its metric's by."""
    history = finding.raw.get("history")
    entries = [one for one in history if isinstance(one, dict) and one.get("status") == "applied"] if isinstance(
        history, list) else []
    if not entries:
        raise MeasureError("scripts/retrospective findings list --status applied",
                           f"finding {finding.id} is applied but its history holds no `applied` entry")
    due = date.fromisoformat(str(entries[-1]["date"])) + period
    metric = finding.raw.get("metric")
    return max(due, date.fromisoformat(str(metric["by"]))) if isinstance(metric, dict) else due


def owed(findings: list[Finding], today: date, period: timedelta) -> list[str]:
    """``<id> (due <day>, <owner>)`` of every applied finding past its due day, the oldest due first."""
    late = sorted((due_day(one, period), one.id, one.owner) for one in findings if one.status == "applied")
    return [f"{identifier} (due {day.isoformat()}, {owner})" for day, identifier, owner in late if day < today]


def _findings(ctx: Context, config: RetroConfig) -> list[Finding]:
    """The ledger; none where neither the checkout nor its HEAD has the folder (``findings add`` creates it)."""
    from retro import store  # the optional retro group

    folder = ctx.repo_root / config.ledger_dir
    if not folder.exists() and not _names(ctx.repo_root, "HEAD", config.ledger_dir):
        return []
    return store.load(folder, config)


def _last(ctx: Context, config: RetroConfig) -> tuple[Retro | None, str]:
    report = committed(ctx, config.reports_dir)
    weekly, foreign = weekly_run(ctx, config)
    found = [one for one in (report, weekly) if one]
    if not found:
        others = f"; {foreign} run(s) of another repository or a removed checkout not counted" if foreign else ""
        return None, (f"no retrospective found (no committed report in {config.reports_dir}, no completed weekly run "
                      f"on this host{others})")
    last = max(found, key=lambda one: one.when)
    days = max(ctx.now - last.when, timedelta(0)).total_seconds() / 86400
    return last, f"last retrospective: {last.label}, {days:.1f} d ago ({last.where})"


def row(ctx: Context, config: RetroConfig) -> Row:
    period = timedelta(days=config.weekly.window_days + GRACE_DAYS)
    last, age = _last(ctx, config)
    findings = _findings(ctx, config)
    target = f"{TARGET}; period {period.days} days"
    if last is None and not findings:
        return Row(ROW, SECTION, Status.UNMEASURED, f"{age}; the findings ledger is empty", target, (), ACTION_START)
    late = owed(findings, ctx.now.astimezone(ZoneInfo(ctx.board.timezone)).date(), period)
    counts = {status: sum(1 for one in findings if one.status == status) for status in ("applied", "verified")}
    value = (f"{age}; {len(late)} of {counts['applied']} applied finding(s) past their due day without a verdict; "
             f"{counts['verified']} verified")
    actions = [ACTION_STALE] if last is None or ctx.now - last.when > period else []
    actions += [ACTION_OWED] if late else []
    evidence = ([last.where] if last else []) + late[:EVIDENCE_CAP]
    if len(late) > EVIDENCE_CAP:
        evidence.append(f"... {len(late) - EVIDENCE_CAP} more (`scripts/retrospective findings list --status applied`)")
    return Row(ROW, SECTION, Status.FAIL if actions else Status.PASS, value, target, tuple(evidence),
               "; ".join(actions))


def _graded(ctx: Context) -> Row:
    try:
        from retro import config as retro_config  # the optional retro group
    except ImportError as exc:  # also a folder that only kept its __pycache__
        if exc.name != "retro":
            raise
        return Row(ROW, SECTION, Status.NA, "the retro template group is not rendered here (templates.retro)",
                   "no target")
    return row(ctx, retro_config.load())


def collect(ctx: Context) -> list[Row]:
    """The section: its one row, UNKNOWN (never PASS) when an input cannot be read or the retro code does not load."""
    return guarded(ROW, SECTION, TARGET, lambda: _graded(ctx))
