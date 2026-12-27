"""Section ``shards``: is every pytest shard under its wall bound on the ruled box, tested weekly?

Target: the ``bound`` of ``scripts/suite_shard_config.json`` (the fleet's
ruling is 600 s of JOB wall on a CX23, tested every week; the bound itself
breaks it).

Nothing is re-measured. The REAL walls are the weekly check's own verdict
(``scripts/shard_wall_budget.py``, run by ``check_platform.shard_wall_workflow``),
read from its newest run and from the ONE rolling issue it keeps (clean closes
it). The static half imports ``scripts/shard_bound_guard.py`` and asks it
whether the COMMITTED derivation and its shrink-only debt ledger still agree.
Both ship with the ``suite-shards`` template group: without it there is no
shard partition to grade, and every row is NA.

``check_platform.shard_wall_mode: single-job`` (hstack#3961) is the other
kind of weekly check: ONE job whose ``timeout-minutes`` IS the bound, as a
single-shard consumer runs it. Its runs grade the first two rows (a green run
finished inside the bound) and the two static rows are NA: there is no
committed partition or ledger.
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import replace
from datetime import timedelta
from types import ModuleType
from typing import TYPE_CHECKING

from check_platform import board_reader
from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status

if TYPE_CHECKING:
    from shard_bound_ledger import LaneLedger

SECTION = "shards"
PLACE = 10
GUARD_MODULE = "shard_bound_guard"
GUARD_COMMAND = "python3 scripts/shard_bound_guard.py --ratchet"
#: The ledger's MODEL transition: a lane re-measured on the bound's label has its old-hardware entries retired.
MODEL_TRANSITION = "python3 scripts/shard_bound_guard.py --rewrite-ledger"
#: The weekly check's own events; a `push` run is the workflow file changing, not the check.
CHECK_EVENTS = frozenset({"schedule", "workflow_dispatch"})
# "Tested every week". UNVALIDATED: the extra day is this board's allowance for a late GitHub cron.
WEEKLY = timedelta(days=7)
WEEKLY_GRACE = timedelta(days=1)
ROW_IDS = ("shards_weekly_check_ran", "shards_real_walls", "shards_committed_derivation", "shards_ledger_debt")
TARGET_WEEKLY = "the weekly real-wall check ran within 7 days (+1 day grace)"
TARGET_WALLS = "every shard under the bound on a throwaway box: 0 OVER, 0 UNMEASURED, 0 SHARED BOX"
TARGET_STATIC = "the committed shard derivation models under the bound and matches its ledger"
TARGET_DEBT = ("0 shards and 0 files recorded over the bound, and 0 lanes measured off the bound's runner label, "
               "in the shard wall ledger")
TARGETS = dict(zip(ROW_IDS, (TARGET_WEEKLY, TARGET_WALLS, TARGET_STATIC, TARGET_DEBT)))
TARGET_JOB = "the newest weekly run concluded success: the job finished inside its timeout-minutes, the bound"
SINGLE_JOB = "single-job"
RUNS_JQ = "[.workflow_runs[]|{id,event,status,conclusion,created_at,html_url}]"
ISSUES_JQ = "[.[]|select(.pull_request==null)|{number,title,updated_at,html_url,body}]"
STATE_LINE = re.compile(
    r"\*\*State: (?P<state>[A-Z ]+)\*\* — (?P<over>\d+) OVER, (?P<unmeasured>\d+) UNMEASURED, "
    r"(?P<shared>\d+) SHARED BOX(?:; (?P<refused>\d+) ATTESTATION REFUSED;)?"
)
OVER_ROW = re.compile(r"^\| OVER \| (?P<lane>[^|]+) \| (?P<shard>[^|]+) \|.*?\| (?P<wall>\d+)s \|", re.MULTILINE)
REMEDY = ("the remedy ladder, in order: re-harvest durations and re-derive the shard count "
          "(`python3 scripts/suite_shard_files.py --write-parts`), then split the offending test file, then reduce "
          "the fixture size")


def _guard_module(ctx: Context) -> ModuleType | None:
    """``shard_bound_guard`` when the suite-shards group is installed in this checkout, else ``None``."""
    if importlib.util.find_spec(GUARD_MODULE) is None:
        return None
    import shard_bound_guard  # noqa: PLC0415 - the static measurer being reused

    return shard_bound_guard


def _newest_check(ctx: Context) -> dict[str, object] | None:
    """The newest COMPLETED scheduled or dispatched run of the weekly check, ``None`` when none is listed."""
    workflow = ctx.board.shard_wall_workflow
    path = f"repos/{ctx.repo}/actions/workflows/{workflow}/runs?per_page=10"
    listing = as_list(ctx.gh.json(path, jq=RUNS_JQ, ttl=TTL_LIVE_SECONDS), f"{workflow} runs")
    done = [run for run in listing if run.get("event") in CHECK_EVENTS and run.get("status") == "completed"]
    return max(done, key=lambda run: str(run["created_at"])) if done else None


def _weekly_row(ctx: Context) -> Row:
    workflow, branch = ctx.board.shard_wall_workflow, ctx.evidence.branch
    dispatch = f"dispatch it: `gh workflow run {workflow} --ref {branch}`"
    newest = _newest_check(ctx)
    if newest is None:
        return Row(ROW_IDS[0], SECTION, Status.FAIL, "no completed scheduled or dispatched run in the newest 10",
                   TARGET_WEEKLY, (workflow,), dispatch)
    created = parse_instant(str(newest["created_at"]))
    age_days = (ctx.now - created).total_seconds() / 86400
    value = (f"run {newest['id']} ({newest['event']}, {newest['conclusion']}) {ctx.when(created)}, "
             f"{age_days:.1f} d ago; `failure` means it reported findings (see shards_real_walls)")
    if ctx.now - created <= WEEKLY + WEEKLY_GRACE:
        return Row(ROW_IDS[0], SECTION, Status.PASS, value, TARGET_WEEKLY, (str(newest["html_url"]),))
    return Row(ROW_IDS[0], SECTION, Status.FAIL, value, TARGET_WEEKLY, (str(newest["html_url"]),), dispatch)


def _no_issue_row(ctx: Context, label: str) -> Row:
    """No rolling issue is open: clean only when the newest check itself concluded green."""
    newest = _newest_check(ctx)
    if newest is not None and newest.get("conclusion") == "success":
        return Row(ROW_IDS[1], SECTION, Status.PASS,
                   "no open rolling issue and the newest weekly check concluded success", TARGET_WALLS,
                   (f"label {label}", str(newest["html_url"])))
    seen = "no completed weekly check is listed" if newest is None else (
        f"the newest weekly check (run {newest['id']}) concluded {newest.get('conclusion')}")
    workflow = ctx.board.shard_wall_workflow
    return Row(ROW_IDS[1], SECTION, Status.FAIL, f"no open rolling issue, yet {seen}: nothing proves the walls",
               TARGET_WALLS, (f"label {label}", str(newest["html_url"]) if newest else workflow),
               f"read that run's summary, then re-run the check: `gh workflow run {workflow} --ref "
               f"{ctx.evidence.branch}`")


def _walls_row(ctx: Context, label: str) -> Row:
    if ctx.board.shard_wall_publish == "page":
        return _page_walls(ctx)
    path = f"repos/{ctx.repo}/issues?labels={label}&state=open&per_page=5"
    issues = as_list(ctx.gh.json(path, jq=ISSUES_JQ, ttl=TTL_LIVE_SECONDS), f"open {label} issues")
    if not issues:
        return _no_issue_row(ctx, label)
    issue = issues[0]
    body = str(issue.get("body") or "")
    evidence = (str(issue["html_url"]), f"updated {ctx.when(parse_instant(str(issue['updated_at'])))}")
    return _wall_body(body, f"issue #{issue['number']}", evidence)


def _page_walls(ctx: Context) -> Row:
    page = board_reader.read(ctx, "shard-wall-budget")
    fresh, published = board_reader.published_line(ctx, page)
    row = _wall_body(page.text, page.html_url, (page.html_url, published))
    if not fresh:
        row = replace(row, status=Status.FAIL, action=f"weekly board overdue: re-run {ctx.board.shard_wall_workflow}")
    return replace(row, value=f"{row.value}; {published}")


def _wall_body(body: str, where: str, evidence: tuple[str, ...]) -> Row:
    state = STATE_LINE.search(body)
    if state is None:
        raise MeasureError(where, "its body carries no `**State: …**` line to read")
    over, unmeasured, shared = (int(state[key]) for key in ("over", "unmeasured", "shared"))
    refused = int(state["refused"] or 0)
    worst = max(OVER_ROW.finditer(body), key=lambda hit: int(hit["wall"]), default=None)
    named = f" (worst {worst['wall']}s, {worst['shard'].strip()})" if worst else ""
    value = f"{over} OVER{named}, {unmeasured} UNMEASURED, {shared} SHARED BOX; {state['state'].strip()}"
    if refused:
        value += f"; {refused} ATTESTATION REFUSED"
    if over == 0 and unmeasured == 0 and shared == 0 and refused == 0 and state["state"] == "CLEAN":
        return Row(ROW_IDS[1], SECTION, Status.PASS, value, TARGET_WALLS, evidence)
    return Row(ROW_IDS[1], SECTION, Status.FAIL, value, TARGET_WALLS, evidence,
               f"{where} names each shard and its heaviest files; apply {REMEDY}")


def _static_rows(ctx: Context, guard: ModuleType) -> list[Row]:
    try:
        config = guard.load_shard_config(guard.CONFIG_PATH)
        findings = guard.all_findings(config, ctx.repo_root)
        ledger = guard.load_ledger(guard.LEDGER_PATH, config.lane_names)
        violations = guard.ratchet_violations(guard.current_state(config, findings), ledger,
                                              config.bound_runner_label)
    except SystemExit as exc:  # the guard's own loaders refuse by exiting; here that is a named failure
        raise MeasureError(GUARD_COMMAND, str(exc)) from exc
    evidence = ("scripts/shard_bound_guard.py", f"scripts/{guard.LEDGER_PATH.name}")
    if violations:
        static = Row(ROW_IDS[2], SECTION, Status.FAIL, f"{len(violations)} ratchet violation(s)", TARGET_STATIC,
                     tuple(violations[:3]), f"`{GUARD_COMMAND}` lists them; apply {REMEDY}")
    else:
        static = Row(ROW_IDS[2], SECTION, Status.PASS,
                     f"{len(findings)} modeled finding(s), none outside the ledger", TARGET_STATIC, evidence)
    return [static, _debt_row(ledger.lanes, ledger.runner_label, evidence)]


def _debt_row(lanes: dict[str, LaneLedger], runner_label: str | None, evidence: tuple[str, ...]) -> Row:
    """Shard, floor and MODEL debt: a lane measured on other hardware proves nothing about the bound's box."""
    shard_debt = sum(lane.over_bound_shard_count for lane in lanes.values())
    floors = sum(len(lane.floors) for lane in lanes.values())
    worst = max((lane.max_shard_wall_seconds for lane in lanes.values()), default=0)
    elsewhere = sorted(f"{name} ({lane.model})" for name, lane in lanes.items() if lane.model is not None)
    value = f"{shard_debt} shard(s) and {floors} file floor(s) recorded over the bound (worst modeled wall {worst}s)"
    if elsewhere:
        value += f"; {len(elsewhere)} lane(s) measured off {runner_label!r}: {', '.join(elsewhere)}"
    if shard_debt == 0 and floors == 0 and not elsewhere:
        return Row(ROW_IDS[3], SECTION, Status.PASS, value, TARGET_DEBT, evidence)
    actions = [f"the ledger is debt, not tolerance: retire it with {REMEDY}"] if shard_debt or floors else []
    if elsewhere:
        actions.append(f"re-harvest the durations table from a shard run on {runner_label!r}, then "
                       f"`{MODEL_TRANSITION}` retires the old-hardware entries")
    return Row(ROW_IDS[3], SECTION, Status.WARN, value, TARGET_DEBT, evidence, "; ".join(actions))


def _not_installed() -> list[Row]:
    reason = ("no shard partition to grade: the suite-shards group is not installed "
              "(`templates.suite_shards` in .hstack.yaml)")
    return [Row(row_id, SECTION, Status.NA, reason, TARGETS[row_id]) for row_id in ROW_IDS]


def _issue_label(guard: ModuleType) -> str:
    try:
        wall = guard.load_shard_config(guard.CONFIG_PATH).wall_check
    except SystemExit as exc:
        raise MeasureError(GUARD_COMMAND, str(exc)) from exc
    if wall is None:
        raise MeasureError(GUARD_COMMAND, "scripts/suite_shard_config.json declares no `wall_check`, so no weekly "
                           "real-wall check is configured")
    return str(wall.issue_label)


def _job_row(ctx: Context) -> Row:
    """``single-job``: the job's ``timeout-minutes`` is the bound, so the newest run's conclusion is the verdict."""
    workflow = ctx.board.shard_wall_workflow
    newest = _newest_check(ctx)
    if newest is None:
        return Row(ROW_IDS[1], SECTION, Status.FAIL, "no completed scheduled or dispatched run in the newest 10",
                   TARGET_JOB, (workflow,), f"dispatch it: `gh workflow run {workflow} --ref {ctx.evidence.branch}`")
    value = f"run {newest['id']} ({newest['event']}) concluded {newest.get('conclusion')}"
    if newest.get("conclusion") == "success":
        return Row(ROW_IDS[1], SECTION, Status.PASS, value, TARGET_JOB, (str(newest["html_url"]),))
    return Row(ROW_IDS[1], SECTION, Status.FAIL, value, TARGET_JOB, (str(newest["html_url"]),),
               f"read that run's log: a timeout is the shard over the bound ({REMEDY}); a test failure is fixed "
               "first. Then re-run it")


def _single_job(ctx: Context) -> list[Row]:
    reason = ("single-job weekly check (`check_platform.shard_wall_mode: single-job`): no committed shard partition "
              "or ledger to grade")
    return [
        *guarded(ROW_IDS[0], SECTION, TARGET_WEEKLY, lambda: _weekly_row(ctx)),
        *guarded(ROW_IDS[1], SECTION, TARGET_JOB, lambda: _job_row(ctx)),
        *(Row(row_id, SECTION, Status.NA, reason, TARGETS[row_id]) for row_id in ROW_IDS[2:]),
    ]


def collect(ctx: Context) -> list[Row]:
    if ctx.board.shard_wall_mode == SINGLE_JOB:
        return _single_job(ctx)
    guard = _guard_module(ctx)
    if guard is None:
        return _not_installed()
    static = guarded(ROW_IDS[2], SECTION, TARGET_STATIC, lambda: _static_rows(ctx, guard))
    if len(static) == 1:
        # The guard could not answer: the debt row is as unknown as the derivation row, never absent.
        static.append(Row(ROW_IDS[3], SECTION, Status.UNKNOWN, static[0].value, TARGET_DEBT, (), static[0].action))
    return [
        *guarded(ROW_IDS[0], SECTION, TARGET_WEEKLY, lambda: _weekly_row(ctx)),
        *guarded(ROW_IDS[1], SECTION, TARGET_WALLS, lambda: _walls_row(ctx, _issue_label(guard))),
        *static,
    ]
