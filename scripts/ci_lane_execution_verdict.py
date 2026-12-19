#!/usr/bin/env python3
"""Reduce declared lane results against mode, selection, prerequisites and exact SHA.

This is a building block for the reusable execution graph, not a full-run proof
by itself. A caller supplies a complete protected selection receipt and native
job results. DB-free PR scopes remain explicit; selected delta lanes with no
applicable execution refuse rather than silently disappearing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

MODES = frozenset({'pr', 'full', 'delta', 'focus'})
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_-]*')
SHA = re.compile(r'[0-9a-f]{40}')
JOB_KEYS = frozenset({'name', 'modes', 'lanes', 'needs', 'optional_needs', 'pr_after'})
RECEIPT_KEYS = frozenset({'mode', 'sha', 'policy_sha256', 'selection', 'jobs'})


class PolicyError(ValueError):
    """The execution contract is incomplete or contradictory."""


@dataclass(frozen=True)
class JobPolicy:
    name: str
    modes: tuple[str, ...]
    lanes: tuple[str, ...]
    needs: tuple[str, ...]
    optional_needs: tuple[str, ...]
    # PR-caller gates of the invocation that runs this job in pr/focus mode (hstack#2749).
    pr_after: tuple[str, ...] = ()

    @property
    def invocation(self) -> str:
        return ','.join(self.pr_after)


@dataclass(frozen=True)
class Row:
    job: str
    expected: bool
    status: str
    why: str


@dataclass(frozen=True)
class Decision:
    verdict: str
    rows: tuple[Row, ...]


def _names(value: object, where: str, *, empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or (not empty and not value):
        raise PolicyError(f'{where}: expected a {"non-empty " if not empty else ""}list')
    if any(not isinstance(name, str) or not IDENTIFIER.fullmatch(name) for name in value):
        raise PolicyError(f'{where}: every value must be a safe job/lane identifier')
    if len(value) != len(set(value)):
        raise PolicyError(f'{where}: repeated identifier')
    return tuple(value)


def _job(raw: object, index: int) -> JobPolicy:
    where = f'policy.jobs[{index}]'
    if not isinstance(raw, dict) or set(raw) - JOB_KEYS:
        raise PolicyError(f'{where}: expected job mapping with keys {sorted(JOB_KEYS)}')
    name = _names([raw.get('name')], where + '.name', empty=False)[0]
    modes = _names(raw.get('modes'), where + '.modes', empty=False)
    if set(modes) - MODES:
        raise PolicyError(f'{where}.modes: allowed modes are {sorted(MODES)}')
    needs = _names(raw.get('needs', []), where + '.needs')
    optional = _names(raw.get('optional_needs', []), where + '.optional_needs')
    if set(optional) - set(needs):
        raise PolicyError(f'{where}.optional_needs: must be a subset of needs')
    lanes = _names(raw.get('lanes', []), where + '.lanes')
    if 'focus' in modes and lanes:
        raise PolicyError(f'{where}: focus jobs require lane-free gates')
    pr_after = _names(raw.get('pr_after', []), where + '.pr_after')
    if 'pr_after' in raw and (not pr_after or list(pr_after) != sorted(pr_after)):
        raise PolicyError(f'{where}.pr_after: expected a non-empty sorted gate list')
    return JobPolicy(name, modes, lanes, needs, optional, pr_after)


def _acyclic(jobs: dict[str, JobPolicy]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            raise PolicyError(f'policy.jobs: cyclic dependency at {name!r}')
        if name in visited:
            return
        visiting.add(name)
        for need in jobs[name].needs:
            visit(need)
        visiting.remove(name)
        visited.add(name)

    for name in jobs:
        visit(name)


def read_policy(raw: object) -> tuple[JobPolicy, ...]:
    """Validate the complete execution projection, including dependency closure."""
    if not isinstance(raw, dict) or set(raw) != {'version', 'jobs'}:
        raise PolicyError('policy: expected exactly version and jobs')
    if type(raw['version']) is not int or raw['version'] != 1:
        raise PolicyError('policy.version: expected integer 1')
    value = raw['jobs']
    if not isinstance(value, list) or not 1 <= len(value) <= 256:
        raise PolicyError('policy.jobs: expected a non-empty list of at most 256 jobs')
    jobs = tuple(_job(item, i) for i, item in enumerate(value))
    names = {job.name for job in jobs}
    if len(names) != len(jobs):
        raise PolicyError('policy.jobs: repeated job name')
    if not any('full' in job.modes for job in jobs):
        raise PolicyError('policy.jobs: no full-mode execution obligation')
    indexed = {job.name: job for job in jobs}
    for job in jobs:
        unknown = set(job.needs) - names
        if unknown:
            raise PolicyError(f'policy.jobs.{job.name}.needs: unknown jobs {sorted(unknown)}')
        if any(indexed[need].invocation != job.invocation for need in job.needs):
            raise PolicyError(f'policy.jobs.{job.name}.needs: a prerequisite runs in another PR invocation')
    _focus_dependencies(jobs)
    _acyclic({job.name: job for job in jobs})
    return jobs


def _focus_dependencies(jobs: tuple[JobPolicy, ...]) -> None:
    indexed = {job.name: job for job in jobs}
    for job in jobs:
        if 'focus' not in job.modes:
            continue
        for need in set(job.needs) - set(job.optional_needs):
            if 'focus' not in indexed[need].modes:
                raise PolicyError(f'policy.jobs.{job.name}: prerequisite {need!r} lacks focus execution')


def policy_digest(raw: object) -> str:
    """Bind the receipt to the complete validated projection, not just its count."""
    read_policy(raw)
    encoded = json.dumps(raw, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def invocation(jobs: tuple[JobPolicy, ...], mode: str, pr_after: str) -> str:
    """The validated PR invocation key; full/delta callers run the whole graph."""
    if not isinstance(pr_after, str) or (pr_after and pr_after not in {job.invocation for job in jobs}):
        raise PolicyError(f'pr_after: {pr_after!r} names no declared PR invocation')
    if pr_after and mode not in {'pr', 'focus'}:
        raise PolicyError(f'pr_after: {mode} execution runs the whole graph; got {pr_after!r}')
    return pr_after


def _receipt(raw: object, policy: object, jobs: tuple[JobPolicy, ...]) -> tuple[str, str, dict[str, bool], dict]:
    if not isinstance(raw, dict) or set(raw) not in (RECEIPT_KEYS, RECEIPT_KEYS | {'pr_after'}):
        raise PolicyError('receipt: expected mode, sha, policy_sha256, selection, jobs and optional pr_after')
    mode, sha = raw['mode'], raw['sha']
    if not isinstance(mode, str) or mode not in MODES or not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise PolicyError('receipt: invalid mode or exact 40-character lowercase SHA')
    if raw['policy_sha256'] != policy_digest(policy):
        raise PolicyError('receipt.policy_sha256: execution policy changed or receipt belongs to another policy')
    selected = raw['selection']
    lanes = {lane for job in jobs for lane in job.lanes}
    if not isinstance(selected, dict) or any(type(flag) is not bool for flag in selected.values()):
        raise PolicyError('receipt.selection: expected lane identifiers mapped to booleans')
    if (mode != 'full' and set(selected) != lanes) or (mode == 'full' and set(selected) - lanes):
        raise PolicyError('receipt.selection: incomplete or unknown lane coverage')
    results = raw['jobs']
    if not isinstance(results, dict) or set(results) != {job.name for job in jobs}:
        raise PolicyError('receipt.jobs: incomplete or unexpected execution results')
    return mode, sha, selected, results


def expected(job: JobPolicy, mode: str, selected: dict[str, bool], pr_after: str = '') -> bool:
    """Whether this invocation must run the job; pr/focus run only the jobs of `pr_after`."""
    if mode in {'pr', 'focus'} and job.invocation != pr_after:
        return False
    return mode in job.modes and (mode == 'full' or not job.lanes or any(selected[lane] for lane in job.lanes))


def _prerequisite(job: JobPolicy, expected: dict[str, bool], results: dict, resolved: dict[str, Row]) -> str | None:
    for need in job.needs:
        result = results[need]
        if not expected[need] and need in job.optional_needs:
            if isinstance(result, dict) and result.get('result') == 'skipped':
                continue
            return f'optional prerequisite {need!r} lacks a proved policy skip'
        if not expected[need]:
            return f'prerequisite {need!r} is inapplicable/unselected without explicit optional policy'
        if not isinstance(result, dict) or result.get('result') != 'success':
            return f'prerequisite {need!r} did not succeed'
        if resolved[need].status != 'PASS':
            return f'prerequisite {need!r} has undischarged identity/dependency obligations'
    return None


def _row(job: JobPolicy, expected: dict[str, bool], results: dict, mode: str, sha: str,
         resolved: dict[str, Row]) -> Row:
    wanted = expected[job.name]
    result = results[job.name]
    observed = result.get('result') if isinstance(result, dict) else None
    if not isinstance(observed, str) or observed not in {'success', 'failure', 'cancelled', 'skipped'}:
        return Row(job.name, wanted, 'UNKNOWN', 'missing or invalid native job result')
    if not wanted:
        status = 'NA' if observed == 'skipped' else 'FAIL'
        return Row(job.name, False, status, f'{mode} policy/selection requires skip, observed {observed}')
    if observed != 'success':
        return Row(job.name, True, 'FAIL', f'execution required, observed {observed}')
    if result.get('head_sha') != sha or result.get('mode') != mode:
        return Row(job.name, True, 'UNKNOWN', 'successful result lacks matching exact SHA/mode evidence')
    problem = _prerequisite(job, expected, results, resolved)
    return Row(job.name, True, 'FAIL' if problem else 'PASS', problem or 'required execution passed at exact SHA/mode')


def _rows(jobs: tuple[JobPolicy, ...], expected: dict[str, bool], results: dict,
          mode: str, sha: str) -> tuple[Row, ...]:
    by_name = {job.name: job for job in jobs}
    resolved: dict[str, Row] = {}

    def resolve(name: str) -> Row:
        if name not in resolved:
            job = by_name[name]
            for need in job.needs:
                resolve(need)
            resolved[name] = _row(job, expected, results, mode, sha, resolved)
        return resolved[name]

    return tuple(resolve(job.name) for job in jobs)


def _unknown(why: str) -> Decision:
    return Decision('UNKNOWN', (Row('control', False, 'UNKNOWN', why),))


def decide(policy: object, receipt: object) -> Decision:
    """FAIL/UNKNOWN never credit successful execution; intentional skips are explicit NA rows."""
    try:
        jobs = read_policy(policy)
        mode, sha, selected, results = _receipt(receipt, policy, jobs)
        pr_after = invocation(jobs, mode, receipt.get('pr_after', '') if isinstance(receipt, dict) else '')
        wanted = {job.name: expected(job, mode, selected, pr_after) for job in jobs}
        if mode == 'delta':
            unsupported = [lane for lane, flag in selected.items() if flag
                           and not any(wanted[job.name] and lane in job.lanes for job in jobs)]
            if unsupported:
                raise PolicyError(
                    f'delta lanes lack applicable execution: {sorted(unsupported)}; full fallback required'
                )
    except PolicyError as exc:
        return _unknown(str(exc))
    rows = _rows(jobs, wanted, results, mode, sha)
    statuses = {row.status for row in rows}
    verdict = 'UNKNOWN' if 'UNKNOWN' in statuses else 'FAIL' if 'FAIL' in statuses else 'PASS'
    return Decision(verdict, rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        decision = decide(json.loads(args.policy.read_text()), json.loads(args.receipt.read_text()))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        decision = _unknown(f'execution evidence unreadable ({args.policy}, {args.receipt}): {exc}')
    print(json.dumps(asdict(decision), sort_keys=True))
    if decision.verdict != 'PASS':
        print(f'lane execution {decision.verdict} (policy={args.policy}, receipt={args.receipt})', file=sys.stderr)
        for row in decision.rows:
            if row.status in {'FAIL', 'UNKNOWN'}:
                print(f'{row.job}: {row.status}: {row.why}', file=sys.stderr)
    return {'PASS': 0, 'FAIL': 1, 'UNKNOWN': 3}[decision.verdict]


if __name__ == '__main__':
    raise SystemExit(main())
