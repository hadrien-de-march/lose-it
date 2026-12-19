#!/usr/bin/env python3
"""Every REFUSAL a re-stamp must survive, and every declaration it needs.

The I/O half lives in ``scripts/deferral_restamp.py``; this module is one of
its two PURE halves — the shared exception classes and module loader, the
argument shape checks, the TRACKER gates and the body rewrite. What the
CLASSIFIER says about the parent, and the two policy questions asked of it
(the round BUDGET and medium-only ELIGIBILITY), live in
``scripts/deferral_restamp_policy.py``. Nothing in either performs network
I/O, so every refusal in the tool is reachable in a unit test without a single
``gh`` call, and every one of them runs BEFORE the tool's two writes.

WHY SEPARATE MODULES, and not more lines in the tool: the fleet's 400-line
file cap applies to every file a change adds, and the tool alone sat just
under it. The splits are by RESPONSIBILITY rather than at the count: "is
this tracker usable, and what does a re-stamped body look like?", "may this
round be taken at all?" and "how does it talk to GitHub?" are three different
questions.

Three failure classes, three exit codes in the tool:

* :class:`RestampError` — exit 1, fail CLOSED. Bad arguments, a broken
  classifier contract, or a tracker that belongs to ANOTHER parent.
* :class:`TrackerUnusableError` — exit 3, file a FRESH tracker. The tracker is
  absent, closed, unlabelled, or carries no single ``**Source SHA:**`` stamp.
* :class:`RoundBudgetExceededError` — exit 4, fix the MEDIUMs IN THE PARENT.
  The parent has spent its deferral rounds (operator ruling 2026-09-08).
* :class:`NotDeferrableError` — exit 6, this verdict is not deferrable AT ALL.
  The parent's CURRENT-head verdict is not a medium-only deferral, so no
  deferral artifact may be written for it.

The last two are RAISED from ``deferral_restamp_policy`` and the last from
``deferral_restamp_verdict`` as well; they are DECLARED here so one module owns
the exception-to-exit-code contract the tool's ``except`` ladder implements.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from _own_pr_review_state_manifest import ManifestError, Original, add_round, parse_manifest, verdict_originals

_SCRIPTS_DIR = Path(__file__).resolve().parent


class RestampError(RuntimeError):
    """The re-stamp could not be completed (exit 1). Fail closed."""


class TrackerUnusableError(RuntimeError):
    """The tracker cannot be re-stamped in place (exit 3). File a fresh one."""


class RoundBudgetExceededError(RuntimeError):
    """The parent has spent its deferral rounds (exit 4). Fix in the parent."""


class NotDeferrableError(RuntimeError):
    """The verdict is not a medium-only deferral (exit 6). Nothing written."""


def load_script_module(name: str, relative_path: str) -> ModuleType:
    """Load a sibling script BY PATH so its declarations can be reused.

    ``scripts/`` is not an installed package, so the classifier and the defer
    producer cannot be imported by name. Reusing their declarations rather
    than re-typing them is the whole point: a second copy of the round budget,
    or of the findings extractor, is a second answer to one question.
    """
    path = _SCRIPTS_DIR / relative_path
    cached = sys.modules.get(name)
    if cached is not None and getattr(cached, "__file__", "") == str(path):
        # ONE instance per name: a second copy of the classifier would carry a
        # second ``_MAX_DEFERRAL_ROUNDS``, and a second copy of the producer a
        # second set of mode specs — two answers to one question again.
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RestampError(f"cannot load the module at {path}")
    module = importlib.util.module_from_spec(spec)
    # Registered BEFORE exec: ``dataclasses`` reads a class's own module out of
    # ``sys.modules``; unregistered, it raises AttributeError mid-definition.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module




#: The deferral producer, loaded by path; ``load_script_module`` is idempotent
#: per name, so this is the SAME instance the tool and the verdict half use.
_DEFER = load_script_module(
    "_restamp_daemon_orchestrate_defer", "codex_own_pr/_daemon_orchestrate_defer.py"
)

#: The stamp field, taken from the producer that WRITES it (a line of its own,
#: case-insensitive, 7-40 hex), so the re-stamp and the first-round filing can
#: never disagree about what a ``**Source SHA:**`` field is.
_SOURCE_SHA_RE: re.Pattern[str] = _DEFER._TRACKING_ISSUE_SOURCE_SHA_RE

#: The tracker labels the merge gate accepts, case-folded (GitHub label names
#: are case-insensitive), taken from the producer that applies them — the
#: ``deferred-medium`` label and its legacy ``codex:fix`` spelling.
_TRACKER_LABELS_FOLDED: frozenset[str] = frozenset(_DEFER._TRACKER_LABELS_FOLDED)

#: Appended round sections. Counted to derive the next round number.
_ROUND_HEADING_RE = re.compile(r"(?m)^## Round ")

#: A FULL commit SHA. Shared with ``deferral_restamp_verdict.py`` so
#: "is this a head SHA?" is asked with one ruler on both sides of the
#: supplied-vs-current comparison.
FULL_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z")

#: The title prefixes the deferral producer files trackers under, each ending
#: in ``#`` (``Deferred MEDIUM findings from #``), taken from its mode specs so
#: a tracker title is read exactly as it was written.
_TITLE_PREFIXES: tuple[str, ...] = tuple(
    str(spec.issue_title_prefix) for spec in _DEFER._MODE_SPECS.values()
)

#: The number right after a title prefix. ``(?!\d)`` keeps ``#42`` out of ``#421``.
_TITLE_PARENT_RE = re.compile(r"\A(\d+)(?!\d)")

#: An EXPLICIT parent declaration line in a tracker body: the producer's
#: ``Parent PR: <pull URL or #N>`` and a hand-written ``Parent: [owner/repo]#N``.
#: Line-anchored, so a finding that merely MENTIONS a PR number declares
#: nothing. The repository is CAPTURED, never discarded: ``another/project``'s
#: PR #N is not this repository's PR #N.
_BODY_PARENT_RE = re.compile(
    r"(?mi)^[ \t]*Parent(?: PR)?:[ \t]*"
    r"(?:(?P<qual>[\w.-]+/[\w.-]+)?#(?P<num>\d+)"
    r"|https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/pull/(?P<url_num>\d+))(?![\w/])"
)



@dataclass(frozen=True)
class TrackerIssue:
    """One tracker issue as ``gh issue view`` reports it."""

    number: int
    state: str
    title: str
    body: str
    labels: tuple[str, ...]



def validate_arguments(args: argparse.Namespace) -> str:
    """EVERY command-line shape check, in ONE place, before any network I/O.

    A check drifting below the first ``gh`` call turns a typo into a message
    blaming GitHub (pinned by ``test_deferral_argument_validation_precedes_io``).
    The head must be FULL length: the 12-char abbreviation
    ``own_pr_review_state.py`` prints re-stamps into a shape the gate rejects.
    """
    pr: int = args.pr
    issue: int | None = args.issue
    if pr <= 0:
        raise RestampError(f"--pr {pr} is not a PR number")
    if issue is not None and issue <= 0:
        raise RestampError(f"--issue {issue} is not an issue number")
    head: str = str(args.head).strip()
    if not FULL_SHA_RE.match(head):
        raise RestampError(
            f"--head {args.head!r} is not a full commit SHA (expected 40 hex). "
            "Resolve it: gh api repos/<owner>/<repo>/pulls/<pr> -q .head.sha"
        )
    return head.lower()




def tracker_parent_declarations(issue: TrackerIssue) -> tuple[tuple[str, int], ...]:
    """The ``(repository, PR)`` parents the tracker EXPLICITLY declares, de-duplicated.

    ``repository`` is ``""`` for a bare ``#N`` (this repository by GitHub's own
    reading) and ``owner/name`` for a qualified reference or a pull URL.

    Two declaration forms, and nothing else: the producer's TITLE
    (``Deferred MEDIUM findings from #<parent>``) and a body line
    ``Parent PR: <#N or pull URL>`` / ``Parent: #N`` (an agent's hand-written
    tracker may carry the parent only there). An incidental ``#N`` in the
    findings is NOT a declaration: counting every mention let another
    parent's tracker whose findings cite this PR pass as this PR's own.
    """
    declared: list[tuple[str, int]] = []
    title = issue.title.strip()
    for prefix in _TITLE_PREFIXES:
        if title.startswith(prefix):
            match = _TITLE_PARENT_RE.match(title[len(prefix):])
            if match is not None:
                declared.append(("", int(match.group(1))))
    for match in _BODY_PARENT_RE.finditer(issue.body):
        qualifier = match.group("qual") or match.group("url_repo") or ""
        number = match.group("num") or match.group("url_num")
        declared.append((qualifier, int(number)))
    return tuple(dict.fromkeys(declared))


def _declares_this_parent(declaration: tuple[str, int], *, parent_pr: int, repo: str) -> bool:
    """A bare ``#N`` is this repository's; a qualified one must NAME this repository."""
    qualifier, number = declaration
    return number == parent_pr and (not qualifier or qualifier.lower() == repo.lower())


def require_tracker_names_parent(issue: TrackerIssue, *, parent_pr: int, repo: str) -> None:
    """PROVE the tracker belongs to THIS parent, and ONLY to it, before any write.

    Without it an ``--issue`` pointing at ANOTHER parent's open, labelled
    tracker passed every gate, and that tracker's ``**Source SHA:**`` was
    rewritten to this parent's head with this parent's findings appended --
    corrupting a deferral that belongs to someone else while leaving this one
    untracked. So the tracker must DECLARE this parent
    (:func:`tracker_parent_declarations`) and declare no other: a declaration
    of a second parent is a conflict, never resolved in this parent's favour.
    "This parent" is ``repo``'s PR ``parent_pr``: a matching NUMBER in another
    repository's pull URL is another parent.

    Exit 1 rather than 3: "file a FRESH tracker" is the wrong remedy for a
    mis-typed ``--issue``, since this parent's real tracker may be open and
    filing a second one manufactures the duplicate the tracking-issue
    idempotency gate exists to refuse. Fail CLOSED instead.
    """
    declared = tracker_parent_declarations(issue)
    if declared and all(_declares_this_parent(d, parent_pr=parent_pr, repo=repo) for d in declared):
        return
    named = ", ".join(f"{qualifier}#{number}" for qualifier, number in declared) or "no parent at all"
    raise RestampError(
        f"tracker #{issue.number} does not name parent PR #{parent_pr} (of {repo}) as its "
        f"only parent: it declares {named} (title: {issue.title!r}; a body "
        "declaration is a `Parent PR:`/`Parent:` line, a mention elsewhere is "
        f"not). Re-stamping it would move ANOTHER parent's Source SHA onto PR "
        f"#{parent_pr}'s head and append PR #{parent_pr}'s findings to their "
        f"tracker. Correct --issue, or drop it and let the lookup resolve the "
        f"tracker from PR #{parent_pr}'s own deferral cross-links."
    )


def require_usable_tracker(issue: TrackerIssue, *, parent_pr: int, repo: str) -> None:
    """Refuse a tracker the gate could not honour; each message names its value.

    ``parent_pr`` is REQUIRED, not a convenience: the association check cannot
    be forgotten by a caller that never had to supply the parent.
    """
    if issue.state != "OPEN":
        raise TrackerUnusableError(
            f"tracker #{issue.number} is not open: state={issue.state} — moving a "
            "settled deferral's stamp re-opens it. File a FRESH tracker."
        )
    if not _TRACKER_LABELS_FOLDED & {label.casefold() for label in issue.labels}:
        raise TrackerUnusableError(
            f"tracker #{issue.number} lacks a {sorted(_TRACKER_LABELS_FOLDED)} label the gate "
            f"validates on: labels={list(issue.labels)}. File a FRESH tracker."
        )
    require_tracker_names_parent(issue, parent_pr=parent_pr, repo=repo)


def round_number(body: str) -> int:
    """The round a re-stamp of *body* records: the ORIGINAL filing is round 1 and writes no heading."""
    return 2 + len(_ROUND_HEADING_RE.findall(body))


def rewrite_tracker_body(*, body: str, issue_number: int, head: str, block: str) -> str:
    """The re-stamped body: stamp MOVED to ``head``, this round's block APPENDED.

    The stamp is rewritten in place in the exact bold-backtick form the gate
    matches, so the body never grows a second one. ``k`` counts the headings
    already there: the ORIGINAL filing is round 1 and writes none.
    """
    matches = list(_SOURCE_SHA_RE.finditer(body))
    if not matches:
        raise TrackerUnusableError(
            f"tracker #{issue_number} carries no `**Source SHA:** `<sha>`` stamp, so "
            "it fails the merge gate's contract — file a FRESH tracker."
        )
    if len(matches) > 1:
        raise TrackerUnusableError(
            f"tracker #{issue_number} carries {len(matches)} `**Source SHA:**` stamps "
            f"({', '.join(m.group(1) for m in matches)}): which is live is ambiguous, "
            "so file a FRESH tracker rather than guessing."
        )
    match = matches[0]
    # Only the SHA group is replaced, so the field keeps its own line and
    # whatever spelling/whitespace the producer wrote around it.
    stamped = f"{body[: match.start(1)]}{head}{body[match.end(1):]}"
    k = round_number(body)
    return f"{stamped.rstrip()}\n\n## Round {k} — {head}\n\n{block.strip()}\n"


def recorded_round(body: str, *, issue_number: int, head: str, block: str) -> int | None:
    """The round *body* ALREADY records for *head* with exactly *block*, ``None`` when it records none.

    Round 7 of #4704: a re-stamp whose issue edit landed and whose cross-link
    post failed is retried; counting headings again would add the SAME head and
    findings as one more round. A body stamped at *head* whose last round is not
    this block refuses: the head alone never proves the findings match.

    Round 8: a FIRST filing at *head* (no round heading) is round 1, so a retry
    after its cross-link post failed can post the cross-link; the caller proves
    its findings are this verdict's (:func:`restamped_body`).
    """
    stamps = [m.group(1).lower() for m in _SOURCE_SHA_RE.finditer(body)]
    if stamps != [head.lower()]:
        return None
    k = round_number(body) - 1
    if k == 1 or body.rstrip().endswith(f"## Round {k} — {head}\n\n{block.strip()}"):
        return k
    raise RestampError(
        f"tracker #{issue_number} is already stamped at {head}, but its last round section is not this "
        "verdict's findings; refusing to add a duplicate round. Read the tracker and the parent's cross-links."
    )


def with_manifest_round(body: str, *, round_no: int, verdict: str, issue_number: int, grades_originals: bool) -> str:
    """hstack#4702: APPEND this round's MEDIUM rows to the tracker's originals manifest, before any write.

    A tracker filed without the manifest stays without one (a later round
    alone would hide the earlier originals); a malformed one refuses (exit 1).
    Round 8 of #4704: nothing is written unless the base declares
    ``review.grades_originals: true``; a manifest tracker re-stamped while it
    is off refuses rather than leave a round its reviewer cannot grade.
    """
    try:
        checked_manifest(body, grades_originals=grades_originals)
        return add_round(body, round_no, verdict, create=False) if grades_originals else body
    except ManifestError as exc:
        raise RestampError(f"tracker #{issue_number}: originals manifest: {exc}") from exc


def checked_manifest(body: str, *, grades_originals: bool) -> list[Original] | None:
    """The tracker's manifest, refused while the base sets ``review.grades_originals`` off.

    Round 9 of #4704: EVERY path that posts a cross-link for a tracker calls
    this, the first re-stamp and the retry at an already recorded head alike,
    so a manifest tracker never gains a cross-link its reviewer cannot grade.
    """
    listed = parse_manifest(body)
    if listed is not None and not grades_originals:
        raise ManifestError(
            "the tracker carries one but the base sets review.grades_originals off, so this round "
            "would go unrecorded; turn the knob on in the base or file a FRESH tracker"
        )
    return listed


def _first_filing_matches(body: str, *, issue_number: int, verdict: str) -> None:
    """Round 8 of #4704: a first filing WITHOUT a manifest is this verdict only if it carries every MEDIUM line."""
    from codex_own_pr.deferral_tracker_key import missing_verbatim_lines, verdict_medium_record_lines

    if missing_verbatim_lines(verdict_medium_record_lines(verdict), body):
        raise RestampError(
            f"tracker #{issue_number} was filed at this head, but it does not carry every MEDIUM line of this "
            "verdict verbatim; refusing to reuse it. Read the tracker and the parent's cross-links."
        )


def restamped_body(
    body: str, *, issue_number: int, head: str, block: str, verdict: str, grades_originals: bool
) -> str | None:
    """The tracker body to write, or ``None`` when this exact round is ALREADY recorded (round 7 of #4704).

    A retry after a failed cross-link post reuses the round the first attempt
    wrote, once its manifest entries are this verdict's MEDIUM rows; the
    cross-link is then posted without editing the tracker again.
    """
    done = recorded_round(body, issue_number=issue_number, head=head, block=block)
    if done is None:
        return with_manifest_round(
            rewrite_tracker_body(body=body, issue_number=issue_number, head=head, block=block),
            round_no=round_number(body), verdict=verdict, issue_number=issue_number,
            grades_originals=grades_originals,
        )
    try:
        listed = checked_manifest(body, grades_originals=grades_originals)
        wanted = verdict_originals(verdict, done) if listed is not None else []
    except ManifestError as exc:
        raise RestampError(f"tracker #{issue_number}: originals manifest: {exc}") from exc
    mine = [entry for entry in listed or [] if entry["id"].split(".")[0] == str(done)]
    if listed is None and done == 1:
        _first_filing_matches(body, issue_number=issue_number, verdict=verdict)
    if listed is not None and mine != wanted:
        raise RestampError(
            f"tracker #{issue_number} records round {done} at {head}, but its manifest entries for that round are "
            "not this verdict's MEDIUM rows; refusing to reuse or duplicate it"
        )
    return None
