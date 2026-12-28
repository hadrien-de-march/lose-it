"""Section ``main``: is the branch deploys ship from green?

Two targets, the pytest proof rule of the fleet's reference consumer, the
canonical default since 2026-11-14 (OPERATOR RULING 2026-11-12, a weekly run and an
8-day proof, and 2026-11-13, a proof is valid until it expires; ``hstack.pytest_proof_window``):

* the branch TIP carries a green exact-SHA quality run (the reading the
  ``deploy`` section shares, ``check_platform.quality``). The full verification
  is not read here: a weekly cadence leaves it days behind the tip by design
  (before 2026-11-14 this row wanted the newest ``main-ci/full`` ON the tip,
  which a weekly cadence leaves WARN six days a week);
* every pytest shard has a green run inside the proof window. With a freshness
  watchdog (``check_platform.freshness_workflow``) that is the watchdog's OWN
  printed verdict (``… state=GREEN|RED|UNVERIFIED``) read from its newest
  run that reached one (``success`` or ``failure``; a cancelled or skipped run
  printed nothing and its job log is a 404), never re-derived. Without one it is the newest decided
  ``check_platform.branch_verdict_context`` status (the full verification),
  green and stamped inside ``proof_ttl_hours``, found by the proof-window walk
  (``check_platform.proof_walk``): UNKNOWN when its commit ceiling stopped it.

``main_pytest_proof_window`` was ``main_pytest_72h_proof`` until the window
became a knob with a 192 h default.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta

from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list, guarded, parse_instant
from check_platform.proof_walk import read_walk, undecided
from check_platform.quality import COMMAND as QUALITY_COMMAND
from check_platform.quality import Reading
from check_platform.quality import read as read_quality
from check_platform.rows import MeasureError, Row, Status
from check_platform.run_links import link_note, link_or_stand_in, links
from check_platform.watchdog_runs import completed_runs, runs_path

SECTION = "main"
PLACE = 10
TIP_ROW = "main_quality_on_tip"
PROOF_ROW = "main_pytest_proof_window"
CADENCE_ROW = "main_watchdog_cadence"
ISSUE_ROW = "main_verdict_issue"
RUNS_JQ = "[.workflow_runs[]|{id,run_attempt,status,conclusion,created_at,html_url}]"
#: The proof row's projection: it also orders by when each run's current attempt began (hstack#5064). The cadence
#: row keeps ``RUNS_JQ``, so a listing cached under it, by that row or by an earlier release, still answers it (#5163),
#: and so does the proof row offline for a first attempt (hstack#5168).
ATTEMPT_RUNS_JQ = "[.workflow_runs[]|{id,run_attempt,status,conclusion,created_at,run_started_at,html_url}]"
#: What the proof row adds when it graded, offline, a listing cached under ``RUNS_JQ`` (hstack#5168).
LEGACY_LISTING_NOTE = "; read offline from a watchdog run listing cached under the older projection"
JOBS_JQ = "[.jobs[]|{id,name,conclusion}]"
ISSUES_JQ = "[.[]|select(.pull_request==null)|{number,title,updated_at,html_url}]"
VERDICT_NEEDLE = "state="
VERDICT_LINE = re.compile(r"pytest-freshness\S*:.*?\bstate=(?P<state>[A-Za-z]+)\b[\s(—-]*(?P<reason>.*?)\)?\s*$")
GREEN = "green"
REASON_CHARS = 260
#: The watchdog's own exits: ``success`` (no alert) or ``failure`` (an alert, or it could not decide). Any other
#: conclusion (``cancelled``, ``skipped``, ``timed_out``…) means its runner never let it print a verdict.
VERDICT_CONCLUSIONS = frozenset({"success", "failure"})
#: How long the tip's own in-flight quality run may take before ``main_quality_on_tip`` stops reading NA and warns.
#: The canonical quality-only run budgets 15 min for its job; the other 5 min are for queueing.
TIP_QUALITY_GRACE_MINUTES = 20
#: The value of the cadence row when ``check_platform.freshness_workflow`` is ``null`` (hstack#3338).
NO_WATCHDOG = ("no freshness watchdog declared (`check_platform.freshness_workflow: null`), so there is no "
               "watchdog cadence to grade")


def target_tip(ctx: Context) -> str:
    return f"the {ctx.evidence.branch} tip carries a green exact-SHA `{ctx.evidence.quality_job}` run"


def target_proof(ctx: Context) -> str:
    if ctx.board.freshness_workflow is None:
        return (f"every pytest shard green inside the {ctx.evidence.proof_ttl_hours} h proof window: the newest "
                f"decided `{ctx.board.branch_verdict_context}` status is green and stamped inside it")
    return "the freshness watchdog's newest verdict is GREEN: a green full pytest run inside its proof window"


def target_cadence(ctx: Context) -> str:
    return f"the freshness watchdog completed a run within {ctx.board.freshness_max_age_hours} h"


def target_issue(ctx: Context) -> str:
    return f"no open `{ctx.board.freshness_issue_label}` issue"


def _full_run_command(ctx: Context, sha: str) -> str:
    evidence = ctx.evidence
    pinned = f" -f {evidence.quality_sha_input}={sha}" if evidence.quality_sha_input else ""
    return f"`gh workflow run {evidence.quality_workflow} --ref {evidence.branch}{pinned}`"


def _newest_green(reading: Reading) -> str:
    exact = reading.exact
    if exact is None:
        return f"no green exact-SHA quality run on the {reading.examined - 1} commit(s) before it"
    return f"the newest green is on {exact.sha[:9]}, {exact.commits_behind} commit(s) behind{link_note(exact.run_url)}"


def _late(reading: Reading) -> Status:
    """Outside the grace the row grades as with no run in flight: FAIL with no green anywhere, else WARN."""
    return Status.FAIL if reading.exact is None else Status.WARN


def _in_flight_row(ctx: Context, reading: Reading, target: str, ensure: str) -> Row:
    """The tip has no green yet but its OWN run has not completed: NA inside the grace, WARN or FAIL past it."""
    run = reading.tip_run
    if run is None:
        raise ValueError(f"tip {reading.tip[:9]}: _in_flight_row called without an in-flight run")
    tip, newest = reading.tip[:9], _newest_green(reading)
    note, rejected = _rejected_note(reading)  # named on both late returns too (hstack#5043)
    # A run GitHub listed with no link is said in the value, never linked as text (hstack#5044, hstack#5047).
    unlinked, evidence = link_note(run.url), links(run.url, *rejected)
    if run.created_epoch is None:
        problem = run.created_problem or "GitHub listed no readable created_at for it"
        value = (f"tip {tip}: its own exact-SHA quality run is {run.status}, but {problem}, so it earns no grace; "
                 f"{newest}{unlinked}{note}")
        return Row(TIP_ROW, SECTION, _late(reading), value, target, evidence, ensure)
    created = datetime.fromtimestamp(run.created_epoch, UTC)
    # A rerun's clock starts at its own attempt, never at the first attempt's creation (hstack#5009).
    began = "created" if run.attempt == 1 else f"attempt {run.attempt} started"
    # Graded to the second, so a run 20 min 1 s old is past a 20 min grace (a floored minute would grant 21).
    seconds = max(0.0, (ctx.now - created).total_seconds())
    if seconds <= TIP_QUALITY_GRACE_MINUTES * 60:
        value = (f"tip {tip}: its own exact-SHA quality run is {run.status}, {began} {ctx.when(created)} "
                 f"({int(seconds // 60)} min ago, inside the {TIP_QUALITY_GRACE_MINUTES} min grace); {newest}"
                 f"{unlinked}{note}")  # the sibling runs are named, not linked (hstack#5048)
        return Row(TIP_ROW, SECTION, Status.NA, value, target, links(run.url))
    value = (f"tip {tip}: its own exact-SHA quality run has been {run.status} for {math.ceil(seconds / 60)} min, "
             f"past the {TIP_QUALITY_GRACE_MINUTES} min grace ({began} {ctx.when(created)}); {newest}{unlinked}{note}")
    return Row(TIP_ROW, SECTION, _late(reading), value, target, evidence, ensure)


def _rejected_note(reading: Reading) -> tuple[str, tuple[str, ...]]:
    """The row's words and links for the tip's own runs that completed red or list a status that is not in flight.

    Such a run earns no grace, and naming it only on stderr left the board unable to say why the run it lists
    did not count (hstack#5009). Every WARN or FAIL tip row carries it; an NA row grades a run that earns the
    grace, so a rejected run changes nothing there, and a completed red never reaches one.
    """
    note, urls = "", [url for url, _why in (*reading.tip_red, *reading.tip_rejected, *reading.tip_unclocked)]
    if reading.tip_red:  # it voids every grace, a retry in flight included (DatasightCatalog #376, hstack#5009)
        named = ", ".join(f"{url} ({conclusion})" for url, conclusion in reading.tip_red)
        run = reading.tip_run
        urls += [] if run is None else [run.url]
        held = "" if run is None else f", not even its {run.status} run {run.url}"
        if run is not None and run.created_problem is not None:  # its clock problem is still said (hstack#5051)
            held += f" ({run.created_problem})"
        note += f"; the tip's own run(s) {named} completed without success, so no tip run earns the grace{held}"
    return note + _sibling_note(reading), tuple(urls)


def _sibling_note(reading: Reading) -> str:
    """The row's words for the tip's other runs: a status not in flight, no readable clock, or no link (#5051)."""
    note = ""
    if reading.tip_rejected:
        named = ", ".join(f"{url} (status {status})" for url, status in reading.tip_rejected)
        note += f"; the tip's own run(s) {named} list a status that is not in flight, so none earned the grace"
    if reading.tip_unclocked:  # the graded run states its own problem; these are the others (hstack#5044)
        named = "; ".join(f"{url}: {problem}" for url, problem in reading.tip_unclocked)
        note += f"; other tip run(s) earn no grace either: {named}"
    if reading.tip_unlinked:  # clocked runs the graded one outran: their stand-in is named, never dropped (#5051)
        named = ", ".join(f"{url} ({status})" for url, status in reading.tip_unlinked)
        note += f"; other in-flight tip run(s) {named}"
    return note


def _pass_row(reading: Reading, green_url: str, target: str) -> Row:
    """A green exact-SHA run on the tip: PASS, linking that run only, while the value names every other tip run the
    reading flagged: a red one with its conclusion (hstack#5058), an ignored run's clock problem and the siblings'
    problems (hstack#5051), and each run GitHub gave no link (hstack#5048). None of them downgrades the green."""
    run = reading.tip_run
    ignored = "" if run is None else link_note(run.url)
    if run is not None and run.created_problem is not None:
        ignored = f"; ignored tip run {run.url}: {run.created_problem}"
    red = "".join(f"; tip run {url} completed without success ({conclusion})" for url, conclusion in reading.tip_red)
    value = (f"tip {reading.tip[:9]} carries a green exact-SHA quality run{link_note(green_url)}{ignored}{red}"
             f"{_sibling_note(reading)}")
    return Row(TIP_ROW, SECTION, Status.PASS, value, target, links(green_url))


def _tip_row(ctx: Context) -> Row:
    reading = read_quality(ctx)
    exact, target = reading.exact, target_tip(ctx)
    ensure = f"`{QUALITY_COMMAND} --sha {reading.tip}` (waits for, reruns or dispatches quality on the tip)"
    if exact is not None and exact.commits_behind == 0:
        return _pass_row(reading, exact.run_url, target)
    # A completed red on the tip grades at once, a retry in flight or not, as documented (DatasightCatalog #376).
    if reading.tip_run is not None and not reading.tip_red:
        return _in_flight_row(ctx, reading, target, ensure)
    if reading.unstarted_since is not None:  # its run is started after the push, so a new tip has none yet
        minutes = (ctx.now.timestamp() - reading.unstarted_since) / 60
        if abs(minutes) <= TIP_QUALITY_GRACE_MINUTES:
            return Row(TIP_ROW, SECTION, Status.NA, f"tip {reading.tip[:9]}: no quality run is listed for it yet; "
                       f"committed {max(0, int(minutes))} min ago, inside the {TIP_QUALITY_GRACE_MINUTES} min grace; "
                       f"{_newest_green(reading)}", target)
    note, rejected = _rejected_note(reading)
    if exact is None:
        return Row(TIP_ROW, SECTION, Status.FAIL, f"tip {reading.tip[:9]}: no green exact-SHA quality run on it or "
                   f"on the {reading.examined - 1} commit(s) before it{note}", target, links(*rejected), ensure)
    value = (f"tip {reading.tip[:9]} has no green exact-SHA quality run yet; the newest is on {exact.sha[:9]}, "
             f"{exact.commits_behind} commit(s) behind{link_note(exact.run_url)}{note}")
    return Row(TIP_ROW, SECTION, Status.WARN, value, target, links(exact.run_url, *rejected), ensure)


def _attempt_start(run: dict[str, object]) -> datetime:
    """When the run's CURRENT attempt began: ``created_at`` for a first attempt, ``run_started_at`` for a rerun."""
    field = "created_at" if run.get("run_attempt") == 1 else "run_started_at"
    try:
        return parse_instant(str(run.get(field)))
    except ValueError as exc:
        raise MeasureError(f"gh run view {run['id']}", f"watchdog run {run['id']} (run_attempt "
                           f"{run.get('run_attempt')!r}) lists {field} {run.get(field)!r}: {exc}") from exc


def _watchdog_runs(ctx: Context, workflow: str, *, by_attempt: bool = False
                   ) -> tuple[dict[str, object], list[dict[str, object]]]:
    """The newest completed run that reached a verdict, and the newer completed runs that did not, newest first.

    ``by_attempt`` (the proof row) orders by when each run's current attempt began, so an old run rerun an hour ago
    outranks a run first created after it (hstack#5064); the cadence row keeps the creation order. Offline, the proof
    row reads a listing cached under the older projection (``RUNS_JQ``): a first attempt is ordered by its
    ``created_at``, while a rerun, listed there with no ``run_started_at``, stays a named failure (hstack#5168).
    """
    # Read down to the proof window, so a fresh rerun of an older run is listed (``watchdog_runs``, hstack#5287).
    listed = completed_runs(ctx, workflow, ATTEMPT_RUNS_JQ if by_attempt else RUNS_JQ, RUNS_JQ if by_attempt else None)
    runs = (sorted(listed, key=_attempt_start, reverse=True) if by_attempt
            else sorted(listed, key=lambda run: str(run["created_at"]), reverse=True))
    if not runs:
        raise MeasureError(f"gh run list --workflow {workflow}", "no completed run listed")
    for index, run in enumerate(runs):
        if run["conclusion"] in VERDICT_CONCLUSIONS:
            return run, runs[:index]
    raise MeasureError(f"gh run view {runs[0]['id']}",
                       f"{ctx.repo} {workflow}: none of the newest {len(runs)} completed run(s) reached a verdict "
                       f"({_listed(runs)}); inspect the newest run")


def _listed(runs: list[dict[str, object]]) -> str:
    return ", ".join(f"{run['id']} ({run['conclusion']})" for run in runs)


def _verdictless_note(verdictless: list[dict[str, object]]) -> str:
    """What a row appends when newer runs ended without a verdict; empty when there are none."""
    return f"; newer run(s) {_listed(verdictless)} reached no verdict" if verdictless else ""


def _cadence_row(ctx: Context) -> Row:
    workflow = ctx.board.freshness_workflow
    if workflow is None:
        return Row(CADENCE_ROW, SECTION, Status.NA, NO_WATCHDOG, target_cadence(ctx))
    run, verdictless = _watchdog_runs(ctx, workflow)
    created = parse_instant(str(run["created_at"]))
    hours = (ctx.now - created).total_seconds() / 3600
    value = (f"run {run['id']} ({run['conclusion']}) {ctx.when(created)}, {hours:.1f} h ago; `failure` means it "
             f"reported an alert or could not decide (see {PROOF_ROW}){_verdictless_note(verdictless)}")
    link = link_or_stand_in(run.get("html_url"), f"watchdog run {run['id']}")  # hstack#5048
    value, evidence = value + link_note(link), links(link)
    if ctx.now - created <= timedelta(hours=ctx.board.freshness_max_age_hours):
        return Row(CADENCE_ROW, SECTION, Status.PASS, value, target_cadence(ctx), evidence)
    return Row(CADENCE_ROW, SECTION, Status.WARN, value, target_cadence(ctx), evidence,
               _refresh_action(ctx, workflow, verdictless))


def _refresh_action(ctx: Context, workflow: str, verdictless: list[dict[str, object]]) -> str:
    """Refresh the watchdog's verdict, after inspecting the newest run that reached none, if any."""
    first = (f"inspect the newest run with `gh run view {verdictless[0]['id']}`, then "
             if verdictless else "its schedule is late: ")
    return f"{first}refresh {PROOF_ROW} with `gh workflow run {workflow} --ref {ctx.evidence.branch}`"


def _printed_verdict(ctx: Context, run: dict[str, object]) -> re.Match[str]:
    """The LAST verdict line any job of the run printed; none is a named failure."""
    attempt = run.get("run_attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise MeasureError(f"gh run view {run['id']} --json attempt",
                           f"completed watchdog run has invalid run_attempt {attempt!r}")
    path = f"repos/{ctx.repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs"
    jobs = as_list(ctx.gh.json(path, jq=JOBS_JQ, ttl=TTL_SETTLED_SECONDS), f"jobs of run {run['id']}")
    for job in jobs:
        lines = ctx.gh.lines(f"repos/{ctx.repo}/actions/jobs/{job['id']}/logs", VERDICT_NEEDLE)
        hits = [hit for hit in map(VERDICT_LINE.search, lines) if hit]
        if hits:
            return hits[-1]
    raise MeasureError(f"gh run view {run['id']} --log", f"no job of the run printed a `{VERDICT_NEEDLE}` verdict")


def _green_printed_at(run: dict[str, object], verdict: re.Match[str]) -> datetime:
    """When the graded attempt printed its GREEN: the timestamp GitHub puts at the head of every job-log line.

    A rerun of an old run keeps the run's ``created_at``, so that instant would age a fresh GREEN (hstack#5064). A
    line with no readable timestamp is a named failure, never the creation time in its place.
    """
    stamp = verdict.string.split(maxsplit=1)[0].lstrip("﻿")
    try:
        return parse_instant(stamp)
    except ValueError as exc:
        raise MeasureError(f"gh run view {run['id']} --log", f"attempt {run.get('run_attempt')} printed its GREEN "
                           f"verdict on a line with no readable log timestamp ({stamp!r}): {exc}") from exc


def _graded_run(ctx: Context, workflow: str, *, legacy: bool
                ) -> tuple[dict[str, object], list[dict[str, object]], re.Match[str], datetime]:
    """The proof row's graded run, the newer runs that reached no verdict, the verdict it printed, and its instant.

    When the listing is the one cached under the older projection, a failure to grade it says so in its detail,
    its command and its UNKNOWN grade kept: a rerun listed there has no ``run_started_at`` (hstack#5168), and a
    GREEN line with no readable timestamp is a failure to grade it too (hstack#5273).
    """
    try:
        run, verdictless = _watchdog_runs(ctx, workflow, by_attempt=True)
        verdict = _printed_verdict(ctx, run)
        # A GREEN ages from when it was printed; any other verdict is dated by its run, as before (hstack#5064).
        green = verdict["state"].lower() == GREEN
        stamped = _green_printed_at(run, verdict) if green else parse_instant(str(run["created_at"]))
        return run, verdictless, verdict, stamped
    except MeasureError as exc:
        if not legacy:
            raise
        raise MeasureError(exc.command, f"{LEGACY_LISTING_NOTE.removeprefix('; ')}: {exc.detail}") from exc


def _proof_row(ctx: Context) -> Row:
    workflow = ctx.board.freshness_workflow
    if workflow is None:
        return _stamped_proof_row(ctx)
    legacy = ctx.gh.serves_legacy(runs_path(ctx.repo, workflow, 1), ATTEMPT_RUNS_JQ, RUNS_JQ)  # on the row (#5168)
    run, verdictless, verdict, stamped = _graded_run(ctx, workflow, legacy=legacy)
    state, reason = verdict["state"].lower(), verdict["reason"].strip()
    value = (f"{state.upper()} at {ctx.when(stamped)}: {reason[:REASON_CHARS]}{_verdictless_note(verdictless)}"
             f"{LEGACY_LISTING_NOTE if legacy else ''}")
    link = link_or_stand_in(run.get("html_url"), f"watchdog run {run['id']}")  # hstack#5048
    value, evidence = value + link_note(link), links(link)
    hours, age = ctx.evidence.proof_ttl_hours, (ctx.now - stamped).total_seconds() / 3600
    if state == GREEN and age <= hours:
        return Row(PROOF_ROW, SECTION, Status.PASS, value, target_proof(ctx), evidence)
    if state == GREEN:
        # Newer runs that reach no verdict leave an old GREEN standing; past the proof window it vouches for a
        # run that has itself expired (TravelVibeManager #345, FriendsVibeManager #112, hstack#4974).
        return Row(PROOF_ROW, SECTION, Status.FAIL, f"{value}; that GREEN is {age:.1f} h old, past the {hours} h "
                   "proof window", target_proof(ctx), evidence, _refresh_action(ctx, workflow, verdictless))
    label = ctx.board.freshness_issue_label
    return Row(PROOF_ROW, SECTION, Status.FAIL, value, target_proof(ctx), evidence,
               f"read the open `{label}` issue: it names the red run or the missing proof and the exact dispatch "
               "that refills the window; fix the red first")


def _stamped_proof_row(ctx: Context) -> Row:
    """No watchdog: the newest decided full verdict, green and stamped inside ``proof_ttl_hours``."""
    reading, target = read_walk(ctx), target_proof(ctx)
    decided, context, hours = reading.decided, ctx.board.branch_verdict_context, ctx.evidence.proof_ttl_hours
    refill = f"refill the window: {_full_run_command(ctx, reading.tip)}"
    if decided is None:
        status, value = undecided(reading.walked, reading.walk_stop, context, hours)
        return Row(PROOF_ROW, SECTION, status, value, target, (), refill)
    if not reading.decided_green:
        return Row(PROOF_ROW, SECTION, Status.FAIL, f"RED on {decided.sha[:9]}: the newest decided `{context}` "
                   f"status is a failure{link_note(decided.run_url)}", target, links(decided.run_url),
                   f"read that run's failed job and fix its cause on the branch, then {refill}")
    if decided.stamped_epoch is None:
        raise MeasureError(QUALITY_COMMAND, f"the `{context}` status on {decided.sha[:9]} carries no created_at")
    stamped = datetime.fromtimestamp(decided.stamped_epoch, UTC)
    age = (ctx.now - stamped).total_seconds() / 3600
    value = (f"green on {decided.sha[:9]}, stamped {ctx.when(stamped)}, {age:.1f} h ago (window {hours} h)"
             f"{link_note(decided.run_url)}")
    if age <= hours:
        return Row(PROOF_ROW, SECTION, Status.PASS, value, target, links(decided.run_url))
    return Row(PROOF_ROW, SECTION, Status.FAIL, f"{value}: the window has lapsed", target, links(decided.run_url),
               refill)


def _issue_row(ctx: Context) -> Row:
    label, target = ctx.board.freshness_issue_label, target_issue(ctx)
    listing = ctx.gh.json(f"repos/{ctx.repo}/issues?labels={label}&state=open&per_page=5", jq=ISSUES_JQ,
                          ttl=TTL_LIVE_SECONDS)
    issues = as_list(listing, f"open {label} issues")
    if not issues:
        return Row(ISSUE_ROW, SECTION, Status.PASS, f"no open {label} issue", target, (f"label {label}",))
    issue = issues[0]
    value = f"#{issue['number']} open: {issue['title']} (updated {ctx.when(parse_instant(str(issue['updated_at'])))})"
    return Row(ISSUE_ROW, SECTION, Status.FAIL, value, target, (str(issue["html_url"]),),
               f"read #{issue['number']}: it names the red run or the missing proof and the exact dispatch; the "
               "watchdog closes it at its next GREEN verdict")


def collect(ctx: Context) -> list[Row]:
    return [
        *guarded(TIP_ROW, SECTION, target_tip(ctx), lambda: _tip_row(ctx)),
        *guarded(PROOF_ROW, SECTION, target_proof(ctx), lambda: _proof_row(ctx)),
        *guarded(CADENCE_ROW, SECTION, target_cadence(ctx), lambda: _cadence_row(ctx)),
        *guarded(ISSUE_ROW, SECTION, target_issue(ctx), lambda: _issue_row(ctx)),
    ]
