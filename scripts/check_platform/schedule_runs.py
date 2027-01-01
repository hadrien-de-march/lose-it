"""The run listings that the scheduled-workflow rows read (``schedule_cadence``, ``schedule_results``).

One shared fetch for any number of workflows (:func:`read_listing`), and the own runs of one workflow that looks late
or failed (:func:`with_own_runs`, :func:`with_own_scheduled`). GitHub can answer each from the past, so no row blames a
workflow on the shared listing alone, and an own listing that lacks a run already known is refused by name.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final

from check_platform.context import Context, parse_instant
from check_platform.rows import MeasureError

RUN_PAGE: Final = 100
RUN_PAGES: Final = 3
#: One page of a workflow's own runs, every branch's included.
OWN_RUNS: Final = 100
#: The name of that page beside the events of the shared listings (:meth:`Listing.cuts`).
OWN: Final = "own"
WORKFLOW_PAGE: Final = 100
WORKFLOWS_JQ = "{total_count, workflows: [.workflows[] | {path, state, created_at}]}"
RUNS_JQ = ("{workflow_runs: [.workflow_runs[] | {id, path, event, status, conclusion, created_at, "
           "updated_at, actor: {login: .actor.login}}]}")
OWN_JQ = RUNS_JQ.replace("{id, ", "{id, head_branch, ")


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
                        str(actor.get("login") or ""),
                        parse_instant(str(item.get("updated_at") or item["created_at"]))))
    return runs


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
        """The creation times each cut listing holds, among those that can serve the workflow. Dispatches serve only a
        ``target``, and so do the runs of its other triggers, which no listing but its own holds (:data:`OWN`). Kept
        apart: an old dispatch says nothing about how far the schedule runs reach."""
        streams = {"schedule": self.complete, **({"workflow_dispatch": self.dispatch_complete} if target else {})}
        cut = {event: [run.created_at for run in self.runs if run.event == event]
               for event, complete in streams.items() if not complete}
        if target and len(self.own) >= OWN_RUNS:
            cut[OWN] = [run.created_at for run in self.own]
        return cut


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


def _old_answer(own: Sequence[Run], file: str, listing: Listing) -> str:
    """Why ``own``, the newest runs of ``file``, is an answer from the past, in words; else ``""``: it lacks a run that
    was listed before it was asked for. The run itself is looked for, since a newer one, of another branch for example,
    does not show that the list has no gap. A full page owes no run older than its oldest one."""
    reach = min(run.created_at for run in own) if len(own) >= OWN_RUNS else None
    held = {run.id for run in own}
    lacked = [run for run in listing.runs if run.path.rsplit("/", 1)[-1] == file and run.id not in held
              and (reach is None or run.created_at > reach)]
    if not lacked:
        return ""
    known = max(lacked, key=lambda run: run.created_at)
    newest = max((run.created_at for run in own), default=None)
    seen = f"ends at {newest:%Y-%m-%d %H:%M} UTC" if newest else "is empty"
    return (f"GitHub answered from an old state: the list {seen} and lacks run {known.id} of "
            f"{known.created_at:%Y-%m-%d %H:%M} UTC, which was already known")


def with_own_runs(ctx: Context, file: str, listing: Listing) -> Listing:
    """``listing`` and the newest runs of ``file`` on the branch, whatever their event, from its own listing.

    That one is asked for without any filter, its branch included. GitHub answers a filtered run listing from its
    search index, and its answer can be days old (hstack 2026-12-29: both filtered listings of three workflows ended
    three to seven days ago while each had run within the hour, three false rows). The runs of other branches come
    along: they serve nothing and only show how far back the answer reaches. An answer that is old all the same proves
    nothing, so it is a named failure and never a late workflow.
    """
    path = f"repos/{ctx.repo}/actions/workflows/{file}/runs?per_page={OWN_RUNS}"
    raw = ctx.gh.json(path, jq=OWN_JQ)
    own = parse_runs(raw, f"gh api {path}")
    if old := _old_answer(own, file, listing):
        raise MeasureError(f"gh api {path}", old)
    items = raw["workflow_runs"] if isinstance(raw, dict) else []
    here = [run for run, item in zip(own, items, strict=True) if item.get("head_branch") == ctx.evidence.branch]
    return replace(listing, runs=tuple(dict.fromkeys((*listing.runs, *here))), own=tuple(own))


def own_fall_short(listing: Listing, since: datetime) -> bool:
    """Whether the own runs are a full page that ends after ``since``: they cannot show a run of before their end."""
    return len(listing.own) >= OWN_RUNS and min(run.created_at for run in listing.own) > since


def with_own_scheduled(ctx: Context, file: str, listing: Listing) -> Listing:
    """``listing`` and the newest ``schedule`` runs of ``file`` on the branch.

    For a workflow whose newest runs of every event end before its bound: a weekly one that is dispatched 40 times a
    day. The filter makes GitHub answer from its search index, which can be days old: what it lacks proves nothing, and
    a run it calls unfinished may have been cancelled since. So only finished runs are taken from it, and a run that
    another listing holds keeps what that one says."""
    path = (f"repos/{ctx.repo}/actions/workflows/{file}/runs?branch={ctx.evidence.branch}&event=schedule"
            f"&per_page={RUN_PAGE}")
    scheduled = parse_runs(ctx.gh.json(path, jq=RUNS_JQ), f"gh api {path}")
    known = {run.id for run in (*listing.runs, *listing.own)}
    finished = [run for run in scheduled if run.conclusion and run.id not in known]
    return replace(listing, runs=(*listing.runs, *finished))
