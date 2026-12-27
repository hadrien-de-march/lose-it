"""``looked_after`` section: the repositories with no session of their own that this repository looks after.

OPERATOR REQUEST 2026-12-23: the board shows the repositories this one is responsible for. Each entry of
``check_platform.responsible_for`` gets four rows, ``<name>`` being the repository's name:

* ``looked_after_main/<name>``: the newest decided run of each workflow on its default branch. A red one FAILs.
* ``looked_after_prs/<name>``: its open pull requests and the oldest one's age. One that conflicts, or whose exact head
  has been green for more than :data:`GREEN_HOURS` h without a merge, WARNs. A green one whose checks were not all
  listed, and one whose mergeability GitHub has not settled, is named beside them, and without them the row is no
  PASS either.
* ``looked_after_issues/<name>``: its open issues against the fleet goal, under :data:`ISSUE_GOAL`.
* ``looked_after_version/<name>``: its hstack pin against the newest release (``consumers.up_to_date_row``). A
  repository with no ``.hstack.yaml`` is UNMEASURED with the action to adopt hstack.

A board that lists the fleet (``check_platform.consumers``) also prints ``fleet_looked_after``
(``looked_after_fleet.py``). With neither list the section is one NA row and reads nothing.

A failed read is UNKNOWN, never green. The reads and their bound are in ``looked_after_reads.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Final

from check_platform import looked_after_fleet
from check_platform.consumer_census import Hstack, read_hstack, trusted_hstack
from check_platform.consumer_config import LookedAfter
from check_platform.consumers import UP_TARGET, github_pin, staled, up_to_date_row
from check_platform.context import Context, as_list, guarded, parse_instant
from check_platform.looked_after_reads import PRS_READ, RUNS_READ, RestDoor, Snapshot, finished_runs, snapshot
from check_platform.reviews_listing import as_object
from check_platform.rows import VALUE_CHARS, GitHubNotFound, MeasureError, Row, Status

SECTION: Final = "looked_after"
PLACE: Final = 10
MAIN_ROW, PRS_ROW, ISSUES_ROW, VERSION_ROW = (
    "looked_after_main", "looked_after_prs", "looked_after_issues", "looked_after_version")
GREEN_HOURS: Final = 4
ISSUE_GOAL: Final = 10
RED: Final = frozenset({"failure", "timed_out", "startup_failure"})
#: A finished run that decided nothing: the workflow's previous run is read instead.
UNDECIDED: Final = frozenset({"cancelled", "skipped", "neutral", "stale", "action_required"})
#: Dispatched on the default branch, but it tests the commit its caller names: it says nothing about the branch.
NAMED_COMMIT: Final = frozenset({"agent-pytest.yml"})
MAIN_TARGET: Final = "the newest decided run of every workflow on its default branch is green"
PRS_TARGET: Final = f"no conflicting open pull request, none green for more than {GREEN_HOURS} h without a merge"
ISSUES_TARGET: Final = f"< {ISSUE_GOAL} open issues"
RERUN: Final = "rerun this section in 5 minutes: GitHub computes a mergeability on demand"
Run = Mapping[str, object]


def where(entry: LookedAfter) -> str:
    """How an action names the repository: with its checkout when one is declared."""
    if entry.checkout is None:
        return entry.repo
    return f"{entry.repo} (checkout {'$' if '/' not in entry.checkout else ''}{entry.checkout})"


def newest_decided(runs: list[dict[str, object]], repo: str) -> tuple[dict[str, Run], list[str]]:
    """The newest decided run of each workflow file, and the workflows whose listed runs decided nothing. The files
    in :data:`NAMED_COMMIT` are left out."""
    newest: dict[str, Run] = {}
    seen: dict[str, None] = {}
    for run in runs:
        path, conclusion = run.get("path"), run.get("conclusion")
        if not isinstance(path, str) or conclusion not in RED | UNDECIDED | {"success"}:
            raise MeasureError(f"gh api repos/{repo}/actions/runs", f"unexpected run {dict(run)!r}"[:300])
        workflow = path.rsplit("/", 1)[-1]
        if workflow in NAMED_COMMIT:
            continue
        seen[workflow] = None
        if conclusion not in UNDECIDED:
            newest.setdefault(workflow, run)
    return newest, [workflow for workflow in seen if workflow not in newest]


def main_row(ctx: Context, entry: LookedAfter, name: str, branch: str, runs: list[dict[str, object]]) -> Row:
    newest, undecided = newest_decided(runs, entry.repo)
    row_id = f"{MAIN_ROW}/{name}"
    if not newest:
        return Row(row_id, SECTION, Status.UNMEASURED, f"no decided workflow run on {branch}", MAIN_TARGET, (),
                   f"run the CI of {where(entry)} on {branch} once, so its state is known")
    red = {workflow: run for workflow, run in newest.items() if run["conclusion"] in RED}
    basis = f"{branch}, newest {RUNS_READ} finished runs"
    if undecided:
        basis += f"; no decided run of {', '.join(undecided)}"
    if not red:
        return Row(row_id, SECTION, Status.PASS, f"{len(newest)} workflows green ({basis})"[:VALUE_CHARS], MAIN_TARGET)
    proof = tuple(f"{workflow}: {run['conclusion']} {ctx.when(parse_instant(str(run.get('created_at'))))} "
                  f"{run.get('html_url')}" for workflow, run in red.items())
    named = ", ".join(f"{workflow} (run {str(run.get('html_url')).rsplit('/', 1)[-1]})"
                      for workflow, run in red.items())
    return Row(row_id, SECTION, Status.FAIL,
               f"{len(red)} of {len(newest)} workflows red: {named}; {basis}"[:VALUE_CHARS], MAIN_TARGET,
               proof, f"open each red run of {where(entry)}, fix its cause and get a green run on {branch}")


def green_since(pr: Mapping[str, object]) -> datetime | None:
    """When the last check of the pull request's exact head finished, if every check is green; else ``None``."""
    commits = as_list(as_object(pr.get("commits"), "commits").get("nodes"), "head commit")
    if len(commits) != 1:
        raise MeasureError("gh api graphql", f"{len(commits)} head commits were listed, not one")
    rollup = as_object(commits[0].get("commit"), "commit").get("statusCheckRollup")
    if rollup is None or as_object(rollup, "check rollup").get("state") != "SUCCESS":
        return None
    contexts = as_object(as_object(rollup, "check rollup").get("contexts"), "checks")
    checks = as_list(contexts.get("nodes"), "checks")
    if as_object(contexts.get("pageInfo"), "check pagination").get("hasNextPage") is not False:
        raise MeasureError("gh api graphql", f"only the first {len(checks)} checks were listed, so when the last one "
                                             "finished is not known")
    ends = [str(end) for check in checks if (end := check.get("completedAt") or check.get("createdAt"))]
    if not ends:
        raise MeasureError("gh api graphql", "it is green with no dated check")
    return max(parse_instant(end) for end in ends)


def age(span: timedelta) -> str:
    hours = span.total_seconds() / 3600
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days"


def pr_problems(ctx: Context, prs: tuple[Mapping[str, object], ...]) -> tuple[list[str], list[str]]:
    """One line per pull request that conflicts or has been green too long, and one per pull request whose checks
    could not be judged (a green head with a cut listing, say): that one never hides the others. A conflicting one can
    be in both, and is not named green."""
    problems: list[str] = []
    unread: list[str] = []
    for pr in prs:
        conflicts = pr.get("mergeable") == "CONFLICTING"
        if conflicts:
            problems.append(f"#{pr.get('number')} conflicts with its base")
        try:
            since = green_since(pr)
        except MeasureError as exc:
            unread.append(f"#{pr.get('number')} checks not judged: {exc.detail}")
            continue
        if not conflicts and since is not None and ctx.now - since > timedelta(hours=GREEN_HOURS):
            problems.append(f"#{pr.get('number')} green for {age(ctx.now - since)} and not merged")
    return problems, unread


def unsettled_line(prs: tuple[Mapping[str, object], ...]) -> list[str]:
    """The line naming the pull requests GitHub has not told the mergeability of, or no line."""
    named = [f"#{pr.get('number')}" for pr in prs if pr.get("mergeable") not in ("MERGEABLE", "CONFLICTING")]
    return [f"GitHub has not settled whether {', '.join(named)} conflicts"] if named else []


def prs_row(ctx: Context, entry: LookedAfter, name: str, seen: Snapshot) -> Row:
    row_id = f"{PRS_ROW}/{name}"
    if not seen.prs_total:
        return Row(row_id, SECTION, Status.PASS, "no open pull request", PRS_TARGET)
    if not seen.prs:
        raise MeasureError("gh api graphql", f"{seen.prs_total} open pull requests of {entry.repo}, none listed")
    oldest = seen.prs[0]
    value = (f"{seen.prs_total} open; oldest #{oldest.get('number')}, "
             f"{age(ctx.now - parse_instant(str(oldest.get('createdAt'))))} old")
    problems, unread = pr_problems(ctx, seen.prs)
    unsettled = unsettled_line(seen.prs)
    if seen.prs_total > len(seen.prs):
        problems.append(f"only the oldest {PRS_READ} were read")
    lines = [*problems, *unread, *unsettled]
    if lines:
        status = Status.WARN if problems else Status.UNKNOWN if unread else Status.UNMEASURED
        steps = [f"in {where(entry)}, resolve each conflict and merge or close each green one"] if problems else []
        steps += [f"check by hand in {where(entry)} each one whose checks were not judged"] if unread else []
        steps += [RERUN] if unsettled else []
        return Row(row_id, SECTION, status, f"{value}; {'; '.join(lines)}"[:VALUE_CHARS], PRS_TARGET, tuple(lines),
                   "; ".join(steps))
    return Row(row_id, SECTION, Status.PASS, value, PRS_TARGET)


def issues_row(entry: LookedAfter, name: str, count: int) -> Row:
    row_id, value = f"{ISSUES_ROW}/{name}", f"{count} open"
    if count < ISSUE_GOAL:
        return Row(row_id, SECTION, Status.PASS, value, ISSUES_TARGET)
    return Row(row_id, SECTION, Status.FAIL, value, ISSUES_TARGET, (),
               f"fix or close issues of {where(entry)} until under {ISSUE_GOAL} are open")


def newest_hstack(ctx: Context) -> Hstack:
    """The releases: hstack's own checkout on the board that lists the fleet, else the trusted source."""
    now, limit = ctx.now.timestamp(), ctx.board.trusted_source_max_age_hours
    return read_hstack(ctx.repo_root, now, limit) if ctx.board.consumers else trusted_hstack(ctx.home, now, limit)


def version_row(ctx: Context, door: RestDoor, entry: LookedAfter, name: str, seen: Callable[[], Snapshot]) -> Row:
    row_id = f"{VERSION_ROW}/{name}"
    try:
        pin = door.read(entry.repo, lambda: github_pin(ctx, entry.repo))
    except GitHubNotFound:
        seen()  # raises when the repository itself cannot be read: that 404 says nothing about its file
        return Row(row_id, SECTION, Status.UNMEASURED, "not on hstack: it has no .hstack.yaml", UP_TARGET, (),
                   f"adopt hstack in {where(entry)}")
    hstack = newest_hstack(ctx)
    return replace(staled(up_to_date_row(name, pin, hstack), hstack), id=row_id, section=SECTION)


def repository_rows(ctx: Context, door: RestDoor, entry: LookedAfter) -> list[Row]:
    """The four rows of one repository; each failed read turns only the rows that need it UNKNOWN."""
    name = entry.repo.rsplit("/", 1)[-1]
    kept: list[Snapshot | Exception] = []

    def seen() -> Snapshot:
        if not kept:
            try:
                kept.append(snapshot(ctx, entry.repo))
            except Exception as exc:  # noqa: BLE001 - kept to be raised for each row that needs it, never re-sent
                kept.append(exc)
        if isinstance(kept[0], Exception):
            raise kept[0]
        return kept[0]

    def main() -> Row:
        branch = seen().branch
        return main_row(ctx, entry, name, branch, finished_runs(ctx, door, entry.repo, branch))

    return [
        *guarded(f"{MAIN_ROW}/{name}", SECTION, MAIN_TARGET, main),
        *guarded(f"{PRS_ROW}/{name}", SECTION, PRS_TARGET, lambda: prs_row(ctx, entry, name, seen())),
        *guarded(f"{ISSUES_ROW}/{name}", SECTION, ISSUES_TARGET, lambda: issues_row(entry, name, seen().issues)),
        *guarded(f"{VERSION_ROW}/{name}", SECTION, UP_TARGET, lambda: version_row(ctx, door, entry, name, seen)),
    ]


def collect(ctx: Context) -> list[Row]:
    door = RestDoor()
    rows = [row for entry in ctx.board.responsible_for for row in repository_rows(ctx, door, entry)]
    if ctx.board.consumers:
        rows += guarded(looked_after_fleet.ROW, SECTION, looked_after_fleet.TARGET,
                        lambda: looked_after_fleet.build(ctx, SECTION))
    return rows or [Row(SECTION, SECTION, Status.NA, "this repository looks after no other one",
                        "no target: check_platform.responsible_for is empty")]
