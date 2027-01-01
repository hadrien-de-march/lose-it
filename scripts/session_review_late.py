#!/usr/bin/env python3
"""The second look at a session review whose pull request is merged already (docs/session-review.md).

A review that was drawn, or lent in a server reviewer's place, decides its pull request at once, and its record says
``sampled=1 agree=-``. The audit's pass starts the workflow ``session-review-sample.yml`` for one of them
(session_review_late_pass.py). The workflow calls this file three times:

    session_review_late.py start  --repo <owner/name> --pr <n> --run-id <id> --meters <folder>
        prints head=, reviewers= and primary= for the review; an empty head: nothing to review now
    session_review_late.py found  --head <sha> --verdict <json> --comment <md>
        prints found=, the reviewer and its severe findings, from the two files the review script left
    session_review_late.py record --repo <owner/name> --pr <n>
        reads $SECOND_LOOK_FOUND, opens the repair of a missed HIGH, writes one verdict record for each session review

A verdict record counts only when the Actions bot wrote it, so the comparison is made there. Nothing is written on the
pull request. Exit codes: 0 done or nothing to do; 1 nothing was compared, and the review stays owed.
Python 3.8 and the standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from session_review_brief import BriefError, earlier_findings  # noqa: E402
from session_review_github import Api, ApiError, gh_api, pages  # noqa: E402
from session_review_merge import (  # noqa: E402
    SESSION,
    SEVERE,
    Payload,
    agreement,
    all_findings,
    findings_of,
    severity,
)
from session_review_records import (  # noqa: E402
    BOT,
    Records,
    Verdict,
    day_anchor,
    post_status,
    read_records,
    short,
    verdict_text,
)
from session_review_reviewers import SERVER_REVIEWERS, answering  # noqa: E402

#: As many days of records as the audit reads.
RECORD_DAYS = 15
#: How the name of the job starts that reviews a pull request, here and in every repository that syncs it.
REVIEW_JOB = "Agent PR Review"
#: UNVALIDATED: a judgement. Each active run costs a call; with more of them the pull requests go first unasked.
RUNS_READ = 30
TEXT_CHARS = 400
#: How the review script marks a HIGH that it shows as a MEDIUM, because an earlier repair added the line. Inside a
#: review the comparison comes before that step, so such a finding is a HIGH here too.
CAPPED = "Capped from HIGH: "


class NotCompared(RuntimeError):
    """No server reviewer graded the merged head this time; nothing is recorded, and the review stays owed."""


@dataclass(frozen=True)
class Merged:
    """The merged head of a pull request, "" when it is not merged, and the session reviews of exactly that head that
    are owed a comparison. ``still_open``: it may be merged later."""

    head: str = ""
    runs: tuple[Verdict, ...] = ()
    still_open: bool = False


def say(text: str) -> None:
    """One line of the job's log; standard output is for the workflow."""
    print(f"session-review-late: {text}", file=sys.stderr, flush=True)


def owed(known: Records) -> dict[int, list[Verdict]]:
    """The accepted session reviews that ask for a second look and have no comparison, by pull request, oldest first.

    The record alone says so: a lent review that took a server reviewer's place is marked there like a drawn one. A
    review job that runs again may write ``agree=-`` once more after the comparison, so every record of a run is read.
    """
    compared = {one.run_id for one in known.verdicts if one.agree != "-"}
    newest = {one.run_id: one for one in known.verdicts if one.sampled and one.run_id not in compared}
    found: dict[int, list[Verdict]] = {}
    for one in sorted(newest.values(), key=lambda one: (one.at, one.run_id)):
        found.setdefault(one.pr, []).append(one)
    return found


def of_head(known: Records, runs: Sequence[Verdict], head: str) -> tuple[Verdict, ...]:
    """Those of *runs* that reviewed this head."""
    reviewed = {start.run_id for start in known.starts if start.head12 == short(head)}
    return tuple(one for one in runs if one.run_id in reviewed)


def read_merged(api: Api, repo: str, known: Records, pr: int, runs: Sequence[Verdict]) -> Merged:
    """Which of *runs* reviewed the head that was merged. A review of an earlier head has nothing to compare: another
    review decided the head that came after it."""
    pull = api("GET", f"repos/{repo}/pulls/{pr}", None)
    head = pull.get("head") if isinstance(pull, Mapping) else None
    if not isinstance(pull, Mapping) or not isinstance(head, Mapping):
        raise ApiError(f"GET pull request {pr} answered no pull request")
    if pull.get("merged") is not True:
        return Merged(still_open=pull.get("state") == "open")
    sha = str(head.get("sha"))
    return Merged(sha, of_head(known, runs, sha))


def listed(api: Api, path: str, key: str) -> list[Mapping[str, object]]:
    """The rows under *key* of one answer about Actions."""
    answer = api("GET", path, None)
    rows = answer.get(key) if isinstance(answer, Mapping) else None
    if not isinstance(rows, list):
        raise ApiError(f"GET {path} answered no {key}")
    return [row for row in rows if isinstance(row, Mapping)]


def no_place(api: Api, repo: str) -> str:
    """Why a second look may not take a reviewer's place now, "" when it may: a pull request waits for one, or so many
    runs are active that nobody can tell."""
    active: dict[str, None] = {}
    for state in ("queued", "in_progress"):
        rows = listed(api, f"repos/{repo}/actions/runs?status={state}&per_page={RUNS_READ + 1}", "workflow_runs")
        active.update(dict.fromkeys(str(row.get("id")) for row in rows))
    if len(active) > RUNS_READ:
        return f"over {RUNS_READ} runs are active, too many to tell whether a pull request waits for a reviewer"
    for run in active:
        for job in listed(api, f"repos/{repo}/actions/runs/{run}/jobs?per_page=100", "jobs"):
            if str(job.get("name")).startswith(REVIEW_JOB) and job.get("status") not in ("in_progress", "completed"):
                return "a pull request waits for a reviewer"
    return ""


def to_review(api: Api, repo: str, pr: int, run_id: str, now: float) -> str:
    """The merged head to review now, "" when no comparison is owed for it or it has to give way."""
    known = read_records(api, repo, now, RECORD_DAYS)
    merged = read_merged(api, repo, known, pr, owed(known).get(pr, []))
    if run_id not in {one.run_id for one in merged.runs}:
        say(f"run {run_id} of #{pr} needs no comparison: it has one, was not drawn, or its head was not merged")
        return ""
    why = no_place(api, repo)
    if why:
        say(f"{why}: this second look gives way")
    return "" if why else merged.head


def start(api: Api, args: argparse.Namespace, now: float) -> int:
    """The first call: what to review, and by whom. It fails when no reviewer can answer, before any is called."""
    head = to_review(api, args.repo, args.pr, args.run_id, now)
    may, why = answering(args.meters, os.environ.get("AGENT_REVIEW_DISABLED_REVIEWERS", "")) if head else ([], "")
    if why:
        say(f"not asked: {why}")
    if head and not may:
        raise NotCompared("no server reviewer can answer on this machine")
    print(f"head={head}\nreviewers={','.join(may)}\nprimary={may[0] if may else ''}")
    return 0


def _severe(finding: Mapping[str, object]) -> bool:
    return severity(finding) in SEVERE or str(finding.get("description") or "").startswith(CAPPED)


def server_answer(verdict: Mapping[str, object], comment: str, head: str) -> Payload:
    """The reviewer and its severe findings; NotCompared unless a server reviewer graded exactly *head*."""
    title = re.match(r"\s*## Agent Review \S+ (\w+)", comment)
    sha = re.search(r"^\*\*SHA:\*\* `([0-9a-f]{40})`", comment, re.MULTILINE)
    used = re.search(r"^\*\*Used reviewer:\*\* `([^`\r\n]*)`", comment, re.MULTILINE)
    by, said = used[1] if used else "nobody", title[1] if title else "none"
    if by not in SERVER_REVIEWERS or said not in ("PASS", "FAIL") or verdict.get("verdict") not in ("PASS", "FAIL"):
        raise NotCompared(f"no server reviewer graded it (used: {by}, verdict: {said})")
    if sha is None or sha[1] != head:
        raise NotCompared(f"the verdict is about {sha[1] if sha else 'no commit'}, not about {head}")
    if verdict["verdict"] == "FAIL" and not findings_of(verdict):
        raise NotCompared("the verdict is FAIL and names no finding that explains it")
    kept = [{"severity": severity(one) if severity(one) in SEVERE else "HIGH", "file": one.get("file"),
             "line": one.get("line"), "description": str(one.get("description") or "")[:TEXT_CHARS]}
            for one in all_findings(verdict) if _severe(one)]
    return {"head": head, "by": by, "findings": kept}


def found(args: argparse.Namespace) -> int:
    """The second call: the review's two files as one line for the job that records."""
    for path in (args.verdict, args.comment):
        if not path.is_file():
            raise NotCompared(f"the review ended without {path.name}")
    verdict = json.loads(args.verdict.read_text(encoding="utf-8"))
    if not isinstance(verdict, dict):
        raise NotCompared(f"{args.verdict.name} holds no verdict")
    print(f"found={json.dumps(server_answer(verdict, args.comment.read_text(encoding='utf-8'), args.head))}")
    return 0


def session_answer(comments: Sequence[Mapping[str, object]], head: str, one: Verdict) -> Payload:
    """The severe findings of a session review. Its record says when there were none; else they are in the verdict
    comment of its head, which holds those of all its session reviews together."""
    for comment in reversed(comments) if one.high else ():
        body, author = str(comment.get("body") or ""), comment.get("user")
        by_session = re.search(rf"^\*\*Used reviewer:\*\* `{SESSION}`", body, re.MULTILINE)
        if by_session and f"**SHA:** `{head}`" in body and isinstance(author, Mapping) and author.get("login") == BOT:
            return {"findings": [{"severity": item.severity, "file": item.path}
                                 for item in earlier_findings((comment,), "")]}
    if one.high:
        raise NotCompared(f"the comment with the HIGH of session review {one.run_id} is not on #{one.pr} any more")
    return {"findings": []}


def _files(payload: Payload) -> set[str]:
    return {str(item.get("file") or "") for item in findings_of(payload, SEVERE)}


def _opening(pr: int, head: str) -> str:
    """How the repair of a merged head begins, by which a repeated comparison finds it."""
    return f"#{pr} was merged at `{head}` on a session's review, and "


def _line(finding: Mapping[str, object]) -> str:
    """One finding on one line, by which a repeated comparison knows it again. It closes no fence."""
    said = " ".join(str(finding.get("description") or "").split())
    place = f"{finding.get('file') or '(no file named)'}:{finding.get('line') or 0}"
    return f"{finding.get('severity')} {place} {said}".replace("```", "'''")


def repair_issue(runs: Sequence[Verdict], server: Payload, lines: Sequence[str], job_url: str) -> dict[str, object]:
    """The issue a miss opens. Findings stand in a fence: a reviewer's text is quoted, never rendered."""
    names, pr, quoted = ", ".join(one.run_id for one in runs), runs[0].pr, "\n".join(lines)
    return {"title": f"Repair: a server review found a HIGH in #{pr} that the session's review had missed",
            "body": f"{_opening(pr, str(server['head']))}a later server review of the same commit ({server['by']}) "
                    f"found what that review had missed. Session review: run {names}.\n\n```text\n{quoted}\n```\n\n"
                    "Check whether main still has it, then repair it or say why it is no fault. The whole verdict is "
                    f"on the summary page of [this run]({job_url}); nothing was written on the pull request. For 7 "
                    "days every review of that session waits for a server reviewer (`docs/session-review.md`)."}


def open_repair(api: Api, repo: str, runs: Sequence[Verdict], server: Payload,
                missed: Sequence[Mapping[str, object]], job_url: str) -> None:
    """The missed findings that no repair of this merged head names yet, into its open issue, else into a new one.

    A comparison that broke off before its record is made again, by a new review that may find something else. What the
    issue says already stays as it is. Only the bot's own counts as there: anybody can open one that looks alike."""
    first = datetime.fromtimestamp(min(one.at for one in runs), timezone.utc)  # noqa: UP017 -- Python 3.8
    bot = BOT.replace("[", "%5B").replace("]", "%5D")
    path = f"repos/{repo}/issues?state=all&creator={bot}&since={first:%Y-%m-%dT%H:%M:%SZ}"
    opening = _opening(runs[0].pr, str(server["head"]))
    ours = [item for item in pages(api, path) if str(item.get("body") or "").startswith(opening)]
    told = {line for item in ours for line in str(item["body"]).splitlines()}
    lines = [line for line in dict.fromkeys(map(_line, missed)) if line not in told]
    still_open = [item for item in ours if item.get("state") == "open"]
    if lines and still_open:
        target = f"repos/{repo}/issues/{still_open[0]['number']}"
        # Read again right before the write, which replaces the whole text: a person may have edited it since the list.
        issue = api("GET", target, None)
        if not isinstance(issue, Mapping) or issue.get("state") != "open":
            raise NotCompared(f"{target} is not open any more, so nobody would see what is added to it")
        text = str(issue.get("body") or "")
        more = "\n".join(line for line in lines if line not in text.splitlines())  # another comparison may add it too
        if more:
            added = f"Found by [a repeated comparison]({job_url}):\n\n```text\n{more}\n```"
            api("PATCH", target, {"body": f"{text}\n\n{added}"})
    elif lines:
        api("POST", f"repos/{repo}/issues", repair_issue(runs, server, lines, job_url))


def compare(api: Api, repo: str, pr: int, server: Payload, job_url: str, now: float) -> dict[str, str]:
    """Compare the one server review with each session review of the merged head; the result of each run.

    The repair comes before the records: a review without its record is still owed, so nothing is lost in between.
    """
    known = read_records(api, repo, now, RECORD_DAYS)
    merged = read_merged(api, repo, known, pr, owed(known).get(pr, []))
    if not merged.runs:
        return {}
    if merged.head != server.get("head"):
        raise NotCompared(f"#{pr} was merged at {merged.head}, and the review is of {server.get('head')}")
    comments = pages(api, f"repos/{repo}/issues/{pr}/comments") if any(one.high for one in merged.runs) else []
    ours = {one.run_id: session_answer(comments, merged.head, one) for one in merged.runs}
    agree = {run_id: agreement(server, said) for run_id, said in ours.items()}
    missing = [one for one in merged.runs if agree[one.run_id] == "miss"]
    if missing:
        missed = [item for item in all_findings(server)
                  if any(str(item.get("file") or "") not in _files(ours[one.run_id]) for one in missing)]
        open_repair(api, repo, missing, server, missed, job_url)
    anchor = day_anchor(api, repo, datetime.fromtimestamp(now, timezone.utc).date())  # noqa: UP017 -- Python 3.8
    for one in merged.runs:
        post_status(api, repo, anchor, verdict_text(replace(one, agree=agree[one.run_id])))
    return agree


def record(api: Api, args: argparse.Namespace, now: float) -> int:
    """The last call, with a token that may write."""
    server = json.loads(os.environ["SECOND_LOOK_FOUND"])
    if not isinstance(server, dict) or server.get("by") not in SERVER_REVIEWERS:
        raise NotCompared("SECOND_LOOK_FOUND holds no answer of a server reviewer")
    home, job = os.environ.get("GITHUB_SERVER_URL", "https://github.com"), os.environ["GITHUB_RUN_ID"]
    agree = compare(api, args.repo, args.pr, server, f"{home}/{args.repo}/actions/runs/{job}", now)
    say("; ".join(f"run {run_id}: agree={said}" for run_id, said in agree.items()) or f"nothing is owed on #{args.pr}")
    return 0


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compare a merged session review with a server reviewer's")
    commands = parser.add_subparsers(dest="command", required=True)
    first, last = commands.add_parser("start"), commands.add_parser("record")
    for command in (first, last):
        command.add_argument("--repo", required=True)
        command.add_argument("--pr", required=True, type=int)
    first.add_argument("--run-id", required=True)
    first.add_argument("--meters", required=True, type=Path, help="the folder of the reviewers' two weekly meters")
    read = commands.add_parser("found")
    read.add_argument("--head", required=True)
    read.add_argument("--verdict", required=True, type=Path)
    read.add_argument("--comment", required=True, type=Path)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, api: Api | None = None, now: float | None = None) -> int:
    """The workflow's three calls."""
    args = _arguments(argv)
    try:
        if args.command == "found":
            return found(args)
        step = start if args.command == "start" else record
        return step(api or gh_api(), args, time.time() if now is None else now)
    except (ApiError, BriefError, KeyError, NotCompared, ValueError) as why:
        say(f"NOT COMPARED: {type(why).__name__}: {why}; the review stays owed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
