"""One tick of the Agent Review INFRASTRUCTURE re-run janitor (hstack#5392): read GitHub, decide, act.

``.github/workflows/review-infra-rerun.yml`` runs this on the control pool every 15 minutes (the cron is
``watchdog_schedules.review_infra_rerun``) with the job's own token. The decisions are
``review_infra_rerun.decide`` (and, for a verdict that names no job or a signed-out reviewer,
``review_infra_waiting``), loaded from beside this file; this file only talks to ``gh``:

1. read the open PRs with their comments and submitted reviews (``review_pulls_listing``), all of them before any
   decision: a verdict waiting for a founders' approval of Claude reviews is due on another PR's verdict
   (``review_infra_rerun.newest_proofs``), at most ``RECOVERY_RERUNS_PER_TICK`` of them a tick;
2. for a PR whose verdict is due, refuse while the verdict's run, or any run of the same workflow on the
   head, is still queued or in progress: that run will post the fresh verdict;
3. otherwise one PR comment recording the attempt, then ``gh run rerun --job <job>``;
4. a PR with no verdict at all on its head goes to ``review_lost_rerun``: a review job that died is started again once;
5. a verdict due within ``WAIT_FOR_DUE`` is waited for, and its PR read and decided again, in the same tick: one PR
   at a time in the order of the deadlines, none begun after ``LAST_START`` and no ``gh`` call past ``LAST_CALL``;
6. the step summary names each PR whose head has no review yet, with what was decided and why
   (``review_rerun_report``).

``--dry-run`` reads what a live tick reads, the live-run check of step 2 included, so it prints the decision a
live tick would take on the same state; it stops before step 3 and changes nothing. Standard library only.
The exit status is 1 when any ``gh`` call failed (each failure is printed naming the PR and the call), 0
otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import review_infra_rerun as rules  # noqa: E402
import review_infra_waiting as waiting  # noqa: E402
import review_lost_rerun as lost  # noqa: E402
import review_pulls_listing as listing  # noqa: E402
from review_call_limit_attempts import policy_for  # noqa: E402
from review_rerun_report import Report  # noqa: E402

#: ``gh`` with these arguments and this stdin; returns stdout and raises :class:`GhError` on a non-zero exit.
Gh = Callable[[Sequence[str], str | None], str]
#: The bound of the one-by-one listing of the open pull requests; the tick says when a repository reaches it.
LIST_LIMIT = 500
#: A verdict due this soon is waited for in the tick itself. The job is killed at 10 min and one pass takes about 1.
WAIT_FOR_DUE = timedelta(minutes=5)
#: GitHub's hour ends on its own clock: act a few seconds after the reset a verdict names.
DUE_MARGIN = timedelta(seconds=5)
#: From the tick's start: after LAST_START no waited pull request is begun, so the one in hand has a minute to record
#: its attempt AND re-run it; after LAST_CALL no ``gh`` call runs. Both hold whatever the number of deadlines, and
#: leave the job 2 of its 10 min for its setup.
LAST_START = timedelta(minutes=7)
LAST_CALL = timedelta(minutes=8)


class GhError(RuntimeError):
    """A ``gh`` call exited non-zero or met the tick's end; the message names the call and the cause."""


def run_gh(args: Sequence[str], stdin: str | None = None, until: datetime | None = None) -> str:
    """Run ``gh`` and return its stdout; a non-zero exit raises naming the call and its stderr.

    With ``until`` the call is not made past that time, and is stopped at it. A repeated read needs GitHub's answer of
    now, so a ``gh`` wrapper that keeps answers for a while is told not to."""
    left = None if until is None else (until - datetime.now(UTC)).total_seconds()
    if left is not None and left <= 0:
        raise GhError(f"`gh {' '.join(args)}` not made: this tick's calls end {LAST_CALL} after its start")
    try:
        done = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, check=False, timeout=left,
                              env={**os.environ, "HSTACK_GH_POLL_FLOOR_SECONDS": "0"})
    except subprocess.TimeoutExpired as error:
        raise GhError(f"`gh {' '.join(args)}` stopped: this tick's calls end {LAST_CALL} after its start") from error
    if done.returncode != 0:
        raise GhError(f"`gh {' '.join(args)}` exited {done.returncode}: {done.stderr.strip() or 'no stderr'}")
    return done.stdout


def open_pulls(gh: Gh, repo: str) -> list[dict[str, object]]:
    """The open PRs: number, draft flag, labels and head SHA."""
    fields = "number,isDraft,labels,headRefOid"
    loaded = json.loads(gh(["pr", "list", "--repo", repo, "--state", "open", "--limit", str(LIST_LIMIT), "--json",
                            fields], None))
    if not isinstance(loaded, list):
        raise GhError(f"`gh pr list --repo {repo}` printed {type(loaded).__name__}, expected a JSON list")
    return [entry for entry in loaded if isinstance(entry, dict)]


def comments(gh: Gh, repo: str, number: int) -> tuple[rules.Comment, ...]:
    """Every conversation comment of PR ``number``, oldest first."""
    jq = ".[] | {login: .user.login, created_at, body}"
    text = gh(["api", "--paginate", f"repos/{repo}/issues/{number}/comments", "--jq", jq], None)
    return tuple(
        rules.Comment(str(row["login"]), rules.parse_time(str(row["created_at"])), str(row["body"] or ""))
        for row in listing.json_values(text)
        if isinstance(row, dict)
    )


def submitted_comment(repo: str, number: int, row: dict[str, object]) -> rules.Comment:
    """One submitted review as a ``Comment``; a bad ``submitted_at`` names the PR, review, field, value, cause."""
    raw_time = row.get("created_at")
    try:
        if not isinstance(raw_time, str):
            raise ValueError(f"expected an ISO-8601 string, got {type(raw_time).__name__}")
        at = rules.parse_time(raw_time)
    except ValueError as error:
        raise ValueError(f"{repo} PR #{number} review {row.get('id')} has invalid submitted_at={raw_time!r}: "
                         f"{error}") from error
    return rules.Comment(str(row["login"]), at, str(row["body"] or ""))


def reviews(gh: Gh, repo: str, number: int) -> tuple[rules.Comment, ...]:
    """Every SUBMITTED review of PR ``number``, stamped with its ``submitted_at``.

    A ``PENDING`` review is dropped: it is not published and has no publication time, so it is never given
    one. Any other review without a valid ``submitted_at`` raises, naming the review; it is never skipped.
    """
    jq = ".[] | {id, login: .user.login, created_at: .submitted_at, state, body}"
    text = gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews", "--jq", jq], None)
    return tuple(
        submitted_comment(repo, number, row)
        for row in listing.json_values(text)
        if isinstance(row, dict) and row.get("state") != "PENDING"
    )


def pull_request(gh: Gh, repo: str, entry: dict[str, object]) -> rules.PullRequest:
    """The PR as the rules read it. One that a person holds is read whole too: the summary counts its review."""
    labels = entry.get("labels")
    rows = labels if isinstance(labels, list) else []
    names = tuple(str(label.get("name")) for label in rows if isinstance(label, dict))
    return reread(gh, repo, rules.PullRequest(int(str(entry["number"])), str(entry["headRefOid"]),
                                              bool(entry.get("isDraft")), names, ()))


def reread(gh: Gh, repo: str, pr: rules.PullRequest) -> rules.PullRequest:
    """``pr`` with its comments and submitted reviews as they are now."""
    return rules.PullRequest(pr.number, pr.head, pr.draft, pr.labels, comments(gh, repo, pr.number),
                             reviews(gh, repo, pr.number))


def live_run(gh: Gh, repo: str, run_id: int, head: str) -> str | None:
    """Why a re-run would duplicate a run that is still coming, or ``None`` when nothing is live."""
    run = json.loads(gh(["api", f"repos/{repo}/actions/runs/{run_id}", "--jq", "{status, workflow_id}"], None))
    if run["status"] != "completed":
        return f"run {run_id} is {run['status']}"
    # Every page: a live run listed after the first 100 runs of the head must still stop the re-run.
    runs = listing.counted(gh, f"repos/{repo}/actions/runs?head_sha={head}&per_page=100", "workflow_runs",
                           "{id, status, workflow_id}")
    for other in runs:
        if other["workflow_id"] == run["workflow_id"] and other["status"] != "completed":
            return f"run {other['id']} of the same workflow on head {head[:12]} is {other['status']}"
    return None


def act(gh: Gh, repo: str, pr: rules.PullRequest, decision: rules.Decision, policy: rules.Policy, *,
        dry_run: bool) -> str:
    """Record the attempt and re-run the decided job; returns what was done. ``tick`` has checked no run is live.

    A verdict posted since the PR was read is not run again. A dry run stops just before the first write, so it decides
    as a live tick would on the same state. The record goes first on purpose: a record whose re-run then fails costs
    one of ``max_attempts`` and leaves the verdict to the backoff step; a re-run whose record failed would be repeated
    on every tick.
    """
    rerun = rules.rerun_args(repo, decision)
    if rules.newest_head_verdict(reread(gh, repo, pr)) != rules.newest_head_verdict(pr):
        return f"{rules.WAIT}: a newer verdict was posted while this tick was reading; the next tick decides on it"
    if dry_run:
        return f"would re-run job {decision.job_id} of run {decision.run_id} (dry run): {decision.reason}"
    attempt = len(rules.recorded_keys(pr)) + 1
    gh(["pr", "comment", str(pr.number), "--repo", repo, "--body-file", "-"],
       rules.record_body(pr.head, decision, attempt, policy, rerun))
    gh(rerun, None)
    return f"re-ran job {decision.job_id} of run {decision.run_id}: {decision.reason}"


def read_pulls(gh: Gh, repo: str, report: Report, only: frozenset[int] | None = None) -> list[rules.PullRequest]:
    """Every open PR (or those in ``only``) as the rules read it; each that could not be read is in ``report``."""
    entries = listing.read(gh, repo, report.warn) if only is None else None
    if entries is None:
        found = open_pulls(gh, repo)
        if len(found) >= LIST_LIMIT:
            report.failed(None, f"only the newest {LIST_LIMIT} open pull requests of {repo} were listed; the review of "
                                "an older one is not started by itself")
        entries = [entry for entry in found if only is None or int(str(entry["number"])) in only]
    pulls: list[rules.PullRequest] = []
    for entry in entries:
        if isinstance(entry, rules.PullRequest):
            pulls.append(entry)
            continue
        try:
            pulls.append(pull_request(gh, repo, entry))
        except (GhError, KeyError, TypeError, ValueError) as error:
            report.failed(int(str(entry["number"])), error)
    return pulls


def decided_live_run(gh: Gh, repo: str, pr: rules.PullRequest, decision: rules.Decision) -> str | None:
    """:func:`live_run` for a decision to re-run; ``None``, with no ``gh`` call, for any other decision."""
    if decision.action != rules.RERUN:
        return None
    rules.rerun_args(repo, decision)  # refuses a decision without a run id; its argv has the job id only (hstack#6259)
    return live_run(gh, repo, int(str(decision.run_id)), pr.head)


def step(gh: Gh, repo: str, pr: rules.PullRequest, decision: rules.Decision, policy: rules.Policy, *,
         dry_run: bool, over_cap: bool, live: str | None) -> str:
    """What one decision came to, acting on a re-run; a recovery past the tick's cap waits for the next tick, and
    a run still *live* is left to post the fresh verdict."""
    if decision.action != rules.RERUN:
        return f"{decision.action}: {decision.reason}"
    if over_cap:
        return (f"{rules.WAIT}: {decision.reason}; this tick already acted on "
                f"{rules.RECOVERY_RERUNS_PER_TICK} recovery re-runs, the next tick takes it")
    if live is not None:
        return f"skip: {live}; that run posts the fresh verdict"
    return act(gh, repo, pr, decision, policy, dry_run=dry_run)


class Waited(NamedTuple):
    """When a waiting verdict is due, and the other PR's proof it was decided with: a second read has only one PR."""

    due: datetime
    proof: rules.Proof | None


def due_soon(pr: rules.PullRequest, policy: rules.Policy, now: datetime, proof: rules.Proof | None) -> datetime | None:
    """When a verdict that waits now is due, if that is within :data:`WAIT_FOR_DUE`; else ``None``. One that another
    PR's verdict starts is not: the pass over all PRs takes it, which counts those."""
    verdict = rules.newest_head_verdict(pr)
    if verdict is None:
        return None
    policy = policy_for(pr, policy)
    due = rules.schedule(verdict, rules.recorded_keys(pr), policy)[0]
    if not now < due <= now + WAIT_FOR_DUE:
        return None
    decision = waiting.plan(pr, policy, due, proof)
    return due if decision.action == rules.RERUN and not decision.key.startswith(rules.RECOVERY) else None


def passed_meanwhile(pulls: Sequence[rules.PullRequest], policy: rules.Policy, now: datetime,
                     read_at: datetime) -> dict[int, Waited]:
    """The PRs whose named reset came between ``now`` and ``read_at``, while the open PRs were being read."""
    proof_for = waiting.proof_of(pulls)
    passed: dict[int, Waited] = {}
    for pr in pulls:
        verdict, proof = rules.newest_head_verdict(pr), proof_for(pr)
        due = due_soon(pr, policy, now, proof)
        if verdict is not None and due is not None and due in verdict.resets and due <= read_at:
            passed[pr.number] = Waited(due, proof)
    return passed


def one_pass(gh: Gh, repo: str, policy: rules.Policy, now: datetime, dry_run: bool,
             pulls: Sequence[rules.PullRequest], report: Report, known: rules.Proof | None = None) -> dict[int, Waited]:
    """Decide and act for each PR of ``pulls``, each outcome told to ``report``; returns who is due soon.

    Every PR is read before any decision, because a verdict waiting for a founders' approval is due on
    another PR's proof (``waiting.proof_of``); that read is the one the tick already made, no extra call. ``known``
    is the proof an earlier read found, for a PR that is read again alone.
    """
    proof_for = waiting.proof_of(pulls)
    recoveries = 0
    soon: dict[int, Waited] = {}
    for pr in pulls:
        try:
            verdict = rules.newest_head_verdict(pr)
            if rules.hold_reason(pr) is None and verdict is None:
                report.say(pr.number, lost.recover(
                    gh, repo, pr, dry_run=dry_run, live_run=live_run, reread=partial(reread, gh, repo, pr)))
                continue
            proof, allowed = proof_for(pr) or known, policy_for(pr, policy)
            if (due := due_soon(pr, policy, now, proof)) is not None:
                soon[pr.number] = Waited(due, proof)  # first: its named time needs no login alert, which may be refused
            decision = waiting.decide(gh, repo, pr, allowed, now, proof)
            if decision.action != rules.WAIT:
                soon.pop(pr.number, None)
            recovery = decision.action == rules.RERUN and decision.key.startswith(rules.RECOVERY)
            over_cap = recovery and recoveries >= rules.RECOVERY_RERUNS_PER_TICK
            live = None if over_cap else decided_live_run(gh, repo, pr, decision)
            # Counted before acting: a recovery that then fails used its turn; one left to a live run did not.
            recoveries += int(recovery and not over_cap and live is None)
            done = step(gh, repo, pr, decision, allowed, dry_run=dry_run, over_cap=over_cap, live=live)
            report.say(pr.number, done, reviewed=verdict is not None and verdict.label != rules.INFRASTRUCTURE)
        except (GhError, KeyError, TypeError, ValueError) as error:
            report.failed(pr.number, error)
    return soon


def serve_soon(gh: Gh, repo: str, policy: rules.Policy, report: Report, soon: dict[int, Waited], *,
               last_start: datetime, clock: Callable[[], datetime], sleep: Callable[[float], None]) -> None:
    """Wait for each PR of ``soon`` in the order of their deadlines, then read and decide it again.

    One PR at a time, so an early reset never waits for another PR's later backoff. A PR whose turn comes after
    ``last_start`` is the next tick's: the tick ends in time however many are due.
    """
    for number in sorted(soon, key=lambda number: (soon[number].due, number)):
        due = soon[number].due + DUE_MARGIN
        if max(due, clock()) > last_start:
            report.say(number, f"wait: due by {rules.iso(due)}, and this tick begins no pull request after "
                               f"{rules.iso(last_start)}: the next tick takes it")
            continue
        report.say(number, f"due by {rules.iso(due)}: waiting for it")
        sleep(max(0.0, (due - clock()).total_seconds()))
        try:
            pulls = read_pulls(gh, repo, report, frozenset({number}))
            one_pass(gh, repo, policy, max(due, clock()), False, pulls, report, soon[number].proof)
        except (GhError, ValueError) as error:  # the listing of the open PRs: the next PR reads its own
            report.failed(number, error)


def serve_all(gh: Gh, repo: str, policy: rules.Policy, now: datetime, dry_run: bool, report: Report, *,
              clock: Callable[[], datetime], sleep: Callable[[float], None]) -> None:
    """Read the open PRs, decide each, then :func:`serve_soon` for the PRs due within :data:`WAIT_FOR_DUE`.

    A reset that passes while the open PRs are read is served first, not after the many calls of the re-runs that were
    due already. The PRs are then read again, so that what was recorded meanwhile counts.
    """
    pulls = read_pulls(gh, repo, report)
    serve = partial(serve_soon, gh, repo, policy, report, last_start=now + LAST_START, clock=clock, sleep=sleep)
    passed = {} if dry_run else passed_meanwhile(pulls, policy, now, clock())
    if passed:
        serve(passed)
        pulls = read_pulls(gh, repo, report)
    soon = one_pass(gh, repo, policy, now, dry_run, pulls, report)
    if not dry_run:
        serve(soon)


def tick(gh: Gh, repo: str, policy: rules.Policy, now: datetime, dry_run: bool, *,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC), sleep: Callable[[float], None] = time.sleep,
         summary: Path | None = None) -> int:
    """:func:`serve_all`, then the summary; 1 when anything could not be read or done, 0 otherwise.

    A verdict due two minutes after a tick would else wait for the next one, and GitHub drops most of those. Each of
    those PRs is read again at its time, so a push, a hold or a verdict of the meantime counts.
    """
    report = Report()
    try:
        serve_all(gh, repo, policy, now, dry_run, report, clock=clock, sleep=sleep)
    except (GhError, ValueError) as error:
        report.failed(None, f"the open pull requests of {repo} could not be listed, so none but those named here was "
                            f"decided; the next tick lists them again: {error}")
    finally:
        report.write(summary)
    return 1 if report.errors else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name of the repository")
    parser.add_argument("--backoff-minutes", type=int, required=True)
    parser.add_argument("--max-attempts", type=int, required=True)
    parser.add_argument("--free-call-limit-reruns", type=int, default=0,
                        help="re-runs a head gets after GitHub's call limit on top of --max-attempts")
    parser.add_argument("--dry-run", action="store_true", help="print the decisions; re-run nothing")
    args = parser.parse_args(argv)
    if args.backoff_minutes < 1 or args.max_attempts < 1 or args.free_call_limit_reruns < 0:
        parser.error(f"--backoff-minutes and --max-attempts must be >= 1 and --free-call-limit-reruns >= 0; got "
                     f"{args.backoff_minutes}, {args.max_attempts}, {args.free_call_limit_reruns}")
    policy = rules.Policy(args.backoff_minutes, args.max_attempts, args.free_call_limit_reruns)
    now, summary = datetime.now(UTC), os.environ.get("GITHUB_STEP_SUMMARY")
    return tick(partial(run_gh, until=now + LAST_CALL), args.repo, policy, now, args.dry_run,
                summary=Path(summary) if summary else None)


if __name__ == "__main__":
    sys.exit(main())
