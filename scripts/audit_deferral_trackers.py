#!/usr/bin/env python3
"""Report deferral trackers that were resolved WITHOUT a fix ever landing.

``medium_defer_watchdog`` covers the first half of the deferral contract: a PR
that merged past the gate without filing its tracking issue. This covers the
second half, which had no check at all — what happens to the tracker afterwards.
A tracker can be CLOSED with no code change behind it: closed by hand, as a
duplicate, or by a bot. Nothing looked, so the deferred findings were simply
gone. Audited on hstack 2026-08-05, 35 trackers: FOUR were closed with no
closing reference at all, and one of those (#1198) still had its finding live in
``main`` five weeks later.

``deferral_tracker_probe`` (imported as a sibling of this file; both live in
``scripts/``) finds the trackers and classifies each closure. This module turns
that classification into a report, and ``deferral_acknowledgements`` owns the
allowlist that can suppress one: which closures are problems, which the
acknowledgement allowlist suppresses, and the per-category counts that print on
every run whatever their values, so an abnormal closure that was accepted is
still visible.

It only ever READS. Closing issues is operator-reserved (hstack#1389), and a
tracker whose fix genuinely landed under a PR that forgot the closing keyword is
a reporting problem, not something to auto-close.

Requires Python 3.11+ (``dt.UTC``). The rendered watchdog runs it under the 3.12
virtualenv the job already prepares — NOT the runner's bare ``python3``, which
on the fleet's macOS control runners is Apple's 3.9.6.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from typing import NamedTuple

# Re-exported below for callers that imported these from here before the
# acknowledgement ledger was split out (hstack#1576).
from deferral_acknowledgements import (
    Acknowledgement,
    closure_evidence,
    load_acknowledged,
    stale_acknowledgements,
)
from deferral_closure_batch import first_pages
from deferral_tracker_probe import (
    ACCOUNTED_FOR,
    CLOSURE_CATEGORIES,
    LABEL_ONLY,
    TRACKER_BODY_MARKER,
    TRACKER_LABEL_CANONICAL,
    AuditError,
    Closure,
    classify_closure,
    default_scan_limit,
    list_trackers,
)


def _tracker_number(tracker: dict[str, object]) -> int:
    """The issue number, or an AuditError naming what was returned instead.

    ``int(str(...))`` raised an uncaught ValueError on a present-but-malformed
    number -- a ``null`` in an otherwise successful ``gh issue list`` response --
    and the CLI then exited 1, the FINDINGS code, for what is a probe failure
    that deserves 2. Reporting "I found a problem" when the truth is "I could
    not read the answer" is the same class this audit exists to catch in other
    people code (hstack#1576).
    """

    raw = tracker.get("number")
    try:
        return int(str(raw))
    except (TypeError, ValueError) as exc:
        raise AuditError(
            f"tracker listing returned {raw!r} as an issue number, which is not "
            "readable as one; the audit cannot report on trackers it cannot "
            "identify"
        ) from exc


class AuditReport(NamedTuple):
    """Problems found, plus what the scan saw so the summary can never lie."""

    problems: list[str]
    counts: dict[str, int]
    # (tracker number, the problem that was suppressed, the human reason).
    # Declared as list[int] while the code stored and unpacked three-tuples,
    # which strict mypy rejects at five sites -- the summary prints the reason
    # beside the number, so the number alone was never the whole record
    # (hstack#1576).
    acknowledged: list[tuple[int, str, str]]


def _created_at(tracker: dict[str, object]) -> dt.datetime:
    """The creation timestamp, which must be TIMEZONE-AWARE to be comparable.

    ``fromisoformat`` accepts a value with no offset, and the naive datetime it
    returns then raises ``TypeError`` when subtracted from the aware ``now``.
    That escaped as an uncaught traceback and exit 1 -- the code that means
    "findings" -- from a scan that had in fact failed to READ its input, which
    exit 2 exists to say (hstack#1576).
    """

    raw = str(tracker.get("createdAt", ""))
    try:
        created = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AuditError(
            f"tracker #{tracker.get('number')}: `gh issue list` reported createdAt {raw!r}, "
            f"which is not an ISO timestamp, so its age cannot be judged: {exc}"
        ) from exc
    if created.tzinfo is None or created.utcoffset() is None:
        raise AuditError(
            f"tracker #{tracker.get('number')}: `gh issue list` reported createdAt {raw!r}, "
            "which carries no timezone, so its age cannot be judged against an "
            "aware clock. Refusing to guess an offset."
        )
    return created


def _commit_closer_problem(
    number: int, title: object, who: str, closure: Closure, verify: str
) -> str:
    """What was OBSERVED about a commit closure, stated as observation.

    The probe cannot tell a reviewed merge from a direct push that GitHub also
    marked merged, and the earlier wording asserted the direct push outright,
    which was wrong whenever the commit HAD been reviewed (hstack#1576).
    """

    return (
        f"#{number} was CLOSED by {closure.reference} from {who} — {title!r}. A commit, not a "
        f"merged pull request, closed it; whether that commit reached the default branch "
        f"through review cannot be established from the API, so check it: {verify}."
    )


def _tracker_problem(
    tracker: dict[str, object], closure: Closure, *, stale_days: int, now: dt.datetime
) -> str | None:
    """The problem text for one tracker, or ``None`` when it is accounted for.

    Each category states only what the probe established: a direct push is
    reported as one because NO merged pull request was found containing the
    commit, never because the closer happened to be a commit.
    """
    number = _tracker_number(tracker)
    title = tracker["title"]
    verify = "verify the finding at code level"
    if closure.kind == "open":
        age_days = (now - _created_at(tracker)).days
        if age_days < stale_days:
            return None
        return (
            f"#{number} is still OPEN after {age_days}d with no fix PR — "
            f"{title!r}. Land the fix, or say in the issue why it is moot."
        )
    who = closure.actor or "an unknown actor"
    if closure.kind == "commit-closer":
        return _commit_closer_problem(number, title, who, closure, verify)
    if closure.kind == "other-closer":
        return (
            f"#{number} was CLOSED by {who} via {closure.reference} — {title!r}. That is not a "
            f"merged pull request and nothing here is evidence a fix landed; {verify}."
        )
    return (
        f"#{number} was CLOSED by {who} with NO closing reference at all — {title!r}. A closed "
        f"tracker is not evidence a fix landed; {verify} and reopen the work if it is still live."
    )


def _acknowledgement_objection(
    *, number: int, entry: Acknowledgement, closure: Closure, problem: str
) -> str | None:
    """Why this acknowledgement does NOT cover this problem; ``None`` when it does.

    Split out of ``audit`` for the 30-line cap (hstack#1576), and it
    is the right seam: ``audit`` walks trackers, this decides one allowlist
    entry against one observed closure.

    Bound to the EVIDENCE, not to the number. Suppressing by number silenced
    every later state of a tracker, so a reopen-and-go-stale, or a second
    manual closure after the verified fix proved incomplete, landed in
    ``acknowledged`` and main returned 0 on evidence that no longer described
    it.
    """
    observed = closure_evidence(closure)
    if entry.evidence is None:
        return (
            f"#{number} is acknowledged with a legacy entry that names no evidence, so it "
            f"would silence every future state of this tracker. Re-verify it and record "
            f'{{"reason": "...", "evidence": "{observed}"}} — the problem it is currently '
            f"hiding is: {problem}"
        )
    if entry.evidence != observed:
        return (
            f"#{number} is acknowledged for closure evidence {entry.evidence!r}, but it now "
            f"shows {observed!r}. The acknowledgement does not cover this state, so the "
            f"problem stands: {problem}"
        )
    return None


def _label_only_problems(issues: list[dict[str, object]], seen: set[int]) -> list[str]:
    """One finding per issue the dedicated tracker label names and nothing else identifies.

    REPORTED, never classified and never filtered: the label says "tracker",
    the missing title and marker say this scan cannot confirm it, and a closure
    graded on an issue it cannot confirm is a tracker would be a guess either
    way. The label pass used to drop these -- its predicate could discover
    nothing the title and body passes would not -- so a renamed tracker whose
    marker was edited away vanished from the audit and its manual closure read
    as an all-clear (hstack#1576).

    Not acknowledgeable: the remedy lives in the issue (restore the marker or
    the title, or remove the label), and an allowlist entry that outlived the
    marker would silence a tracker nobody can identify. Counted as ``seen`` so
    an acknowledgement granted for its last classified closure is not reported
    as stale while the marker is being restored -- it applies again the moment
    the issue classifies.
    """

    problems: list[str] = []
    for issue in issues:
        number = _tracker_number(issue)
        seen.add(number)
        problems.append(
            f"#{number} is a LABEL-ONLY tracker: it carries the {TRACKER_LABEL_CANONICAL!r} "
            f"label but neither a tracker title nor the {TRACKER_BODY_MARKER} body marker "
            f"(missing, or edited away) — {issue['title']!r}. Its closure was NOT examined, "
            f"because nothing but the label says what it is: restore the marker or the "
            f"title so the next run can classify it, or remove the label if it was never "
            f"a tracker."
        )
    return problems


def audit(
    repo: str, *, limit: int, stale_days: int, now: dt.datetime,
    acknowledged: dict[int, Acknowledgement] | None = None,
) -> AuditReport:
    """Every tracker, classified by how it was closed. Empty problems means clean."""
    acknowledged = acknowledged or {}
    problems: list[str] = []
    counts = dict.fromkeys(CLOSURE_CATEGORIES, 0)
    suppressed: list[tuple[int, str, str]] = []
    seen: set[int] = set()
    scan = list_trackers(repo, limit)
    pages = first_pages(repo, [_tracker_number(tracker) for tracker in scan.trackers])
    for tracker in scan.trackers:
        number = _tracker_number(tracker)
        seen.add(number)
        page = pages.get(number)
        closure = classify_closure(repo, number, page) if page else classify_closure(repo, number)
        counts[closure.kind] = counts.get(closure.kind, 0) + 1
        if closure.kind in ACCOUNTED_FOR:
            continue
        problem = _tracker_problem(tracker, closure, stale_days=stale_days, now=now)
        if problem is not None:
            _file_problem(number, problem, closure, acknowledged.get(number), problems=problems, suppressed=suppressed)
    counts[LABEL_ONLY] = len(scan.label_only)
    problems.extend(_label_only_problems(scan.label_only, seen))
    problems.extend(stale_acknowledgements(acknowledged, seen))
    return AuditReport(problems, counts, sorted(suppressed))


def _file_problem(
    number: int, problem: str, closure: Closure, entry: Acknowledgement | None, *,
    problems: list[str], suppressed: list[tuple[int, str, str]],
) -> None:
    """Report ``problem``, unless a valid acknowledgement suppresses it (an invalid one is reported instead)."""
    if entry is None:
        problems.append(problem)
        return
    objection = _acknowledgement_objection(number=number, entry=entry, closure=closure, problem=problem)
    if objection is not None:
        problems.append(objection)
        return
    suppressed.append((number, problem, entry.reason))


def summarise(report: AuditReport) -> str:
    """Counts per closure category, printed on every run whatever their values.

    "Every tracker was closed by a merged fix PR" was false the moment an
    acknowledgement, a reviewed-commit closure or a commit closer was accepted,
    and it hid which ones.
    """
    counts = report.counts
    line = (
        "deferral-tracker audit: "
        f"{counts['pull-request']} closed by a merged PR, "
        f"{counts['disposition']} closed on a reviewed disposition, "
        f"{counts['sections-done']} closed with every section marked done, "
        f"{counts['commit-closer']} closed by a commit (review status unverifiable), "
        f"{counts['other-closer']} closed by another kind of closer, "
        f"{counts['manual']} closed with no closing reference, "
        f"{counts['open']} still open, "
        # Beside the closure counts, not among them: these were never
        # classified, and a summary that left them out would be a silent
        # omission.
        f"{counts[LABEL_ONLY]} label-only (tracker label, no tracker title or body marker; not classified)"
    )
    if report.acknowledged:
        named = ", ".join(
            f"#{number} ({problem} — acknowledged: {reason})"
            for number, problem, reason in report.acknowledged
        )
        return f"{line}; {len(report.acknowledged)} suppressed by the acknowledgement allowlist ({named})"
    return f"{line}; 0 suppressed by the acknowledgement allowlist"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument(
        # ``default=None``, resolved inside ``main``. A ``default=`` expression is
        # evaluated when the PARSER is built, which happens before any try block
        # -- so a misspelled HSTACK_DEFERRAL_AUDIT_LIMIT escaped as a traceback
        # at exit 1, the code that means FINDINGS, for what is a configuration
        # failure that this script promises to report as 2. It did so even when
        # a perfectly good ``--limit`` was passed, because the default is built
        # whether or not it is used (hstack#1576).
        "--limit", type=int, default=None,
        help="how many issues each search asks for first (default 1000, or HSTACK_DEFERRAL_AUDIT_LIMIT). "
             "From 1000 up, a search that fills it is read on until its end; below, it is refused, "
             "never truncated.",
    )
    parser.add_argument(
        "--stale-days", type=int, default=14,
        help="an open tracker older than this is reported as unresolved",
    )
    parser.add_argument(
        "--acknowledged", default=None,
        help="path to a JSON object mapping tracker number to the evidence that its fix landed; "
             "a missing file is not an error, it suppresses nothing and the run says so",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    inputs = _load_inputs(args)
    if inputs is None:
        return 2
    limit, acknowledged = inputs
    try:
        report = audit(
            args.repo, limit=limit, stale_days=args.stale_days,
            now=dt.datetime.now(dt.UTC), acknowledged=acknowledged,
        )
    except AuditError as exc:
        # A probe failure must never read as "every tracker is accounted for".
        print(f"deferral-tracker audit FAILED to complete: {exc}", file=sys.stderr)
        return 2
    return _print_report(report)


def _load_inputs(args: argparse.Namespace) -> tuple[int, dict[int, Acknowledgement]] | None:
    """The scan window and the acknowledgement allowlist, or None after printing why either is unreadable."""
    try:
        limit = args.limit if args.limit is not None else default_scan_limit()
    except AuditError as exc:
        # Exit 2, not a traceback at 1: an unreadable window is a configuration
        # failure, and 1 means "findings" to everything that reads this code.
        print(f"deferral-tracker audit FAILED to read its scan window: {exc}", file=sys.stderr)
        return None

    try:
        acknowledged = load_acknowledged(args.acknowledged)
    except (OSError, ValueError, AuditError) as exc:
        print(
            f"deferral-tracker audit FAILED to read its acknowledgement allowlist "
            f"{args.acknowledged!r}: {exc}",
            file=sys.stderr,
        )
        return None
    return limit, acknowledged


def _print_report(report: AuditReport) -> int:
    print(summarise(report))
    if not report.problems:
        return 0
    print("deferral-tracker audit: deferred findings may have been dropped", file=sys.stderr)
    for problem in report.problems:
        print(f"  {problem}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
