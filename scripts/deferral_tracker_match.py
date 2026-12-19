#!/usr/bin/env python3
"""The deferral-tracker MODEL: what a tracker is, and when two name one deferral.

Split out of ``check_deferral_duplicate.py`` by RESPONSIBILITY so no module of
the tool reaches the 400-line file cap: this module knows how a tracker issue
LOOKS (its ``**Source SHA:**`` stamps, the parent it names) and nothing about
``gh``. ``deferral_tracker_listing.py`` fetches trackers, ``deferral_duplicate_report.py``
prints verdicts, ``check_deferral_duplicate.py`` is the CLI. All three, and
``deferral_pickup.py``, match with the functions here, so filing and pickup can
never disagree about what "the same deferral" means.

Ported from the reference consumer repository; the ``#NNNN`` numbers in these
comments are that repository's issues and PRs, kept as provenance for the
measured failures each rule answers.
"""

from __future__ import annotations

import importlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _deferral_theme_close import SectionState  # noqa: E402 — sys.path bootstrap must precede the import
from _deferral_theme_sections import is_theme_tracker  # noqa: E402 — same bootstrap
from deferral_tracker_probe import (  # noqa: E402 — sys.path bootstrap must precede the import
    TRACKER_LABEL_CANONICAL,
    TRACKER_LABELS,
)

#: The stamp both producers write — ``build_tracking_issue_body`` in
#: ``scripts/codex_own_pr/_daemon_orchestrate_defer.py`` and the hand-written
#: agent form documented in CLAUDE.md. Bold marker, backticked SHA.
_SOURCE_SHA_RE = re.compile(r"\*\*Source SHA:\*\*\s*`([0-9a-fA-F]{7,40})`")

#: The label the MERGE GATE keys on. A tracker without it cannot satisfy the
#: gate it was created for, so its absence is a defect worth reporting — but
#: NOT a reason to skip the row while looking for duplicates. The ONE
#: definition lives in ``deferral_tracker_probe.py``.
_TRACKER_LABEL = TRACKER_LABEL_CANONICAL

#: Labels that make an issue a PLAUSIBLE tracker. The candidate query is the
#: UNION, never the intersection.
#:
#: CLAUDE.md documents this duplicate class as keyed on the TITLE varying
#: between producers — the daemon writes a deterministic
#: `Deferred MEDIUM findings from #<parent>` and an agent writes a human
#: summary — and prescribes the Source SHA as "the key neither session can
#: vary". That is right about the SHA and incomplete about the QUERY: the
#: label is a SECOND axis that varies between producers exactly like the title
#: does, and filtering on it means the SHA comparison is never reached.
#:
#: That is not hypothetical. #6584 carried `codex:fix` only, so the check
#: returned OK for parent #6582 at `ecae38eb8355…` and #6590 was filed against
#: the same (parent, SHA) 2.5h later. #6584's title was the daemon's
#: deterministic form, so title-hardening WOULD have matched it — the label
#: filter is what dropped the row (issue #6599).
_CANDIDATE_LABELS = TRACKER_LABELS


class DuplicateCheckError(RuntimeError):
    """The check could not be completed — the caller must not proceed."""


@dataclass(frozen=True)
class TrackerIssue:
    """One OPEN candidate tracker issue as seen by the check."""

    number: int
    title: str
    body: str
    #: The issue's labels. Carried so a tracker that is a real duplicate but
    #: MISSING `deferred-medium` can be reported as malformed rather than
    #: silently accepted: the merge gate keys on that label, so an unlabelled
    #: tracker is not merely a dedup blind spot — it is a deferral that cannot
    #: satisfy the gate it was created for.
    labels: tuple[str, ...] = ()
    #: A THEME tracker's sections, seal and ticks (theme-medium-trackers PR 3), read from its comments by the
    #: listing; ``None`` for a per-parent tracker, whose stamps live in its body.
    theme: SectionState | None = None


def require_theme_state(issue: TrackerIssue) -> SectionState | None:
    """The theme state of a theme tracker, ``None`` for a per-parent one; an unread theme tracker REFUSES.

    A theme tracker's body carries no ``**Source SHA:**`` stamp, so matching its body would read every one of
    its sections as absent and authorise a duplicate filing or a second pickup.
    """
    if issue.theme is None and is_theme_tracker(issue.title, issue.body):
        raise DuplicateCheckError(
            f"#{issue.number} ({issue.title}) is a theme tracker whose section comments were not read; "
            "refusing to match it by its body, which carries no Source SHA"
        )
    return issue.theme


def theme_section_matches(state: SectionState, parent_pr: int, head_sha: str) -> bool:
    """True when a COUNTED section (before the seal) of ``state`` is this (parent PR, Source SHA)."""
    return any(s.parent == parent_pr and shas_match(s.source_sha, head_sha) for s in state.counted)


def parse_source_shas(body: str) -> list[str]:
    """Every ``**Source SHA:** `<sha>``` stamp in an issue body, lowercased.

    A re-stamped tracker (the parent was pushed for a ci-red fix, so the
    deferral was re-anchored) carries the NEW stamp in the live position and
    the OLD one quoted in its re-stamp note. Both are returned: a session
    landing on the old SHA must still find the tracker, or it files a second
    one for a deferral that has merely moved.
    """
    return [m.group(1).lower() for m in _SOURCE_SHA_RE.finditer(body)]


def shas_match(left: str, right: str) -> bool:
    """True when two stamps name the same commit.

    Stamps are written full-length, but issue prose (and #6019 itself) cites
    abbreviated forms, so the comparison is prefix-based in either direction
    with an explicit 7-character floor — shorter than that is not a SHA and is
    rejected rather than matched loosely.
    """
    a, b = left.strip().lower(), right.strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


#: Every spelling of a GitHub issue/PR reference, with its repository when it
#: names one: ``#N``, ``owner/repo#N``, and ``github.com/owner/repo/(pull|issues)/N``.
#: One pattern for all of them, so no reader of references can learn a spelling
#: another reader still misses (the URL form was missed twice, in two readers).
_REFERENCE_RE = re.compile(
    r"(?:(?P<qual>[\w.-]+/[\w.-]+))?#(?P<num>\d+)"
    r"|github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/(?:pull|issues)/(?P<url_num>\d+)",
    re.IGNORECASE,
)


def references(text: str, number: int, repo: str = "") -> bool:
    """True when ``text`` names ``repo``'s issue/PR ``number`` in any spelling.

    A bare ``#N`` is this repository's by GitHub's own reading; a qualified
    ``owner/repo#N`` or a URL counts only when it names ``repo`` (compared
    case-insensitively), so ``other/project#N`` is another repository's item. An
    empty ``repo`` accepts bare references only. Numbers are compared whole:
    ``#60051`` is not ``#6005``.
    """
    for found in _REFERENCE_RE.finditer(text):
        named = found.group("qual") or found.group("url_repo") or ""
        raw_number = found.group("num") or found.group("url_num")
        if int(raw_number) == number and (not named or named.lower() == repo.lower()):
            return True
    return False


def references_parent(issue: TrackerIssue, parent_pr: int, repo: str = "") -> bool:
    """True when the tracker names ``repo``'s parent PR in its title or body, in any spelling.

    Keyed on the REFERENCE rather than on the title SHAPE: the daemon's title
    and an agent's title differ, and a tracker may name its parent only as
    ``Parent PR: https://github.com/<repo>/pull/N`` — missing that let a second
    tracker be filed for a (parent, Source SHA) that already had one.
    """
    return references(issue.title, parent_pr, repo) or references(issue.body, parent_pr, repo)


def declares_parent(issue: TrackerIssue, parent_pr: int, repo: str = "") -> bool:
    """True when the tracker declares ``repo``'s PR ``parent_pr`` as its ONLY parent.

    STRICTLY NARROWER than :func:`references_parent`, and deliberately so.
    ``references_parent`` matches ``#<parent>`` ANYWHERE, which is right for the
    duplicate question — there it is conjoined with a matching Source SHA, so
    a tracker for some other PR cannot collide. The RE-STAMP question has no
    second key: it matches the parent while the SHAs deliberately DIFFER, and
    exit 3 prescribes MUTATING the named issue. A prose mention once nominated
    another PR's tracker for exactly that (#9080 -> #9088).

    The rule is not restated here: it is ``deferral_restamp_gates.
    require_tracker_names_parent``, the gate the re-stamp TOOL itself enforces
    before it writes (a producer title prefix, or a ``Parent PR:``/``Parent:``
    line; every declaration must name this parent, a qualified one this
    ``repo``). A second copy of the rule is how this check could nominate a
    tracker the tool then refuses. An empty ``repo`` never matches a
    repository-qualified declaration — that fails closed, toward filing.
    """
    gates = _restamp_gates()
    try:
        gates.require_tracker_names_parent(issue, parent_pr=parent_pr, repo=repo)
    except gates.RestampError:
        return False
    return True


def _restamp_gates() -> ModuleType:
    """``deferral_restamp_gates`` beside this file, imported only when a re-stamp question is asked.

    Deferred because it loads the deferral producer to read its title
    prefixes; the duplicate question never needs it.
    """
    return importlib.import_module("deferral_restamp_gates")


def find_duplicates(
    *, issues: list[TrackerIssue], parent_pr: int, head_sha: str, repo: str = ""
) -> list[TrackerIssue]:
    """Trackers in ``issues`` that already cover this (parent PR, Source SHA).

    State-agnostic BY DESIGN: the caller decides which population to ask
    about. ``_check`` asks it twice — once over the OPEN trackers and once
    over the CLOSED ones — because an already-RESOLVED deferral of this exact
    (parent, Source SHA) is just as much a reason not to file as a live one,
    and reading it as absence is how #10191 and #10192 were filed (#10193).
    """
    return [issue for issue in issues if _covers(issue, parent_pr, head_sha, repo)]


def _covers(issue: TrackerIssue, parent_pr: int, head_sha: str, repo: str) -> bool:
    """A theme tracker covers the deferral through its SECTION; a per-parent one through its body stamps."""
    state = require_theme_state(issue)
    if state is not None:
        return theme_section_matches(state, parent_pr, head_sha)
    return references_parent(issue, parent_pr, repo) and any(
        shas_match(stamp, head_sha) for stamp in parse_source_shas(issue.body)
    )


def find_restamp_candidates(
    *, issues: list[TrackerIssue], parent_pr: int, head_sha: str, repo: str = ""
) -> list[TrackerIssue]:
    """OPEN trackers for this parent whose stamps all name an EARLIER head.

    These are RE-STAMP candidates, not duplicates: the deferral of this parent
    is already tracked, but by an earlier ROUND's Source SHA. Under the
    2026-09-08 ruling a repeat medium-only round moves the existing tracker's
    stamp to the new head and appends its findings, so filing a second tracker
    here would manufacture the duplicate this module exists to prevent.
    """
    candidates: list[TrackerIssue] = []
    for issue in issues:
        # A theme tracker is never re-stamped: a later round of the parent is a NEW section comment
        # (append-only rounds, theme-medium-trackers plan), so it is never a re-stamp candidate.
        if require_theme_state(issue) is not None:
            continue
        # DECLARES, not merely references — see `declares_parent` for the
        # measured false positive this closes (#9080 nominated #9087's
        # tracker for mutation on a prose mention).
        if not declares_parent(issue, parent_pr, repo):
            continue
        stamps = parse_source_shas(issue.body)
        # No parseable stamp is NOT a candidate. It cannot be PROVEN to be an
        # earlier round of this deferral — an unstamped issue that merely
        # mentions `#<parent>` may be any issue at all — and an empty
        # `parse_source_shas` is the same "cannot prove" that the duplicate
        # side already fails closed on. Re-stamping it would move a deferral
        # stamp onto an issue never established to be a deferral tracker.
        if not stamps:
            continue
        # A stamp that matches the head belongs to the DUPLICATE path, which
        # the caller consults first; this row is that round, not an earlier one.
        if any(shas_match(stamp, head_sha) for stamp in stamps):
            continue
        candidates.append(issue)
    return candidates


def find_mention_only_trackers(
    *, issues: list[TrackerIssue], parent_pr: int, head_sha: str, repo: str = ""
) -> list[TrackerIssue]:
    """Stamped OPEN trackers that MENTION this parent without declaring it.

    These are what the re-stamp path used to act on. They are reported so the
    narrowing is visible rather than silent: if one of them really is this
    parent's tracker under a phrasing neither producer writes, the caller can
    see it and re-stamp by hand instead of filing a second one — typically by
    adding the ``Parent PR: #<parent>`` line the re-stamp gate accepts.
    """
    return [
        issue
        for issue in issues
        if require_theme_state(issue) is None
        and references_parent(issue, parent_pr, repo)
        and not declares_parent(issue, parent_pr, repo)
        and parse_source_shas(issue.body)
        and not any(
            shas_match(stamp, head_sha) for stamp in parse_source_shas(issue.body)
        )
    ]
