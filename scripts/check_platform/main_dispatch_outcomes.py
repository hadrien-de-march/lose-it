"""Row ``main_deploy_candidate_dispatches``: producer dispatches not ending in success in 24 h, split by ref.

Programme qtp-reference-2026-12, row a35, ported from the reference's ``main_dispatch_outcomes`` (the reference wins;
its ref classes became a knob). WHY (its retro finding of 2026-11-22): one count of failed ``workflow_dispatch`` runs
of the deploy-candidate producer mixes causes. On the deploy branch a failure is a re-dispatch into a red already
known there; on a refresher's exact-SHA tags it is a first detection of a new red, by design. The row grades the
TOTAL against ``merge_flow.dispatch_target_per_day`` (default 3) and the split, by ``merge_flow.dispatch_classes``
(the deploy branch always first, everything else "other refs"), says which half to work on. A retro metric, not a
merge or deploy gate: over target is a WARN.

A run of named test files (``deploy_candidate_files``) is left out of the grade and counted beside it: it is never
deploy evidence, and a test that shows a defect before its repair is red there by design. On 27 December 2026 such
runs were 466 of 475 dispatches a day, and 3 red whole suites of 6 on main could not be seen in the row.

Reads: the REST listing of the producer's dispatches created in the last 24 h (cached :data:`TTL_LIVE_SECONDS`), one
call per :data:`PAGE` runs. A listing past :data:`MAX_PAGES` pages, or one whose pages do not add up to GitHub's count,
is refused (UNKNOWN), never split partially. NA only where nothing asks for a producer (:func:`no_producer`): the
rendered name is then hstack's default, and GitHub answers 404 for a workflow the repository never had.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from check_platform import merge_flow_config
from check_platform.context import TTL_LIVE_SECONDS, Context
from check_platform.rows import MeasureError, Row, Status

ROW: Final = "main_deploy_candidate_dispatches"
SECTION: Final = "merge_flow"
WINDOW: Final = timedelta(hours=24)
PAGE: Final = 100
#: GitHub lists at most 1,000 results of a filtered run listing.
MAX_PAGES: Final = 10
RUNS_JQ: Final = "{total: .total_count, runs: [.workflow_runs[]|{id,display_title,head_branch,status,conclusion}]}"
#: How a run of named test files says so in its name: ``deploy_evidence_walk.TARGETED_RUN_MARK`` and what it ran. It is
#: written out, because the board also runs in a repository that has no ``deploy_evidence_walk.py``.
NAMED_FILES_MARK: Final = " — shards of named files"
OTHER: Final = "other refs"
CONFIG_NAME: Final = ".hstack.yaml"
WORKFLOWS: Final = ".github/workflows"


def target(workflow: str, per_day: int) -> str:
    return (f"at most {per_day} {workflow} dispatches a day not ending in success, all refs, runs of named test "
            "files left out (merge_flow.dispatch_target_per_day)")


def ref_class(branch: str, classes: tuple[tuple[str, str], ...]) -> str:
    """The label of the first class whose ref equals ``branch``, or prefixes it when it ends in ``-`` or ``/``."""
    for label, ref in classes:
        if branch == ref or (ref.endswith(("-", "/")) and branch.startswith(ref)):
            return label
    return OTHER


def _page(ctx: Context, path: str) -> tuple[list[dict[str, object]], int]:
    """One page of the listing and GitHub's count of the whole of it."""
    payload = ctx.gh.json(path, jq=RUNS_JQ, ttl=TTL_LIVE_SECONDS)
    runs = payload.get("runs") if isinstance(payload, dict) else None
    total = payload.get("total") if isinstance(payload, dict) else None
    if not isinstance(runs, list) or not isinstance(total, int) or isinstance(total, bool):
        raise MeasureError(f"gh api {path}", f"no `runs` list / `total` count in {payload!r:.200}")
    return [run for run in runs if isinstance(run, dict)], total


def _runs(ctx: Context, workflow: str) -> list[dict[str, object]]:
    """Every dispatch of the window. The window is closed at the board's instant: a dispatch made between two page
    reads would otherwise raise GitHub's count and shift one run onto the next page."""
    since, until = (at.strftime("%Y-%m-%dT%H:%M:%SZ").replace(":", "%3A") for at in (ctx.now - WINDOW, ctx.now))
    seen: dict[object, dict[str, object]] = {}
    for page in range(1, MAX_PAGES + 1):
        path = (f"repos/{ctx.repo}/actions/workflows/{workflow}/runs?event=workflow_dispatch"
                f"&created={since}..{until}&per_page={PAGE}&page={page}")
        runs, total = _page(ctx, path)
        seen.update((run.get("id"), run) for run in runs)
        if len(seen) >= total:
            return list(seen.values())
        if len(runs) < PAGE:
            break
    raise MeasureError(f"gh api {path}", f"{total} dispatches in 24 h but {page} page(s) hold {len(seen)}: "
                       "the split would be partial")


def no_producer(ctx: Context) -> bool:
    """Whether nothing in this repository asks for a producer: no shard lane to prove, no such workflow file, and no
    ``deploy_evidence.producer_workflow`` of its own. A producer that is declared, or that a lane needs, and that
    GitHub does not have stays UNKNOWN: that is a defect, not a repository without one."""
    if ctx.evidence.shard_lanes or (ctx.repo_root / WORKFLOWS / ctx.evidence.producer_workflow).is_file():
        return False
    return not merge_flow_config.declares_producer(ctx.repo_root / CONFIG_NAME)


def _named_files(done: list[dict[str, object]]) -> tuple[list[dict[str, object]], str]:
    """The runs of ``done`` that ran shards, and what the row says about those of named test files."""
    shards = [run for run in done if NAMED_FILES_MARK not in str(run.get("display_title"))]
    named = [run for run in done if NAMED_FILES_MARK in str(run.get("display_title"))]
    red = sum(run.get("conclusion") != "success" for run in named)
    return shards, f"; left out: {len(named)} run(s) of named test files, {red} not green" if named else ""


def build(ctx: Context, per_day: int, extra: tuple[tuple[str, str], ...]) -> Row:
    workflow, branch = ctx.evidence.producer_workflow, ctx.evidence.branch
    if no_producer(ctx):
        return Row(ROW, SECTION, Status.NA, f"no shard lane and no producer workflow here ({workflow} is only the "
                   "default of deploy_evidence.producer_workflow)", "no target: nothing is dispatched")
    classes = ((branch, branch), *extra)
    runs, left_out = _named_files([run for run in _runs(ctx, workflow) if run.get("status") == "completed"])
    counts = {label: [0, 0] for label in (*(label for label, _ref in classes), OTHER)}
    for run in runs:
        tally = counts[ref_class(str(run.get("head_branch", "")), classes)]
        tally[0] += 1
        tally[1] += run.get("conclusion") != "success"
    failed = sum(not_ok for _total, not_ok in counts.values())
    split = "; ".join(f"{label} {not_ok} of {total}" for label, (total, not_ok) in counts.items())
    value = (f"{failed} of {len(runs)} completed dispatches in the 24 h to {ctx.when(ctx.now)} did not end in "
             f"success (not-success of total: {split}){left_out}")
    evidence = (f"gh run list --workflow {workflow} --event workflow_dispatch",)
    if failed <= per_day:
        return Row(ROW, SECTION, Status.PASS, value, target(workflow, per_day), evidence)
    return Row(ROW, SECTION, Status.WARN, value, target(workflow, per_day), evidence,
               f"a `{branch}` failure re-ran a shard already red there: fix that red before dispatching again; a "
               "failure on a refresher's tag is a NEW red: fix the test or the merge its verdict line names")
