"""Scheduled-workflow reliability (section ``ci``): did each cron workflow run for its cron, and is the tick alive?

Ported from a consumer's reference implementation (programme qtp-reference-2026-12, row a34), where GitHub delivered
about three ``schedule`` runs a day to every scheduled workflow whatever its cron (a ``*/10`` workflow ran 20 of 1008
declared slots in 7 days) and no board row graded it. hstack's own tick is the catch-up workflow
(``schedule-catchup.yml``, rendered only when ``schedule_catchup.targets`` is declared), which dispatches the targets
whose newest verdict is stale; these rows grade the result, with no new knob.

* ``ci_schedule_cadence/<workflow>``: one row per workflow file of the repository's own ``.github/workflows`` that
  declares a ``cron``. PASS when a run SERVED the cron within :data:`MISSED_INTERVALS` of its WORST cron interval
  (``schedule_cron.max_gap``): a non-cancelled ``schedule`` run on main, or, for a workflow the catch-up tick targets
  (``scripts/schedule_catchup.json``), a dispatch by the Actions bot on main. Where the repository carries the tick's
  launchd backstop, a dispatch of a target by the account that backstop signs in as counts too (:func:`backstop_login`:
  ``repo.github_login``, else the repository owner's mapped account); GitHub cannot tell its dispatch from one that
  account made by hand. Any other human dispatch, a push run or a cancelled run never counts. A target's bound is never
  under what the catch-up promises, its ``max_age_hours`` plus one backstop tick (:data:`BACKSTOP_REACH`), and the
  watchdog's never under ``check_platform.freshness_max_age_hours`` (:func:`_bound`). Without that
  backstop only GitHub activity ticks, so while no PR is open and no tick ran since a target fell due, its bound is the
  tick's own, :data:`TICK_BOUND` (``schedule_quiet``). FAIL names the action. NA for a workflow GitHub reports disabled, and for a workflow
  registered less than one bound ago, whether or not it ran. No row is late on the shared listing alone: the workflow's
  own newest runs are read first, since GitHub once answered that listing from a state two days old (hstack 2026-12-26,
  one of about 60 readings: three false rows). UNKNOWN, never PASS or FAIL, when no listed run served in time and a
  listing that was cut (``schedule`` runs, and ``workflow_dispatch`` runs for a target) may hide one that did
  (:func:`_hidden`); UNKNOWN too when the cron cannot be read, or when GitHub lists no such workflow.
* ``ci_schedule_tick_kick``: the catch-up tick itself. NA without ``schedule-catchup.yml``. FAIL when its newest run
  (any event) is older than :data:`TICK_BOUND`, or the workflow is disabled: the action is the one command that
  kicks it by hand. UNKNOWN when no run is readable.

Budget: ONE workflows listing, up to :data:`RUN_PAGES` pages of the repository-wide ``schedule`` runs on main, one
page of ``workflow_dispatch`` runs when a catch-up tick exists, and one run listing of the tick: at most 7 calls for
any number of workflows. Only a late workflow costs one more, its own newest runs, and one GraphQL read of the oldest
open PR joins them only when a target of a repository without the backstop is late.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status, unknown_row
from check_platform.schedule_cron import max_gap
from check_platform.schedule_quiet import missed_by_a_tick, quiet_bound

SECTION = "ci"
PLACE: Final = 20
CADENCE_PREFIX = "ci_schedule_cadence/"
TICK_ROW = "ci_schedule_tick_kick"
TICK_WORKFLOW = "schedule-catchup.yml"
CATCHUP_CONFIG = Path("scripts") / "schedule_catchup.json"
CATCHUP_BACKSTOP = Path("scripts") / "schedule_catchup_backstop.py"
BOT_ACTOR = "github-actions[bot]"
# UNVALIDATED: the 2026-11-29 measurement behind the reference rows: GitHub drops most schedule events, so one missed
# slot is noise and three in a row is an outage.
MISSED_INTERVALS: Final = 3
#: A target becomes eligible past its ``max_age_hours`` and the backstop passes three times per ``max_age_hours``, so
#: its next dispatch comes at most a third late (``schedule_catchup_backstop.TICKS_PER_WINDOW``). Measured 2026-12-22:
#: 0.25 h target, 196 runs, gap p50 15.7 min and p90 16.4 min, against 15 min for three of its ``*/5`` intervals.
BACKSTOP_REACH: Final = 4 / 3
# UNVALIDATED: the tick fires on every push to main and every completion of a watchdog, so over a quiet 6 h it still
# ran unless it is disabled or its triggers broke.
TICK_BOUND: Final = timedelta(hours=6)
RUN_PAGE: Final = 100
RUN_PAGES: Final = 3
OWN_RUNS: Final = 20
TICK_RUNS: Final = 10
WORKFLOW_PAGE: Final = 100
WORKFLOWS_JQ = "{total_count, workflows: [.workflows[] | {path, state, created_at}]}"
RUNS_JQ = ("{workflow_runs: [.workflow_runs[] | {id, path, event, status, conclusion, created_at, "
           "updated_at, actor: {login: .actor.login}}]}")
TARGET_CADENCE = (f"every scheduled workflow ran for its cron (a schedule run, or a catch-up tick dispatch for a "
                  f"target) within {MISSED_INTERVALS} of its worst cron intervals, or, when longer, a target's "
                  f"max_age_hours plus one tick, the watchdog's freshness_max_age_hours or the tick's "
                  f"{TICK_BOUND.total_seconds() / 3600:.0f} h in a quiet repository with no launchd backstop")
TARGET_TICK = f"the catch-up tick ({TICK_WORKFLOW}) ran within {TICK_BOUND.total_seconds() / 3600:.0f} h"
_CRON = re.compile(r"""^\s*-\s*cron:\s*["']?([^"'#\n]+?)["']?\s*(?:#.*)?$""", re.MULTILINE)


@dataclass(frozen=True)
class Run:
    """One workflow run, reduced to what serving a cron depends on."""

    id: int
    path: str
    event: str
    conclusion: str
    created_at: datetime
    actor: str
    #: GitHub's ``updated_at``: when a finished run ended, or its latest change while it runs. ``run_started_at`` is no
    #: use here: on a first attempt it equals ``created_at`` however long the run waited for a runner.
    updated_at: datetime


@dataclass(frozen=True)
class Catchup:
    """What the catch-up tick owes: each target's ``max_age_hours``, and the logins its dispatches carry."""

    max_age: Mapping[str, timedelta]
    logins: frozenset[str] = frozenset({BOT_ACTOR})
    #: Whether a launchd backstop ticks with no GitHub event, so a quiet repository owes the same cadence.
    clocked: bool = False

    def bound(self, file: str, interval: timedelta) -> timedelta:
        """The oldest a serving run of ``file`` may be."""
        return max(interval * MISSED_INTERVALS, self.max_age.get(file, timedelta()) * BACKSTOP_REACH)


def crons_by_workflow(root: Path) -> dict[str, tuple[str, ...]]:
    """Every workflow file of ``root/.github/workflows`` that declares a cron, with its cron lines."""
    found: dict[str, tuple[str, ...]] = {}
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        crons = tuple(_CRON.findall(path.read_text(encoding="utf-8")))
        if crons:
            found[path.name] = crons
    return found


def _max_age(entry: object, config: Path) -> tuple[str, timedelta]:
    """One target's workflow file and its ``max_age_hours``; an incomplete target is refused by name."""
    workflow = entry.get("workflow") if isinstance(entry, dict) else None
    if not isinstance(entry, dict) or not isinstance(workflow, str) or not workflow.strip():
        raise MeasureError(f"read {config}", f"a target must be an object naming its workflow, got {entry!r}")
    hours = entry.get("max_age_hours")
    if isinstance(hours, bool) or not isinstance(hours, int | float) or not 0 < hours < math.inf:
        raise MeasureError(f"read {config}",
                           f"target {workflow}: max_age_hours must be a number above 0, got {hours!r}")
    return workflow, timedelta(hours=hours)


def backstop_login(repo: str, github_login: str) -> str:
    """The account the launchd backstop dispatches as, by the backstop's own rule (``launchd_backstop.pin_account``):
    the configured login, else the repository owner's mapped account. hstack configures none, so its backstop's
    dispatches read as a stranger's (2026-12-22 18:01 Paris: two FAIL rows over runs 9 and 57 min old)."""
    if github_login:
        return github_login
    from codex_own_pr._gh_account import expected_account  # scripts group, as the backstop imports it

    return expected_account(owner=repo.split("/", 1)[0]) or ""


def read_catchup(root: Path, repo: str, github_login: str) -> Catchup:
    """The workflow files the catch-up tick dispatches; none without a rendered ``schedule_catchup.json``."""
    config = root / CATCHUP_CONFIG
    if not config.is_file():
        return Catchup({})
    raw = json.loads(config.read_text(encoding="utf-8"))
    entries = raw.get("targets") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise MeasureError(f"read {config}", f"expected an object with a 'targets' list, got {type(raw).__name__}")
    ages = dict(_max_age(entry, config) for entry in entries)
    clocked = (root / CATCHUP_BACKSTOP).is_file()
    backstop = backstop_login(repo, github_login) if clocked else ""
    return Catchup(ages, frozenset({BOT_ACTOR, backstop} - {""}), clocked)


def parse_runs(raw: object, source: str) -> list[Run]:
    """The runs of one listing page; a changed API shape is a named failure, never an empty list."""
    items = raw.get("workflow_runs") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise MeasureError(source, f"expected an object with a workflow_runs list, got {type(raw).__name__}")
    runs: list[Run] = []
    for item in items:
        actor = item.get("actor") if isinstance(item, dict) else None
        if not isinstance(item, dict) or not isinstance(item.get("created_at"), str) or not isinstance(actor, dict):
            raise MeasureError(source, f"a run lacks created_at or actor: {item!r}")
        runs.append(Run(int(item["id"]), str(item.get("path", "")), str(item.get("event", "")),
                        str(item.get("conclusion") or ""), parse_instant(item["created_at"]),
                        str(actor.get("login") or ""), parse_instant(str(item.get("updated_at") or item["created_at"]))))
    return runs


def serves(run: Run, file: str, catchup: Catchup) -> str:
    """How ``run`` served the cron of ``file`` (``schedule`` or ``catch-up dispatch``), or ``""`` if it did not."""
    if run.path.rsplit("/", 1)[-1] != file or run.conclusion == "cancelled":
        return ""
    if run.event == "schedule":
        return "schedule"
    dispatched = run.event == "workflow_dispatch" and run.actor in catchup.logins and file in catchup.max_age
    return "catch-up dispatch" if dispatched else ""


def _span(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours * 60:.0f} min" if hours < 2 else (f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} d")


@dataclass(frozen=True)
class Listing:
    """The shared fetch: every workflow's state, and the newest runs that could have served a cron."""

    states: Mapping[str, tuple[str, datetime]]
    runs: tuple[Run, ...]
    #: Whether the ``schedule`` listing ended before :data:`RUN_PAGES` pages (it holds every run), so absence is proven.
    complete: bool
    #: The same for the one page of ``workflow_dispatch`` runs; read only when a catch-up tick has targets.
    dispatch_complete: bool = True
    #: The newest runs of ONE workflow, whatever their event (:func:`with_own_runs`): none it had since is missing.
    own: tuple[Run, ...] = ()

    def cuts(self, target: bool) -> dict[str, list[datetime]]:
        """The creation times each cut event listing holds, among those that can serve the workflow (dispatches serve
        only a ``target``). Kept apart: an old dispatch says nothing about how far the schedule runs reach."""
        streams = {"schedule": self.complete, **({"workflow_dispatch": self.dispatch_complete} if target else {})}
        return {event: [run.created_at for run in self.runs if run.event == event]
                for event, complete in streams.items() if not complete}


def _read_states(ctx: Context) -> dict[str, tuple[str, datetime]]:
    path = f"repos/{ctx.repo}/actions/workflows?per_page={WORKFLOW_PAGE}"
    raw = ctx.gh.json(path, jq=WORKFLOWS_JQ)
    items = raw.get("workflows") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not isinstance(raw, dict) or int(raw.get("total_count", 0)) > WORKFLOW_PAGE:
        raise MeasureError(f"gh api {path}", f"expected one object of <= {WORKFLOW_PAGE} workflows, got {raw!r:.200}")
    return {str(item["path"]).rsplit("/", 1)[-1]: (str(item["state"]), parse_instant(str(item["created_at"])))
            for item in items}


def _read_runs(ctx: Context, event: str, pages: int) -> tuple[list[Run], bool]:
    runs: list[Run] = []
    for page in range(1, pages + 1):
        query = f"branch={ctx.evidence.branch}&event={event}&per_page={RUN_PAGE}&page={page}"
        path = f"repos/{ctx.repo}/actions/runs?{query}"
        batch = parse_runs(ctx.gh.json(path, jq=RUNS_JQ), f"gh api {path}")
        runs += batch
        if len(batch) < RUN_PAGE:
            return runs, True
    return runs, False


def read_listing(ctx: Context, with_dispatch: bool) -> Listing:
    """Two to five calls however many workflows there are."""
    states = _read_states(ctx)
    runs, complete = _read_runs(ctx, "schedule", RUN_PAGES)
    dispatched, dispatch_complete = _read_runs(ctx, "workflow_dispatch", 1) if with_dispatch else ([], True)
    return Listing(states, (*runs, *dispatched), complete, dispatch_complete)


def with_own_runs(ctx: Context, file: str, listing: Listing) -> Listing:
    """``listing`` and the newest runs of ``file``, whatever their event, from that workflow's own listing."""
    path = f"repos/{ctx.repo}/actions/workflows/{file}/runs?branch={ctx.evidence.branch}&per_page={OWN_RUNS}"
    own = parse_runs(ctx.gh.json(path, jq=RUNS_JQ), f"gh api {path}")
    return replace(listing, runs=tuple(dict.fromkeys((*listing.runs, *own))), own=tuple(own))


def read_ticks(ctx: Context) -> list[Run]:
    """The newest runs of the catch-up tick on the branch, whatever their event; none without a readable history."""
    path = f"repos/{ctx.repo}/actions/workflows/{TICK_WORKFLOW}/runs?branch={ctx.evidence.branch}&per_page={TICK_RUNS}"
    return parse_runs(ctx.gh.json(path, jq=RUNS_JQ), f"gh api {path}")


def _quiet_bound(ctx: Context, file: str, created: datetime, bound: timedelta,
                 catchup: Catchup) -> tuple[timedelta, str]:
    """The bound a late target really owes when its newest serving run was ``created`` then, and why. Without a
    backstop the tick rides on pushes and watchdog completions, so in a quiet repository no tick comes to refresh a
    watchdog that has nothing to watch (2026-12-22: four rows FAILed every quiet night while ``ci_schedule_tick_kick``
    allowed the tick 6 h). From the first PR or tick after that quiet stretch its own bound counts again (2026-12-27:
    two rows FAILed 8 min after a PR opened, while the tick waited for a runner). A target that an ended tick left
    undispatched stays late, as it does with no tick history."""
    max_age = catchup.max_age.get(file)
    if max_age is None or catchup.clocked or bound >= TICK_BOUND or ctx.now - created <= bound:
        return bound, ""
    ticks, due = read_ticks(ctx), created + max_age
    if not ticks or missed_by_a_tick(ticks, due):
        return bound, ""
    return quiet_bound(ctx, ticks, created, due, (bound, TICK_BOUND))


def _hidden(ctx: Context, file: str, listing: Listing, bound: timedelta, catchup: Catchup) -> str:
    """The cut listing that may hide a run that served in time, in words; else ``""``. The youngest run it can hide is
    as old as its oldest listed one, and is owed the bound that run would get, a quiet repository's included. Past every
    bound a run can be owed it hides nothing, whatever the repository's activity, so that is not read."""
    for event, listed in listing.cuts(file in catchup.max_age).items():
        oldest = min((*listed, *(run.created_at for run in listing.own)), default=ctx.now)
        if ctx.now - oldest > max(bound, TICK_BOUND):
            continue
        allowed, _ = _quiet_bound(ctx, file, oldest, bound, catchup)
        if ctx.now - oldest <= allowed:
            return (f"the newest {len(listed)} {event} runs reach back only {_span(ctx.now - oldest)}, "
                    f"its own included, not past the bound {_span(allowed)}")
    return ""


def _bound(ctx: Context, file: str, crons: tuple[str, ...], catchup: Catchup) -> timedelta:
    """The oldest a run that served ``file`` may be. The declared watchdog's is never under the age its repository
    allows it (ShapeVibeManager, 2026-12-28: a run 9.7 h old read FAIL past 9 h here, under a declared 12 h)."""
    declared = ctx.board.freshness_max_age_hours if file == ctx.board.freshness_workflow else 0
    return max(catchup.bound(file, max(max_gap(cron) for cron in crons)), timedelta(hours=declared))


def _cadence_row(ctx: Context, file: str, crons: tuple[str, ...], listing: Listing, catchup: Catchup) -> Row:
    row_id, evidence = CADENCE_PREFIX + file, (f"crons {' | '.join(crons)}",)
    bound = _bound(ctx, file, crons, catchup)
    state = listing.states.get(file)
    if state is None:
        return Row(row_id, SECTION, Status.UNKNOWN, "GitHub lists no such workflow", TARGET_CADENCE, evidence,
                   f"{file} declares a cron but GitHub does not list it: check the file is on {ctx.evidence.branch}")
    if state[0] != "active":
        return Row(row_id, SECTION, Status.NA, f"GitHub state {state[0]}: a disabled workflow owes no cadence",
                   TARGET_CADENCE, evidence)
    if ctx.now <= state[1] + bound:
        return Row(row_id, SECTION, Status.NA, f"registered {ctx.when(state[1])}: nothing owed before "
                   f"{ctx.when(state[1] + bound)} (registration + bound {_span(bound)})", TARGET_CADENCE, evidence)
    row = _judged(ctx, file, evidence, listing, catchup, bound)
    if row.status is Status.PASS:
        return row
    again = _judged(ctx, file, evidence, with_own_runs(ctx, file, listing), catchup, bound)
    return again if again.status is not Status.PASS else replace(again, value=f"{again.value}; the shared listing "
                                                                 "missed it, the workflow's own names it")


def _judged(ctx: Context, file: str, evidence: tuple[str, ...], listing: Listing, catchup: Catchup,
            bound: timedelta) -> Row:
    """PASS when a listed run served the cron in time, else late or, behind a cut listing, unknown."""
    row_id = CADENCE_PREFIX + file
    served = [(run, how) for run in listing.runs if (how := serves(run, file, catchup))]
    if not served:
        value = f"no run served the cron since {ctx.when(ctx.now - bound)}"
        return _late_row(ctx, row_id, evidence, value, _hidden(ctx, file, listing, bound, catchup))
    run, how = max(served, key=lambda pair: pair[0].created_at)
    owed, quiet = _quiet_bound(ctx, file, run.created_at, bound, catchup)
    proof, age = (*evidence, quiet) if quiet else evidence, ctx.now - run.created_at
    value = f"newest {how} run {run.id} created {ctx.when(run.created_at)} ({_span(age)} ago, bound {_span(owed)})"
    if age <= owed:
        return Row(row_id, SECTION, Status.PASS, value, TARGET_CADENCE, proof)
    return _late_row(ctx, row_id, proof, value, _hidden(ctx, file, listing, bound, catchup))


def _late_row(ctx: Context, row_id: str, evidence: tuple[str, ...], value: str, cut: str) -> Row:
    """No listed run served in time: late, unless a listing was ``cut`` and may hide one that did."""
    if not cut:
        return Row(row_id, SECTION, Status.FAIL, value, TARGET_CADENCE, evidence, _action(ctx, row_id))
    file = row_id.removeprefix(CADENCE_PREFIX)
    return Row(row_id, SECTION, Status.UNKNOWN, f"{value}; {cut}", TARGET_CADENCE, evidence,
               f"the shared listing was cut short: read `gh run list --workflow {file} --limit 50` for a run that "
               f"served the cron within the bound")


def _action(ctx: Context, row_id: str) -> str:
    file = row_id.removeprefix(CADENCE_PREFIX)
    return (f"GitHub dropped the schedule events of {file}: read `gh run list --workflow {file}`; declare it in "
            f"`schedule_catchup.targets` so the tick dispatches it, or run it by hand now with `gh workflow run "
            f"{file} --ref {ctx.evidence.branch}`")


def tick_row(ctx: Context, listing: Listing, exists: bool) -> Row:
    """``ci_schedule_tick_kick``: the catch-up tick ran recently; one run listing, only when it exists."""
    if not exists:
        return Row(TICK_ROW, SECTION, Status.NA, f"no {TICK_WORKFLOW}: `schedule_catchup.targets` is not declared",
                   TARGET_TICK)
    kick = f"gh workflow run {TICK_WORKFLOW} --ref {ctx.evidence.branch}"
    state = listing.states.get(TICK_WORKFLOW)
    if state is None or state[0] != "active":
        seen = state[0] if state else "not listed by GitHub"
        return Row(TICK_ROW, SECTION, Status.FAIL, f"{TICK_WORKFLOW} is {seen}",
                   TARGET_TICK, (), f"enable it and kick it now: `gh workflow enable {TICK_WORKFLOW}` then `{kick}`")
    newest = next(iter(read_ticks(ctx)), None)
    if newest is None:
        return Row(TICK_ROW, SECTION, Status.UNKNOWN, f"{TICK_WORKFLOW} has no readable run history", TARGET_TICK, (),
                   f"kick it once and read its first run: `{kick}`")
    age = ctx.now - newest.created_at
    value = f"newest tick run {newest.id} ({newest.event}) {ctx.when(newest.created_at)}, {_span(age)} ago"
    if age <= TICK_BOUND:
        return Row(TICK_ROW, SECTION, Status.PASS, value, TARGET_TICK)
    return Row(TICK_ROW, SECTION, Status.FAIL, value, TARGET_TICK, (),
               f"kick the tick now: `{kick}`, then read why no push or watchdog completion triggered it")


def _cadence_rows(ctx: Context, table: Mapping[str, tuple[str, ...]], listing: Listing,
                  catchup: Catchup) -> list[Row]:
    rows: list[Row] = []
    for file, crons in table.items():
        build = partial(_cadence_row, ctx, file, crons, listing, catchup)
        rows += guarded(CADENCE_PREFIX + file, SECTION, TARGET_CADENCE, build)
    return rows


def collect(ctx: Context) -> list[Row]:
    """One row per cron workflow plus the tick row, all from one shared listing."""
    exists = (ctx.repo_root / ".github" / "workflows" / TICK_WORKFLOW).is_file()
    try:
        table = crons_by_workflow(ctx.repo_root)
        catchup = read_catchup(ctx.repo_root, ctx.repo, ctx.evidence.github_login)
        listing = read_listing(ctx, bool(catchup.max_age)) if table or exists else Listing({}, (), True)
    except Exception as exc:  # reported loudly as UNKNOWN rows, never swallowed
        return [unknown_row(CADENCE_PREFIX + "table", SECTION, TARGET_CADENCE, exc),
                unknown_row(TICK_ROW, SECTION, TARGET_TICK, exc)]
    return [*_cadence_rows(ctx, table, listing, catchup),
            *guarded(TICK_ROW, SECTION, TARGET_TICK, lambda: tick_row(ctx, listing, exists))]
