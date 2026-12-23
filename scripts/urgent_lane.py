#!/usr/bin/env python3
"""The urgent merge lane: a PR that fixes a DANGER row may merge before its Agent Review verdict.

Founders' decision 2026-12-17 (danger plan, row H2). The normal gate waits for an Agent Review
verdict on the exact head; while money is at risk that wait is the cost. This lane removes the WAIT
and nothing else, for one PR shape, behind a consumer verifier and a base knob that is off by default.
``scripts/guarded-gh-pr-merge.sh <pr> --urgent-lane`` runs it; nothing else does.

A PR takes the lane only when ALL of these hold (``check``; every refusal names its clause):

* ``merge.urgent_lane.enabled`` is true on the BASE branch (``urgent_lane_facts``); off, exit 4; the
  base is the repository's default branch (founders' decision 2026-12-17; the guarded merge refuses
  any other base before it extracts or runs anything);
* the body carries exactly one line, alone, ``Danger: <row id> <incident comment URL>``;
* the PR is OPEN, not a draft, carries no ``do-not-merge`` and is not DIRTY;
* ``quality`` and ``managed-drift-guard`` are COMPLETED/SUCCESS on the head, with no red twin;
* no Agent Review verdict names the head yet (a verdict takes the normal gate, HIGH and
  DESIGN_CONFLICT included);
* the diff touches no lane gate path: the verifier, the incident hook, ``.hstack.yaml``,
  ``.github/workflows/``, this lane's own scripts, any path of ``.hstack-rendered-hashes.json``, or
  the in-tree target any of them links to;
* the incident comment is under 24 h old and the ledger holds under three live lane merges for it;
* the verifier exits 0 given ``<pr> <head sha> <row id> <incident URL> <base branch> <base sha>``.

ONE TRUSTED TREE (the redesign DECIDED on #6657 after the review round cap): at admission the
guarded merge pins the base commit (the PR's ``baseRefOid``) and extracts ``git archive`` of it into
a private 0700 directory it removes on exit. This program, its modules, the verifier and the incident
hook all run from that tree (``python3 -I -B`` for Python, the tree as working directory); the knobs
and the rendered paths are read from it too. Nothing in the PR head is ever executed, and a path the
base tree lacks refuses. The verifier is told exactly what was admitted, so it can refuse a mismatch.

The verifier must be READ-ONLY: ``--check-only`` runs it too. ``reserve`` re-reads the PR (a hold, a
moved head, a red check, an edited ``Danger:`` line, or a base branch or base commit other than the
admitted one refuses) and takes a ledger slot under its lock right before the merge; ``settle merged``
then writes the ledger line, dispatches the post-merge Agent Review of the merged diff (row H3,
``urgent_lane_audit``), writes the ``DANGER-LANE MERGE:`` comment naming that review run on the PR
and, through ``incident_hook``, the incident record. ``urgent_lane_review.py`` reads that review.
Exit codes: 0 accepted or done, 2 unreadable fact or audit failure, 3 refused, 4 lane off.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tests_green_predicate as predicate  # noqa: E402
import urgent_lane_audit as audit  # noqa: E402
import urgent_lane_facts as facts  # noqa: E402
import urgent_lane_ledger as ledger  # noqa: E402

MANDATORY_CHECKS = ("quality", "managed-drift-guard")
LANE_GATE_PATHS = (".hstack.yaml", ".hstack-rendered-hashes.json", "scripts/guarded-gh-pr-merge.sh",
                   "scripts/urgent_lane.py", "scripts/urgent_lane_facts.py", "scripts/urgent_lane_ledger.py",
                   "scripts/tests_green_predicate.py", "scripts/urgent_lane_audit.py", "scripts/urgent_lane_review.py",
                   "scripts/_own_pr_review_state_parse.py", "scripts/check_platform/urgent_lane_reviews.py")
WORKFLOW_PREFIX = ".github/workflows/"
HOLD_LABEL = "do-not-merge"
# The Agent Review check names the guarded merge reads: the review job and its manual re-review rows.
REVIEW_CHECK_NAMES = frozenset({"agent pr review", "agent-review", "agent review",
                                "agent pr review / review", "agent pr review (manual)"})
SCRIPT_TIMEOUT_SECONDS = 600
EXIT_ERROR, EXIT_REFUSED, EXIT_DISABLED = 2, 3, 4
REQUIRED_FLAGS = (("comments_json", "check"), ("comments_json", "reserve"), ("fresh_pr_json", "reserve"),
                  ("reservation", "settle"), ("scratch", "settle"))


class Refused(Exception):
    """The PR does not qualify for the lane; the message names the clause."""


class Disabled(Exception):
    """The base knob is off: the lane does not exist for this merge."""


@dataclass(frozen=True)
class Lane:
    repo: str
    pr: int
    head: str
    row: str
    incident: str
    incident_repo: str
    incident_comment: str
    knobs: facts.Knobs
    tree: Path
    base_branch: str
    base_sha: str

    def entry(self) -> dict[str, object]:
        return {"repo": self.repo, "pr": self.pr, "head": self.head, "row": self.row, "incident": self.incident}

    def script_args(self) -> list[str]:
        """The verifier and incident hook interface: exactly what was admitted."""
        return [str(self.pr), self.head, self.row, self.incident, self.base_branch, self.base_sha]


def danger_line(body: str) -> re.Match[str]:
    """The one ``Danger:`` line of the body, alone on its line."""
    lines = [line.strip() for line in body.splitlines() if line.strip().startswith("Danger:")]
    if len(lines) != 1:
        raise Refused(f"danger line: the body carries {len(lines)} `Danger:` lines, the lane needs exactly one")
    match = facts.DANGER_LINE_RE.match(lines[0])
    if match is None:
        raise Refused(f"danger line: {lines[0][:160]!r} {facts.danger_line_fault(lines[0])}")
    if not match["row"].isprintable():
        raise Refused(f"danger line: the row id {match['row'][:160]!r} carries a control character")
    return match


def shape_refusal(pr: dict[str, object]) -> str | None:
    """Draft, hold, conflict or a closed PR: never the lane's."""
    raw_labels = pr.get("labels")
    labels = raw_labels if isinstance(raw_labels, list) else []
    names = {str(label.get("name", "")).lower() for label in labels if isinstance(label, dict)}
    if pr.get("state") != "OPEN":
        return f"shape: the PR is {pr.get('state')!r}, not OPEN"
    if pr.get("isDraft") is not False:
        return "shape: a draft PR never takes the lane"
    if HOLD_LABEL in names:
        return "shape: the PR carries do-not-merge (operator hold)"
    if pr.get("mergeStateStatus") == "DIRTY":
        return "shape: the head conflicts with the base (DIRTY)"
    return None


def mandatory_refusal(pr: dict[str, object]) -> str | None:
    """``quality`` and ``managed-drift-guard`` each have a SUCCESS row and no red one, as the guarded merge
    decides: twins resolve through ``supersede_completed_twins``, then any non-green row blocks."""
    raw_rows = pr.get("statusCheckRollup")
    rows = [row for row in predicate.rollup_rows(raw_rows if isinstance(raw_rows, list) else [])
            if predicate.matches_any_lane(row["name"], MANDATORY_CHECKS)]
    missing = [lane for lane in MANDATORY_CHECKS if not any(
        predicate.lane_matches(row["name"], lane) and row["status"] == "COMPLETED" and row["conclusion"] == "SUCCESS"
        for row in rows)]
    if missing:
        return f"checks: no COMPLETED/SUCCESS row on the head for {', '.join(missing)}"
    red = [f"{row['name']} {row['status']}/{row['conclusion'] or '<none>'}"
           for row in predicate.supersede_completed_twins(rows) if not predicate.is_green(row)]
    return f"checks: mandatory row(s) not green on the head: {', '.join(red)}" if red else None


def review_refusal(pr: dict[str, object]) -> str | None:
    """An Agent Review row that COMPLETED on the head: the lane only ever skips a review still running.

    The guarded merge's authority rule: SKIPPED twins drop out, and when every review row carries a
    start time only the latest attempt counts; otherwise every row counts (fail closed). A failed or
    cancelled review with no verdict refuses here, so the normal gate judges it.
    """
    raw_rows = pr.get("statusCheckRollup")
    rows = [(row["name"], row["status"], row["conclusion"], row["started_at"])
            for row in predicate.rollup_rows(raw_rows if isinstance(raw_rows, list) else [])
            if row["name"].strip().lower() in REVIEW_CHECK_NAMES and row["conclusion"] != "SKIPPED"]
    if rows and all(row[3] for row in rows):
        latest = max(row[3] for row in rows)
        rows = [row for row in rows if row[3] == latest]
    done = [f"{name} {conclusion or '<none>'}" for name, status, conclusion, _ in rows if status == "COMPLETED"]
    if not done:
        return None
    return (f"review: the Agent Review completed on the head ({', '.join(done)}) with no lane left to "
            "skip; the normal gate judges a completed review")


def frozen_refusal(lane: Lane, changed: set[str]) -> str | None:
    """The lane never carries a PR that edits the lane's own gate."""
    frozen = set(LANE_GATE_PATHS) | {lane.knobs.verifier} | facts.rendered_paths(lane.tree)
    if lane.knobs.incident_hook:
        frozen.add(lane.knobs.incident_hook)
    if lane.knobs.fixer_hook:  # Row H3: the tick runs it from the merged checkout, so a Danger PR never edits it.
        frozen.add(lane.knobs.fixer_hook)
    frozen |= facts.in_tree_targets(lane.tree, frozen)
    hits = sorted(path for path in changed if path in frozen or path.startswith(WORKFLOW_PREFIX))
    return f"scope: the diff touches lane gate path(s) {', '.join(hits[:8])}" if hits else None


def incident_age_refusal(lane: Lane, now: datetime) -> str | None:
    raw = facts.run(["gh", "api", f"repos/{lane.incident_repo}/issues/comments/{lane.incident_comment}"])
    created = json.loads(raw).get("created_at") if raw.strip() else None
    if not isinstance(created, str):
        raise facts.FactError(f"incident {lane.incident}: the comment carries no created_at")
    stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
    if now - stamp >= ledger.MAX_INCIDENT_AGE:
        return f"cap: incident {lane.incident} was raised at {created}, 24 h or more ago"
    return None


def run_script(lane: Lane, path: str) -> subprocess.CompletedProcess[str]:
    """A consumer script of the lane, run from the trusted base tree with :meth:`Lane.script_args`."""
    script = facts.trusted_script(lane.tree, path, lane.base_sha)
    argv = [sys.executable, "-I", "-B", str(script)] if path.endswith(".py") else ["bash", str(script)]
    return subprocess.run([*argv, *lane.script_args()], cwd=lane.tree, capture_output=True, text=True,
                          check=False, timeout=SCRIPT_TIMEOUT_SECONDS)


def evaluate(lane: Lane, pr: dict[str, object], comments: list[object]) -> None:
    """Raise :class:`Refused` naming the first clause the PR breaks; return when it takes the lane."""
    now = datetime.now(UTC)
    for refusal in (shape_refusal(pr), mandatory_refusal(pr)):
        if refusal is not None:
            raise Refused(refusal)
    if facts.head_verdicts(comments, lane.head):
        raise Refused("verdict: an Agent Review verdict already names this head; the normal gate decides it")
    checks: tuple[Callable[[], str | None], ...] = (
        lambda: frozen_refusal(lane, facts.changed_paths(lane.repo, lane.base_sha, lane.head)),
        lambda: ledger.cap_refusal(ledger.read_events(lane.knobs.ledger), lane.incident, now),
        lambda: incident_age_refusal(lane, now))
    for check in checks:
        refusal = check()
        if refusal is not None:
            raise Refused(refusal)
    if lane.knobs.incident_hook:  # A hook the base tree lacks refuses now, never after the merge landed.
        facts.trusted_script(lane.tree, lane.knobs.incident_hook, lane.base_sha)
    proc = run_script(lane, lane.knobs.verifier)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[-400:]
        raise Refused(f"verifier: {lane.knobs.verifier} exited {proc.returncode}: {detail}")


AUDIT_ERRORS = (Refused, facts.FactError, ledger.LedgerError, OSError, ValueError, subprocess.TimeoutExpired)


def _post_audit_comment(lane: Lane, scratch: Path, review: str) -> None:
    scratch.write_text(audit.audit_body(lane, MANDATORY_CHECKS, review), encoding="utf-8")
    facts.run(["gh", "pr", "comment", str(lane.pr), "--repo", lane.repo, "--body-file", str(scratch)])


def _run_incident_hook(lane: Lane) -> None:
    proc = run_script(lane, lane.knobs.incident_hook)
    if proc.returncode != 0:
        raise facts.FactError(f"exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}")


def record_merge(lane: Lane, reservation: str, scratch: Path) -> list[str]:
    """Every audit write of one lane merge; each runs on its own, and each failure is named.

    The post-merge review is dispatched before the PR comment, so the comment names its run (row H3).
    """
    review = audit.ReviewDispatch(lane.repo, lane.pr, lane.base_branch, lane.knobs.review_workflow,
                                  lane.knobs.ledger, {**lane.entry(), "id": reservation})
    writes: list[tuple[str, Callable[[], object]]] = [
        ("ledger", lambda: ledger.settle(lane.knobs.ledger, reservation, "merged", lane.entry())),
        ("post-merge review", review.dispatch),
        ("PR comment", lambda: _post_audit_comment(lane, scratch, review.line))]
    if lane.knobs.incident_hook:
        writes.append((f"incident hook {lane.knobs.incident_hook}", lambda: _run_incident_hook(lane)))
    failures: list[str] = []
    for name, write in writes:
        try:
            write()
        except AUDIT_ERRORS as exc:
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
    return failures


def base_refusal(lane: Lane, pr: dict[str, object]) -> str | None:
    """A PR read whose base branch or base commit is not the one the trusted tree was extracted from."""
    seen = (str(pr.get("baseRefName") or ""), str(pr.get("baseRefOid") or ""))
    if seen == (lane.base_branch, lane.base_sha):
        return None
    return (f"base: the PR targets {seen[0] or '<none>'} at {seen[1][:12] or '<none>'}, not the admitted "
            f"{lane.base_branch} at {lane.base_sha[:12]} the lane's trusted tree came from")


def drift_refusal(lane: Lane, fresh: dict[str, object]) -> str | None:
    """What changed since admission: another base, a moved head, a hold, a red check or another incident."""
    base = base_refusal(lane, fresh)
    if base is not None:
        return base
    fresh_head = str(fresh.get("headRefOid") or "")
    if fresh_head != lane.head:
        return f"shape: the head moved from {lane.head[:12]} to {fresh_head[:12] or '<none>'} after admission"
    for refusal in (shape_refusal(fresh), mandatory_refusal(fresh), review_refusal(fresh)):
        if refusal is not None:
            return refusal
    match = danger_line(str(fresh.get("body") or ""))
    if (match["row"], match["url"]) != (lane.row, lane.incident):
        return (f"danger line: the body now names `{match['row']} {match['url']}`, "
                f"not the admitted `{lane.row} {lane.incident}`")
    return None


def reserve_slot(lane: Lane, comments: list[object], fresh: dict[str, object]) -> str:
    """Take a ledger slot right before the merge, re-judging what may have changed since ``check``.

    The verifier may run for minutes. ``fresh`` is the PR re-read just before this call: another base
    branch or base commit than admitted, an operator hold, a moved head, a red mandatory check, a
    review that completed (failed or cancelled with no verdict) or an edited ``Danger:`` line refuses
    with no ledger entry; a verdict published meanwhile sends the PR to the normal gate, and an
    incident that crossed 24 h meanwhile takes no slot.
    """
    drift = drift_refusal(lane, fresh)
    if drift is not None:
        raise Refused(f"{drift} (re-read right before the reservation)")
    if facts.head_verdicts(comments, lane.head):
        raise Refused("verdict: an Agent Review verdict named this head before the lane reserved its merge")
    now = datetime.now(UTC)
    refusal = incident_age_refusal(lane, now)
    if refusal is not None:
        raise Refused(refusal)
    try:
        return ledger.reserve(lane.knobs.ledger, lane.entry(), now)
    except ledger.CapRefused as exc:
        raise Refused(str(exc)) from exc


def _trusted_tree(args: argparse.Namespace) -> Path:
    tree = Path(args.tree)
    if not tree.is_absolute() or not tree.is_dir():
        raise facts.FactError(f"--tree {args.tree!r} is not the absolute path of the extracted base tree")
    if re.fullmatch(r"[0-9a-f]{40}", args.base_sha) is None or not args.base_branch:
        raise facts.FactError(f"base {args.base_branch!r} at {args.base_sha!r} is not a branch and a 40-hex commit")
    return tree


def load_lane(args: argparse.Namespace) -> tuple[Lane, dict[str, object]]:
    """The lane context, or :class:`Refused` / ``FactError`` / :class:`Disabled`."""
    tree = _trusted_tree(args)
    source = f"{args.base_branch}@{args.base_sha[:12]}:.hstack.yaml"
    knobs = facts.parse_knobs(facts.tree_file(tree, ".hstack.yaml"), source, Path.home())
    if not knobs.enabled:
        raise Disabled(f"merge.urgent_lane.enabled is not true in {source}")
    pr = json.loads(Path(args.pr_json).read_text(encoding="utf-8"))
    head = str(pr.get("headRefOid") or "")
    if re.fullmatch(r"[0-9a-f]{40}", head) is None:
        raise facts.FactError(f"PR #{args.pr}: headRefOid {head!r} is not a 40-hex commit")
    match = danger_line(str(pr.get("body") or ""))
    lane = Lane(args.repo, args.pr, head, match["row"], match["url"], match["repo"], match["comment"],
                knobs, tree, args.base_branch, args.base_sha)
    mismatch = base_refusal(lane, pr)
    if mismatch is not None:
        raise facts.FactError(f"the admitted PR read disagrees with --base-branch/--base-sha: {mismatch}")
    return lane, pr


def _command(args: argparse.Namespace) -> int:
    lane, pr = load_lane(args)
    if args.command == "check":
        evaluate(lane, pr, facts.flat_comments(Path(args.comments_json)))
        print(f"URGENT-LANE ACCEPTED: PR #{lane.pr} head {lane.head[:12]} row {lane.row} incident {lane.incident}")
        return 0
    if args.command == "reserve":
        fresh = json.loads(Path(args.fresh_pr_json).read_text(encoding="utf-8"))
        if not isinstance(fresh, dict):
            raise facts.FactError(f"{args.fresh_pr_json}: the fresh PR read is not a JSON object")
        print(reserve_slot(lane, facts.flat_comments(Path(args.comments_json)), fresh))
        return 0
    failures = record_merge(lane, args.reservation, Path(args.scratch))
    for failure in failures:
        print(f"URGENT-LANE AUDIT INCOMPLETE: PR #{lane.pr}: {failure}", file=sys.stderr)
    return EXIT_ERROR if failures else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("check", "reserve", "settle"))
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--pr-json", required=True)
    parser.add_argument("--tree", required=True, help="the trusted base tree the guarded merge extracted")
    parser.add_argument("--base-branch", required=True, help="the admitted PR's base branch")
    parser.add_argument("--base-sha", required=True, help="the admitted base commit the tree came from")
    parser.add_argument("--comments-json", help="check, reserve: the gate's issue comments and PR reviews")
    parser.add_argument("--fresh-pr-json", help="reserve: the PR re-read right before the reservation")
    parser.add_argument("--reservation", help="settle: the id reserve printed")
    parser.add_argument("--scratch", help="settle: a file the PR comment body is written to")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    missing = [flag for flag, command in REQUIRED_FLAGS if args.command == command and not getattr(args, flag)]
    if missing:
        print(f"urgent_lane: {args.command} needs --{missing[0].replace('_', '-')}", file=sys.stderr)
        return EXIT_ERROR
    try:
        return _command(args)
    except Disabled as exc:
        print(f"URGENT-LANE OFF: {exc}; the PR takes the normal gate", file=sys.stderr)
        return EXIT_DISABLED
    except Refused as exc:
        print(f"URGENT-LANE REFUSED: PR #{args.pr}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except (facts.FactError, ledger.LedgerError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"URGENT-LANE ERROR: PR #{args.pr}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
