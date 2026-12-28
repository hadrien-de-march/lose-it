"""One board row per job red on the default branch, read from the rolling main-red issue (qtp-reference-2026-12, n3b).

``.github/workflows/main-red-issue.yml`` keeps ONE open issue whose body holds the record of every red job
(``scripts/main_red_state.py``): its failures, the first run that showed each one, the merges landed since the run
before. These rows only read that record, so the board, the issue and the room post cannot disagree:

* ``main_red/<job>``: FAIL while the job is in the record. It leaves when the workflow sees the job green again on a
  commit that contains the red; a job of named test files, whose name no later run has, when its files ran green there.
* ``main_red/issue``: UNKNOWN, only when the issue cannot be read. A record nobody can read is never "nothing is red".
* ``main_red/record``: whether the workflow that keeps the record works. FAIL when the latest attempt of one of its
  runs failed in the last 24 h (the run it had to read is not in the issue), or when a run of a judged workflow ended
  in that time and no run of it names that one in its title (it was never started on it); a workflow counts from the
  commit that put it on the workflow's list. UNKNOWN when one has waited
  over 3 h, UNMEASURED while no run has succeeded, NA when the workflow is not installed.

Guard tests: tests/test_check_platform/test_check_platform_main_red.py
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from check_platform.context import Context, as_list, guarded, parse_instant, run_command
from check_platform.rows import MeasureError, Row, Status
from check_platform.run_links import links

if TYPE_CHECKING:  # the rolling issue's own module: a repository without the workflow may not hold it
    from main_red_state import Cleared, Entry, Ledger, Where

SECTION = "main"
PLACE = 20
RECORD_ROW = "main_red/record"
ISSUE_ROW = "main_red/issue"
JOB_TARGET = "no judged job red on the default branch"
RECORD_TARGET = "every completed run of a judged workflow read into the rolling issue (24 h)"
WORKFLOW = "main-red-issue.yml"
STATE_SCRIPT = "main_red_state.py"
#: ``main_red_state.LABEL`` and ``MARKER``: read here without that module, which may not be installed.
LABEL = "pytest-freshness"
ISSUES_JQ = ('[.[]|select((.body // "")|startswith("<!-- main-red-issue -->"))'
             "|{number,html_url,updated_at,body}]")
RUNS_JQ = "[.workflow_runs[]|{id,status,conclusion,created_at,updated_at,html_url,display_title}]"
#: The files of the judged workflows, in the follower's own command.
JUDGED_FILES = re.compile(r'--judged "[^"=]+=([^"]+)"')
#: The run a follower was started on, at the end of its title.
TITLE_RUN = re.compile(r" run (\d+)$")
FAILED = frozenset({"failure", "timed_out", "startup_failure", "cancelled"})
FAILED_WINDOW = timedelta(hours=24)
#: GitHub re-runs a run for 30 days after its first attempt, and an attempt can end a day later.
RERUN_LIMIT = timedelta(days=31)
WAIT_LIMIT = timedelta(hours=3)
#: The conclusions a follower has something to read in, and how long after the end it may still be on its way.
READABLE = frozenset({"success", "failure", "timed_out"})
START_GRACE = timedelta(minutes=30)
SHOWN_FAILURES = 3
RUNS_LISTED = 100
RUNS_PAGES = 10

When = Callable[[datetime], str]


@dataclass(frozen=True)
class Tracked:
    """The open rolling issue: its link and its decoded record."""

    number: int
    url: str
    ledger: Ledger


def issues_path(repo: str) -> str:
    return f"repos/{repo}/issues?labels={LABEL}&state=open&per_page=100"


def not_installed(repo_root: Path) -> str:
    """Why there is no record to read, or ``""``."""
    missing = [name for name in (f".github/workflows/{WORKFLOW}", f"scripts/{STATE_SCRIPT}")
               if not (repo_root / name).is_file()]
    return f"no rolling main-red issue here: {' and '.join(missing)} not installed (`main_red`)" if missing else ""


def tracked(listing: object, repo: str) -> Tracked | None:
    """The open rolling issue of ``listing`` (the answer to :data:`ISSUES_JQ`), ``None`` when none is open."""
    from main_red_state import StateError, unpack  # may not be installed; see TYPE_CHECKING

    rows = as_list(listing, issues_path(repo))
    if not rows:
        return None
    number = int(str(rows[0]["number"]))
    try:
        ledger = unpack(str(rows[0]["body"]))
    except StateError as exc:
        raise MeasureError(f"gh issue view {number} --repo {repo}", f"issue #{number}: {exc}. Restore its body from "
                           "the edit history") from exc
    return Tracked(number, str(rows[0]["html_url"]), ledger)


def first_shown(entry: Entry) -> Where:
    """The oldest run that shows a failure the job still has."""
    return min((failure.first for failure in entry.failures), key=lambda where: where.at, default=entry.newest)


def merges(where: Where) -> str:
    """The merges a red can come from, every one of them: two texts are equal only when the merges are."""
    if not where.prs:
        return "a merge not identified"
    listed = ", ".join(f"#{number}" for number in where.prs)
    return listed if len(where.prs) == 1 else f"one of {listed}"


def came_with(entry: Entry) -> list[str]:
    """The merges the job's failures can come from, oldest first, each said once. A failure that is only counted has no
    merge in the record."""
    places = sorted((failure.first for failure in entry.failures), key=lambda where: where.at)
    texts = list(dict.fromkeys(merges(where) for where in places or [entry.newest]))
    return [*texts, f"{entry.more} more failure(s) with no merge recorded"] if entry.more else texts


def later_merges(entry: Entry) -> str:
    """What follows the first of :func:`came_with`, ``""`` when nothing does."""
    return "".join(f"; then {text}" for text in came_with(entry)[1:])


def failures_text(entry: Entry, shown: int = SHOWN_FAILURES) -> str:
    """The first failures by name, and how many more there are. A run whose log could not be read comes after them, as
    in the issue: its line says less."""
    texts = [failure.text for failure in (*entry.named, *entry.unread)[:shown]]
    more = len(entry.failures) + entry.more - len(texts)
    return "; ".join(texts) + (f" and {more} more" if more > 0 else "")


def last_green(issue: Tracked, job: str) -> str:
    """The link of the newest green that ended a red of the whole ``job``, ``""`` when the record lists none."""
    found: Cleared | None = next((item for item in issue.ledger.cleared if item.job == job and item.whole), None)
    return found.url if found else ""


def job_row(entry: Entry, issue: Tracked, when: When) -> Row:
    first = first_shown(entry)
    value = (f"red: {failures_text(entry)}; first shown by {merges(first)} at {first.sha[:9]}, "
             f"{when(parse_instant(first.at))}{later_merges(entry)}; still red at {entry.still.sha[:9]}, "
             f"{when(parse_instant(entry.still.at))}")
    # Only when that one merge brought every failure: otherwise the job stays red after the revert.
    revert = f" or revert {merges(first)};" if len(first.prs) == 1 and len(came_with(entry)) == 1 else ";"
    leaves = "once a later run of the default branch ran its test files green" if entry.named_files else (
        "at a green run of the job on the default branch")
    action = f"fix it in a pull request (issue #{issue.number} lists the failures){revert} the row leaves {leaves}"
    return Row(f"main_red/{entry.job}", SECTION, Status.FAIL, value, JOB_TARGET,
               links(*dict.fromkeys((issue.url, first.url, entry.still.url))), action)


def _job_rows(ctx: Context) -> list[Row]:
    issue = tracked(ctx.gh.json(issues_path(ctx.repo), jq=ISSUES_JQ), ctx.repo)
    if issue is None:
        return []
    return [job_row(entry, issue, ctx.when) for _, entry in sorted(issue.ledger.entries.items())]


def _failed_row(failed: list[dict[str, object]]) -> Row:
    reruns = "; ".join(f"gh run rerun {run['id']}" for run in failed[:SHOWN_FAILURES])
    return Row(RECORD_ROW, SECTION, Status.FAIL, f"{len(failed)} run(s) of {WORKFLOW} failed in 24 h: what they had to "
               "read may be missing from the issue", RECORD_TARGET, links(*(str(run["html_url"]) for run in failed)),
               f"read the log, then `{reruns}`")


def _why_none(runs: list[dict[str, object]], seen: list[tuple[datetime, dict[str, object]]]) -> str:
    if seen:
        return f"none of the {len(seen)} listed has succeeded"
    return f"the {len(runs)} newest had nothing to read" if runs else "it never ran"


def record_row(runs: list[dict[str, object]], now: datetime, when: When) -> Row:
    """The grade of the workflow's own runs, newest first; a run its ``if`` skipped had nothing to read."""
    seen = [(parse_instant(str(run["created_at"])), run) for run in runs if run.get("conclusion") != "skipped"]
    failed = [run for _, run in seen if run.get("conclusion") in FAILED
              and now - parse_instant(str(run["updated_at"])) <= FAILED_WINDOW]  # a re-run keeps its created_at
    if failed:
        return _failed_row(failed)
    late = [(at, run) for at, run in seen if run.get("status") != "completed" and now - at > WAIT_LIMIT]
    if late:
        at, run = late[-1]
        return Row(RECORD_ROW, SECTION, Status.UNKNOWN, f"{len(late)} run(s) of {WORKFLOW} waiting over 3 h, the "
                   f"oldest since {when(at)}: the issue may be behind", RECORD_TARGET, links(str(run["html_url"])),
                   "read why the control pool does not take the job")
    if not any(run.get("conclusion") == "success" for _, run in seen):
        return Row(RECORD_ROW, SECTION, Status.UNMEASURED, f"no run of {WORKFLOW} read a run: {_why_none(runs, seen)}",
                   RECORD_TARGET, (), "let one judged workflow complete on the default branch, then rerun the board")
    return Row(RECORD_ROW, SECTION, Status.PASS, f"newest run {when(seen[0][0])}, none failed in 24 h", RECORD_TARGET,
               links(str(seen[0][1]["html_url"])))


def _listed(ctx: Context, query: str, reach: timedelta) -> Iterator[dict[str, object]]:
    """The workflow's runs that ``query`` keeps, newest first, down to the first page that reaches past ``reach``."""
    for page in range(1, RUNS_PAGES + 1):
        path = f"repos/{ctx.repo}/actions/workflows/{WORKFLOW}/runs?{query}per_page={RUNS_LISTED}&page={page}"
        runs = as_list(ctx.gh.json(path, jq=RUNS_JQ), path)
        yield from runs
        if len(runs) < RUNS_LISTED or ctx.now - parse_instant(str(runs[-1]["created_at"])) > reach:
            return
    raise MeasureError(f"gh api {path}", f"its newest {RUNS_PAGES * RUNS_LISTED} runs are all younger than "
                       f"{reach / timedelta(hours=1):g} h; older ones are not read")


def _runs(ctx: Context) -> list[dict[str, object]]:
    """The runs of the day, and every failed one that can still have been re-run today: a re-run keeps the place of the
    day its run was created. Every completed run of a watched workflow starts one, so a busy repository fills a page
    in hours. A run can be listed twice, and can end between the two reads: its latest state counts.

    Cost: the pages of the day, and one more call per conclusion in :data:`FAILED` while each has under 100 runs in
    31 days (the listing takes one conclusion at a time). GitHub's page on the listing does not name
    ``startup_failure`` as a filter, yet it is one: asked for it on 2026-12-24, two repositories listed 3 and 29 runs,
    and every one read had that conclusion. Listing all completed runs of 31 days instead would pass the 1,000 a listing
    gives, and leave the row UNKNOWN."""
    listed: dict[object, dict[str, object]] = {}
    failed = [(f"status={conclusion}&", RERUN_LIMIT) for conclusion in sorted(FAILED)]
    for query, reach in (("", FAILED_WINDOW), *failed):
        for run in _listed(ctx, query, reach):
            before = listed.get(run["id"])
            if before is None or parse_instant(str(run["updated_at"])) >= parse_instant(str(before["updated_at"])):
                listed[run["id"]] = run
    return sorted(listed.values(), key=lambda run: str(run["created_at"]), reverse=True)


def _reckoned_from(ctx: Context, runs: list[dict[str, object]], started: dict[int, datetime]) -> datetime | None:
    """Since when an ended run must be in a follower's title: the first title that names one, or the day GitHub knew
    the workflow when it never ran. ``None`` while its runs name none: they are of a version before the titles."""
    if started:
        return min(started.values())
    if runs:
        return None
    path = f"repos/{ctx.repo}/actions/workflows/{WORKFLOW}"
    answer = ctx.gh.json(path, jq="{created_at}")
    if not isinstance(answer, dict):
        raise MeasureError(f"gh api {path}", f"answered {answer!r:.200}, not a workflow")
    return parse_instant(str(answer["created_at"]))


def _git(root: Path, *args: str) -> str:
    done = run_command(["git", *args], cwd=root)
    if done.returncode:
        raise MeasureError(f"git {' '.join(args)}", f"exited {done.returncode} in {root}: {done.stderr.strip()}")
    return done.stdout


def _judged_since(ctx: Context, file: str) -> datetime:
    """When the follower's command began to name ``file``, if that was in the window, else the window's start: GitHub
    starts no follower on a run that ended before. A commit without a parent, as at the edge of a shallow clone, shows
    no change."""
    start, path = ctx.now - FAILED_WINDOW, f".github/workflows/{WORKFLOW}"
    log = ("log", "--first-parent", f"--since={start.isoformat()}", "--format=%ct %P", "--", path)
    for commit in _git(ctx.repo_root, *log).splitlines():
        stamp, *parents = commit.split()
        at = datetime.fromtimestamp(int(stamp), UTC)
        if at > ctx.now or not parents:
            continue
        held = _git(ctx.repo_root, "ls-tree", "--name-only", parents[0], "--", path)
        before = _git(ctx.repo_root, "show", f"{parents[0]}:{path}") if held else ""
        if file not in JUDGED_FILES.findall(before):
            return at
    return start


def _unread(ctx: Context, runs: list[dict[str, object]]) -> list[dict[str, object]]:
    """The judged runs of the default branch that ended in the last 24 h and that no follower was started on, newest
    first. Cost: one call per judged workflow, its newest 100 ended runs."""
    titles = ((TITLE_RUN.search(str(run.get("display_title") or "")), run) for run in runs)
    started = {int(named.group(1)): parse_instant(str(run["created_at"])) for named, run in titles if named}
    known = _reckoned_from(ctx, runs, started)
    if known is None:
        return []
    command = (ctx.repo_root / ".github" / "workflows" / WORKFLOW).read_text(encoding="utf-8")
    unread = []
    for file in dict.fromkeys(JUDGED_FILES.findall(command)):
        since = max(known, _judged_since(ctx, file))
        path = (f"repos/{ctx.repo}/actions/workflows/{file}/runs?branch={ctx.evidence.branch}&status=completed"
                f"&per_page={RUNS_LISTED}")
        unread += [run for run in as_list(ctx.gh.json(path, jq=RUNS_JQ), path)
                   if run["id"] not in started and run.get("conclusion") in READABLE
                   and since <= parse_instant(str(run["updated_at"])) <= ctx.now - START_GRACE]
    return sorted(unread, key=lambda run: str(run["updated_at"]), reverse=True)


def _unread_row(unread: list[dict[str, object]], runs: list[dict[str, object]], when: When) -> Row:
    never = "" if runs else f"{WORKFLOW} never ran, and "
    starts = "; ".join(f"gh workflow run {WORKFLOW} -f run_id={run['id']}" for run in unread[:SHOWN_FAILURES])
    return Row(RECORD_ROW, SECTION, Status.FAIL, f"{never}{len(unread)} ended run(s) of a judged workflow started no "
               f"run of it in 24 h, the newest ended {when(parse_instant(str(unread[0]['updated_at'])))}: a red there "
               "is in no issue", RECORD_TARGET, links(*(str(run["html_url"]) for run in unread[:SHOWN_FAILURES])),
               f"`{starts}`; GitHub announces no run that a workflow's own token started, so its last job must do it")


def _record(ctx: Context) -> Row:
    runs = _runs(ctx)
    row = record_row(runs, ctx.now, ctx.when)
    if row.status not in {Status.PASS, Status.UNMEASURED}:
        return row
    unread = _unread(ctx, runs)
    return _unread_row(unread, runs, ctx.when) if unread else row


def collect(ctx: Context) -> list[Row]:
    missing = not_installed(ctx.repo_root)
    if missing:
        return [Row(RECORD_ROW, SECTION, Status.NA, missing, RECORD_TARGET)]
    return (guarded(ISSUE_ROW, SECTION, JOB_TARGET, lambda: _job_rows(ctx))
            + guarded(RECORD_ROW, SECTION, RECORD_TARGET, lambda: _record(ctx)))
