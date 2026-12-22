#!/usr/bin/env python3
"""Is a RED full Main CI run SUPERSEDED, shard by shard?

``pytest_freshness_watchdog.py`` pins RED while the newest decided full run is
red, so a flake on ONE shard that was fixed on ``main`` the same day used to
cost a whole new full run. The reference consumer measured a 76-job rerun for
that case (operator ruling 2026-10-01 there; ported here by hstack#4308,
operator ruling 2026-11-14, the reference consumer being the model). The rule:

* a red run stops pinning the watchdog RED once EVERY shard job that failed in
  it has been re-proven green by a job of the SAME name, in a LATER run, on a
  commit that STRICTLY DESCENDS from the red run's commit, inside the proof
  window (``main_ci.verdict_window_hours``);
* a shard job is a job whose name, after an optional ``<caller job> / ``
  prefix, starts with one of the declared shard prefixes (the deploy-evidence
  ``shard_lanes``). The verdict job (``Main CI full verification``) and the job
  that stamps it on the commit (``Main CI verdict``) are the CONSEQUENCE of a
  red shard, so neither is asked to be re-proven;
* a NON-shard job the run's own condition SKIPPED ran nothing and failed
  nothing (the reference consumer's #19562), so it never holds the run red; a skipped SHARD still
  owes its re-proof;
* descent is GitHub's compare API, ``ahead`` only: ``identical`` (the same
  commit, possibly an earlier dispatch than the red run), ``behind`` and
  ``diverged`` do not count;
* everything unprovable stays RED and says why per shard: an unreadable job
  list or compare, a non-shard job that failed, a shard with no later green job,
  a red run outside the window, a verdict-less run.

This module is pure decisions over injected readers (the watchdog passes its own
runs/jobs readers, so there is no second GitHub reader). It never decides
GREEN by itself: the watchdog turns a SUPERSEDED run into a GREEN verdict that
names the superseded run and the re-proof of each failed shard.
Canonical copy: ``templates/scripts/pytest_freshness_supersede.py``.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

#: Caller prefix of a shard job inside a run that CALLS the producer: ``<caller job> / <shard job>``.
CALLER_SEPARATOR = " / "
#: The compare status of a commit that strictly descends from the base.
DESCENDS = "ahead"
#: Why a compare answer other than ``ahead`` does not count.
NOT_DESCENDANT = {
    "identical": "is the red run's own commit, not a descendant (a same-commit green never supersedes it)",
    "behind": "is an ANCESTOR of the red run's commit, not a descendant",
    "diverged": "does NOT descend from the red run's commit (a diverged history)",
}


class EvidenceUnreadableError(RuntimeError):
    """A read the supersede rule needs failed; the run stays RED, naming the read."""


class RunLike(Protocol):
    """What the rule reads of a workflow run: the watchdog's ``Run`` rows satisfy it as they are."""

    @property
    def run_id(self) -> int: ...

    @property
    def created_at(self) -> datetime: ...

    @property
    def head_sha(self) -> str: ...

    @property
    def tested_sha(self) -> str: ...

    @property
    def url(self) -> str: ...


def commit_of(run: RunLike) -> str:
    """The commit a run TESTED (its run name's ``on <sha>``), else the head it ran on."""
    return run.tested_sha or run.head_sha


def describe(run: RunLike) -> str:
    return f"run {run.run_id} on `{commit_of(run)[:12]}` {run.url}".strip()


@dataclass(frozen=True)
class JobRow:
    name: str
    conclusion: str | None


@dataclass(frozen=True)
class Rule:
    """What counts: the shard job-name prefixes, the verdict job, the window's start, and the verdict's stamp job."""

    shard_prefixes: tuple[str, ...]
    verdict_job: str | None
    window_start: datetime
    stamp_job: str | None = None


@dataclass(frozen=True)
class Reads:
    """The watchdog's own readers: raw job rows of a run id, and a raw compare payload."""

    jobs: Callable[[int], Sequence[object]]
    compare: Callable[[str, str], object]


@dataclass(frozen=True)
class Clearance:
    shard: str
    proof: RunLike | None
    detail: str


@dataclass(frozen=True)
class Supersession:
    """The red run's per-shard verdict. ``problem`` blocks it as a whole."""

    red: RunLike
    clearances: tuple[Clearance, ...] = ()
    problem: str | None = None

    @property
    def superseded(self) -> bool:
        return self.problem is None and bool(self.clearances) and all(c.proof is not None for c in self.clearances)

    def blockers(self) -> list[str]:
        """Every reason this run is NOT superseded, per shard where it applies."""
        reasons = [self.problem] if self.problem is not None else []
        return reasons + [f"`{c.shard}`: {c.detail}" for c in self.clearances if c.proof is None]


def shard_key(name: str, prefixes: Sequence[str]) -> str | None:
    """The shard job name without its caller prefix, or ``None`` when ``name`` is not a shard job."""
    for candidate in (name, name.split(CALLER_SEPARATOR, 1)[-1]):
        if any(prefix and candidate.startswith(prefix) for prefix in prefixes):
            return candidate
    return None


def parse_jobs(raw: Sequence[object], run_id: int) -> list[JobRow]:
    """Typed job rows; a row GitHub could not have produced makes the whole listing unreadable."""
    rows: list[JobRow] = []
    for entry in raw:
        name = entry.get("name") if isinstance(entry, dict) else None
        conclusion = entry.get("conclusion") if isinstance(entry, dict) else None
        if not isinstance(name, str) or (conclusion is not None and not isinstance(conclusion, str)):
            raise EvidenceUnreadableError(f"run {run_id}: unreadable job row {entry!r}")
        rows.append(JobRow(name, conclusion))
    return rows


def _failed_shards(red: RunLike, jobs: Sequence[JobRow], rule: Rule) -> list[str] | str:
    """The shards of ``red`` to re-prove, or the problem that blocks the whole run."""
    shards: set[str] = set()
    foreign: set[str] = set()
    for job in jobs:
        if job.conclusion == "success" or job.name in (rule.verdict_job, rule.stamp_job):
            continue
        key = shard_key(job.name, rule.shard_prefixes)
        if key is not None:
            shards.add(key)
        elif job.conclusion != "skipped":
            foreign.add(f"{job.name} ({job.conclusion})")
    if foreign:
        return (f"non-shard job(s) {sorted(foreign)} did not succeed in run {red.run_id}; "
                "only a shard job can be re-proven")
    if not shards:
        return f"run {red.run_id} is red but no shard job in it failed; nothing to re-prove"
    return sorted(shards)


def _descent_problem(red: RunLike, proof: RunLike, reads: Reads, seen: dict[str, str]) -> str | None:
    """Why the re-proof commit does not descend from the red run commit; ``None`` when it does."""
    base, head = commit_of(red), commit_of(proof)
    if head not in seen:
        payload = reads.compare(base, head)
        status = payload.get("status") if isinstance(payload, dict) else None
        if not isinstance(status, str):
            raise EvidenceUnreadableError(f"compare {base[:12]}...{head[:12]} has no status: {payload!r}")
        seen[head] = status
    if seen[head] == DESCENDS:
        return None
    if seen[head] in NOT_DESCENDANT:
        return f"the green job in {describe(proof)} {NOT_DESCENDANT[seen[head]]}"
    raise EvidenceUnreadableError(f"compare {base[:12]}...{head[:12]} answered status {seen[head]!r}")


def _find_proofs(
    red: RunLike, owed: set[str], candidates: Iterable[RunLike], rule: Rule, reads: Reads
) -> tuple[dict[str, RunLike], dict[str, str]]:
    """Newest-first walk of the later runs: shard -> its re-proof, and shard -> why a green did not count."""
    proofs: dict[str, RunLike] = {}
    rejected: dict[str, str] = {}
    seen: dict[str, str] = {}
    for candidate in candidates:
        if candidate.run_id <= red.run_id or candidate.created_at < rule.window_start:
            break
        rows = parse_jobs(reads.jobs(candidate.run_id), candidate.run_id)
        green = {shard_key(row.name, rule.shard_prefixes) for row in rows if row.conclusion == "success"}
        for shard in sorted((owed - set(proofs)) & {key for key in green if key is not None}):
            why = _descent_problem(red, candidate, reads, seen)
            if why is None:
                proofs[shard] = candidate
            else:
                rejected.setdefault(shard, why)
        if len(proofs) == len(owed):
            break  # before the next candidate is asked for: a later page read must not undo a complete proof
    return proofs, rejected


def _clearance(shard: str, proof: RunLike | None, why: str | None) -> Clearance:
    if proof is not None:
        return Clearance(shard, proof, f"re-proven green by {describe(proof)}, a descendant of the red commit")
    return Clearance(shard, None, why or "no green job of this shard in a later run inside the window")


def _newest_first(run: RunLike) -> int:
    """Run ids grow with creation across a repository, so ``-id`` merges several listings."""
    return -run.run_id


def _pages(workflow: str, page: Callable[[str, int], Sequence[RunLike]], rule: Rule) -> Iterator[RunLike]:
    """One workflow, newest first, a page at a time, until the window is left or the listing ends."""
    number = 1
    while True:
        rows = page(workflow, number)
        yield from sorted(rows, key=_newest_first)
        if not rows or any(row.created_at < rule.window_start for row in rows):
            return
        number += 1


def later_runs(
    known: Iterable[RunLike], workflows: Sequence[str], page: Callable[[str, int], Sequence[RunLike]], rule: Rule
) -> Iterator[RunLike]:
    """Candidate re-proofs, newest first: runs already read, merged lazily with extra workflows' pages."""
    streams = [iter(sorted(known, key=_newest_first)), *(_pages(name, page, rule) for name in workflows)]
    return heapq.merge(*streams, key=_newest_first)


def assess(red: RunLike, candidates: Iterable[RunLike], rule: Rule, reads: Reads) -> Supersession:
    """Per-shard verdict on one red run; an unreadable read blocks it, named, never clears it."""
    if red.created_at < rule.window_start:
        return Supersession(red, problem=f"red run {red.run_id} is outside the proof window; nothing supersedes it")
    try:
        shards = _failed_shards(red, parse_jobs(reads.jobs(red.run_id), red.run_id), rule)
        if isinstance(shards, str):
            return Supersession(red, problem=shards)
        proofs, rejected = _find_proofs(red, set(shards), candidates, rule, reads)
    except EvidenceUnreadableError as exc:
        return Supersession(red, problem=f"evidence needed to supersede run {red.run_id} is unreadable: {exc}")
    return Supersession(red, tuple(_clearance(s, proofs.get(s), rejected.get(s)) for s in shards))


def body_lines(supersession: Supersession) -> list[str]:
    """The alert's per-shard section: the superseded run and each shard's re-proof, or why not."""
    verdict = "SUPERSEDED" if supersession.superseded else "NOT superseded"
    lines = [f"- red run {describe(supersession.red)} is {verdict} (per-shard re-proof on a descendant commit):"]
    if supersession.problem is not None:
        lines.append(f"  - {supersession.problem}")
    for clearance in supersession.clearances:
        mark = "cleared" if clearance.proof is not None else "NOT cleared"
        lines.append(f"  - `{clearance.shard}` {mark}: {clearance.detail}")
    return lines
