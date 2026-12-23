#!/usr/bin/env python3
"""The urgent lane's post-merge review: every lane merge is reviewed, and its findings are acted on at once.

Danger plan row H3 (founders' decision 2026-12-17). A lane merge lands before its Agent Review verdict
(row H2), so its review runs after the merge: ``urgent_lane.py settle`` dispatches it on the merged PR
(``urgent_lane_audit``). ``tick`` then reads each lane merge of the last 7 days from the lane ledger:

* no ``review_dispatched`` line: the review is dispatched again (a failed dispatch at settle); a dispatch
  that fails again is reported (exit 2) and the verdict below is still read;
* the newest Agent Review verdict naming the merged head is a ``review_verdict`` line (an
  INFRASTRUCTURE verdict is no verdict; a malformed one is an error, never a pass);
* each HIGH or MEDIUM opens ONE follow-up issue at once, never a deferral, and starts a fixer through
  ``merge.urgent_lane.fixer_hook`` (the consumer decides who fixes): ``followup`` and ``fixer`` lines.
  No hook configured: the follow-up is still opened and ``tick`` exits 3, naming it;
* a DESIGN_CONFLICT posts ``USER DECISION REQUIRED:`` on the PR and closes the lane for that incident
  (``lane_closed``): ``urgent_lane_ledger.cap_refusal`` refuses every lane admission and reservation of
  the incident until a top-level ``DECIDED:`` comment newer than the closure, by a writer of the
  repository, answers it on the PR; the next tick reads it (``lane_reopened``). A NEW conflict recorded
  after a reopening closes the lane again and posts its own decision request.

Every write is recorded once, so a tick is safe to repeat. ``dispatch --pr <n>`` dispatches the review
of a lane merge again by hand. The check-platform board grades the same ledger (``urgent_lane_reviews``):
no verdict 2 h after a lane merge is FAIL, 6 h after it DANGER. A repository without a
``merge.urgent_lane`` block has no lane merge to review. Exit codes: 0 done, 2 an unreadable fact or a
failed write (each named), 3 a follow-up waits for a fixer the config does not name.
"""

from __future__ import annotations

import argparse
import functools
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _own_pr_review_state_parse as parse  # noqa: E402
import urgent_lane_audit as audit  # noqa: E402
import urgent_lane_facts as facts  # noqa: E402
import urgent_lane_ledger as ledger  # noqa: E402

#: The board and the tick read the lane merges of this window (founders' decision 2026-12-17: 7 days).
WINDOW = timedelta(days=7)
#: The author associations a writer of the repository carries. They only narrow who is asked: a read-only organization
#: MEMBER carries one too, so the collaborator permission decides (:func:`writer`).
DECIDERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
#: The reviewer's own bot: its ``## Agent Review`` is a verdict with no lookup; its ``DECIDED:`` is never a decision.
REVIEW_BOTS = frozenset(parse._TRUSTED_AGENT_REVIEW_LOGINS)
Permission = Callable[[str], str]
FIXER_TIMEOUT_SECONDS = 600
EXIT_ERROR, EXIT_NO_FIXER = 2, 3
ERRORS = (facts.FactError, ledger.LedgerError, OSError, ValueError, subprocess.TimeoutExpired)


@dataclass(frozen=True)
class Verdict:
    """The severity counts of the Agent Review verdict that names a lane merge's head."""

    label: str
    high: int
    medium: int
    design_conflict: int
    url: str

    def fields(self) -> dict[str, object]:
        return {"label": self.label, "high": self.high, "medium": self.medium,
                "design_conflict": self.design_conflict, "verdict_url": self.url}


@dataclass
class LaneMerge:
    """One lane merge (its ``merged`` ledger line) and the newest review event of each kind recorded for it."""

    id: str
    repo: str
    pr: int
    head: str
    row: str
    incident: str
    merged_at: datetime
    events: dict[str, dict[str, object]] = field(default_factory=dict)
    #: The newest recorded verdict with a DESIGN_CONFLICT: it keeps the lane closed even after a later verdict.
    conflict: dict[str, object] | None = None

    def add(self, event: dict[str, object]) -> None:
        if event["event"] == "review_verdict" and event.get("design_conflict"):
            # A new conflict is a new closure, as ``urgent_lane_ledger.open_closures`` replays it: the earlier
            # closure and its reopening answer nothing about it, so it posts its own USER DECISION REQUIRED:.
            self.events.pop("lane_closed", None)
            self.events.pop("lane_reopened", None)
            self.conflict = event
        self.events[str(event["event"])] = event

    def fields(self) -> dict[str, object]:
        return {"id": self.id, "repo": self.repo, "pr": self.pr, "head": self.head, "row": self.row,
                "incident": self.incident}

    def verdict(self) -> Verdict | None:
        """The newest verdict a ``review_verdict`` line recorded, if any."""
        return self.verdict_of(self.events.get("review_verdict"))

    def verdict_of(self, line: dict[str, object] | None) -> Verdict | None:
        if line is None:
            return None
        high, medium, conflict = (line.get(key) for key in ("high", "medium", "design_conflict"))
        if type(high) is not int or type(medium) is not int or type(conflict) is not int:
            raise ledger.LedgerError(f"review_verdict of lane merge {self.id}: counts {high!r}, {medium!r}, "
                                     f"{conflict!r} are not integers")
        return Verdict(str(line.get("label")), high, medium, conflict, str(line.get("verdict_url")))

    def closed(self) -> bool:
        """A DESIGN_CONFLICT closed the lane for this merge's incident, and no ``DECIDED:`` answered it yet."""
        conflicted = self.conflict is not None or "lane_closed" in self.events
        return conflicted and "lane_reopened" not in self.events


def _merge_of(event: dict[str, object]) -> LaneMerge:
    pr, head = event.get("pr"), event.get("head")
    if type(pr) is not int or not isinstance(head, str) or not isinstance(event.get("id"), str):
        raise ledger.LedgerError(f"merged line {event.get('id')!r}: pr {pr!r} / head {head!r} / id are malformed")
    return LaneMerge(str(event["id"]), str(event.get("repo")), pr, head, str(event.get("row")),
                     str(event.get("incident")), datetime.fromisoformat(str(event["ts"])))


def lane_merges(events: list[dict[str, object]], now: datetime) -> list[LaneMerge]:
    """The lane merges of the last :data:`WINDOW`, plus any older one whose closure is still open, oldest first."""
    merges = {str(e.get("id")): _merge_of(e) for e in events if e.get("event") == "merged"}
    for event in events:
        merge = merges.get(str(event.get("id")))
        if merge is not None and event.get("event") in ledger.REVIEW_EVENTS:
            merge.add(event)
    kept = [m for m in merges.values() if now - m.merged_at <= WINDOW or m.closed()]
    return sorted(kept, key=lambda merge: merge.merged_at)


def _login(comment: dict[str, object]) -> str:
    user = comment.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else ""


def writer(comment: dict[str, object], permission: Permission) -> bool:
    """A human whose collaborator permission writes to the repository (admin, maintain or write), never by association
    alone; the reviewer bot is no human writer. A lookup that fails raises, never counts as trusted."""
    login = _login(comment)
    if comment.get("author_association") not in DECIDERS or login in REVIEW_BOTS:
        return False
    if not login:
        raise facts.FactError(f"comment {comment.get('html_url')!r} names no author login: its permission is unknown")
    return permission(login) in facts.WRITE_PERMISSIONS


def trusted_author(comment: dict[str, object], permission: Permission) -> bool:
    """The reviewer's own bot, or a writer of the repository: anyone else's ``## Agent Review`` is no verdict."""
    return _login(comment) in REVIEW_BOTS or writer(comment, permission)


def _verdict_of(comment: object, head: str, permission: Permission) -> Verdict | None:
    body = comment.get("body") if isinstance(comment, dict) else None
    if not isinstance(comment, dict) or not isinstance(body, str) or not facts.REVIEW_TITLE_RE.match(body.lstrip()):
        return None
    if not any(head.startswith(sha) for sha in facts.VERDICT_SHA_RE.findall(body)):
        return None
    if not trusted_author(comment, permission):  # asked last: only a verdict naming the head costs a lookup
        return None
    label = parse._verdict_label(body).strip("*").upper()
    if label == "INFRASTRUCTURE" or parse._INFRASTRUCTURE_TITLE_RE.match(body.lstrip()):
        return None
    counts = parse._structured_current_review_counts(body, head)  # a malformed verdict raises ValueError
    url = str(comment.get("html_url") or "")
    return Verdict(label, counts["high"], counts["medium"], counts["design_conflict"], url)


def head_verdict(comments: list[object], head: str, permission: Permission) -> Verdict | None:
    """The newest trusted Agent Review verdict naming ``head`` (comments oldest first, as GitHub lists them).

    Read newest first: a malformed newest verdict raises, but an older malformed one never hides a newer review.
    """
    for comment in reversed(comments):
        verdict = _verdict_of(comment, head, permission)
        if verdict is not None:
            return verdict
    return None


def decided_after(comments: list[object], since: datetime, permission: Permission) -> str | None:
    """The URL of the first top-level ``DECIDED:`` comment newer than ``since`` by a writer of the repository."""
    for comment in comments:
        body = comment.get("body") if isinstance(comment, dict) else None
        created = comment.get("created_at") if isinstance(comment, dict) else None
        if not isinstance(comment, dict) or not isinstance(body, str) or not isinstance(created, str):
            continue
        if body.lstrip().startswith("DECIDED:") and datetime.fromisoformat(created.replace("Z", "+00:00")) > since:
            if writer(comment, permission):
                return str(comment.get("html_url") or "")
    return None


def pr_comments(repo: str, pr: int) -> list[object]:
    """Every issue comment of the PR, oldest first."""
    raw = facts.run(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr}/comments?per_page=100"])
    pages = json.loads(raw or "[]")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise facts.FactError(f"the comments of {repo} PR #{pr} are not a list of pages")
    return [item for page in pages for item in page]


@dataclass
class Tick:
    """One pass over the lane merges: the config, the checkout and a scratch file for comment bodies."""

    knobs: facts.Knobs
    root: Path
    scratch: Path
    problems: list[str] = field(default_factory=list)
    #: One permission reader per repository for the whole tick, so each author is asked once.
    readers: dict[str, Permission] = field(default_factory=dict)

    def permission(self, repo: str) -> Permission:
        if repo not in self.readers:
            self.readers[repo] = facts.permission_reader(repo)
        return self.readers[repo]

    def record(self, merge: LaneMerge, event: str, extra: dict[str, object]) -> None:
        fields = {**merge.fields(), **extra}
        ledger.record(self.knobs.ledger, event, fields)
        merge.add({**fields, "event": event, "ts": datetime.now(UTC).isoformat()})

    def dispatch(self, merge: LaneMerge, *, again: bool = False) -> None:
        """Dispatch the review of ``merge`` on the repository's default branch, the lane's only base; under the
        dispatch lock, one settle or an earlier tick already recorded is not repeated unless ``again``."""
        branch = facts.run(["gh", "api", f"repos/{merge.repo}", "--jq", ".default_branch"]).strip()
        review = audit.ReviewDispatch(merge.repo, merge.pr, branch, self.knobs.review_workflow, self.knobs.ledger,
                                      merge.fields())
        review.dispatch(again=again)
        merge.events["review_dispatched"] = {"id": merge.id}
        print(f"URGENT-LANE REVIEW: PR #{merge.pr}: {review.line}")

    def handle(self, merge: LaneMerge) -> None:
        """Act on the verdict on the PR; the dispatch retry runs apart (:func:`_tick_all`), so it never blocks this.

        Its parts fail apart, raised together at the end: unreadable comments or an unreadable newer verdict (malformed,
        a failed permission lookup) still leave the recorded one acted on, and a failed decision never skips the
        follow-up. With no comments read the lane never reopens: no ``DECIDED:`` was seen.
        """
        permission, failures = self.permission(merge.repo), list[str]()
        comments = _attempt(failures, "the PR's comments", functools.partial(pr_comments, merge.repo, merge.pr)) or []
        fresh = _attempt(failures, "the verdict on the PR", functools.partial(head_verdict, comments, merge.head,
                                                                               permission))
        recorded = merge.verdict()
        verdict = fresh or recorded  # a newer verdict (a review dispatched again) supersedes the recorded one
        if fresh is not None and fresh != recorded:
            self.record(merge, "review_verdict", fresh.fields())
        conflict = merge.verdict_of(merge.conflict)
        if conflict is not None:  # first, so a slow fixer never delays it; apart, so neither failure skips the other
            _attempt(failures, f"decision for {conflict.url}",
                     functools.partial(self.close_or_reopen, merge, conflict, comments, permission))
        if verdict is not None and verdict.high + verdict.medium:
            _attempt(failures, f"follow-up for {verdict.url}", functools.partial(self.follow_up, merge, verdict))
        if failures:
            raise facts.FactError(" | ".join(failures))

    def follow_up(self, merge: LaneMerge, verdict: Verdict) -> None:
        """ONE follow-up issue per verdict with findings, then its fixer; each recorded once."""
        followup = merge.events.get("followup", {})
        issue = str(followup.get("issue") or "") if followup.get("verdict_url") == verdict.url else ""
        if not issue:
            self.scratch.write_text(audit.followup_body(merge, verdict), encoding="utf-8")
            title = (f"Urgent-lane follow-up: fix the {verdict.high} HIGH and {verdict.medium} MEDIUM finding(s) "
                     f"of the post-merge review of PR #{merge.pr}")
            out = facts.run(["gh", "issue", "create", "--repo", merge.repo, "--title", title,
                             "--body-file", str(self.scratch)])
            issue = out.strip().splitlines()[-1] if out.strip() else ""
            if not issue.startswith("https://"):
                raise facts.FactError(f"gh issue create for PR #{merge.pr} printed no issue URL: {out[:200]!r}")
            self.record(merge, "followup", {"issue": issue, "verdict_url": verdict.url})
        if merge.events.get("fixer", {}).get("issue") != issue:
            self.start_fixer(merge, verdict, issue)

    def start_fixer(self, merge: LaneMerge, verdict: Verdict, issue: str) -> None:
        hook = self.knobs.fixer_hook
        if not hook:
            self.problems.append(f"PR #{merge.pr}: follow-up {issue} has no fixer: merge.urgent_lane.fixer_hook is "
                                 "unset, so hand it to a fixer by hand and set the knob")
            return
        script = facts.trusted_script(self.root, hook, "the checkout")
        argv = [sys.executable, "-I", "-B", str(script)] if hook.endswith(".py") else ["bash", str(script)]
        args = [str(merge.pr), merge.head, merge.row, merge.incident, issue, verdict.url]
        proc = subprocess.run([*argv, *args], cwd=self.root, capture_output=True, text=True, check=False,
                              timeout=FIXER_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            raise facts.FactError(f"fixer hook {hook} exited {proc.returncode} for follow-up {issue}: "
                                  f"{(proc.stderr or proc.stdout).strip()[-300:]}")
        self.record(merge, "fixer", {"hook": hook, "issue": issue})

    def close_or_reopen(self, merge: LaneMerge, verdict: Verdict, comments: list[object],
                        permission: Permission) -> None:
        """Close the lane for the incident once; reopen it when a writer's ``DECIDED:`` newer than the closure
        answers."""
        closed = merge.events.get("lane_closed")
        if closed is None:
            self.scratch.write_text(audit.decision_body(merge, verdict), encoding="utf-8")
            out = facts.run(["gh", "pr", "comment", str(merge.pr), "--repo", merge.repo,
                             "--body-file", str(self.scratch)])
            self.record(merge, "lane_closed", {"comment": out.strip() or f"PR #{merge.pr}"})
            return
        if "lane_reopened" in merge.events:
            return
        decided = decided_after(comments, datetime.fromisoformat(str(closed.get("ts"))), permission)
        if decided is not None:
            self.record(merge, "lane_reopened", {"decided": decided})


def read_merges(root: Path, now: datetime, home: Path) -> tuple[facts.Knobs | None, list[LaneMerge]]:
    """The review knobs of the checkout's ``.hstack.yaml`` and the lane merges its ledger records."""
    knobs = facts.review_knobs(facts.tree_file(root, ".hstack.yaml"), f"{root}/.hstack.yaml", home)
    if knobs is None:
        return None, []
    return knobs, lane_merges(ledger.read_events(knobs.ledger), now)


def _attempt[T](failures: list[str], name: str, act: Callable[[], T]) -> T | None:
    """Run one action and return its result; its failure is named in ``failures`` and never skips what follows."""
    try:
        return act()
    except ERRORS as exc:
        failures.append(f"{name}: {type(exc).__name__}: {exc}")
        return None


def _each(merges: list[LaneMerge], act: Callable[[LaneMerge], None]) -> list[str]:
    failures: list[str] = []
    for merge in merges:
        _attempt(failures, f"PR #{merge.pr}", functools.partial(act, merge))
    return failures


def _tick_all(tick: Tick, merges: list[LaneMerge]) -> list[str]:
    """Dispatch again the reviews settle failed to dispatch, then read every verdict: a dispatch that keeps
    failing is reported on its own and never stops a verdict already on the PR from being acted on."""
    failures = _each([merge for merge in merges if "review_dispatched" not in merge.events], tick.dispatch)
    return failures + _each(merges, tick.handle)


def run(command: str, root: Path, pr: int | None, scratch: Path) -> int:
    knobs, _ = read_merges(root, datetime.now(UTC), Path.home())
    if knobs is None:
        print(f"urgent_lane_review: {root}/.hstack.yaml has no merge.urgent_lane block; no lane merge to review")
        return 0
    tick = Tick(knobs, root, scratch)
    # One tick at a time per ledger, deciding from a ledger read INSIDE the lock, so two overlapping ticks never
    # open the same follow-up twice; a lock of its own, so lane reservations never wait on GitHub or a fixer.
    with ledger.locked(knobs.ledger.with_name(knobs.ledger.name + ".review")):
        merges = lane_merges(ledger.read_events(knobs.ledger), datetime.now(UTC))
        if command == "dispatch":
            merges = [merge for merge in merges if merge.pr == pr][-1:]
            if not merges:
                raise facts.FactError(f"no lane merge of PR #{pr} in the ledger {knobs.ledger} (7 days, or closed)")
        by_hand = functools.partial(tick.dispatch, again=True)  # dispatch --pr: again, even after a recorded one
        failures = _each(merges, by_hand) if command == "dispatch" else _tick_all(tick, merges)
    for line in failures + tick.problems:
        print(f"URGENT-LANE REVIEW {'ERROR' if line in failures else 'NO FIXER'}: {line}", file=sys.stderr)
    return EXIT_ERROR if failures else EXIT_NO_FIXER if tick.problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("command", choices=("tick", "dispatch"))
    parser.add_argument("--repo-root", default=str(Path(__file__).absolute().parents[1]),
                        help="the checkout whose .hstack.yaml names the ledger and the hooks (default: this one)")
    parser.add_argument("--pr", type=int, help="dispatch: the lane-merged PR to review again")
    parser.add_argument("--scratch", help="a file for comment bodies (default: <ledger>.review-body.md)")
    args = parser.parse_args(argv)
    if args.command == "dispatch" and args.pr is None:
        print("urgent_lane_review: dispatch needs --pr", file=sys.stderr)
        return EXIT_ERROR
    root = Path(args.repo_root).resolve()
    try:
        scratch = Path(args.scratch) if args.scratch else _default_scratch(root)
        return run(args.command, root, args.pr, scratch)
    except ERRORS as exc:
        print(f"URGENT-LANE REVIEW ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


def _default_scratch(root: Path) -> Path:
    knobs = facts.review_knobs(facts.tree_file(root, ".hstack.yaml"), f"{root}/.hstack.yaml", Path.home())
    target = knobs.ledger if knobs is not None else root / ".urgent-lane-ledger"
    return target.with_name(target.name + ".review-body.md")


if __name__ == "__main__":
    raise SystemExit(main())
