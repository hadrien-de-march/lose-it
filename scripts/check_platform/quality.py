"""What the quality workflow has proven on the newest branch commits, measured ONCE per run.

Two readings, from one listing of commits and one listing of runs, both through the board's counted reader:

* ``decided``: the newest first-parent commit that carries a DECIDED verdict commit status
  (``check_platform.branch_verdict_context``, green or red), which it is, and when the status was stamped. The
  ``main`` section grades it against the proof window when no freshness watchdog is declared.
* ``exact``: the newest first-parent commit whose exact-SHA quality is green by the evidence gate's own rule: a run
  of one of ``quality_run_events`` named ``quality_run_title`` whose quality job
  ``ensure_exact_quality_decide.decide`` accepts. The ``deploy`` section grades it, and the ``main`` section grades
  whether it sits on the tip.

A quality run is matched to the commit it TESTED by the ``{sha}`` its run name carries (hstack#3339): a dispatched
run's ``head_sha`` is the branch tip, not the tested commit.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from types import ModuleType
from zoneinfo import ZoneInfo

from check_platform.context import (TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list, parse_instant,
                                    readable_epoch)
from check_platform.rows import MeasureError
from check_platform.run_links import cached_pairs, link_note, link_or_stand_in

COMMAND = "python3 scripts/ensure_exact_quality.py"
# Versioned: a record cached before ``tip_run`` or ``tip_red`` existed is never read (ToDoVibeManager #108, #5009).
CACHE_KEY = "quality_verdicts:v2"
RUN_PAGE = 100
COMMITS_JQ = "[.[]|{sha,parents:[.parents[].sha],date:.commit.committer.date}]"
RUNS_JQ = ("[.workflow_runs[]|{id,event,status,conclusion,created_at,run_attempt,run_started_at,"
           "title:.display_title,url:.html_url}]")
STATUSES_JQ = "[.[]|{context,state,url:.target_url,created_at}]"
GREEN_STATE = "success"
#: Commit-status states that are a verdict; ``pending`` is a run still in flight.
DECIDED_STATES = frozenset({GREEN_STATE, "failure", "error"})
#: The workflow-run ``status`` values GitHub gives a run that is still in flight. Only these earn the tip grace: a null
#: or unknown status is no evidence that the run is active (hstack#4993).
IN_FLIGHT_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
JOBS_JQ = "[.jobs[]|{name,status,conclusion,url:.html_url}]"


@dataclass(frozen=True)
class Hit:
    """One commit of the examined chain and the run that answers for it."""

    sha: str
    commits_behind: int
    committed_epoch: int
    run_url: str
    #: When the verdict status was stamped (``decided`` only); ``None`` for an ``exact`` hit or an unreadable stamp.
    stamped_epoch: int | None = None

    def age_minutes(self, now_epoch: float) -> int:
        return int((now_epoch - self.committed_epoch) // 60)


@dataclass(frozen=True)
class InFlightRun:
    """A quality run on the tip that has not completed: what the row names and when it was created."""

    status: str
    #: When the graded ATTEMPT began (``created_at``, or ``run_started_at`` for a rerun: hstack#5009); ``None`` when
    #: GitHub listed no readable instant: such a run earns no grace, and the row says why.
    created_epoch: int | None
    url: str
    #: With ``created_epoch`` ``None``: the run and what was wrong with its instant, printed in the row value.
    created_problem: str | None = None
    #: GitHub's ``run_attempt``: 1 unless the run was rerun.
    attempt: int = 1


@dataclass(frozen=True)
class Reading:
    tip: str
    examined: int
    #: ``None`` when none of the examined commits carries a decided run.
    decided: Hit | None
    decided_green: bool
    #: ``None`` when none of the examined commits has a green exact-SHA quality run.
    exact: Hit | None
    #: The tip's OWN exact-SHA quality run while it has not completed (queued, in progress...); ``None`` when none.
    tip_run: InFlightRun | None = None
    #: ``(url, status)`` of the tip's runs whose status is not in flight (hstack#5009), and ``(url, problem)`` of its
    #: in-flight runs, other than the graded one, whose clock cannot be read (hstack#5044): the row names both.
    tip_rejected: tuple[tuple[str, str], ...] = ()
    tip_unclocked: tuple[tuple[str, str], ...] = ()
    #: ``(url, conclusion)`` of the tip's runs that completed without success: no tip run earns the grace (#5009).
    tip_red: tuple[tuple[str, str], ...] = ()
    #: ``(stand-in, status)`` of the tip's clocked in-flight runs GitHub listed with no link, other than the graded
    #: one: a run losing the grace to a newer one is still named on the row (hstack#5051).
    tip_unlinked: tuple[tuple[str, str], ...] = ()


def _decide_module() -> ModuleType:
    import ensure_exact_quality_decide  # noqa: PLC0415 - lazy: the group's pure decision, reused as is

    return ensure_exact_quality_decide


def _commit_page(ctx: Context, start: str) -> list[dict[str, object]]:
    """One listing of the commits reachable from ``start`` (a branch or a SHA), ``start`` itself first."""
    path = f"repos/{ctx.repo}/commits?sha={start}&per_page={ctx.board.quality_commit_limit}"
    listing = as_list(ctx.gh.json(path, jq=COMMITS_JQ, ttl=TTL_LIVE_SECONDS), f"commits from {start}")
    if not listing:
        raise MeasureError(f"gh api {path}", "the branch lists no commit")
    return listing


def _first_parent_chain(ctx: Context) -> list[dict[str, object]]:
    """The newest ``quality_commit_limit`` first-parent commits of the branch, tip first.

    A listing holds EVERY reachable commit, so a merge's side-branch commits can push its first parent
    off the page. The walk then asks again FROM that parent: it stops at the limit or at the root
    commit, never at a page boundary.
    """
    limit = ctx.board.quality_commit_limit
    chain: list[dict[str, object]] = []
    start: object = ctx.evidence.branch
    while start is not None and len(chain) < limit:
        listing = _commit_page(ctx, str(start))
        wanted: object = listing[0]["sha"]
        for commit in listing:
            if commit["sha"] != wanted or len(chain) >= limit:
                continue
            chain.append(commit)
            parents = commit.get("parents")
            wanted = parents[0] if isinstance(parents, list) and parents else None
        start = wanted
    return chain


def _runs_by_sha(ctx: Context) -> dict[str, list[dict[str, object]]]:
    """Every listed quality run of a counted event under the commit its run name says it tested, newest first."""
    workflow, branch = ctx.evidence.quality_workflow, ctx.evidence.branch
    prefix, _, suffix = ctx.evidence.quality_run_title.partition("{sha}")
    tested_sha = re.compile(re.escape(prefix) + "([0-9a-f]{40})" + re.escape(suffix))
    path = f"repos/{ctx.repo}/actions/workflows/{workflow}/runs?branch={branch}&per_page={RUN_PAGE}"
    out: dict[str, list[dict[str, object]]] = {}
    for run in as_list(ctx.gh.json(path, jq=RUNS_JQ, ttl=TTL_LIVE_SECONDS), f"{workflow} runs"):
        tested = tested_sha.fullmatch(str(run.get("title", "")))
        if tested and run.get("event") in ctx.evidence.quality_run_events:
            out.setdefault(tested.group(1), []).append(run)
    return out


def _hit(commit: dict[str, object], behind: int, run: dict[str, object]) -> dict[str, object]:
    epoch = int(parse_instant(str(commit["date"])).timestamp())
    # A run GitHub listed with no link keeps a stand-in, never the text None (hstack#5048).
    link = link_or_stand_in(run.get("url"), f"the run for {str(commit['sha'])[:9]}")
    return {"sha": commit["sha"], "commits_behind": behind, "committed_epoch": epoch, "run_url": link}


def _decided(ctx: Context, chain: list[dict[str, object]]) -> tuple[dict[str, object] | None, bool]:
    """The newest commit carrying a DECIDED verdict status, and whether it is green.

    The verdict is the commit status the quality workflow stamps on the commit it verified
    (``check_platform.branch_verdict_context``), never a run's conclusion: a run that skipped the
    verification also concludes ``success``, and stamps nothing. A pending status decides nothing.
    """
    context = ctx.board.branch_verdict_context
    for behind, commit in enumerate(chain):
        path = f"repos/{ctx.repo}/commits/{commit['sha']}/statuses?per_page={RUN_PAGE}"
        statuses = as_list(ctx.gh.json(path, jq=STATUSES_JQ, ttl=TTL_LIVE_SECONDS), f"statuses of {commit['sha']}")
        for status in statuses:  # GitHub lists them newest first
            if status.get("context") != context or status.get("state") not in DECIDED_STATES:
                continue
            stamped = status.get("created_at")
            hit = {**_hit(commit, behind, status),
                   "stamped_epoch": int(parse_instant(stamped).timestamp()) if isinstance(stamped, str) else None}
            return hit, status.get("state") == GREEN_STATE
    return None, False


def _quality_job_green(ctx: Context, sha: str, run: dict[str, object], decide: ModuleType) -> bool:
    """Whether the gate's own decision accepts this quality-only run as a green on ``sha``."""
    path = f"repos/{ctx.repo}/actions/runs/{run['id']}/jobs?per_page=100"
    jobs = as_list(ctx.gh.json(path, jq=JOBS_JQ, ttl=TTL_SETTLED_SECONDS), f"jobs of run {run['id']}")
    job = next((item for item in jobs if item.get("name") == ctx.evidence.quality_job), None)
    observed = decide.QualityRun(
        run_id=int(str(run["id"])), run_url=str(run.get("url")), run_status=str(run.get("status")),
        job_status=None if job is None else str(job.get("status")),
        job_conclusion=None if job is None or job.get("conclusion") is None else str(job["conclusion"]),
        job_url=None if job is None else str(job.get("url")),
    )
    verdict = decide.decide(sha, (observed,), dispatched=False, baseline=frozenset())
    return bool(verdict.action is decide.Action.DONE)


def _exact(ctx: Context, chain: list[dict[str, object]], runs: dict[str, list[dict[str, object]]],
           decide: ModuleType) -> dict[str, object] | None:
    for behind, commit in enumerate(chain):
        sha = str(commit["sha"])
        title = ctx.evidence.quality_run_title.format(sha=sha)
        for run in runs.get(sha, []):
            if run.get("title") == title and run.get("conclusion") == "success" and _quality_job_green(
                    ctx, sha, run, decide):
                return _hit(commit, behind, run)
    return None


def _tip_in_flight(ctx: Context, tip: str, runs: dict[str, list[dict[str, object]]]
                   ) -> tuple[dict[str, object] | None, list[list[str]], list[list[str]], list[list[str]]]:
    """From the listing already read: the graded tip run, the runs rejected for their status as ``[url, status]``,
    and the OTHER in-flight runs with no readable clock as ``[url, problem]`` (hstack#5044) or, clocked, with no
    link as ``[stand-in, status]`` (hstack#5051).

    It grades the run whose CURRENT attempt began last among those with a readable start (a tie keeps listing order;
    hstack#5043), else the newest with none, so the row says why there is no grace. Every matching run that cannot
    earn it is named on stderr (hstack#4993) and on the row.
    """
    title = ctx.evidence.quality_run_title.format(sha=tip)
    dated: dict[str, object] | None = None
    dated_epoch = 0
    undated: dict[str, object] | None = None
    rejected: list[list[str]] = []
    unclocked: list[list[str]] = []
    unlinked: list[list[str]] = []
    for run in runs.get(tip, []):
        if run.get("title") != title or run.get("status") == "completed":
            continue
        record, problem = _in_flight_record(run)
        if problem is not None:
            _diagnose(f"{problem}; the tip run on {tip[:9]} earns no grace")
        if record is None:
            rejected.append([link_or_stand_in(run.get("url"), f"run {run.get('id')}"), repr(run.get("status"))])
            continue
        epoch = record["created_epoch"]
        if isinstance(epoch, int) and link_note(str(record["url"])):
            unlinked.append([str(record["url"]), str(record["status"])])
        if isinstance(epoch, int) and (dated is None or epoch > dated_epoch):
            dated, dated_epoch = record, epoch
        elif epoch is None:
            unclocked.append([str(record["url"]), str(problem)])
            undated = record if undated is None else undated
    graded = dated if dated is not None else undated
    return (graded, rejected, *_others(graded, unclocked, unlinked))


def _others(graded: dict[str, object] | None, unclocked: list[list[str]], unlinked: list[list[str]]
            ) -> tuple[list[list[str]], list[list[str]]]:
    """The unclocked and the unlinked runs other than the graded one, which states its own problem and link."""
    own = graded["url"] if graded is not None and graded["created_epoch"] is None else None
    return ([entry for entry in unclocked if entry[0] != own],
            [entry for entry in unlinked if graded is None or entry[0] != graded["url"]])


def _tip_red(ctx: Context, tip: str, runs: dict[str, list[dict[str, object]]]) -> list[list[str]]:
    """The tip's own runs that completed without success as ``[url, conclusion]`` (hstack#5009); read() logs them."""
    title = ctx.evidence.quality_run_title.format(sha=tip)
    return [[link_or_stand_in(run.get("url"), f"run {run.get('id')}"), str(run.get("conclusion"))]
            for run in runs.get(tip, [])
            if run.get("title") == title and run.get("status") == "completed" and run.get("conclusion") != "success"]


def _in_flight_record(run: dict[str, object]) -> tuple[dict[str, object] | None, str | None]:
    """A matching run as the cached in-flight record (``None`` unless its status is in flight), and what was wrong."""
    status = run.get("status")
    if not _is_in_flight_status(status):
        return None, f"run {run.get('id')} lists status {status!r}, not an in-flight status"
    attempt, problem = _live_attempt(run)
    epoch: int | None = None
    if problem is None:
        epoch, problem = _attempt_start(run, attempt)
    return {"status": status, "created_epoch": epoch, "created_problem": problem,
            "url": link_or_stand_in(run.get("url"), f"run {run.get('id')}"), "attempt": attempt}, problem


def _positive(raw: object) -> bool:
    """Whether a value is a positive integer (a bool is not one)."""
    return isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1


def _live_attempt(run: dict[str, object]) -> tuple[int, str | None]:
    """GitHub's ``run_attempt``, or 1 with what was wrong when it is not a positive integer (hstack#5043).

    A ``null`` (the listing's projection of a missing field) is a first attempt; any other value names no attempt.
    """
    raw = run.get("run_attempt")
    if raw is None:
        return 1, None
    if _positive(raw):
        return int(str(raw)), None
    return 1, (f"run {run.get('id')} lists run_attempt {raw!r}, not a positive integer, so when its current attempt "
               "began cannot be told")


def _is_in_flight_status(status: object) -> bool:
    """Whether a run status is one GitHub gives an in-flight run. A non-string (null, a list, an object) never is,
    and never raises: a malformed listing must not abort the shared measurement."""
    return isinstance(status, str) and status in IN_FLIGHT_STATUSES


def _diagnose(message: str) -> None:
    """One stderr line at measurement time, so an unusable run listing is seen even when the tip row reads PASS."""
    print(f"check-platform: quality reading: {message}", file=sys.stderr)


def _attempt_start(run: dict[str, object], attempt: int) -> tuple[int | None, str | None]:
    """When the run's CURRENT attempt began, or ``None`` with what was wrong (the run, the field, the value, the error).

    A first attempt began at ``created_at``; a rerun keeps that ``created_at`` and begins at ``run_started_at``, or it
    read WARN or FAIL the moment it queued (TravelVibeManager #346, hstack#5009).

    Never raises: this optional reading shares ``_measure`` with the exact-SHA green the deploy section grades, and an
    exception here would discard that green too. A ``None`` earns no grace, and the tip row prints the problem.
    """
    field = "created_at" if attempt == 1 else "run_started_at"
    value = run.get(field)
    where = f"run {run.get('id')}" if attempt == 1 else f"run {run.get('id')} (attempt {attempt})"
    if not isinstance(value, str):
        return None, f"{where} lists no {field} (got {value!r})"
    try:
        return int(parse_instant(value).timestamp()), None
    except ValueError as error:
        return None, f"{where} lists {field} {value!r}, which does not parse: {error}"


def _measure(ctx: Context) -> dict[str, object]:
    decide = _decide_module()
    chain = _first_parent_chain(ctx)
    runs = _runs_by_sha(ctx)
    decided, green = _decided(ctx, chain)
    tip_run, rejected, unclocked, unlinked = _tip_in_flight(ctx, str(chain[0]["sha"]), runs)
    return {"tip": chain[0]["sha"], "examined": len(chain), "decided": decided, "decided_green": green,
            "exact": _exact(ctx, chain, runs, decide), "tip_run": tip_run, "tip_rejected": rejected,
            "tip_unclocked": unclocked, "tip_red": _tip_red(ctx, str(chain[0]["sha"]), runs),
            "tip_unlinked": unlinked}


def _as_hit(raw: object) -> Hit | None:
    if not isinstance(raw, dict):
        return None
    stamped = raw.get("stamped_epoch")
    return Hit(sha=str(raw["sha"]), commits_behind=int(str(raw["commits_behind"])),
               committed_epoch=int(str(raw["committed_epoch"])),
               run_url=link_or_stand_in(raw.get("run_url"), f"the cached run for {str(raw['sha'])[:9]}"),
               stamped_epoch=stamped if isinstance(stamped, int) and not isinstance(stamped, bool) else None)


def _as_in_flight(raw: object, zone: ZoneInfo, tip: str) -> tuple[InFlightRun | None, tuple[tuple[str, str], ...]]:
    """The cached tip run, and the run itself as a rejected ``(url, status)`` when its status is not in flight.

    A missing key reads as no in-flight run. A cached status that is not in flight (an earlier rule cached any but
    ``completed``) never earns the grace; it is named on stderr (hstack#4993) and on the row (hstack#5044). ``tip``
    is ``""`` for a fresh measurement, which logged its run; a cache hit logs the recorded clock and link (#5168).
    """
    if raw is None:
        return None, ()
    if not isinstance(raw, dict):  # _measure writes a record or null; anything else is no reading (hstack#5047)
        _diagnose(f"the cached tip_run is {raw!r}, not a record; the cached measurement is refused")
        raise MeasureError(COMMAND, f"the cached tip_run is {raw!r}, not a record; delete the board's cache.json")
    status = raw.get("status")
    if not _is_in_flight_status(status):
        _diagnose(f"the cached tip run {raw.get('url')} lists status {status!r}, not an in-flight status; it earns "
                  "no grace")
        return None, ((link_or_stand_in(raw.get("url"), "the cached tip run"), repr(status)),)
    created, problem, attempt = raw.get("created_epoch"), raw.get("created_problem"), raw.get("attempt", 1)
    if not _positive(attempt):
        # Written by _in_flight_record as a positive integer; anything else names no attempt, so no clock is trusted.
        _diagnose(f"the cached tip run {raw.get('url')} lists attempt {attempt!r}, not a positive integer; it earns "
                  "no grace")
        created, problem, attempt = None, f"its cached attempt {attempt!r} is not a positive integer", 1
    if created is not None and not readable_epoch(created, zone):
        # The row must name the cached field, never blame GitHub's created_at (hstack#5048, hstack#5051).
        _diagnose(f"the cached tip run {raw.get('url')} lists created_epoch {created!r}; it earns no grace")
        created, problem = None, f"its cached created_epoch {created!r} is not an epoch"
    run = InFlightRun(status=str(status), created_epoch=created if readable_epoch(created, zone) else None,
                      url=link_or_stand_in(raw.get("url"), "the cached tip run"),
                      created_problem=problem if isinstance(problem, str) else None, attempt=int(str(attempt)))
    if tip and run.created_epoch is None and run.created_problem is not None and problem == raw.get("created_problem"):
        _diagnose(f"the cached tip run {run.url} on {tip[:9]} earns no grace: {run.created_problem}")
    if tip and link_note(str(raw.get("url"))):  # a recorded stand-in; link_or_stand_in names any other non-link
        _diagnose(f"the cached tip run {run.url} on {tip[:9]} is {run.status}, named without a link")
    return run, ()


def read(ctx: Context) -> Reading:
    """The measurement, cached for the run and for five minutes."""
    raw, hit = ctx.gh.recall(CACHE_KEY, TTL_LIVE_SECONDS, lambda: _measure(ctx))
    if not isinstance(raw, dict) or not isinstance(raw.get("tip"), str):
        raise MeasureError(COMMAND, "the cached answer is not a measurement")
    tip, tip_red = str(raw["tip"]), cached_pairs(raw, COMMAND, "tip_red")
    tip_run, legacy = _as_in_flight(raw.get("tip_run"), ZoneInfo(ctx.board.timezone), tip if hit else "")
    unlinked = cached_pairs(raw, COMMAND, "tip_unlinked")
    rejected, unclocked = cached_pairs(raw, COMMAND, "tip_rejected"), cached_pairs(raw, COMMAND, "tip_unclocked")
    # Every run the reading names is logged on every reading, a cache hit included (hstack#5058, round 2 of #5163).
    for pairs, words in ((tip_red, "completed {}, so no tip run earns the grace"), (unlinked, "is {}, named without a "
                         "link"), (rejected, "lists status {}, not an in-flight status"), (unclocked, "earns no grace: {}")):
        for url, why in pairs:
            _diagnose(f"the tip run {url} on {tip[:9]} " + words.format(why))
    return Reading(tip=tip, examined=int(str(raw.get("examined", 0))), decided=_as_hit(raw.get("decided")),
                   decided_green=bool(raw.get("decided_green")), exact=_as_hit(raw.get("exact")),
                   tip_run=tip_run, tip_rejected=rejected + legacy, tip_unclocked=unclocked, tip_red=tip_red,
                   tip_unlinked=unlinked)
