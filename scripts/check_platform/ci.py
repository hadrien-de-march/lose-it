"""Section ``ci``: how fast the merge-gating PR jobs are under the base fast_platform rule.

Target: every merge-gating PR job under ``check_platform.pr_lane_bound_seconds`` of job wall while the base
``fast_platform`` rule is ON (the fleet's ruling is 180 s: "PR test lanes under fast-platform target < 3 min"; the bound
itself breaks it). Under the rule the jobs that gate a merge are ``quality`` and ``managed-drift-guard``
(``GATE_CHECKS``); unless the base sets ``fast_platform_pr_tests: false`` the PR-time tests run INSIDE ``quality``, so
its wall carries them (hstack#4475, hstack#7354). Measured on the heads of the most recent merged PRs: ONE
``check-runs`` read per head (the rows GitHub's merge box shows), bounded by ``--prs``. NA with the rule OFF (the target
is only set for fast-platform) or when the sample holds no merged PR head. A job at or over the bound whose runner was
OVERLOADED (``OVERLOAD_FACTOR``: the host's set-up and clean-up far above the sample's median while the job's own work
was under the bound) is labelled so, raw wall and overhead shown, and leaves the row PASS instead of FAIL (hstack#4703);
its job record is read only then.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from statistics import median

from check_platform import (
    fixed_runner_idle, fleet_mirror, gate_starvation, lane_machine, pool_full_disk,
    pool_app_coverage,
    pool_blind,
    pool_feeder,
    pool_guest_record,
    pool_idle_cause,
    pool_mac_share,
    pool_mirror,
    pool_queue_wait,
    pool_spend,
    pool_tier_wait,
    review_listeners,
    review_mirror,
    runner_version,
)
from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list, guarded, parse_instant
from check_platform.rows import BOARD_COMMAND, MeasureError, Row, Status
from check_platform.windows import rule_active

SECTION = "ci"
PLACE = 10
MAX_PR_SAMPLE = 15
LANE_ROW = "ci_pr_lane_wall"
REVIEW_ROW = "ci_agent_review_latency"
TARGET_REVIEW = "informational: no ruled latency target"
#: Conclusions that mean the lane RAN to a verdict (a skipped or cancelled row measured nothing).
MEASURING = frozenset({"success", "failure", "timed_out"})
#: A cancelled lane measured nothing UNLESS it had already run past the bound: that wall
#: is a lower bound, so it breaks the target whatever its conclusion (the shard budget's rule).
#: Only if it RAN: a job cancelled while still queued has a check-run ``started_at`` at its creation, so
#: its "wall" is queue time (hstack#3598). The check-run id is the Actions job id; the job says.
OBSERVED = MEASURING | {"cancelled"}
PULLS_JQ = "[.[]|select(.merged_at!=null)|{number,merged_at,sha:.head.sha}]"
CHECKS_JQ = "[.check_runs[]|{id,name,status,conclusion,started_at,completed_at}]"
#: The PR jobs that gate a merge under the base rule, by their canonical ``ci.yml`` check names: the never-waived
#: static gate (named ``quality`` under the rule; it also runs the PR-time tests unless the base sets
#: ``fast_platform_pr_tests: false``) and the managed-drift guard, which the rule never sheds.
GATE_CHECKS = ("quality", "managed-drift-guard")
RULE_ON = "fast platform rule ON (.hstack.yaml)"
#: One job record serves two readers: ``_never_ran`` (runner and step count) and ``_overhead`` (the runner's clock).
JOB_JQ = ('{runner:(.runner_name // ""),started_at,completed_at,'
          'steps:[(.steps // [])[]|{name,started_at,completed_at}]}')
#: GitHub's own first and last step of every job: the runner's set-up and clean-up, never the lane's work.
SETUP_STEP = "Set up job"
COMPLETE_STEP = "Complete job"
#: A lane is OVERLOADED, not slow, when its runner overhead (the job's clock up to the end of ``Set up job`` plus
#: from the start of ``Complete job`` to the job's end) is at least ``OVERLOAD_FACTOR`` times the sample's median
#: overhead AND at least ``OVERLOAD_FLOOR_SECONDS``, while its own work (the record's set-up end to clean-up start,
#: see ``Overhead``) is under the bound (hstack#4703, operator ruling 2026-11-23). Why 5x and 30 s: measured on
#: TravelVibeManager #315-#333 (30 gating
#: jobs on runner mac-vtm) the median overhead was 11 s, the idle range 6-18 s and the slowest uncontended job 68 s;
#: the two jobs run while the host's load average was 105-143 on 16 CPUs read 106 s (quality, wall 215 s) and 91 s
#: (managed-drift-guard, wall 150 s); ToDoVibeManager #96 read 103 s and 88 s against a median of 13 s on its last 10
#: heads (slowest uncontended 56 s). 5x the median (55 s and 65 s on those samples) with a 30 s floor labels all
#: four and no idle job; a median that is itself high (a chronically slow host) raises the bar instead of excusing
#: the lane, and a lane whose own work breaks the bound FAILs whatever its overhead. The job records are read for
#: EVERY gating job whatever its wall (hstack#5069): a 175 s check-run over 290 s of own work is a FAIL even when no
#: wall in the sample reaches the bound.
OVERLOAD_FACTOR = 5.0
OVERLOAD_FLOOR_SECONDS = 30.0
Heads = list[dict[str, object]]


@dataclass(frozen=True)
class Lane:
    pr: int
    name: str
    started_epoch: float
    wall_seconds: float
    #: False for a lane cancelled mid-run (a merge cancels the PR's lanes): its wall is a lower bound.
    ran_to_verdict: bool = True
    #: The check-run id, which is the Actions job id: the key of ``actions/jobs/<id>``.
    job_id: int = 0


def target_lanes(ctx: Context) -> str:
    return (f"every merge-gating PR job ({', '.join(GATE_CHECKS)}) < {ctx.board.pr_lane_bound_seconds} s job wall "
            "under the base fast_platform rule")


def _merged_heads(ctx: Context) -> Heads:
    """The ``--prs`` most recently merged PRs, newest merge first."""
    listing = ctx.gh.json(
        f"repos/{ctx.repo}/pulls?state=closed&sort=updated&direction=desc&per_page=40",
        jq=PULLS_JQ, ttl=TTL_LIVE_SECONDS,
    )
    merged = sorted(as_list(listing, "merged PR listing"), key=lambda pr: str(pr["merged_at"]), reverse=True)
    return merged[: max(1, min(ctx.pr_sample, MAX_PR_SAMPLE))]


def _lanes(ctx: Context, heads: Heads) -> list[Lane]:
    """Every check row of the sampled heads that ran to a verdict, control rows included."""
    out: list[Lane] = []
    for head in heads:
        path = f"repos/{ctx.repo}/commits/{head['sha']}/check-runs?per_page=100"
        rows = as_list(ctx.gh.json(path, jq=CHECKS_JQ, ttl=TTL_SETTLED_SECONDS), f"check-runs of {head['sha']}")
        for row in rows:
            if row.get("conclusion") not in OBSERVED or not row.get("started_at") or not row.get("completed_at"):
                continue
            started = parse_instant(str(row["started_at"]))
            wall = (parse_instant(str(row["completed_at"])) - started).total_seconds()
            verdict = row.get("conclusion") in MEASURING
            if not verdict and wall >= ctx.board.pr_lane_bound_seconds and _never_ran(ctx, row):
                continue
            out.append(Lane(int(str(head["number"])), str(row["name"]), started.timestamp(), wall, verdict,
                            int(str(row["id"]))))
    return out


def _job(ctx: Context, job_id: int) -> dict[str, object]:
    """The Actions job record behind a check-run (``JOB_JQ`` shape), or a named failure."""
    path = f"repos/{ctx.repo}/actions/jobs/{job_id}"
    job = ctx.gh.json(path, jq=JOB_JQ, ttl=TTL_SETTLED_SECONDS)
    if not isinstance(job, dict):
        raise MeasureError(f"gh api {path}", f"expected a job object, got {job!r}"[:200])
    return job


def _never_ran(ctx: Context, row: dict[str, object]) -> bool:
    """A cancelled job that never reached a runner: its "wall" was queue time. One with a runner and no step did run:
    GitHub leaves the steps out when it copies a job into its run's next attempt."""
    return not _job(ctx, int(str(row.get("id")))).get("runner")


@dataclass(frozen=True)
class Overhead:
    """What one job record says about the host: its runner overhead, and the lane's own work between the runner steps.

    Both come from the JOB record's clock. The check-run wall is a second API's figure of the same job; "wall minus
    overhead" mixes the two, and a 300 s job record behind a 215 s check-run would read 109 s of work where the record
    shows 194 s (review of hstack#4706). The work interval is what the bound is checked against.
    """

    seconds: float
    work_seconds: float


#: The four job-record clock fields ``_overhead`` reads, in order, named in a malformed-instant error.
CLOCK_FIELDS = ("started_at", "set-up completed_at", "clean-up started_at", "completed_at")


def _instant(job_id: object, field: str, value: object) -> datetime:
    """One job-record instant, or a ``MeasureError`` naming the record and the field (row UNKNOWN, hstack#4708)."""
    try:
        return parse_instant(str(value))
    except ValueError as exc:
        raise MeasureError(f"gh api actions/jobs/{job_id}",
                           f"actions/jobs/{job_id}: {field} {value!r} is not an instant: {exc}") from exc


def _overhead(job: dict[str, object], job_id: object = "?") -> Overhead | str:
    """Runner overhead and own work of one job record in seconds, or the reason it cannot be read.

    The reason is reported by the caller on the lane's line (the lane keeps its plain FAIL), never silently a pass:
    a job record GitHub has purged, a step list without the runner steps in place, or a clock out of order proves
    nothing about the host. A malformed timestamp raises a ``MeasureError`` naming ``actions/jobs/<job_id>`` and the
    clock field: a changed API shape, row UNKNOWN, and the operator knows which record to inspect (hstack#4708).
    """
    listed = job.get("steps")
    steps = [step for step in (listed if isinstance(listed, list) else []) if isinstance(step, dict)]
    # GitHub's two runner steps are always the FIRST and the LAST step of a job. The position decides and the name
    # only confirms it: a workflow step may reuse the display name "Set up job", and looking the names up would let
    # a 205 s user step so named count as overhead and pass 205 s of lane work (review of hstack#4706).
    # Each end is recognised on its own, so a lone runner step still has its clock read (hstack#5021).
    setup = steps[0] if steps and steps[0].get("name") == SETUP_STEP else None
    cleanup = steps[-1] if steps and steps[-1].get("name") == COMPLETE_STEP else None
    clock = (job.get("started_at"), None if setup is None else setup.get("completed_at"),
             None if cleanup is None else cleanup.get("started_at"), job.get("completed_at"))
    # Every PRESENT instant is validated first, so an empty or malformed one is named even when another is missing
    # (None) or a runner step is (hstack#5021); only then does a missing step or instant read as an incomplete job.
    started, setup_end, done_start, ended = (None if instant is None else _instant(job_id, field, instant)
                                             for field, instant in zip(CLOCK_FIELDS, clock, strict=True))
    if setup is None or cleanup is None:
        return "no runner steps in first and last position"
    if started is None or setup_end is None or done_start is None or ended is None:
        return "no job clock"
    # The four instants must be in order: a set-up that ends after the clean-up began is an impossible record, and
    # summing it would read 400 s of overhead on a 215 s job and pass the lane (review of hstack#4706).
    if not started <= setup_end <= done_start <= ended:
        return (f"job clock out of order (start {clock[0]}, set-up end {clock[1]}, clean-up start {clock[2]}, "
                f"end {clock[3]})")
    return Overhead((setup_end - started).total_seconds() + (ended - done_start).total_seconds(),
                    (done_start - setup_end).total_seconds())


def _lane_overhead(ctx: Context, lane: Lane) -> tuple[Overhead | None, str, str]:
    """A gating lane's runner overhead and own work, or None and the reason it could not be read; then its runner.

    A job record GitHub cannot serve (purged, 404, offline cache miss) or cannot be read leaves the lane's wall
    standing and only its overhead unknown: the lane keeps its plain FAIL and SAYS why it was not labelled, which
    is louder than turning the whole row UNKNOWN and hiding the wall that is known. The reason names the endpoint
    and the whole cause, so the operator can retry the read from the board output (review of hstack#4706).
    """
    try:
        job = _job(ctx, lane.job_id)
    except MeasureError as exc:
        return None, f"runner overhead unreadable (actions/jobs/{lane.job_id}: {exc.detail})", ""
    # Outside the try: a malformed instant is a changed API shape and turns the row UNKNOWN (hstack#4708).
    measured, runner = _overhead(job, lane.job_id), str(job.get("runner") or "")
    if isinstance(measured, str):
        return None, f"runner overhead unreadable (actions/jobs/{lane.job_id}: {measured})", runner
    return measured, "", runner


def _overloaded_label(lane: Lane, measured: Overhead | None, baseline: float | None, bound: float) -> str:
    """``overloaded, overhead 106s vs median 11s`` when the host, not the lane, was slow; ``""`` otherwise.

    A lane cancelled mid-run never earns the label: its work never finished, so the work the record shows is a lower
    bound and says nothing about the bound (review of hstack#4706). The bound is checked against the JOB record's own
    work interval, never against the check-run wall minus the overhead (see ``Overhead``).
    """
    if measured is None or baseline is None or not lane.ran_to_verdict:
        return ""
    if measured.seconds < max(OVERLOAD_FLOOR_SECONDS, OVERLOAD_FACTOR * baseline) or measured.work_seconds >= bound:
        return ""
    return f"overloaded, overhead {measured.seconds:.0f}s vs median {baseline:.0f}s"


def _lane_line(lane: Lane, *notes: str | None) -> str:
    """One evidence line: the raw wall always, then the overload label or why it is unread, and a slow machine."""
    line = f"{lane.name} {lane.wall_seconds:.0f}s (PR #{lane.pr})"
    if not lane.ran_to_verdict:
        line = f"{line} cancelled mid-run, a lower bound"
    return f"{line}: {'; '.join(filter(None, notes))}" if any(notes) else line


def _lane_row(ctx: Context, heads: Heads, lanes: list[Lane]) -> Row:
    bound, target = float(ctx.board.pr_lane_bound_seconds), target_lanes(ctx)
    if not heads:
        return Row(LANE_ROW, SECTION, Status.NA, f"{RULE_ON}: no merged PR head in the sample", target)
    gates = sorted((lane for lane in lanes if lane.name in GATE_CHECKS
                    and (lane.ran_to_verdict or lane.wall_seconds >= bound)),
                   key=lambda lane: (lane.pr, lane.name, lane.started_epoch))
    prs = ", ".join(f"#{head['number']}" for head in heads)
    if not gates:
        return Row(LANE_ROW, SECTION, Status.UNMEASURED,
                   f"{RULE_ON}: no merge-gating PR job ran to a verdict on {len(heads)} merged head(s)", target,
                   (prs,), f"sample more heads: `{BOARD_COMMAND} --section ci --prs {MAX_PR_SAMPLE}`")
    worst = max(gates, key=lambda lane: lane.wall_seconds)
    # Distinct jobs: two merged PRs sharing a head list the same job twice (review of hstack#4706).
    value = (f"{RULE_ON}: worst {worst.wall_seconds:.0f}s ({worst.name}, PR #{worst.pr}); "
             f"{len({lane.job_id for lane in gates})} gating job(s) on {len({lane.pr for lane in gates})} of "
             f"{len(heads)} merged head(s)")
    return _graded_row(ctx, gates, bound, value, target, prs)


@dataclass(frozen=True)
class Measured:
    """What the gating lanes' job records say, ready to grade: baseline, the lines to show, who fails, the counts."""

    baseline: float | None
    evidence: tuple[str, ...]
    failing: list[Lane]
    count: str
    machines: dict[int, str]  #: job id -> its machine under the speed floor, for a lane over the bound


def _measure(ctx: Context, gates: list[Lane], bound: float) -> Measured:
    """Read the job records of the gating lanes (one per distinct job, cached an hour) and label the overloaded ones.

    The baseline is the median overhead of the sample's jobs, the labelled lanes are every lane far above it, over the
    bound or not, so the row shows the host's condition and not only the lanes it broke.
    """
    # Keyed by job id and read ONCE per id: two merged PRs sharing a head SHA list the same job twice, which is one
    # record, one read, one weight in the median and one job in the counts, never a second measurement nor a missing
    # one (review of hstack#4706). The evidence keeps one line per PR.
    jobs = {lane.job_id: lane for lane in gates}
    overheads = {job_id: _lane_overhead(ctx, lane) for job_id, lane in jobs.items()}
    read = [measured.seconds for measured, _reason, _runner in overheads.values() if measured is not None]
    # The median of the records that happened to read is not the sample's median: with overheads 10/10/80/80 under
    # the bound, two purged 80 s records drop it from 80 s to 10 s and turn a FAIL into a label (review of
    # hstack#4706). No record, no baseline: every unreadable lane is shown with its cause and nothing is labelled.
    complete = len(read) == len(overheads)
    baseline = median(read) if complete else None
    labels = {lane.job_id: _overloaded_label(lane, overheads[lane.job_id][0], baseline, bound) for lane in gates}

    def over(lane: Lane) -> bool:
        # Once the record is read, work it shows over the bound breaks the target even under a shorter check-run
        # wall: the two APIs' figures of one job disagreeing is no reason to omit the longer one (review of #4706).
        measured = overheads[lane.job_id][0]
        return lane.wall_seconds >= bound or (measured is not None and measured.work_seconds >= bound)

    def note(lane: Lane) -> str:
        # A lane failed by the record's own work under a shorter check-run wall says so, or the operator sees
        # "175s" against a 180 s bound and cannot tell why it fails (hstack#4708).
        measured, reason, _runner = overheads[lane.job_id]
        if labels[lane.job_id] or measured is None:
            return labels[lane.job_id] or reason
        if lane.wall_seconds < bound <= measured.work_seconds:
            return f"own work {measured.work_seconds:.0f}s on the job record"
        return ""

    shown = [lane for lane in gates if over(lane) or labels[lane.job_id] or overheads[lane.job_id][0] is None]
    broke = {lane.job_id: (overheads[lane.job_id][2], lane.started_epoch) for lane in shown if over(lane)}
    machines, unread = lane_machine.slow_machines(ctx, broke)
    evidence = tuple(_lane_line(lane, note(lane), machines.get(lane.job_id)) for lane in shown)
    failing = [lane for lane in shown if over(lane) and not labels[lane.job_id]]
    shown_ids = {lane.job_id for lane in shown}
    count = (f"{len(shown_ids)} job(s) shown, {sum(1 for job_id in shown_ids if labels[job_id])} overloaded, runner "
             f"overhead read on {len(read)} of {len(overheads)} gating job(s)"
             + ("" if complete else ", no baseline from an incomplete sample") + unread)
    return Measured(baseline, evidence, failing, count, machines)


def _graded_row(ctx: Context, gates: list[Lane], bound: float, value: str, target: str, prs: str) -> Row:
    """Grade the lanes on their job records: FAIL unless every lane over the bound ran on an overloaded runner.

    The job records are read for every gating job (``_measure``), whatever its check-run wall (hstack#5069): a record
    showing own work at or over the bound fails under a shorter wall. One rule at every wall: a record that cannot be
    read leaves the lane's wall standing and its line names why (a malformed instant makes the row UNKNOWN). A
    cancelled lane keeps the grading it had before the label existed: it fails on its wall and is never labelled.
    """
    measured = _measure(ctx, gates, bound)
    if measured.failing:
        slow = max(measured.failing, key=lambda lane: lane.wall_seconds)
        action = (f"open `{slow.name}` on PR #{slow.pr} (`gh pr checks {slow.pr}`), find its slow step, and make "
                  "it faster (raise `check_platform.pr_lane_bound_seconds` for a longer test suite)"
                  + lane_machine.advice(measured.machines.get(slow.job_id)))
        return Row(LANE_ROW, SECTION, Status.FAIL, f"{value}; {measured.count}", target, measured.evidence, action)
    if max(lane.wall_seconds for lane in gates) < bound:
        return Row(LANE_ROW, SECTION, Status.PASS, f"{value}; no job record shows work at or over the bound; "
                   f"{measured.count}", target, measured.evidence or (prs,))
    # PASS, not WARN (operator decision): a run whose job setup and cleanup took far longer than usual is labelled
    # overloaded instead of failing the row, and the board must turn green after the next sync, while on this
    # board a WARN is not green (TVM read a WARN count as not fully green on 2026-11-23). The lane met its target
    # on its own work; the host's relief is #4703 fixes 1 and 3, named in the value so the label is never silent.
    median_text = f"{measured.baseline:.0f}s" if measured.baseline is not None else "n/a"
    value = (f"{value}; every job over the bound ran on an overloaded runner (overhead >= {OVERLOAD_FACTOR:.0f}x the "
             f"sample median {median_text}), its own work under {bound:.0f}s, so the lane passes and the host is the "
             f"finding (hstack#4703 fixes 1 and 3); {measured.count}")
    return Row(LANE_ROW, SECTION, Status.PASS, value, target, measured.evidence)


def _review_row(ctx: Context, heads: Heads, lanes: list[Lane]) -> Row:
    review = ctx.board.review_check
    walls = sorted(lane.wall_seconds for lane in lanes if lane.name == review and lane.ran_to_verdict)
    prs = ", ".join(f"#{head['number']}" for head in heads)
    if not walls:
        value = f"no completed `{review}` job on {len(heads)} merged head(s)"
    else:
        value = f"`{review}` job wall: median {median(walls):.0f}s, max {walls[-1]:.0f}s over {len(walls)} job(s)"
    return Row(REVIEW_ROW, SECTION, Status.NA, value, TARGET_REVIEW, (prs,))


def collect(ctx: Context) -> list[Row]:
    """The two lane rows from ONE sample of merged heads, the listeners row and the pool's two rows."""
    sample: dict[str, tuple[Heads, list[Lane]]] = {}

    def read() -> tuple[Heads, list[Lane]]:
        if "s" not in sample:
            heads = _merged_heads(ctx)
            sample["s"] = (heads, _lanes(ctx, heads))
        return sample["s"]

    def lane_row() -> Row:
        if rule_active(ctx):
            return _lane_row(ctx, *read())
        return Row(LANE_ROW, SECTION, Status.NA, "fast platform rule OFF (base .hstack.yaml)",
                   target_lanes(ctx), ("The fast-platform target does not apply; timed windows are ignored.",))

    return [
        *guarded(LANE_ROW, SECTION, target_lanes(ctx), lane_row),
        *guarded(REVIEW_ROW, SECTION, TARGET_REVIEW, lambda: _review_row(ctx, *read())),
        *review_listeners.collect(ctx),
        *gate_starvation.collect(ctx), *fixed_runner_idle.collect(ctx), *pool_full_disk.collect(ctx),
        *pool_queue_wait.collect(ctx),
        *pool_tier_wait.collect(ctx),
        *pool_app_coverage.collect(ctx), *pool_mac_share.collect(ctx),
        *pool_blind.collect(ctx), *pool_feeder.collect(ctx),
        *pool_idle_cause.collect(ctx),
        *pool_guest_record.collect(ctx),
        *pool_spend.collect(ctx), *pool_mirror.collect(ctx),
        *review_mirror.collect(ctx), *fleet_mirror.collect(ctx),
        *runner_version.collect(ctx),
    ]
