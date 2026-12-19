#!/usr/bin/env python3
"""Answer "is this deferred-MEDIUM tracker still REAL?" — the missing edge.

The deferral flow has a closed loop with one edge missing, and this is the
detector for it.

Ported from the reference consumer repository; ``#NNNN`` numbers here are that
repository's issues and PRs. The per-finding classifier is
``reconcile_tracker_classify.py``.

WHAT IS MISSING. A MEDIUM-only PR defers its findings to a tracker and merges.
The real fix lands later — and it lands in a PR that cites the PARENT, or a
neighbouring tracker, or nothing at all. Measured 2026-08-29 over all 71 open
``deferred-medium`` trackers: **ZERO** carry a ``Fixes #`` from any merged PR,
across 600 merged PRs. So the tracker is never linked to its own discharge and
can only be retired by a human reading the code.

Two measured examples, both fixed and both still open at the time of writing:

* **#7662** — both findings fixed in ``scripts/harvest_liveness.py``, whose
  docstrings cite ``#7723, finding 1`` and ``finding 2``. A different tracker
  number.
* **#7762** — fixed and pinned by a test class titled *"agent-review MEDIUM on
  #7751"*. The PARENT PR, not the tracker.

WHAT THIS TOOL WILL NOT DO, and why that matters more than what it does. It
NEVER reports a tracker as resolved. It reports CANDIDATES for a human to
verify by reading, because the cheap signal is wrong in a specific, measured
way: a "thin" tracker body carries no code spelling at all, so "no spelling
found in the file" means *nothing to look for*, not *fixed*. A first draft of
this classifier called #7673 and #7672 resolved on exactly that reasoning; both
are still real. Filing a false resolution is strictly worse than leaving a
tracker open, so every uncertain case must land in ``UNVERIFIABLE``.

Nor does it close anything. Closing is permitted (hstack#1875), but a
resolution claim that rests on reading the code is CONTESTABLE, and
``CLAUDE.md`` "Issue-disposition PRs" routes a contestable close through a
doc-only disposition PR the reviewer judges; this tool only nominates the
candidates such a PR would argue.

WHERE THE FINDINGS COME FROM. The tracker body, never the parent's reviews:
the producer copies the deferred ``- [path:line]`` finding lines into the body
and every re-stamp appends its round's lines, so the body is the complete
record of what THIS tracker defers. (The donor read the parent's latest review,
which judged a later round's different quotation, and a re-stamp rewrites the
old Source SHA in place so earlier rounds' reviews cannot be found again.)

RELATION TO ITS SIBLINGS. ``check_deferral_duplicate`` answers "may I FILE a
tracker?"; ``deferral_pickup`` answers "may I WORK this one?". Both assume the
finding is real. This answers the question neither asks — "is it still?"
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deferral_tracker_listing import _GH_RESULT_CAP  # noqa: E402 — the measured gh row cap
from deferral_tracker_match import _restamp_gates  # noqa: E402 — the ONE declaration rule
from deferral_tracker_probe import TRACKER_LABELS  # noqa: E402 — sys.path bootstrap must precede the import
from reconcile_theme_sections import attach_theme_comments, open_section_findings  # noqa: E402 — sections
from reconcile_tracker_classify import (  # noqa: E402,F401 — re-exported API
    FindingCheck,
    Verdict,
    classify,
    normalize,
    parse_findings,
    parse_tracker_findings,
    read_source,
    read_source_checked,
    render_report,
    testable_spellings,
)


class PrerequisiteFailed(RuntimeError):
    """A prerequisite of the check failed, so NOTHING was verified.

    agent-review MEDIUM on #7820 (tracker #7822). The failure this type exists
    to prevent is the instruments-that-report-success-for-work-they-never-did
    class: a malformed ``gh`` response used to become zero trackers and a
    failed ``git rev-parse`` used to become an undated report, both of which
    ``main`` printed as a clean report and returned 0 for. In a tool whose
    entire job is to be trusted about what it verified, "checked nothing"
    rendered as "nothing to check" is the worst possible output.

    An EMPTY tracker list from a well-formed query is legitimate and is NOT
    this: it stays exit 0.
    """


def _gh_json(args: list[str], what: str) -> object:
    proc = subprocess.run(  # noqa: S603
        ["gh", *args], capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise PrerequisiteFailed(
            f"{what}: gh exited {proc.returncode}: {proc.stderr.strip()}"
        )
    try:
        return json.loads(proc.stdout or "null")
    except json.JSONDecodeError as exc:
        raise PrerequisiteFailed(
            f"{what}: gh exited 0 but its stdout is not JSON ({exc})"
        ) from exc


def parent_of(tracker_body: str, tracker_title: str) -> int | None:
    """The parent PR a tracker defers from, or ``None`` when unstated.

    The tracker's own DECLARATION first — a producer title or a ``Parent PR:``
    line, bare, qualified or as a pull URL, read by the canonical re-stamp
    gate's rule — then the prose ``from #N`` older trackers carry.
    """
    shape = SimpleNamespace(title=tracker_title, body=tracker_body)
    declared = _restamp_gates().tracker_parent_declarations(shape)
    if declared:
        return int(declared[0][1])
    match = re.search(r"from #(\d+)", f"{tracker_title} {tracker_body}")
    return int(match.group(1)) if match else None


def resolve_repo() -> str:
    """``owner/name`` of the current directory's repository, or a LOUD refusal.

    No hardcoded default: the canonical tool runs in every consumer, and a
    default naming one repository would silently audit the wrong tracker set.
    """
    raw = _gh_json(["repo", "view", "--json", "nameWithOwner"], "current repository")
    slug = str(raw.get("nameWithOwner") or "").strip() if isinstance(raw, dict) else ""
    if not slug:
        raise PrerequisiteFailed("`gh repo view` returned no nameWithOwner — pass --repo explicitly")
    return slug


def open_trackers(repo: str, limit: int) -> list[dict[str, object]]:
    """Every OPEN tracker under ANY deferral tracker label, merged on number.

    The UNION of ``deferral_tracker_probe.TRACKER_LABELS`` (``deferred-medium``
    and the legacy ``codex:fix``), one query per label — ``gh --label A
    --label B`` is an AND. A tracker filed before the label migration carries
    only the legacy label and would otherwise never be reconciled.
    """
    merged: dict[int, dict[str, object]] = {}
    for label in TRACKER_LABELS:
        for row in _labelled_trackers(repo, label, limit):
            merged[int(str(row.get("number")))] = row
    return [merged[number] for number in sorted(merged, reverse=True)]


def _labelled_trackers(repo: str, label: str, limit: int) -> list[dict[str, object]]:
    """OPEN issues carrying exactly ``label``; a malformed reply REFUSES."""
    what = f"open {label} trackers"
    # ``gh issue list`` never returns more than _GH_RESULT_CAP rows whatever
    # --limit asks for, so a larger --limit would make the full-page refusal
    # below unreachable and a truncated backlog would read as complete. The
    # page actually requested — and the one the refusal compares against — is
    # therefore bounded by the cap.
    page = min(limit, _GH_RESULT_CAP)
    raw = _gh_json(
        ["issue", "list", "--repo", repo, "--state", "open", "--label", label,
         "--limit", str(page), "--json", "number,title,body"],
        what,
    )
    if not isinstance(raw, list):
        raise PrerequisiteFailed(
            f"{what}: `gh issue list` returned {type(raw).__name__}, not a JSON array — the "
            "query succeeded but its schema is not what this tool reads, so NOTHING was "
            "checked. An empty array is legitimate and stays exit 0; this is not that."
        )
    if len(raw) >= page:
        remedy = (
            "raise --limit rather than read a truncated backlog as a complete one"
            if page < _GH_RESULT_CAP
            else f"`gh` returns at most {_GH_RESULT_CAP} rows, so no --limit can list this backlog; "
            "narrow it (--only) or have the operator retire resolved trackers"
        )
        raise PrerequisiteFailed(
            f"{what}: `gh issue list` returned {len(raw)} rows, the full {page}-row page "
            f"(--limit {limit}), so trackers beyond it may be missing — {remedy}."
        )
    return [_valid_tracker_row(row, f"{what} in {repo} row {index}") for index, row in enumerate(raw)]


def _valid_tracker_row(row: object, where: str) -> dict[str, object]:
    """A listing row with every requested field present and typed — or a refusal naming it.

    ``gh`` returns every key named in ``--json`` (a body-less issue returns
    ``""``, never ``null``), so a missing or ``null`` field is a schema shift.
    Coercing it to ``""`` would read a stamped tracker as unstamped and report
    it clean.
    """
    if not isinstance(row, dict):
        raise PrerequisiteFailed(f"{where} is not a JSON object ({row!r:.120}) — nothing was checked for it")
    number = row.get("number")
    if isinstance(number, bool) or not isinstance(number, int):
        raise PrerequisiteFailed(f"{where} has no integer 'number' ({number!r})")
    for field in ("title", "body"):
        if not isinstance(row.get(field), str):
            raise PrerequisiteFailed(f"{where} has an unusable {field!r} ({row.get(field)!r:.80})")
    return row


def tracker_findings(*, body: str, title: str) -> tuple[int | None, list[tuple[str, str]], str | None]:
    """``(parent, findings, blocking_reason)`` for one tracker, read from the tracker ITSELF.

    Separated from the judging so that every "I could not look" path states
    its own reason in one place. The findings are the ``- [path:line]`` lines
    the tracker body carries (every round's), never the parent's latest review
    — see :func:`reconcile_tracker_classify.parse_tracker_findings`.
    """
    parent = parent_of(body, title)
    if parent is None:
        return None, [], "tracker names no parent PR — read it by hand"
    findings = parse_tracker_findings(body)
    if not findings:
        return parent, [], "the tracker body lists no `- [file:line] …` finding to test — read it by hand"
    return parent, findings, None


def check_tracker(*, repo_root: Path, tracker: dict[str, object]) -> list[FindingCheck]:
    """Every finding of one tracker, judged against the tree."""
    number = int(str(tracker.get("number")))
    try:
        sections = open_section_findings(tracker)
    except ValueError as exc:
        raise PrerequisiteFailed(str(exc)) from exc
    if sections is not None:  # a THEME tracker: every open section, each against its own parent
        return [check for parent, found, why in sections for check in _judged(number, parent, repo_root, found, why)]
    parent, findings, blocked = tracker_findings(
        body=str(tracker["body"]),
        title=str(tracker["title"]),
    )
    return _judged(number, parent or 0, repo_root, findings, blocked)


def _judged(
    number: int, parent: int, root: Path, findings: list[tuple[str, str]], blocked: str | None
) -> list[FindingCheck]:
    if blocked is not None:
        return [FindingCheck(number, parent, "-", Verdict.UNVERIFIABLE, blocked)]
    return [judge_finding(number, parent, root, path, text) for path, text in findings]


def judge_finding(tracker: int, parent: int, repo_root: Path, path: str, text: str) -> FindingCheck:
    """One finding; a cited file that EXISTS but cannot be read is reported with its cause."""
    source, failure = read_source_checked(repo_root, path)
    if failure is not None:
        return FindingCheck(
            tracker, parent, path, Verdict.UNVERIFIABLE,
            f"cited file could not be read: {failure}", incomplete=True,
        )
    return classify(tracker=tracker, parent=parent, path=path, text=text, source=source)


def measured_tree(repo_root: Path) -> str:
    """The SHA this run actually read, or a LOUD refusal.

    Every verdict here is a statement about ONE tree, and a tree goes stale.
    Measured 2026-08-29 in the reference consumer: tracker #7809 was verified
    by grepping the shared checkout — which sat on an older main — and the
    finding was reported still real. It had been fixed by #7814 on a newer main, and I
    published the stale answer on the issue.

    So the report DATES ITSELF. An undated verdict invites exactly that
    mistake, and a shared checkout is routinely behind a worktree that just
    fetched, which makes it the likeliest place to make it.

    agent-review MEDIUM on #7820 (tracker #7822): a failed ``git rev-parse``
    used to yield the string ``UNKNOWN (...)`` and let ``main`` print a clean,
    undated report and return 0. Pointing ``--repo-root`` at a non-git
    directory therefore rendered "checked nothing" as "nothing to check". It
    now RAISES.
    """
    proc = subprocess.run(  # noqa: S603,S607
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise PrerequisiteFailed(
            f"cannot date this report: `git rev-parse HEAD` in {repo_root} exited "
            f"{proc.returncode}: {proc.stderr.strip() or '(no stderr)'} — "
            "--repo-root does not name a git tree, so every verdict below would "
            "be undated. Point --repo-root at a checkout."
        )
    sha = proc.stdout.strip()
    if not sha:
        raise PrerequisiteFailed(
            f"cannot date this report: `git rev-parse HEAD` in {repo_root} "
            "succeeded but printed no SHA."
        )
    return sha


def fetch_only(repo: str, numbers: list[int]) -> list[dict[str, object]]:
    """The ``--only`` trackers, each read DIRECTLY — never through the backlog listing.

    Listing the whole backlog first made ``--only`` unable to escape the
    full-page refusal, so a backlog at gh's row cap could not be reconciled one
    tracker at a time. A named issue that is not an OPEN tracker-labelled
    issue REFUSES: reporting it clean would claim a check that never ran.
    """
    trackers: list[dict[str, object]] = []
    for number in sorted(set(numbers)):
        what = f"--only tracker #{number} in {repo}"
        row = _gh_json(
            ["issue", "view", str(number), "--repo", repo, "--json", "number,title,body,state,labels"], what
        )
        if not isinstance(row, dict):
            raise PrerequisiteFailed(f"{what}: `gh issue view` returned {type(row).__name__}, not an object")
        labels = {str(label.get("name")) for label in row.get("labels") or [] if isinstance(label, dict)}
        if row.get("state") != "OPEN" or not labels.intersection(TRACKER_LABELS):
            raise PrerequisiteFailed(
                f"{what} is not an OPEN issue carrying one of {list(TRACKER_LABELS)} "
                f"(state={row.get('state')!r}, labels={sorted(labels)}) — nothing was checked for it."
            )
        tracker = {key: row.get(key) for key in ("number", "title", "body")}
        trackers.append(_valid_tracker_row(tracker, what))
    return trackers


def select_only(trackers: list[dict[str, object]], only: list[int] | None) -> list[dict[str, object]]:
    """The ``--only`` subset; a requested tracker that was not read REFUSES.

    Silently dropping it would print a clean "0 finding(s) checked" for a
    tracker this run never looked at (closed, unlabelled, or a typo).
    """
    if not only:
        return trackers
    wanted = set(only)
    chosen = [t for t in trackers if int(str(t.get("number"))) in wanted]
    missing = wanted - {int(str(t.get("number"))) for t in chosen}
    if missing:
        raise PrerequisiteFailed(
            f"--only named {', '.join(f'#{n}' for n in sorted(missing))}, which is not among the "
            "OPEN tracker-labelled issues this run read — nothing was checked for it."
        )
    return chosen


def report_incomplete(checks: list[FindingCheck]) -> int:
    """Exit 1, naming each cause, when any cited file could not be READ (not merely absent)."""
    failed = [check for check in checks if check.incomplete]
    for check in failed:
        print(f"reconcile-deferred-trackers: INCOMPLETE — {check.render()}", file=sys.stderr)
    return 1 if failed else 0


def check_all(root: Path, trackers: list[dict[str, object]]) -> list[FindingCheck]:
    """Every finding of every tracker, judged against the tree at ``root``."""
    checks: list[FindingCheck] = []
    for tracker in trackers:
        checks.extend(check_tracker(repo_root=root, tracker=tracker))
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="", help="owner/name (default: `gh repo view`)")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument(
        "--only", type=int, action="append", default=None,
        help="check just these tracker numbers (repeatable)",
    )
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()
    # Both prerequisites are measured BEFORE any judging, so a run that cannot
    # verify anything refuses loudly instead of printing an empty clean report.
    try:
        tree = measured_tree(root)
        repo = args.repo.strip() or resolve_repo()
        trackers = fetch_only(repo, args.only) if args.only else open_trackers(repo, args.limit)
        trackers = attach_theme_comments(repo, trackers, _gh_json)
    except (PrerequisiteFailed, ValueError) as exc:
        print(f"reconcile-deferred-trackers: REFUSING — {exc}", file=sys.stderr)
        return 2
    try:
        checks = check_all(root, trackers)
    except PrerequisiteFailed as exc:
        print(f"reconcile-deferred-trackers: REFUSING — {exc}", file=sys.stderr)
        return 2
    print(render_report(checks, tree=tree))
    return report_incomplete(checks)


if __name__ == "__main__":
    sys.exit(main())
