"""One tick of the Agent Review INFRASTRUCTURE re-run janitor (hstack#5392): read GitHub, decide, act.

``.github/workflows/review-infra-rerun.yml`` runs this on the control pool every 15 minutes (the cron is
``watchdog_schedules.review_infra_rerun``) with the job's own token. The decisions are
``review_infra_rerun.decide``, loaded from beside this file; this file only talks to ``gh``:

1. list the open PRs, then read the comments and the submitted reviews of each one that no person holds, all
   of them before any decision: a verdict waiting for a founders' approval of Claude reviews is due on another
   PR's verdict (``review_infra_rerun.newest_proofs``), at most ``RECOVERY_RERUNS_PER_TICK`` of them a tick;
2. for a PR whose verdict is due, refuse while the verdict's run, or any run of the same workflow on the
   head, is still queued or in progress: that run will post the fresh verdict;
3. otherwise one PR comment recording the attempt, then ``gh run rerun --job <job>``;
4. a PR with no verdict at all on its head goes to ``review_lost_rerun``: a review job that died is started again once;
5. a verdict due within ``WAIT_FOR_DUE`` is waited for, and its PR read and decided again, in the same tick: one PR
   at a time in the order of the deadlines, none begun after ``LAST_START`` and no ``gh`` call past ``LAST_CALL``.

``--dry-run`` reads what a live tick reads, the live-run check of step 2 included, so it prints the decision a
live tick would take on the same state; it stops before step 3 and changes nothing. Standard library only.
The exit status is 1 when any ``gh`` call failed (each failure is printed naming the PR and the call), 0
otherwise.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import review_infra_rerun as rules  # noqa: E402
import review_lost_rerun as lost  # noqa: E402

#: ``gh`` with these arguments and this stdin; returns stdout and raises :class:`GhError` on a non-zero exit.
Gh = Callable[[Sequence[str], str | None], str]
_LOG = "review-infra-rerun:"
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

    With ``until`` the call is not made past that time, and is stopped at it."""
    left = None if until is None else (until - datetime.now(UTC)).total_seconds()
    if left is not None and left <= 0:
        raise GhError(f"`gh {' '.join(args)}` not made: this tick's calls end {LAST_CALL} after its start")
    try:
        done = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, check=False, timeout=left)
    except subprocess.TimeoutExpired as error:
        raise GhError(f"`gh {' '.join(args)}` stopped: this tick's calls end {LAST_CALL} after its start") from error
    if done.returncode != 0:
        raise GhError(f"`gh {' '.join(args)}` exited {done.returncode}: {done.stderr.strip() or 'no stderr'}")
    return done.stdout


def json_values(text: str) -> list[object]:
    """Every JSON value in ``text`` (``gh --jq`` prints one per result, compact or not)."""
    decoder, index = json.JSONDecoder(), 0
    values: list[object] = []
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index == len(text):
            return values
        value, index = decoder.raw_decode(text, index)
        values.append(value)


def open_pulls(gh: Gh, repo: str) -> list[dict[str, object]]:
    """The open PRs: number, draft flag, labels and head SHA."""
    fields = "number,isDraft,labels,headRefOid"
    loaded = json.loads(gh(["pr", "list", "--repo", repo, "--state", "open", "--limit", "500", "--json", fields], None))
    if not isinstance(loaded, list):
        raise GhError(f"`gh pr list --repo {repo}` printed {type(loaded).__name__}, expected a JSON list")
    return [entry for entry in loaded if isinstance(entry, dict)]


def comments(gh: Gh, repo: str, number: int) -> tuple[rules.Comment, ...]:
    """Every conversation comment of PR ``number``, oldest first."""
    jq = ".[] | {login: .user.login, created_at, body}"
    text = gh(["api", "--paginate", f"repos/{repo}/issues/{number}/comments", "--jq", jq], None)
    return tuple(
        rules.Comment(str(row["login"]), rules.parse_time(str(row["created_at"])), str(row["body"] or ""))
        for row in json_values(text)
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
        for row in json_values(text)
        if isinstance(row, dict) and row.get("state") != "PENDING"
    )


def pull_request(gh: Gh, repo: str, entry: dict[str, object]) -> rules.PullRequest:
    """The PR as the rules read it; its comments and reviews are fetched only when no person holds it."""
    labels = entry.get("labels")
    rows = labels if isinstance(labels, list) else []
    names = tuple(str(label.get("name")) for label in rows if isinstance(label, dict))
    pr =rules.PullRequest(int(str(entry["number"])), str(entry["headRefOid"]), bool(entry.get("isDraft")), names, ())
    if rules.hold_reason(pr) is not None:
        return pr
    return rules.PullRequest(pr.number, pr.head, pr.draft, pr.labels, comments(gh, repo, pr.number),
                             reviews(gh, repo, pr.number))


def reread(gh: Gh, repo: str, pr: rules.PullRequest) -> rules.PullRequest:
    """``pr`` with its comments and submitted reviews as they are now."""
    return rules.PullRequest(pr.number, pr.head, pr.draft, pr.labels, comments(gh, repo, pr.number),
                             reviews(gh, repo, pr.number))


def live_run(gh: Gh, repo: str, run_id: int, head: str) -> str | None:
    """Why a re-run would duplicate a run that is still coming, or ``None`` when nothing is live."""
    run = json.loads(gh(["api", f"repos/{repo}/actions/runs/{run_id}", "--jq", "{status, workflow_id}"], None))
    if run["status"] != "completed":
        return f"run {run_id} is {run['status']}"
    jq = ".workflow_runs[] | {id, status, workflow_id}"
    # Every page: a live run listed after the first 100 runs of the head must still stop the re-run.
    runs = gh(["api", "--paginate", f"repos/{repo}/actions/runs?head_sha={head}&per_page=100", "--jq", jq], None)
    for other in json_values(runs):
        if isinstance(other, dict) and other["workflow_id"] == run["workflow_id"] and other["status"] != "completed":
            return f"run {other['id']} of the same workflow on head {head[:12]} is {other['status']}"
    return None


def act(gh: Gh, repo: str, pr: rules.PullRequest, decision: rules.Decision, policy: rules.Policy, *,
        dry_run: bool) -> str:
    """Record the attempt and re-run the decided job; returns the line to print. ``tick`` has checked no run is live.

    A dry run stops just before the first write, so it decides as a live tick would on the same state. The record
    goes first on purpose. A record whose re-run then fails costs one of ``max_attempts`` and leaves the verdict to
    the backoff step; a re-run whose record failed would be repeated on every tick.
    """
    rerun = rules.rerun_args(repo, decision)
    if dry_run:
        return (f"{_LOG} #{pr.number} would re-run job {decision.job_id} of run {decision.run_id} (dry run): "
                f"{decision.reason}")
    attempt = len(rules.recorded_keys(pr)) + 1
    gh(["pr", "comment", str(pr.number), "--repo", repo, "--body-file", "-"],
       rules.record_body(pr.head, decision, attempt, policy, rerun))
    gh(rerun, None)
    return f"{_LOG} #{pr.number} re-ran job {decision.job_id} of run {decision.run_id}: {decision.reason}"


def read_pulls(gh: Gh, repo: str, only: frozenset[int] | None = None) -> tuple[list[rules.PullRequest], int]:
    """Every open PR (or those in ``only``) as the rules read it, and how many could not be read (each printed
    naming the PR)."""
    pulls: list[rules.PullRequest] = []
    failed = 0
    for entry in open_pulls(gh, repo):
        if only is not None and int(str(entry["number"])) not in only:
            continue
        try:
            pulls.append(pull_request(gh, repo, entry))
        except (GhError, KeyError, TypeError, ValueError) as error:
            failed += 1
            print(f"::error::{_LOG} PR #{entry.get('number')}: {error}", file=sys.stderr)
    return pulls, failed


def decided_live_run(gh: Gh, repo: str, pr: rules.PullRequest, decision: rules.Decision) -> str | None:
    """:func:`live_run` for a decision to re-run; ``None``, with no ``gh`` call, for any other decision."""
    if decision.action != rules.RERUN:
        return None
    rules.rerun_args(repo, decision)  # refuses a decision without a run id; its argv has the job id only (hstack#6259)
    return live_run(gh, repo, int(str(decision.run_id)), pr.head)


def step(gh: Gh, repo: str, pr: rules.PullRequest, decision: rules.Decision, policy: rules.Policy, *,
         dry_run: bool, over_cap: bool, live: str | None) -> str:
    """The line one decision prints, acting on a re-run; a recovery past the tick's cap waits for the next tick, and
    a run still *live* is left to post the fresh verdict."""
    if decision.action != rules.RERUN:
        return f"{_LOG} #{pr.number} {decision.action}: {decision.reason}"
    if over_cap:
        return (f"{_LOG} #{pr.number} {rules.WAIT}: {decision.reason}; this tick already acted on "
                f"{rules.RECOVERY_RERUNS_PER_TICK} recovery re-runs, the next tick takes it")
    if live is not None:
        return f"{_LOG} #{pr.number} skip: {live}; that run posts the fresh verdict"
    return act(gh, repo, pr, decision, policy, dry_run=dry_run)


def due_soon(pr: rules.PullRequest, policy: rules.Policy, now: datetime, proof: rules.Proof | None) -> datetime | None:
    """When a verdict that waits now is due, if that is within :data:`WAIT_FOR_DUE`; else ``None``."""
    verdict = rules.newest_head_verdict(pr)
    if verdict is None:
        return None
    due = rules.schedule(verdict, rules.recorded_keys(pr), policy)[0]
    if not now < due <= now + WAIT_FOR_DUE or rules.decide(pr, policy, due, proof).action != rules.RERUN:
        return None
    return due


def one_pass(gh: Gh, repo: str, policy: rules.Policy, now: datetime, dry_run: bool,
             only: frozenset[int] | None = None) -> tuple[int, dict[int, datetime]]:
    """Read every open PR (or those in ``only``), then decide and act for each: how many failed, and who is due soon.

    Every PR is read before any decision, because a verdict waiting for a founders' approval is due on
    another PR's proof (``rules.newest_proofs``); that read is the one the tick already made, no extra call.
    """
    pulls, failed = read_pulls(gh, repo, only)
    proofs = rules.newest_proofs(pulls)
    recoveries = 0
    soon: dict[int, datetime] = {}
    for pr in pulls:
        try:
            if rules.hold_reason(pr) is None and rules.newest_head_verdict(pr) is None:
                print(f"{_LOG} #{pr.number} " + lost.recover(
                    gh, repo, pr, dry_run=dry_run, live_run=live_run, reread=partial(reread, gh, repo, pr)))
                continue
            proof = rules.proof_for(proofs, pr.number)
            decision = rules.decide(pr, policy, now, proof)
            if decision.action == rules.WAIT and (due := due_soon(pr, policy, now, proof)) is not None:
                soon[pr.number] = due
            recovery = decision.action == rules.RERUN and decision.key.startswith(rules.RECOVERY)
            over_cap = recovery and recoveries >= rules.RECOVERY_RERUNS_PER_TICK
            live = None if over_cap else decided_live_run(gh, repo, pr, decision)
            # Counted before acting: a recovery that then fails used its turn; one left to a live run did not.
            recoveries += int(recovery and not over_cap and live is None)
            print(step(gh, repo, pr, decision, policy, dry_run=dry_run, over_cap=over_cap, live=live))
        except (GhError, KeyError, TypeError, ValueError) as error:
            failed += 1
            print(f"::error::{_LOG} PR #{pr.number}: {error}", file=sys.stderr)
    return failed, soon


def serve_soon(gh: Gh, repo: str, policy: rules.Policy, soon: dict[int, datetime], last_start: datetime, *,
               clock: Callable[[], datetime], sleep: Callable[[float], None]) -> int:
    """Wait for each PR of ``soon`` in the order of their deadlines, then read and decide it again; how many failed.

    One PR at a time, so an early reset never waits for another PR's later backoff. A PR whose turn comes after
    ``last_start`` is the next tick's: the tick ends in time however many are due.
    """
    failed = 0
    queue = sorted(soon, key=lambda number: (soon[number], number))
    for index, number in enumerate(queue):
        due = soon[number] + DUE_MARGIN
        print(f"{_LOG} #{number} due by {rules.iso(due)}: waiting for it", flush=True)
        sleep(max(0.0, (due - clock()).total_seconds()))
        if clock() > last_start:
            names = ", ".join(f"#{later}" for later in queue[index:])
            print(f"{_LOG} {names}: this tick begins no pull request after {rules.iso(last_start)}, the next tick "
                  "takes them", flush=True)
            break
        try:
            failed += one_pass(gh, repo, policy, max(due, clock()), False, frozenset({number}))[0]
        except GhError as error:  # the listing of the open PRs: the next PR reads its own
            failed += 1
            print(f"::error::{_LOG} PR #{number}: {error}", file=sys.stderr)
    return failed


def tick(gh: Gh, repo: str, policy: rules.Policy, now: datetime, dry_run: bool, *,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC), sleep: Callable[[float], None] = time.sleep) -> int:
    """One pass over every open PR, then :func:`serve_soon` for the PRs due within :data:`WAIT_FOR_DUE`.

    A verdict due two minutes after a tick would else wait for the next one, and GitHub drops most of those. Each of
    those PRs is read again at its time, so a push, a hold or a verdict of the meantime counts. 1 when any ``gh``
    call failed, 0 otherwise.
    """
    failed, soon = one_pass(gh, repo, policy, now, dry_run)
    if soon and not dry_run:
        failed += serve_soon(gh, repo, policy, soon, now + LAST_START, clock=clock, sleep=sleep)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name of the repository")
    parser.add_argument("--backoff-minutes", type=int, required=True)
    parser.add_argument("--max-attempts", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true", help="print the decisions; re-run nothing")
    args = parser.parse_args(argv)
    if args.backoff_minutes < 1 or args.max_attempts < 1:
        parser.error(f"--backoff-minutes and --max-attempts must be >= 1; got {args.backoff_minutes}, "
                     f"{args.max_attempts}")
    policy = rules.Policy(backoff_minutes=args.backoff_minutes, max_attempts=args.max_attempts)
    now = datetime.now(UTC)
    return tick(partial(run_gh, until=now + LAST_CALL), args.repo, policy, now, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
