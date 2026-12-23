"""One tick of the Agent Review INFRASTRUCTURE re-run janitor (hstack#5392): read GitHub, decide, act.

``.github/workflows/review-infra-rerun.yml`` runs this on the control pool every 15 minutes (the cron is
``watchdog_schedules.review_infra_rerun``) with the job's own token. The decisions are
``review_infra_rerun.decide``, loaded from beside this file; this file only talks to ``gh``:

1. list the open PRs, then read the comments and the submitted reviews of each one that no person holds, all
   of them before any decision: a verdict waiting for a founders' approval of Claude reviews is due on another
   PR's verdict (``review_infra_rerun.newest_proofs``), at most ``RECOVERY_RERUNS_PER_TICK`` of them a tick;
2. for a PR whose verdict is due, refuse while the verdict's run, or any run of the same workflow on the
   head, is still queued or in progress: that run will post the fresh verdict;
3. otherwise one PR comment recording the attempt, then ``gh run rerun --job <job>``.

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
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import review_infra_rerun as rules  # noqa: E402

#: ``gh`` with these arguments and this stdin; returns stdout and raises :class:`GhError` on a non-zero exit.
Gh = Callable[[Sequence[str], str | None], str]
_LOG = "review-infra-rerun:"


class GhError(RuntimeError):
    """A ``gh`` call exited non-zero; the message names the call and its stderr."""


def run_gh(args: Sequence[str], stdin: str | None = None) -> str:
    """Run ``gh`` and return its stdout; a non-zero exit raises naming the call and its stderr."""
    done = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, check=False)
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


def read_pulls(gh: Gh, repo: str) -> tuple[list[rules.PullRequest], int]:
    """Every open PR as the rules read it, and how many could not be read (each printed naming the PR)."""
    pulls: list[rules.PullRequest] = []
    failed = 0
    for entry in open_pulls(gh, repo):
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


def tick(gh: Gh, repo: str, policy: rules.Policy, now: datetime, dry_run: bool) -> int:
    """Read every open PR, then decide and act for each; 1 when any ``gh`` call failed, 0 otherwise.

    Every PR is read before any decision, because a verdict waiting for a founders' approval is due on
    another PR's proof (``rules.newest_proofs``); that read is the one the tick already made, no extra call.
    """
    pulls, failed = read_pulls(gh, repo)
    proofs = rules.newest_proofs(pulls)
    recoveries = 0
    for pr in pulls:
        try:
            decision = rules.decide(pr, policy, now, rules.proof_for(proofs, pr.number))
            recovery = decision.action == rules.RERUN and decision.key.startswith(rules.RECOVERY)
            over_cap = recovery and recoveries >= rules.RECOVERY_RERUNS_PER_TICK
            live = None if over_cap else decided_live_run(gh, repo, pr, decision)
            # Counted before acting: a recovery that then fails used its turn; one left to a live run did not.
            recoveries += int(recovery and not over_cap and live is None)
            print(step(gh, repo, pr, decision, policy, dry_run=dry_run, over_cap=over_cap, live=live))
        except (GhError, KeyError, TypeError, ValueError) as error:
            failed += 1
            print(f"::error::{_LOG} PR #{pr.number}: {error}", file=sys.stderr)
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
    return tick(run_gh, args.repo, policy, datetime.now(UTC), args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
