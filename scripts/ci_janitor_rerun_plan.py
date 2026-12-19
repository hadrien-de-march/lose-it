#!/usr/bin/env python3
"""Which ONE job to re-run so every non-successful job of a run restarts.

THE RULE THIS SERVES. CLAUDE.md "Git Workflow" (hstack): a retry reruns ONLY
the exact existing job — ``gh run rerun --job <job-database-id>`` —
never ``--failed`` and never a whole-workflow rerun; the one wider form belongs
to the own-pr daemons' bounded infra harness, which the janitor is not. The
janitor used to recover a fail-fast-cancelled run with ``--failed`` and, when
GitHub refused that, a full rerun. Both are gone; this oracle is what replaces
them.

WHY ONE JOB CAN BE ENOUGH. GitHub re-runs the selected job AND every job that
depends on it, while a second job-rerun request is refused as "already
running" once the first attempt is in flight. So the janitor needs the single
job whose DEPENDENT CLOSURE covers every job that did not succeed. The
canonical fail-fast step cancels the whole run, which stamps every live lane
``cancelled``; the lanes share an upstream (``select-lanes`` in the canonical
template), and re-running that one job restarts all of them and the aggregate
gate, while the review job — which does not depend on it — keeps its verdict.

THE CHOICE, in order: the closure must contain every non-successful job; it
should not contain a SPARED job that already succeeded (a re-review on an
unchanged head is verdict churn); then the smallest closure wins, ties broken
by declaration order. When only a closure that re-runs a succeeded spared job
covers the run, that plan is still returned and SAYS so — a head that can never
reach a green gate is worse than one repeated review. A key that fans out
(matrix, reusable workflow) names several job ids and is never a root.

Verdicts (one ``<verdict>|…`` token on stdout, exit 0 — the sweeps run this
under ``set -e``):
  ``job|<id>|<key>|<why>``  re-run exactly this job.
  ``none|<why>``            nothing to re-run: every job succeeded or skipped.
  ``refuse|<why>``          no single job restarts them all, or a job row cannot
                            be tied to the workflow. The janitor reports the run
                            and the jobs by name and re-runs nothing.
  ``indeterminate|<why>``   the input could not be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ci_janitor_needs_graph import GraphError, Job, dependents, parse  # noqa: E402

#: Conclusions that need no rerun. ``skipped`` is a job its own ``if:`` left out.
SETTLED = frozenset({"success", "skipped"})


class Row(NamedTuple):
    """One API job row, reduced to the latest attempt that ran it."""

    job_id: int
    name: str
    conclusion: str | None
    attempt: int


def latest_rows(jobs: list[Any]) -> dict[str, Row]:
    """Newest attempt per job NAME. ``filter=all`` lists every attempt, and a job
    not re-run in a later attempt keeps its earlier row as its current state."""
    rows: dict[str, Row] = {}
    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise ValueError(f"job[{index}] is not an object")
        job_id, name, attempt = job.get("id"), job.get("name"), job.get("run_attempt", 1)
        if not isinstance(job_id, int) or not isinstance(name, str) or not isinstance(attempt, int):
            raise ValueError(f"job[{index}] lacks an integer id/run_attempt or a string name")
        conclusion = job.get("conclusion")
        if conclusion is not None and not isinstance(conclusion, str):
            raise ValueError(f"job[{index}] has a non-string conclusion")
        row = Row(job_id, name, conclusion, attempt)
        if name not in rows or rows[name].attempt < attempt:
            rows[name] = row
    return rows


def key_of(name: str, jobs: dict[str, Job]) -> str:
    """The workflow key an API row belongs to. Raises ``GraphError`` if none or
    several match: a row that cannot be tied to the graph makes every plan a guess."""
    hits = [
        job.key for job in jobs.values()
        if job.display is not None
        and (name == job.display or name.startswith((f"{job.display} (", f"{job.display} / ")))
    ]
    if len(hits) != 1:
        raise GraphError(f"job row {name!r} matches {len(hits)} workflow job(s) {hits}")
    return hits[0]


def rows_by_key(rows: dict[str, Row], jobs: dict[str, Job]) -> dict[str, list[Row]]:
    grouped: dict[str, list[Row]] = {}
    for row in rows.values():
        grouped.setdefault(key_of(row.name, jobs), []).append(row)
    return grouped


class Candidate(NamedTuple):
    reruns_spared: bool
    size: int
    order: int
    key: str


def _candidates(jobs: dict[str, Job], grouped: dict[str, list[Row]], needed: set[str],
                spared_green: set[str], kept: set[str]) -> list[Candidate]:
    """Every single-job root whose closure covers ``needed``. A closure that
    would re-run a KEPT job is never a candidate: a kept verdict is an
    exclusion, not a preference (agent-review MEDIUM)."""
    out: list[Candidate] = []
    for order, job in enumerate(jobs.values()):
        if job.fans_out or len(grouped.get(job.key, [])) != 1:
            continue
        closure = dependents(jobs, job.key)
        if needed <= closure and not closure & kept:
            out.append(Candidate(bool(closure & spared_green), len(closure), order, job.key))
    return out


def _names(grouped: dict[str, list[Row]], keys: set[str]) -> str:
    return ", ".join(f"{row.name} (job {row.job_id})" for key in sorted(keys) for row in grouped[key])


def keys_named(jobs: dict[str, Job], idents: tuple[str, ...]) -> set[str]:
    """The workflow keys an identifier names: a job key, or its display name."""
    return {job.key for job in jobs.values() if job.key in idents or job.display in idents}


def plan(jobs: dict[str, Job], rows: dict[str, Row], spare: tuple[str, ...],
         keep: tuple[str, ...] = ()) -> str:
    """The verdict token for one completed run. ``keep`` names jobs whose
    current result STANDS even though it is not a success — a deferrable
    review verdict the janitor must not re-derive — so they are never counted
    as needing a rerun."""
    if not rows:
        # A run cancelled before GitHub created a single job (held on a
        # concurrency group, cancelled while queued) has no job id to re-run.
        # Saying "nothing to re-run" would read as "every job succeeded".
        return ("refuse|the run has NO job rows at all — it was cancelled before any job was "
                "created (e.g. held on a concurrency group), so there is no exact job to re-run")
    grouped = rows_by_key(rows, jobs)
    live = [row.name for row in rows.values() if row.conclusion is None]
    if live:
        return f"refuse|job(s) {sorted(live)} have no conclusion yet — the run is not settled"
    kept = keys_named(jobs, keep)
    needed = {
        key for key, found in grouped.items()
        if key not in kept and any(r.conclusion not in SETTLED for r in found)
    }
    if not needed:
        return "none|every job succeeded, was skipped, or holds a kept verdict; nothing to re-run"
    spared_green = {key for key in keys_named(jobs, spare) if key in grouped and key not in needed}
    ranked = sorted(_candidates(jobs, grouped, needed, spared_green, kept))
    if not ranked:
        also = f" without also re-running the kept [{_names(grouped, kept & set(grouped))}]" if kept else ""
        return (f"refuse|no single job's dependents cover every non-successful job "
                f"[{_names(grouped, needed)}]{also} — exact-job reruns cannot restart sibling roots "
                f"in one attempt")
    best = ranked[0]
    [root_row] = grouped[best.key]
    cost = (f"; NB it also re-runs the succeeded {sorted(spared_green & dependents(jobs, best.key))}"
            f" — no narrower job covers the run") if best.reruns_spared else ""
    return (f"job|{root_row.job_id}|{best.key}|re-running {root_row.name!r} restarts its "
            f"{best.size - 1} dependent job(s), covering [{_names(grouped, needed)}]{cost}")


def same_graph(texts: list[str]) -> dict[str, Job]:
    """One graph for every workflow revision the run may have executed. A run
    whose base and head declare different graphs has no single answer."""
    graphs = [parse(text) for text in texts]
    if not graphs:
        raise GraphError("no workflow revision was supplied")
    if any(graph != graphs[0] for graph in graphs[1:]):
        raise GraphError("the workflow revisions this run may have executed declare different job graphs")
    return graphs[0]


def decide(texts: list[str], jobs_payload: object, spare: tuple[str, ...],
           keep: tuple[str, ...] = ()) -> str:
    if not isinstance(jobs_payload, list):
        return "indeterminate|jobs payload must be a JSON array of job rows"
    try:
        rows = latest_rows(jobs_payload)
    except ValueError as exc:
        return f"indeterminate|{exc}"
    try:
        return plan(same_graph(texts), rows, spare, keep)
    except GraphError as exc:
        return f"refuse|{exc}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Choose the one job to re-run (see module docstring).")
    parser.add_argument("--workflow", action="append", required=True, type=Path,
                        help="workflow file of one revision the run may have executed (repeatable)")
    parser.add_argument("--spare", action="append", default=[],
                        help="job key or name whose SUCCEEDED result the plan avoids re-running (repeatable)")
    parser.add_argument("--keep", action="append", default=[],
                        help="job key or name whose current result STANDS and is never re-run (repeatable)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        texts = [path.read_text(encoding="utf-8") for path in args.workflow]
        payload = json.loads(sys.stdin.read())
    except (OSError, ValueError) as exc:
        sys.stdout.write(f"indeterminate|{exc}")
        return 0
    sys.stdout.write(decide(texts, payload, tuple(args.spare), tuple(args.keep)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
