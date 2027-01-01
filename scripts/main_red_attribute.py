#!/usr/bin/env python3
"""Driver: bisect a RED ``main`` to the landed commit that broke it, and say so on the alert.

Runs as the ``attribute`` job of ``main-verdict-watchdog.yml``, after the
``watch`` job (:mod:`pytest_freshness_watchdog`), and CONSUMES ITS VERDICT --
``--watchdog-state`` plus, when RED, the red run and the SHA it tested -- instead
of deciding "is main red" for itself. One source of truth: a second derivation
is how the donor consumer's job once measured a different run as red than the
one its watchdog had judged.

## Cost, stated because a CI change that hides its cost is a defect

GREEN or UNVERIFIED exits before any API, git or test work and says why. Only a
RED pays: one log read, a walk back to the previous green verdict, and the
REPORTED FAILING NODE IDS run alone, ``2 + ceil(log2(N))`` times over the ``N``
landed changes in between. It never runs a suite and adds nothing to the merge
path.

## What it refuses to do

It never pushes, edits code, closes an issue or edits the rolling alert's body.
Its only mutation is ONE comment per red commit on the watchdog's open alert,
guarded by a marker keyed on that commit (:mod:`main_red_attribution_report`).
Ported from the donor consumer (porting program, Prompt 16).
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_attribution import Attribution, LandedChange, Outcome, ProbeDiagnostic, ProbeResult
from main_red_attribution_report import already_posted, render_comment, render_full_lists
from main_red_bisect import attribute, declined
from main_red_node_ids import NO_READABLE_NAME, read_failing_names
from main_red_probe import (
    JobLogUnavailableError,
    failing_job_log,
    first_parent_range,
    make_probe,
    require_commit,
)
from pytest_freshness_watchdog import (
    LABEL,
    PAGE_SIZE,
    GhRunner,
    Settings,
    State,
    default_gh,
    fetch_runs,
    find_open_alert,
    resolve_verdict,
)

#: How many pages of runs the walk back to the previous green may read before it
#: reports "no passing run" (a named refusal), so a long-red branch costs bounded reads.
MAX_GREEN_PAGES = 10


@dataclass(frozen=True)
class RedRun:
    """The red run the watchdog named, and the commit it tested."""

    run_id: int
    head_sha: str


def watchdog_verdict(args: argparse.Namespace) -> tuple[State, RedRun | None]:
    """Parse the handed-over verdict; anything missing or unknown raises.

    No fallback to measuring the state here: a second derivation is exactly how
    this job could disagree with ``watch``.
    """
    raw = str(args.watchdog_state).strip()
    if not raw:
        raise RuntimeError(
            f"the `watch` job produced no verdict (its result: {args.watch_result or 'unknown'!r}), so "
            "there is nothing to attribute and no basis to call main red or green. Its own log says why "
            "it failed; this job refuses rather than re-deriving a verdict of its own."
        )
    known = {state.value: state for state in State}
    if raw not in known:
        raise RuntimeError(f"unknown watchdog state {raw!r}; expected one of {sorted(known)}")
    if known[raw] is not State.RED:
        return known[raw], None
    run_id, head_sha = str(args.red_run_id).strip(), str(args.red_head_sha).strip()
    if not run_id.isdigit() or len(head_sha) != 40:
        raise RuntimeError(
            "the watchdog reported RED but did not name the red run to attribute "
            f"(red_run_id={run_id!r}, red_head_sha={head_sha!r})"
        )
    return State.RED, RedRun(int(run_id), head_sha)


def on_first_parent_chain(sha: str, *, of: str, repo_root: Path) -> bool:
    """Is ``sha`` on ``of``'s FIRST-PARENT chain (``of`` itself included)?

    Plain ancestry is not enough: a green commit reachable only through a merge's
    second parent (a side branch) does not precede the first-parent candidates,
    so anchoring on it blames a first-parent commit that merely inherited the red
    from below the side branch. A failing ``git rev-list`` is loud, never "no".
    """
    result = subprocess.run(
        ["git", "rev-list", "--first-parent", of], cwd=str(repo_root), capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"git rev-list --first-parent {of} exited {result.returncode}: {result.stderr!r}")
    return sha in result.stdout.split()


def previous_green(
    repo: str, settings: Settings, red: RedRun, ancestor: Callable[[str], bool], gh: GhRunner = default_gh
) -> str | None:
    """The tested SHA of the newest GREEN verdict older than the red run on its first-parent chain.

    The same producer the watchdog judged (``settings``), never a different
    workflow. A green whose commit is not an ancestor of the red one (a later
    dispatch of an older SHA, a rewritten branch) cannot anchor a range, so it
    is skipped, and so is one reachable only through a merge's second parent.
    ``None`` becomes the named NO_GOOD_ANCHOR refusal.
    """
    past_red = False
    for page in range(1, MAX_GREEN_PAGES + 1):
        rows = fetch_runs(repo, gh, settings, page)
        for run in sorted(rows, key=lambda r: r.created_at, reverse=True):
            past_red = past_red or run.run_id == red.run_id
            if not past_red or run.run_id == red.run_id or run.status != "completed":
                continue
            sha = run.tested_sha or run.head_sha
            if resolve_verdict(run, repo, gh, settings).conclusion == "success" and ancestor(sha):
                return sha
        if len(rows) < PAGE_SIZE:
            return None
    return None


def issue_comment_bodies(repo: str, number: int) -> list[str]:
    """Every comment body on one issue, all pages; an unreadable listing stops the run."""
    result = subprocess.run(
        ["gh", "api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100", "-q", ".[] | @json"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"could not list comments on {repo}#{number}: exit_code={result.returncode} "
            f"stderr={result.stderr!r}. Guessing 'no comment yet' would post a duplicate attribution every tick."
        )
    return [str(json.loads(line).get("body", "")) for line in result.stdout.splitlines() if line.strip()]


def post_attribution(repo: str, body: str, *, bad_sha: str, dry_run: bool, gh: GhRunner = default_gh) -> int:
    """Comment the attribution ONCE on the watchdog's open alert. Returns the exit code."""
    if dry_run:
        print(body)
        return 0
    number = find_open_alert(repo, gh)
    if number is None:
        raise RuntimeError(
            f"main is RED on {bad_sha[:9]} but no open `{LABEL}` alert exists to attribute it on. "
            "The `watch` job in this same workflow should have opened one; run it first."
        )
    if already_posted(issue_comment_bodies(repo, number), bad_sha=bad_sha):
        print(f"main-red-attribute: {bad_sha[:9]} already attributed on #{number}; not commenting again")
        return 0
    gh(["issue", "comment", str(number), "--repo", repo, "--body", body])
    print(f"main-red-attribute: attribution posted on #{number}")
    return 0


def _range_to_bisect(red: RedRun, good_sha: str | None, repo_root: Path) -> tuple[LandedChange, ...]:
    require_commit(red.head_sha, repo_root=repo_root)
    if good_sha is None:
        return ()
    require_commit(good_sha, repo_root=repo_root)
    return first_parent_range(good_sha=good_sha, bad_sha=red.head_sha, repo_root=repo_root)


def attribution_for(
    args: argparse.Namespace, red: RedRun, good_sha: str | None, candidates: tuple[LandedChange, ...]
) -> tuple[Attribution, Sequence[ProbeDiagnostic]]:
    """Attribute the red, or refuse it by name. A missing log and a log without one readable name are refusals, never a
    crash; an unreadable line beside readable ones is named after the reason."""
    try:
        log_text = failing_job_log(repo=args.repo, run_id=red.run_id)
    except JobLogUnavailableError as exc:
        print(f"main-red-attribute: {Outcome.LOG_UNAVAILABLE.value} -- {exc}")
        return declined(Outcome.LOG_UNAVAILABLE, exc.refusal_reason(), candidates), ()
    names = read_failing_names(log_text)
    if names.note and not names.node_ids:
        return declined(Outcome.PROBE_UNSOUND, NO_READABLE_NAME + names.note, candidates), ()
    node_ids = list(names.node_ids)
    runner = make_probe(
        repo_root=Path(args.repo_root).resolve(), node_ids=node_ids,
        pytest_command=shlex.split(args.pytest_command), rel_rootdir=args.rootdir,
        timeout_seconds=args.probe_timeout_seconds,
    )
    result = attribute(candidates=candidates, node_ids=node_ids, bad_sha=red.head_sha, good_sha=good_sha, probe=runner)
    return replace(result, reason=result.reason + names.note), runner.diagnostics


def build_parser() -> argparse.ArgumentParser:
    """The CLI; the workflow passes the watch job's outputs verbatim."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--workflow", default="main-ci.yml", help="the workflow the watchdog judged")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--verdict-job", default=None, help="the job whose conclusion is the verdict")
    parser.add_argument("--run-url", required=True, help="this job's URL, quoted in the comment")
    parser.add_argument("--repo-root", default=".", help="checkout to bisect in; needs full history")
    parser.add_argument("--rootdir", default=".", help="directory the reported node ids are relative to")
    parser.add_argument("--pytest-command", required=True, help="probe command, shell-split, run in the probe tree")
    parser.add_argument("--watchdog-state", required=True, help="the watch job's `state` output")
    parser.add_argument("--watch-result", default="", help="the watch job's result, quoted when it gave no state")
    parser.add_argument("--red-run-id", default="", help="required when RED")
    parser.add_argument("--red-head-sha", default="", help="required when RED")
    parser.add_argument("--probe-timeout-seconds", type=float, default=900.0, help="a slower probe is UNRUNNABLE")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    state, red = watchdog_verdict(args)
    if red is None:
        print(f"main-red-attribute: watchdog state={state.value}; nothing to attribute, no API, git or test work")
        return 0
    settings = Settings(args.workflow, args.branch, 1, args.verdict_job or None)
    good_sha = previous_green(
        args.repo, settings, red, lambda sha: on_first_parent_chain(sha, of=red.head_sha, repo_root=repo_root)
    )
    candidates = _range_to_bisect(red, good_sha, repo_root)
    result, diagnostics = attribution_for(args, red, good_sha, candidates)
    print(f"main-red-attribute: {result.outcome.value} -- {result.reason}")
    print(f"main-red-attribute: {render_full_lists(result)}")
    body = render_comment(
        result, bad_sha=red.head_sha, good_sha=good_sha, run_url=args.run_url, diagnostics=diagnostics
    )
    posted = post_attribution(args.repo, body, bad_sha=red.head_sha, dry_run=args.dry_run)
    return posted or degraded_exit(result)


#: Outcomes where the job could not MEASURE, as opposed to a measured "no culprit":
#: the refusal is still posted, but the job goes red so the degradation is visible.
DEGRADED_OUTCOMES = frozenset({Outcome.LOG_UNAVAILABLE, Outcome.PROBE_UNSOUND})


def degraded_exit(result: Attribution) -> int:
    """1 (and the refusal on stderr) for an unmeasurable red; 0 otherwise.

    Unmeasurable means a degraded outcome OR any UNRUNNABLE probe: a good anchor
    that could not run ends as NO_GOOD_ANCHOR, which is otherwise a measured answer.
    """
    unrunnable = any(probe is ProbeResult.UNRUNNABLE for _, probe in result.probes)
    if result.outcome not in DEGRADED_OUTCOMES and not unrunnable:
        return 0
    print(f"main-red-attribute: DEGRADED {result.outcome.value}: {result.reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
