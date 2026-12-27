"""Two INFRASTRUCTURE verdicts that need more than ``review_infra_rerun``'s rules, decided on top of them.

* THE VERDICT NAMES NO JOB: once it is due, the newest ended review job of the head runs, unless somebody cancelled it.
* A REVIEWER WAS SIGNED OUT: a person repairs a login, so the blind backoff would spend every attempt before that, and a
  named reset can come days after it. It is due once another pull request shows a reviewer answering again, or once that
  reviewer's login alert (``review_rung_auth_alert.py``) says it is signed in again and no open one says refused.

A named reset stays the latest date; ``max_attempts``, the holds and the cap per tick stay those of the rules.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from functools import lru_cache

import review_infra_rerun as rules
import review_lost_rerun as lost

Gh = Callable[[Sequence[str], str | None], str]
_ALERTS = "issues?state=all&labels=reviewer-auth&per_page=100"
_ALERT_TITLE = re.compile(r"^Reviewer login refused: (?P<rung>[\w.-]+)@")
_ALERT_STATE = re.compile(r"<!-- reviewer-auth-state:(ok|refused) at=(\S+) -->")
_WRITERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _never_back(rung: str, since: datetime) -> str | None:
    """No login alert was read."""
    return None


def plan(pr: rules.PullRequest, policy: rules.Policy, now: datetime, proof: rules.Proof | None,
         back: Callable[[str, datetime], str | None] = _never_back) -> rules.Decision:
    """The rules' decision, except that a review whose reviewer is signed out waits for a sign of its return.

    ``back(rung, since)`` says, in words, that ``rung`` is signed in again since then, or ``None``.
    """
    decision, verdict = rules.decide(pr, policy, now, proof), rules.newest_head_verdict(pr)
    if verdict is None or not verdict.signed_out or decision.action == rules.SKIP:
        return decision
    keys = rules.recorded_keys(pr)
    waiting = rules.approval_wait(pr, verdict, keys, policy, proof)
    if waiting is not None and waiting.action == rules.RERUN:
        return waiting
    if waiting is None and decision.action == rules.RERUN:  # its reset or its backoff came: no alert is read for it
        return decision
    key = f"{rules.RECOVERY}{rules.iso(verdict.created_at)}"
    for rung in () if key in keys else verdict.signed_out:
        said = back(rung, verdict.created_at)
        if said is not None:
            return rules.Decision(pr.number, rules.RERUN, said, verdict.run_id, verdict.job_id, key)
    if waiting is None:
        return decision
    return replace(waiting, reason=f"{', '.join(verdict.signed_out)} was signed out on the machine that reviewed: due "
                                   "when another PR shows a reviewer answering again, or when its login alert says "
                                   "that it is signed in again")


def proof_of(pulls: Sequence[rules.PullRequest]) -> Callable[[rules.PullRequest], rules.Proof | None]:
    """Which newest verdict of another PR shows a reviewer answering again, for each PR.

    A Claude verdict shows it for a review whose reviewer was signed out, unless that review also waits for an
    approval of Claude reviews: Claude would not run for it.
    """
    others, every = rules.newest_proofs(pulls), rules.newest_proofs(pulls, claude=True)

    def found(pr: rules.PullRequest) -> rules.Proof | None:
        verdict = rules.newest_head_verdict(pr)
        claude = verdict is not None and verdict.signed_out and not verdict.approval_waiting
        return rules.proof_for(every if claude else others, pr.number)

    return found


@lru_cache(maxsize=8)
def _alerts(gh: Gh, repo: str, rung: str) -> tuple[bool, datetime | None, int]:
    """Of the login alerts of ``rung``: whether an open one last said refused, and the newest "signed in" with its
    issue. Read once a tick, whose calls all end within ``review_infra_rerun_tick.LAST_CALL``."""
    jq = ".[] | select(.pull_request == null) | {number, state, title, body, who: .author_association} | @json"
    rows = [json.loads(line) for line in gh(["api", "--paginate", f"repos/{repo}/{_ALERTS}", "--jq", jq],
                                            None).splitlines()]
    refused, newest, number = False, None, 0
    for row in rows:
        title = _ALERT_TITLE.match(str(row["title"]))
        if title is None or title["rung"] != rung:
            continue
        said = gh(["api", "--paginate", f"repos/{repo}/issues/{row['number']}/comments", "--jq",
                   ".[] | {body, who: .author_association} | @json"], None).splitlines()
        marks = [mark for text in (row, *map(json.loads, said)) if text["who"] in _WRITERS
                 for mark in _ALERT_STATE.findall(str(text["body"] or ""))]
        if not marks:
            continue
        state, at = marks[-1]
        refused = refused or (state == "refused" and row["state"] == "open")
        if state == "ok" and at != "unknown" and (newest is None or rules.parse_time(at) > newest):
            newest, number = rules.parse_time(at), int(row["number"])
    return refused, newest, number


def signed_in_again(gh: Gh, repo: str, rung: str, since: datetime) -> str | None:
    """That ``rung`` is signed in again since ``since`` with no open refusal, in words, or ``None``."""
    refused, newest, number = _alerts(gh, repo, rung)
    if refused or newest is None or newest <= since:
        return None
    return f"`{rung}` is signed in again since {rules.iso(newest)} (issue #{number})"


def decide(gh: Gh, repo: str, pr: rules.PullRequest, policy: rules.Policy, now: datetime,
           proof: rules.Proof | None) -> rules.Decision:
    """:func:`plan` with the login alerts read, and the job of a verdict that names none."""
    decision = plan(pr, policy, now, proof, lambda rung, since: signed_in_again(gh, repo, rung, since))
    if decision.action != rules.RERUN or decision.job_id is not None:
        return decision
    job, why = lost.newest_job(gh, repo, pr.head), "its verdict names no job, and"
    if job is None:
        return rules.Decision(pr.number, rules.SKIP, f"{why} this head has no Agent Review job")
    if isinstance(job, str):
        return rules.Decision(pr.number, rules.WAIT, f"{why} {job}: the next tick looks again")
    if job.status != "completed" or job.conclusion in lost.STOPPED:
        state = job.conclusion if job.status == "completed" else job.status
        return rules.Decision(pr.number, rules.SKIP, f"{why} its newest Agent Review job {job.job_id} is {state}")
    return replace(decision, run_id=job.run_id, job_id=job.job_id)
