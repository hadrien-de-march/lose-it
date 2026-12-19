"""Scheduled-workflow reliability (section ``ci``): did each cron workflow run for its cron, and is the tick alive?

Ported from a consumer's reference implementation (programme loseit-reference-2026-12, row a34), where GitHub delivered
about three ``schedule`` runs a day to every scheduled workflow whatever its cron (a ``*/10`` workflow ran 20 of 1008
declared slots in 7 days) and no board row graded it. hstack's own tick is the catch-up workflow
(``schedule-catchup.yml``, rendered only when ``schedule_catchup.targets`` is declared), which dispatches the targets
whose newest verdict is stale; these rows grade the result, with no new knob.

* ``ci_schedule_cadence/<workflow>``: one row per workflow file of the repository's own ``.github/workflows`` that
  declares a ``cron``. PASS when a run SERVED the cron within :data:`MISSED_INTERVALS` of its WORST cron interval
  (``schedule_cron.max_gap``): a non-cancelled ``schedule`` run on main, or, for a workflow the catch-up tick targets
  (``scripts/schedule_catchup.json``), a dispatch by the Actions bot on main. A human dispatch, a push run or a
  cancelled run never counts. FAIL names the action. NA for a workflow GitHub reports disabled, and for a workflow
  registered less than one bound ago. UNKNOWN, never PASS, when no serving run is listed and the listing does not
  reach back one bound, when the cron cannot be read, or when GitHub lists no such workflow.
* ``ci_schedule_tick_kick``: the catch-up tick itself. NA without ``schedule-catchup.yml``. FAIL when its newest run
  (any event) is older than :data:`TICK_BOUND`, or the workflow is disabled: the action is the one command that
  kicks it by hand. UNKNOWN when no run is readable.

Budget: ONE workflows listing, up to :data:`RUN_PAGES` pages of the repository-wide ``schedule`` runs on main, one
page of ``workflow_dispatch`` runs when a catch-up tick exists, and one run listing of the tick: at most 7 calls for
any number of workflows, never one per workflow.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status, unknown_row
from check_platform.schedule_cron import max_gap

SECTION = "ci"
CADENCE_PREFIX = "ci_schedule_cadence/"
TICK_ROW = "ci_schedule_tick_kick"
TICK_WORKFLOW = "schedule-catchup.yml"
CATCHUP_CONFIG = Path("scripts") / "schedule_catchup.json"
BOT_ACTOR = "github-actions[bot]"
# UNVALIDATED: the 2026-11-29 measurement behind the reference rows: GitHub drops most schedule events, so one missed
# slot is noise and three in a row is an outage.
MISSED_INTERVALS: Final = 3
# UNVALIDATED: the tick fires on every push to main and every completion of a watchdog, so over a quiet 6 h it still
# ran unless it is disabled or its triggers broke.
TICK_BOUND: Final = timedelta(hours=6)
RUN_PAGE: Final = 100
RUN_PAGES: Final = 3
WORKFLOW_PAGE: Final = 100
WORKFLOWS_JQ = "{total_count, workflows: [.workflows[] | {path, state, created_at}]}"
RUNS_JQ = ("{workflow_runs: [.workflow_runs[] | {id, path, event, status, conclusion, created_at, "
           "actor: {login: .actor.login}}]}")
TARGET_CADENCE = (f"every scheduled workflow ran for its cron (a schedule run, or a catch-up tick dispatch for a "
                  f"target) within {MISSED_INTERVALS} of its worst cron intervals")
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


def crons_by_workflow(root: Path) -> dict[str, tuple[str, ...]]:
    """Every workflow file of ``root/.github/workflows`` that declares a cron, with its cron lines."""
    found: dict[str, tuple[str, ...]] = {}
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        crons = tuple(_CRON.findall(path.read_text(encoding="utf-8")))
        if crons:
            found[path.name] = crons
    return found


def catchup_targets(root: Path) -> frozenset[str]:
    """The workflow files the catch-up tick dispatches; empty without a rendered ``schedule_catchup.json``."""
    config = root / CATCHUP_CONFIG
    if not config.is_file():
        return frozenset()
    raw = json.loads(config.read_text(encoding="utf-8"))
    entries = raw.get("targets") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise MeasureError(f"read {config}", f"expected an object with a 'targets' list, got {type(raw).__name__}")
    return frozenset(str(entry.get("workflow")) for entry in entries if isinstance(entry, dict))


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
                        str(actor.get("login") or "")))
    return runs


def serves(run: Run, file: str, targets: frozenset[str]) -> str:
    """How ``run`` served the cron of ``file`` (``schedule`` or ``catch-up dispatch``), or ``""`` if it did not."""
    if run.path.rsplit("/", 1)[-1] != file or run.conclusion == "cancelled":
        return ""
    if run.event == "schedule":
        return "schedule"
    dispatched = run.event == "workflow_dispatch" and run.actor == BOT_ACTOR and file in targets
    return "catch-up dispatch" if dispatched else ""


def _span(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours * 60:.0f} min" if hours < 2 else (f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} d")


@dataclass(frozen=True)
class Listing:
    """The shared fetch: every workflow's state, and the newest runs that could have served a cron."""

    states: Mapping[str, tuple[str, datetime]]
    runs: tuple[Run, ...]
    #: Whether the listing ended before :data:`RUN_PAGES` pages (it holds every run), so absence is proven.
    complete: bool

    def reach(self, now: datetime) -> timedelta:
        return now - min((run.created_at for run in self.runs), default=now)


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
    if with_dispatch:
        dispatched, _ = _read_runs(ctx, "workflow_dispatch", 1)
        runs += dispatched
    return Listing(states, tuple(runs), complete)


def _cadence_row(ctx: Context, file: str, crons: tuple[str, ...], listing: Listing, targets: frozenset[str]) -> Row:
    row_id, evidence = CADENCE_PREFIX + file, (f"crons {' | '.join(crons)}",)
    interval = max(max_gap(cron) for cron in crons)
    bound = interval * MISSED_INTERVALS
    state = listing.states.get(file)
    if state is None:
        return Row(row_id, SECTION, Status.UNKNOWN, "GitHub lists no such workflow", TARGET_CADENCE, evidence,
                   f"{file} declares a cron but GitHub does not list it: check the file is on {ctx.evidence.branch}")
    if state[0] != "active":
        return Row(row_id, SECTION, Status.NA, f"GitHub state {state[0]}: a disabled workflow owes no cadence",
                   TARGET_CADENCE, evidence)
    served = [(run, how) for run in listing.runs if (how := serves(run, file, targets))]
    if served:
        return _served_row(ctx, row_id, evidence, max(served, key=lambda pair: pair[0].created_at), bound)
    return _unserved_row(ctx, row_id, file, evidence, listing, state[1], bound)


def _served_row(ctx: Context, row_id: str, evidence: tuple[str, ...], newest: tuple[Run, str], bound: timedelta) -> Row:
    run, how = newest
    age = ctx.now - run.created_at
    value = f"newest {how} run {run.id} created {ctx.when(run.created_at)} ({_span(age)} ago, bound {_span(bound)})"
    if age <= bound:
        return Row(row_id, SECTION, Status.PASS, value, TARGET_CADENCE, evidence)
    return Row(row_id, SECTION, Status.FAIL, value, TARGET_CADENCE, evidence, _action(ctx, row_id))


def _action(ctx: Context, row_id: str) -> str:
    file = row_id.removeprefix(CADENCE_PREFIX)
    return (f"GitHub dropped the schedule events of {file}: read `gh run list --workflow {file}`; declare it in "
            f"`schedule_catchup.targets` so the tick dispatches it, or run it by hand now with `gh workflow run "
            f"{file} --ref {ctx.evidence.branch}`")


def _unserved_row(ctx: Context, row_id: str, file: str, evidence: tuple[str, ...], listing: Listing,
                  registered: datetime, bound: timedelta) -> Row:
    if ctx.now <= registered + bound:
        return Row(row_id, SECTION, Status.NA, f"registered {ctx.when(registered)}: nothing owed before "
                   f"{ctx.when(registered + bound)} (registration + bound {_span(bound)})", TARGET_CADENCE, evidence)
    if not listing.complete and listing.reach(ctx.now) < bound:
        value = (f"no serving run in the newest {len(listing.runs)} listed, which reach back only "
                 f"{_span(listing.reach(ctx.now))}, short of the bound {_span(bound)}")
        return Row(row_id, SECTION, Status.UNKNOWN, value, TARGET_CADENCE, evidence,
                   f"the shared listing does not reach the bound: read `gh run list --workflow {file} --limit 50` "
                   f"back to {ctx.when(ctx.now - bound)} for a run that served the cron")
    return Row(row_id, SECTION, Status.FAIL, f"no run served the cron since {ctx.when(ctx.now - bound)}",
               TARGET_CADENCE, evidence, _action(ctx, row_id))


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
    path = f"repos/{ctx.repo}/actions/workflows/{TICK_WORKFLOW}/runs?branch={ctx.evidence.branch}&per_page=1"
    runs = parse_runs(ctx.gh.json(path, jq=RUNS_JQ), f"gh api {path}")
    if not runs:
        return Row(TICK_ROW, SECTION, Status.UNKNOWN, f"{TICK_WORKFLOW} has no readable run history", TARGET_TICK, (),
                   f"kick it once and read its first run: `{kick}`")
    age = ctx.now - runs[0].created_at
    value = f"newest tick run {runs[0].id} ({runs[0].event}) {ctx.when(runs[0].created_at)}, {_span(age)} ago"
    if age <= TICK_BOUND:
        return Row(TICK_ROW, SECTION, Status.PASS, value, TARGET_TICK)
    return Row(TICK_ROW, SECTION, Status.FAIL, value, TARGET_TICK, (),
               f"kick the tick now: `{kick}`, then read why no push or watchdog completion triggered it")


def _cadence_rows(ctx: Context, table: Mapping[str, tuple[str, ...]], listing: Listing,
                  targets: frozenset[str]) -> list[Row]:
    rows: list[Row] = []
    for file, crons in table.items():
        build = partial(_cadence_row, ctx, file, crons, listing, targets)
        rows += guarded(CADENCE_PREFIX + file, SECTION, TARGET_CADENCE, build)
    return rows


def collect(ctx: Context) -> list[Row]:
    """One row per cron workflow plus the tick row, all from one shared listing."""
    exists = (ctx.repo_root / ".github" / "workflows" / TICK_WORKFLOW).is_file()
    try:
        table = crons_by_workflow(ctx.repo_root)
        targets = catchup_targets(ctx.repo_root)
        listing = read_listing(ctx, bool(targets)) if table or exists else Listing({}, (), True)
    except Exception as exc:  # noqa: BLE001 - reported loudly as UNKNOWN rows, never swallowed
        return [unknown_row(CADENCE_PREFIX + "table", SECTION, TARGET_CADENCE, exc),
                unknown_row(TICK_ROW, SECTION, TARGET_TICK, exc)]
    return [*_cadence_rows(ctx, table, listing, targets),
            *guarded(TICK_ROW, SECTION, TARGET_TICK, lambda: tick_row(ctx, listing, exists))]
