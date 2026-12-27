"""Decide when an Agent Review INFRASTRUCTURE verdict is re-run, and which job (hstack#5392).

An INFRASTRUCTURE verdict (every reviewer rung failed: quota spent, size bound, liveness probe) was never
retried by itself. FriendsVibeManager#106 got one 4 minutes after its push and waited 89 h for a by-hand
re-run, which kept the board's ``review_wait_p90`` row red for 7 days. This module is the decision half of
the janitor that re-runs that EXACT job once the reviewer can answer; ``review_infra_rerun_tick.py`` beside
it reads GitHub and acts. Everything here is pure: no I/O and no clock, so every rule is tested with
invented data (tests/test_review_infra_rerun.py).

The rules, for each open PR:

* skipped: a draft, a ``do-not-merge`` hold, a head with no canonical verdict, a head whose NEWEST verdict
  is not INFRASTRUCTURE, a head that already had ``max_attempts`` re-runs, and a verdict the janitor already
  answered (a record posted after it: the re-run's own verdict is what comes next, so a verdict is never
  re-run twice);
* due at the earliest ``QUOTA-REFUSED ... resets at <ISO time>`` the verdict names that this head was not
  already re-run for, once per (head, reset); a verdict that names no reset, or only resets this head was
  already re-run for, is due ``backoff_minutes`` after it was posted, once per verdict;
* a verdict whose diagnostics name a TRANSIENT rung failure (a rung that timed out, or whose liveness probe hung
  or exited non-zero, and not for a quota, a login, a spent balance or an unprovable headroom) is due at the
  EARLIER of its backoff and its earliest unused reset: another rung's quota reset hours away no longer
  holds back a re-run the timed-out rung can answer now (Datasight#370: grok timed out at 600 s, claude was
  QUOTA-REFUSED for two days, and a by-hand re-run five minutes later passed). A diagnostic the janitor does
  not recognise is NOT read as transient: it keeps the reset schedule, so an unknown durable failure never
  spends an attempt before the reset. The backoff is used once per verdict, like every other key;
* a verdict whose diagnostics hold ``CLAUDE-REVIEW-APPROVAL-NEEDED`` (a Claude rung skipped because no
  founders' approval has reviews left; programme claude-review-budget-2026-12, hstack#6573) waits for proof,
  not a guess: it is due as soon as ANOTHER open PR of the repository shows a non-INFRASTRUCTURE verdict
  newer than it whose used reviewer is not a Claude rung, once per verdict under its own ``recovery:`` key,
  without the backoff. Its blind backoff is not used: without that proof it waits, unless a named reset or a
  transient rung failure schedules it by the rules above. The approval relay is its other way out. A tick
  acts on at most :data:`RECOVERY_RERUNS_PER_TICK` such re-runs, so one reviewer coming back never re-runs
  every waiting PR at once, and ``max_attempts`` still stops each head;
* re-run: ``gh run rerun --job <job>``, the ids read from the verdict's ``**Run:**`` line (or looked up by
  ``review_infra_waiting``, which also holds a verdict whose reviewer was signed out), never a close/reopen,
  a push or a whole-workflow dispatch (docs/reviewer-healthcheck-triage.md step 7).

Each re-run is recorded as one PR comment carrying :data:`MARKER`, posted BEFORE the re-run; the next tick
reads it back, so it never repeats an attempt. Only comments of the Actions bot count, as for the verdicts
themselves. A verdict is read from the PR's conversation comments AND its submitted reviews, the two channels
the review history accepts, so a PASS submitted as a review after an INFRASTRUCTURE comment stops the re-run;
an attempt record is read from the comments only, the one channel the janitor posts it on. Fail-closed by
design: a re-run that fails after its record (the tick exits 1 naming it) is not retried for that verdict,
and a head stops at ``max_attempts``; both are then a person's, as before.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

INFRASTRUCTURE = "INFRASTRUCTURE"
#: The logins that post Agent Review verdicts (the same set ``_own_pr_review_state_parse`` trusts).
TRUSTED_LOGINS = frozenset({"github-actions[bot]", "github-actions"})
#: A PR carrying one of these labels is held by a person: the janitor never acts on it.
HOLD_LABELS = frozenset({"do-not-merge"})
MARKER = "hstack-review-infra-rerun"
RERUN = "rerun"
#: The key prefix of a re-run proven by another reviewer answering again (hstack#6573, row 5).
RECOVERY = "recovery:"
#: At most this many recovery re-runs per tick: one reviewer coming back never floods the review runners.
RECOVERY_RERUNS_PER_TICK = 3
WAIT = "wait"
SKIP = "skip"

_HEADER = re.compile(r"^## Agent Review — (\S+)")
_VERDICT = re.compile(r"^\*\*Verdict:\*\*\s*\*{0,2}([A-Za-z_]+)", re.MULTILINE)
_SHA = re.compile(r"^\*\*SHA:\*\*\s*`([0-9a-f]{40})`", re.MULTILINE)
_RUN = re.compile(r"^\*\*Run:\*\*\s*\S*/actions/runs/(\d+)(?:/job/(\d+))?", re.MULTILINE)
_ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
_RESET = re.compile(rf"QUOTA-REFUSED.*?resets at ({_ISO})")
_DIAGNOSTICS = "### Reviewer Diagnostics"
#: A rung diagnostic naming a failure a re-run soon can clear: a stage timeout, a hung probe
#: (``healthcheck_cli``'s exit-124 line) or a ping that exited non-zero with no known cause, each alone or behind
#: the pre-stage probe's wrapper, or a stage killed under a clamped cascade budget (``record_cascade_detail`` in
#: agent-review.sh). Any other probe or CLI failure (a billing envelope, a refused model) is not (hstack#6456).
_TRANSIENT = re.compile(
    r"^(?:[\w.-]+: (?:timed out after \d+s|(?:pre-stage CLI liveness probe failed: )?"
    r"(?:did not respond within \d+s \(likely hung\b|"
    r"[\w.-]+ CLI exited non-zero on the healthcheck ping \(rc=\d+\)))|"
    r"reviewer '[\w.-]+' timed out under a clamped \d+s cascade-budget limit\.)"
)
#: Words that make a diagnostic durable whatever its shape: a quota, a login, a spent balance, unprovable headroom.
_DURABLE = re.compile(
    r"QUOTA-REFUSED|logged out|not logged in|EXHAUSTED|HTTP 402|UNPROVABLE|CLAUDE-REVIEW-APPROVAL-")
#: Where a diagnostic starts quoting the reviewer's own output (``summarize_reviewer_failure``'s two labels).
_SAMPLE = re.compile(r" Sample (?:output|stderr): ")
#: A Claude rung the approval gate skipped because no approval has reviews left (agent-review.sh, hstack#6573).
_APPROVAL_NEEDED = re.compile(r"^[\w.-]+: CLAUDE-REVIEW-APPROVAL-NEEDED\b")
#: A rung that was signed out, as agent-review.sh says it or as a project's own login check does. "likely logged
#: out" is its guess about any error envelope, so it does not count.
_SIGNED_OUT = re.compile(r"^([\w.-]+)(?:: .*(?<!likely )\blogged out\b|` — \*\*NOT-SIGNED-IN\*\* on )")
_USED = re.compile(r"^\*\*Used reviewer:\*\*[ \t]*`([^`\r\n]*)`", re.MULTILINE)
#: A used-reviewer value that names one rung; anything else (empty, a list, prose) proves nothing.
_RUNG_NAME = re.compile(r"^[A-Za-z][\w.-]*$")
_RECORD = re.compile(rf"^<!-- {MARKER} head=([0-9a-f]{{40}}) key=(\S+) -->", re.MULTILINE)


@dataclass(frozen=True)
class Comment:
    """One PR conversation comment: who posted it, when, and its text."""

    login: str
    created_at: datetime
    body: str


@dataclass(frozen=True)
class Verdict:
    """A canonical Agent Review verdict comment, as far as the janitor reads it."""

    label: str
    sha: str
    created_at: datetime
    run_id: int | None
    job_id: int | None
    resets: tuple[datetime, ...]
    transient: bool = False
    used: str = ""
    approval_waiting: bool = False
    signed_out: tuple[str, ...] = ()


@dataclass(frozen=True)
class PullRequest:
    """An open PR: its current head, draft flag, labels, conversation comments and submitted reviews.

    ``reviews`` holds only SUBMITTED reviews, each stamped with its ``submitted_at``: a pending review has no
    publication time and is not a verdict anyone can see.
    """

    number: int
    head: str
    draft: bool
    labels: tuple[str, ...]
    comments: tuple[Comment, ...]
    reviews: tuple[Comment, ...] = ()


@dataclass(frozen=True)
class Proof:
    """A verdict showing a reviewer answering again: its PR, its label, the rung and when."""

    number: int
    label: str
    reviewer: str
    created_at: datetime


@dataclass(frozen=True)
class Policy:
    """The knobs of ``review.infra_rerun`` in ``.hstack.yaml``."""

    backoff_minutes: int
    max_attempts: int
    free_call_limit_reruns: int = 0


@dataclass(frozen=True)
class Decision:
    """What the janitor does for one PR, and why; ``run_id``/``job_id``/``key`` are set for a re-run."""

    number: int
    action: str
    reason: str
    run_id: int | None = None
    job_id: int | None = None
    key: str = ""


def parse_time(text: str) -> datetime:
    """An ISO-8601 time as GitHub and the reviewer write it (``Z`` or an offset), as an aware datetime."""
    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if parsed.tzinfo is None:
        raise ValueError(f"time {text!r} carries no zone; expected a trailing Z or an offset")
    return parsed


def iso(moment: datetime) -> str:
    """``moment`` in UTC, to the second, with a trailing ``Z``."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def diagnostics(body: str) -> list[str]:
    """The bullets of the verdict's ``### Reviewer Diagnostics`` section, each without its code-span fence."""
    found: list[str] = []
    inside = False
    for line in body.splitlines():
        if line.startswith("#"):
            inside = line.strip() == _DIAGNOSTICS
        elif inside and line.startswith("- "):
            found.append(line[2:].strip().strip("`").strip())
    return found


def _own_words(line: str) -> str:
    """The runner's own part of ``line``: what it quotes of the reviewer's output says nothing about the rung."""
    return _SAMPLE.split(line, maxsplit=1)[0]


def is_transient(diagnostic: str) -> bool:
    """Whether one rung diagnostic names a failure a re-run after the backoff can clear; unknown text is not. Only the
    runner's own words are read: a durable marker the reviewer merely quoted (a review of this file) says nothing."""
    cause = _own_words(diagnostic)
    return _TRANSIENT.match(cause) is not None and _DURABLE.search(cause) is None


def parse_verdict(comment: Comment) -> Verdict | None:
    """The canonical verdict a trusted comment carries, or ``None`` for any other comment."""
    header = _HEADER.match(comment.body)
    sha = _SHA.search(comment.body)
    if comment.login not in TRUSTED_LOGINS or header is None or sha is None:
        return None
    label = _VERDICT.search(comment.body)
    run = _RUN.search(comment.body)
    used = _USED.search(comment.body)
    found = diagnostics(comment.body)
    return Verdict(
        label=label.group(1) if label else header.group(1),
        sha=sha.group(1),
        created_at=comment.created_at,
        run_id=int(run.group(1)) if run else None,
        job_id=int(run.group(2)) if run and run.group(2) else None,
        resets=tuple(sorted(parse_time(found) for line in comment.body.splitlines()
                            for found in _RESET.findall(_own_words(line)))),
        transient=any(map(is_transient, found)),
        used=used.group(1).strip() if used else "",
        approval_waiting=any(_APPROVAL_NEEDED.match(line) for line in found),
        signed_out=tuple(match[1] for match in map(_SIGNED_OUT.match, map(_own_words, found)) if match),
    )


def is_claude_rung(name: str) -> bool:
    """Whether a rung runs the Claude CLI (``claude``, ``claude2`` ... ``claude5``, ``claude-fallback``).

    Every name starting with ``claude`` counts, so a Claude rung added later is never taken for another reviewer.
    """
    return name.lower().startswith("claude")


def proves_recovery(verdict: Verdict, claude: bool = False) -> bool:
    """Whether a verdict shows a rung answering: not INFRASTRUCTURE, one rung named, a Claude one only if ``claude``."""
    return (verdict.label != INFRASTRUCTURE and _RUNG_NAME.match(verdict.used) is not None
            and (claude or not is_claude_rung(verdict.used)))


def newest_proofs(prs: Sequence[PullRequest], claude: bool = False) -> list[Proof]:
    """For each PR, its newest verdict (any head, comment or review) that proves a recovery."""
    proofs: list[Proof] = []
    for pr in prs:
        verdicts = [verdict for verdict in map(parse_verdict, (*pr.comments, *pr.reviews))
                    if verdict is not None and proves_recovery(verdict, claude)]
        if verdicts:
            newest = max(verdicts, key=lambda verdict: verdict.created_at)
            proofs.append(Proof(pr.number, newest.label, newest.used, newest.created_at))
    return proofs


def proof_for(proofs: Sequence[Proof], number: int) -> Proof | None:
    """The newest proof from a PR other than ``number``: a PR's own verdicts never prove its own recovery."""
    others = [proof for proof in proofs if proof.number != number]
    return max(others, key=lambda proof: proof.created_at) if others else None


def records(pr: PullRequest) -> list[tuple[str, datetime]]:
    """Each attempt the janitor recorded on this PR's CURRENT head: its key and when it was posted.

    Comments only: the janitor posts its record as a comment, never as a review.
    """
    found: list[tuple[str, datetime]] = []
    for comment in pr.comments:
        if comment.login in TRUSTED_LOGINS:
            found.extend((key, comment.created_at) for head, key in _RECORD.findall(comment.body) if head == pr.head)
    return found


def recorded_keys(pr: PullRequest) -> frozenset[str]:
    """The attempt keys the janitor already recorded on this PR's CURRENT head."""
    return frozenset(key for key, _ in records(pr))


def newest_head_verdict(pr: PullRequest) -> Verdict | None:
    """The newest canonical verdict on the PR's current head, from its comments and its submitted reviews.

    The later publication in ``comments + reviews`` order wins a tie.
    """
    publications = (*pr.comments, *pr.reviews)
    verdicts = [v for v in map(parse_verdict, publications) if v is not None and v.sha == pr.head]
    return max(reversed(verdicts), key=lambda verdict: verdict.created_at) if verdicts else None


def hold_reason(pr: PullRequest) -> str | None:
    """Why a person holds this PR (draft or a hold label), or ``None``."""
    if pr.draft:
        return "draft"
    held = sorted(HOLD_LABELS.intersection(pr.labels))
    return f"held by label {held[0]}" if held else None


def schedule(verdict: Verdict, keys: frozenset[str], policy: Policy) -> tuple[datetime, str]:
    """When the verdict is due, and the key that records its attempt.

    The earliest named reset this head was not already re-run for: a used reset must not hide a later unused
    one behind the backoff, which could spend the remaining attempts before that reviewer is back. A verdict
    naming a transient rung failure is due at its backoff instead, when that comes first and was not used, and
    while it leaves one attempt for that reset: a chain of transient re-runs never spends the last one.
    """
    backoff = verdict.created_at + timedelta(minutes=policy.backoff_minutes), f"backoff:{iso(verdict.created_at)}"
    unused = [(moment, f"reset:{iso(moment)}") for moment in verdict.resets if f"reset:{iso(moment)}" not in keys]
    if not unused:
        return backoff
    spare = len(keys) < policy.max_attempts - 1
    if verdict.transient and spare and backoff[1] not in keys and backoff[0] < unused[0][0]:
        return backoff
    return unused[0]


def _head_verdict(pr: PullRequest) -> Verdict | Decision:
    """The INFRASTRUCTURE verdict the janitor may act on, or the SKIP that says why there is none."""
    held = hold_reason(pr)
    if held is not None:
        return Decision(pr.number, SKIP, held)
    verdict = newest_head_verdict(pr)
    if verdict is None:
        return Decision(pr.number, SKIP, f"no Agent Review verdict on head {pr.head[:12]}")
    if verdict.label != INFRASTRUCTURE:
        return Decision(pr.number, SKIP, f"the newest verdict on head {pr.head[:12]} is {verdict.label}")
    return verdict


def approval_wait(pr: PullRequest, verdict: Verdict, keys: frozenset[str], policy: Policy,
                  proof: Proof | None) -> Decision | None:
    """The decision for a verdict waiting for a founders' approval, or ``None`` to apply the common rules.

    Due at once, under its ``recovery:`` key, when ``proof`` (another PR's verdict) is newer than it. Without
    proof it keeps a named reset or a transient rung's backoff, and otherwise waits: a blind backoff re-run
    would spend one of ``max_attempts`` and leave none for the moment a reviewer really answers again.
    """
    key = f"{RECOVERY}{iso(verdict.created_at)}"
    if proof is not None and proof.created_at > verdict.created_at and key not in keys:
        return Decision(pr.number, RERUN, f"recovery proven: PR #{proof.number} got a {proof.label} verdict from "
                                          f"`{proof.reviewer}` at {iso(proof.created_at)}", verdict.run_id,
                        verdict.job_id, key)
    if verdict.transient or schedule(verdict, keys, policy)[1].startswith("reset:"):
        return None
    return Decision(pr.number, WAIT, "a Claude rung waits for a founders' approval (CLAUDE-REVIEW-APPROVAL-NEEDED) "
                                     "and no other rung failure clears by itself: due when another PR shows a "
                                     "non-Claude reviewer answering again, or through the approval relay")


def decide(pr: PullRequest, policy: Policy, now: datetime, proof: Proof | None = None) -> Decision:
    """The janitor's one decision for ``pr`` at ``now``; ``proof`` is the newest recovery seen on another PR."""
    verdict = _head_verdict(pr)
    if isinstance(verdict, Decision):
        return verdict
    keys = recorded_keys(pr)
    if len(keys) >= policy.max_attempts:
        return Decision(pr.number, SKIP, f"head {pr.head[:12]} already had {len(keys)} re-runs "
                                         f"(max_attempts {policy.max_attempts}); a person looks at the runner")
    answered = [key for key, at in records(pr) if at >= verdict.created_at]
    if answered:
        return Decision(pr.number, SKIP, f"already re-ran for {answered[-1]}; waiting for that run's verdict")
    waiting = approval_wait(pr, verdict, keys, policy, proof) if verdict.approval_waiting else None
    if waiting is not None:
        return waiting
    due, key = schedule(verdict, keys, policy)
    if key in keys:
        return Decision(pr.number, SKIP, f"already re-ran for {key}; waiting for that run's verdict")
    if now < due:
        return Decision(pr.number, WAIT, f"due at {iso(due)} ({key})")
    return Decision(pr.number, RERUN, f"due since {iso(due)} ({key})", verdict.run_id, verdict.job_id, key)


def rerun_args(repo: str, decision: Decision) -> list[str]:
    """The ``gh`` arguments that re-run exactly the verdict's job, and nothing else."""
    if decision.action != RERUN or decision.run_id is None or decision.job_id is None:
        raise ValueError(f"PR #{decision.number}: no job to re-run in decision {decision!r}")
    return ["run", "rerun", "--job", str(decision.job_id), "--repo", repo]


def record_body(head: str, decision: Decision, attempt: int, policy: Policy, rerun: list[str]) -> str:
    """The PR comment that records one attempt; the next tick reads its marker line back.

    ``rerun`` is the exact argv the tick runs (``rerun_args``), shown verbatim after ``gh`` so the command
    in the comment carries ``--repo`` and works from any directory (hstack#6139 section #6260)."""
    return (
        f"<!-- {MARKER} head={head} key={decision.key} -->\n"
        f"Agent Review re-run {attempt} of at most {policy.max_attempts} on head `{head[:12]}`: the newest "
        f"verdict is INFRASTRUCTURE and its retry is {decision.reason}, so the janitor re-runs job "
        f"{decision.job_id} of run {decision.run_id} (`gh {' '.join(rerun)}`; "
        "hstack#5392). Nothing else was re-run, pushed or dispatched.\n"
    )
