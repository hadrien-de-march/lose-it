#!/usr/bin/env python3
"""Re-stamp the EXISTING deferred-MEDIUM tracker for a REPEAT deferral round.

Operator ruling 2026-09-08. A second medium-only review round on a parent PR
used to make ``scripts/own_pr_review_state.py`` tell the caller to STOP and
escalate with a ``USER DECISION REQUIRED`` cycle table. That escalation is
RETIRED: a repeat round is ordinary and the operator is not its mechanism. The
round RE-STAMPS the tracker the FIRST round opened — ``**Source SHA:**`` moves
to the new head, the findings are APPENDED under a fresh ``## Round <k> —
<head>`` section — then a fresh cross-link goes on the parent, which merges.

WHY re-stamp rather than file a second tracker: a second tracker for one
deferral is exactly the duplicate the tracking-issue idempotency gate refuses,
and the first round's tracker already carries the earlier rounds' findings,
which a fresh filing would silently drop.

WHY APPEND rather than REWRITE: every round's findings are still owed. The
daemon's reuse path (``_refresh_tracking_issue``) rewrites a reused tracker
wholesale because there the old body describes a deferral that never landed;
here every earlier round DID land, so a rewrite retires unresolved findings.

WHY exactly ONE ``**Source SHA:**`` stamp lives in the body: it is the gate's
key, matched against the parent's CURRENT head, so round sections carry their
head in the ``## Round`` heading instead.

This module is the I/O half. Every REFUSAL — the argument shapes, the round
BUDGET, the tracker gates and the body rewrite — lives in
``scripts/deferral_restamp_gates.py``, and everything read out of the parent's
own review payload — its CURRENT head and its CURRENT verdict — lives in
``scripts/deferral_restamp_verdict.py``. Both run BEFORE either write.

Usage: ``deferral_restamp.py --pr <n> --head <full-40-hex-sha> [--issue <n>]``.

Exit codes:

* ``0`` — re-stamped; the tracker issue number is printed on stdout.
* ``3`` — the tracker is UNUSABLE or ABSENT: no prior cross-link carried a
  parseable issue number (and no ``--issue`` was given), it is not ``OPEN``, it
  lacks the ``deferred-medium`` label, or its body carries no / more than one
  stamp. A REFUSAL naming the observed value, not a crash.
* ``4`` — the parent has SPENT its deferral rounds (``defer_round`` has reached
  ``own_pr_review_state.py``'s budget, or it already reports
  ``medium_only_fix_in_parent``). Fix the MEDIUMs in the parent in ONE batched
  push; do not defer again, and do not escalate. Enforced on the ``--issue``
  path too — naming a tracker does not buy a round.
* ``6`` — the parent's CURRENT-head verdict is NOT a medium-only deferral
  (``design_conflict``, ``high_findings``, ``medium_only_in_followup``,
  ``no_review``, ``clean_pass``, or any state this tool has no remedy for), so
  no deferral artifact may be written for it. Checked from the classifier STATE
  and again from the verdict BODY whose findings would be copied, both before
  either write.
* ``5`` — ``--head`` is NOT the parent's current head. Re-stamping would move
  the tracker's stamp BACKWARDS onto a head the PR has left behind. Enforced on
  the ``--issue`` path too, and BEFORE either write.
* ``1`` — could not be completed: bad arguments, a failing ``gh`` call,
  unparseable JSON, no findings, or a tracker that belongs to ANOTHER parent.
  Fail CLOSED: never invent a finding, never write to a foreign tracker, never
  post a first line the gate cannot recognise.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
# ``codex_own_pr`` is a package beside this file, not an installed distribution,
# so the defer producer's own ``from codex_own_pr._gh_cli`` needs this on the path.
sys.path.insert(0, str(_SCRIPTS_DIR))

from _deferral_theme_map import ThemeMapError, TrackerPolicy, read_policy, theme_of  # noqa: E402 — same bootstrap
from _deferral_theme_sections import (  # noqa: E402 — same sys.path bootstrap
    ThemeSectionError,
    counted_sections,
    is_theme_tracker,
    render_section,
)
from _own_pr_review_state_policy import (  # noqa: E402 — same sys.path bootstrap
    ReviewKnobError,
    read_review_grades_originals,
)
from codex_own_pr._gh_cli import gh_executable  # noqa: E402 — needs the path above
from deferral_restamp_gates import (  # noqa: E402 — same sys.path bootstrap
    NotDeferrableError,
    RestampError,
    RoundBudgetExceededError,
    TrackerIssue,
    TrackerUnusableError,
    load_script_module,
    require_usable_tracker,
    restamped_body,
    validate_arguments,
)
from deferral_restamp_policy import (  # noqa: E402 — same sys.path bootstrap
    ClassifierState,
    parse_classifier_state,
    require_medium_only_eligibility,
    require_round_budget,
    resolve_issue_number,
)
from deferral_restamp_verdict import (  # noqa: E402 — same sys.path bootstrap
    PR_DATA_FIELDS,
    HeadNotCurrentError,
    findings_block,
    require_current_head,
    verdict_body,
)

#: The first line the merge gate recognises. Asserted BEFORE anything is posted.
_DEFER_FIRST_LINE_RE = re.compile(r"^MEDIUMs deferred to issue #\d+$")

_CLI_DESCRIPTION = (
    "Re-stamp the EXISTING deferred-MEDIUM tracker for a REPEAT medium-only "
    "deferral round: move its **Source SHA:** to the new head, append this "
    "round's findings under a new '## Round <k>' section, post a fresh "
    "cross-link comment on the parent (operator ruling 2026-09-08)."
)
_CLI_EPILOG = (
    "Exit codes: 0 re-stamped (issue number on stdout); 3 the tracker is unusable "
    "or absent — no parseable prior cross-link, not OPEN, missing the "
    "deferred-medium label, or no/multiple **Source SHA:** stamps — so file a "
    "FRESH tracker; 4 the parent has SPENT its deferral rounds, so fix the "
    "MEDIUMs in the parent in ONE batched push (--issue does not buy a round); "
    "5 --head is not the parent's CURRENT head, so re-read it and re-run; "
    "6 the current-head verdict is NOT a medium-only deferral (DESIGN_CONFLICT, "
    "HIGH, a follow-up head, no review, or a clean pass), so no deferral "
    "artifact may be written for it; "
    "1 could not be completed (bad args, gh failure, bad JSON, no findings, or a "
    "tracker belonging to another parent)."
)

# The FIRST-ROUND producer, loaded by path so its cross-link comment builder is
# REUSED rather than re-implemented. ``load_script_module`` is idempotent per
# name, so this is the SAME instance ``deferral_restamp_verdict`` reads the
# findings extractor and the mode specs from — one producer, one answer.
_DEFER = load_script_module(
    "_restamp_daemon_orchestrate_defer", "codex_own_pr/_daemon_orchestrate_defer.py"
)


def run_gh(gh_args: list[str]) -> str:
    """One ``gh`` invocation via ``gh_executable()`` (the shared REST-quota gate), raising on any non-zero exit."""
    cmd = [gh_executable(), *gh_args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RestampError(
            f"`{' '.join(cmd)}` exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()}"
        )
    return proc.stdout


def classifier_state(*, parent_pr: int, repo: str) -> ClassifierState:
    """``own_pr_review_state.py --json`` for the parent, in ONE invocation: the round count, the state and the
    tracker numbers describe ONE moment, and the BUDGET is read on every path, ``--issue`` included."""
    script = str(_SCRIPTS_DIR / "own_pr_review_state.py")
    cmd = [sys.executable, script, str(parent_pr), "--json", "--repo", repo]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RestampError(
            f"`{' '.join(cmd)}` exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()}"
        )
    return parse_classifier_state(proc.stdout, parent_pr=parent_pr)


def fetch_issue(*, repo: str, number: int) -> TrackerIssue:
    """One tracker issue, as GitHub reports it right now."""
    fields = "number,state,labels,body,title"
    raw = run_gh(["issue", "view", str(number), "--repo", repo, "--json", fields])
    try:
        payload: object = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise RestampError(f"`gh issue view {number}` output is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RestampError(f"issue #{number} is not a JSON object: {payload!r}")
    raw_labels: object = payload.get("labels") or []
    rows = raw_labels if isinstance(raw_labels, list) else []
    names = (str(r.get("name") or "") for r in rows if isinstance(r, dict))
    return TrackerIssue(
        number=number,
        state=str(payload.get("state") or "").upper(),
        title=str(payload.get("title") or ""),
        body=str(payload.get("body") or ""),
        labels=tuple(names),
    )


def fetch_pr_data(*, repo: str, parent_pr: int) -> dict[str, object]:
    """The parent's review payload, head AND verdict in ONE ``gh pr view``, so both describe one moment (two
    calls could prove a head, then read a verdict published for the next one). The fields and parsers come
    from ``deferral_restamp_verdict``, which takes them from ``own_pr_review_state.py``, the round's router."""
    raw = run_gh(
        ["pr", "view", str(parent_pr), "--repo", repo, "--json", PR_DATA_FIELDS]
    )
    try:
        payload: object = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise RestampError(
            f"`gh pr view {parent_pr}` output is not JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise RestampError(f"PR #{parent_pr} is not a JSON object: {payload!r}")
    return {str(key): value for key, value in payload.items()}


def _gh_with_body_file(gh_args: list[str], body: str, label: str) -> str:
    """Run ``gh`` with ``--body-file`` so a long body never rides on argv."""
    with tempfile.TemporaryDirectory(prefix="deferral-restamp-") as tmp:
        path = Path(tmp) / f"{label}.md"
        path.write_text(body, encoding="utf-8")
        return run_gh([*gh_args, "--body-file", str(path)])


def build_crosslink_comment(*, issue_number: int, head: str, block: str) -> str:
    """The parent cross-link comment, built by the daemon's own ``build_defer_comment_body`` so the first line
    and the stamp never drift from what the gate matches; the assertion is the belt."""
    body = str(
        _DEFER.build_defer_comment_body(
            spec=_DEFER._MODE_SPECS["medium-only"],
            issue_number=issue_number,
            current_head=head,
            findings_block=block,
            deferrer_phrase=(
                "Re-stamped onto the existing tracker by "
                "`scripts/deferral_restamp.py` for a repeat medium-only deferral "
                "round (operator ruling 2026-09-08)."
            ),
        )
    )
    first_line = body.splitlines()[0] if body else ""
    if not _DEFER_FIRST_LINE_RE.match(first_line):
        raise RestampError(
            "the shared defer-comment builder produced a first line the merge gate "
            f"cannot recognise: {first_line!r} (expected {_DEFER_FIRST_LINE_RE.pattern}"
            "). Not posting it: the parent would read as deferred while it is not."
        )
    return body


def post_crosslink_comment(*, repo: str, parent_pr: int, body: str) -> None:
    """Post the cross-link on the parent, proving the comment exists."""
    out = _gh_with_body_file(
        ["pr", "comment", str(parent_pr), "--repo", repo], body, "comment"
    )
    if "github.com" not in out:
        raise RestampError(
            f"the cross-link on PR #{parent_pr} was not created: `gh pr comment` "
            f"returned no URL: {out[:200]!r}. The tracker IS re-stamped — post it."
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=_CLI_DESCRIPTION, epilog=_CLI_EPILOG)
    parser.add_argument("--pr", type=int, required=True, help="parent PR number")
    parser.add_argument("--head", required=True, help="parent head SHA (40 hex)")
    parser.add_argument(
        "--issue", type=int, default=None, help="tracker to re-stamp; skips lookup"
    )
    parser.add_argument("--repo", default="", help="owner/name (default: current)")
    return parser


def _restamp(*, parent_pr: int, repo: str, head: str, override: int | None) -> int:
    # ORDER IS THE POINT: everything that can REFUSE runs before anything is WRITTEN, so a missing verdict
    # cannot leave a half-re-stamped tracker whose Source SHA points at a head with no recorded findings.
    # The classifier is read FIRST on EVERY path (an --issue override changes WHICH tracker, never WHETHER a
    # round may be taken), and --head is PROVEN against the live head before any tracker is read (an older
    # SHA used to move the stamp BACKWARDS). ELIGIBILITY ("is this a medium-only deferral at all?") runs
    # before the BUDGET ("may another round be taken?"): a DESIGN_CONFLICT-plus-MEDIUM verdict was re-stamped
    # with the conflict dropped, and a spent design_conflict parent was told to fix in the parent (exit 4).
    # ``medium_only_fix_in_parent`` passes THROUGH eligibility to reach exit 4 with its prior trackers named;
    # the verdict BODY is checked again in ``findings_block``, against the bytes that would be copied.
    classifier = classifier_state(parent_pr=parent_pr, repo=repo)
    require_medium_only_eligibility(classifier, parent_pr=parent_pr)
    require_round_budget(classifier, parent_pr=parent_pr)
    pr_data = fetch_pr_data(repo=repo, parent_pr=parent_pr)
    require_current_head(pr_data, parent_pr=parent_pr, head=head)
    number = resolve_issue_number(classifier, parent_pr=parent_pr, override=override)
    issue = fetch_issue(repo=repo, number=number)
    policy = _theme_policy(issue, pr_data=pr_data, parent_pr=parent_pr)
    if policy is None:
        require_usable_tracker(issue, parent_pr=parent_pr, repo=repo)
    block = findings_block(pr_data, parent_pr=parent_pr, head=head)
    if policy is not None:  # theme-medium-trackers PR 4: a NEW section on the theme's tracker, no body edited
        themed = _theme_restamp(parent_pr=parent_pr, repo=repo, head=head, issue=issue, pr_data=pr_data, policy=policy)
        post_crosslink_comment(repo=repo, parent_pr=parent_pr,
                               body=build_crosslink_comment(issue_number=themed, head=head, block=block))
        print(themed)
        return 0
    new_body = restamped_body(
        issue.body, issue_number=number, head=head, block=block,
        verdict=verdict_body(pr_data, parent_pr=parent_pr, head=head),
        grades_originals=_grades_originals(pr_data, parent_pr=parent_pr),
    )
    comment = build_crosslink_comment(issue_number=number, head=head, block=block)
    if new_body is not None:  # None: a retry, the round is already recorded (round 7 of #4704)
        _gh_with_body_file(["issue", "edit", str(number), "--repo", repo], new_body, "issue")
    post_crosslink_comment(repo=repo, parent_pr=parent_pr, body=comment)
    print(number)
    return 0


def _theme_policy(issue: TrackerIssue, *, pr_data: dict[str, object], parent_pr: int) -> TrackerPolicy | None:
    """The base's tracker policy when a THEME prior tracker meets a base in mode ``theme`` (PR 4), else ``None``.

    ``None`` runs the per-parent re-stamp unchanged: a per-parent prior tracker (legacy ones drain as before) or a
    ``per_parent`` base (whose gates refuse a theme tracker as before). Reads only; nothing is written here."""
    if not is_theme_tracker(issue.title, issue.body):
        return None
    try:
        policy = read_policy(str(pr_data.get("baseRefName") or ""))
    except ThemeMapError as exc:
        raise RestampError(f"PR #{parent_pr}: {exc}") from exc
    return policy if policy.mode == "theme" else None


def _theme_restamp(
    *, parent_pr: int, repo: str, head: str, issue: TrackerIssue, pr_data: dict[str, object], policy: TrackerPolicy
) -> int:
    """PR 1's append path posts this round's section, owned like the parent's earlier one, to the theme's OPEN
    unsealed tracker (a new one when the prior is sealed), under the theme lock; that tracker is returned."""
    from codex_own_pr import deferral_theme_tracker as dtt

    def gh(args: list[str]) -> str:  # the append path tolerates "already exists" only as ITS error class
        try:
            return run_gh(list(args))
        except RestampError as exc:
            raise dtt.OrchestrateDeferError(str(exc)) from exc

    try:
        prior_row = dtt._view(gh, repo=repo, number=issue.number)
        prior = dtt._comment_bodies(prior_row, repo=repo, number=issue.number, run_gh=gh)
        owners = [m.group(1).strip() for sec in counted_sections(prior)[0] if sec.parent == parent_pr
                  for m in [re.search(r"(?m)^owner: (.+)$", sec.body)] if m]
        if not owners:
            raise ThemeSectionError(f"theme tracker #{issue.number} counts no section of PR #{parent_pr}")
        lines = dtt.checked_lines(gh, repo, parent_pr, verdict_body(pr_data, parent_pr=parent_pr, head=head))
        section = render_section(parent=parent_pr, owner=owners[-1], source_sha=head, medium_lines=lines)
        if dtt.reuse_counted_round(gh, repo=repo, number=issue.number, row=prior_row, bodies=prior, parent=parent_pr,
                                   source_sha=head, section=section):  # even sealed since (hstack#5481 MEDIUM 3)
            return issue.number
        theme = theme_of(dtt.changed_files(gh, repo=repo, parent=parent_pr), policy)
        plan = dtt.plan_append(gh, repo=repo, theme=theme, parent=parent_pr, source_sha=head, section=section)
        with dtt.theme_lock(repo, theme, root=dtt.LOCK_ROOT):
            done = dtt.append_section(gh, repo=repo, theme=theme, parent=parent_pr, source_sha=head, section=section,
                                      plan=plan)
    except (ThemeMapError, ThemeSectionError, dtt.OrchestrateDeferError) as exc:
        raise RestampError(f"theme re-stamp of PR #{parent_pr} (prior tracker #{issue.number}): {exc}") from exc
    return int(done.number)


def _grades_originals(pr_data: dict[str, object], *, parent_pr: int) -> bool:
    """``review.grades_originals`` of the parent's BASE branch (round 8 of #4704); unreadable refuses (exit 1)."""
    base = pr_data.get("baseRefName")
    if not isinstance(base, str) or not base:
        raise RestampError(f"PR #{parent_pr} payload names no baseRefName, so review.grades_originals is unknown")
    try:
        return read_review_grades_originals(base)
    except ReviewKnobError as exc:
        raise RestampError(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        # ONE block, and nothing below it may validate the command line.
        head = validate_arguments(args)
        repo: str = str(args.repo).strip() or run_gh(
            ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
        ).strip()
        if not repo:
            raise RestampError("`gh repo view` gave no nameWithOwner — pass --repo")
        # Network I/O starts HERE.
        return _restamp(parent_pr=args.pr, repo=repo, head=head, override=args.issue)
    except TrackerUnusableError as exc:
        print(f"deferral_restamp: FILE FRESH — {exc}", file=sys.stderr)
        return 3
    except RoundBudgetExceededError as exc:
        print(f"deferral_restamp: FIX IN PARENT — {exc}", file=sys.stderr)
        return 4
    except HeadNotCurrentError as exc:
        print(f"deferral_restamp: STALE HEAD — {exc}", file=sys.stderr)
        return 5
    except NotDeferrableError as exc:
        print(f"deferral_restamp: NOT DEFERRABLE — {exc}", file=sys.stderr)
        return 6
    except RestampError as exc:
        print(f"deferral_restamp: FAILED — {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
