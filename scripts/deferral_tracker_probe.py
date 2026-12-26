#!/usr/bin/env python3
"""GitHub-facing half of the deferral-tracker audit: find the trackers, and
establish HOW each one was closed.

Split out of ``audit_deferral_trackers.py``, which keeps the reporting and the
CLI. Every module stays under the fleet 400-line cap: this one FINDS the
trackers, ``deferral_closure_fetch`` reads a timeline, ``deferral_closure_probe``
decides which closure speaks for a tracker, ``deferral_commit_closure`` and
``deferral_pull_request_closure`` decode one closer of each type, and
``deferral_audit_fields`` holds the error type and the field readers they all
share -- the only seam that creates no import cycle, since everything else worth
extracting needs ``AuditError``.

Evidence that a deferral was honoured is REVIEWED code that closed the tracker:
a merged pull request recorded as the ``ClosedEvent`` closer, or a commit closer
that a merged pull request carried onto the default branch. Whether a commit
closer was reviewed is LOOKED UP, never inferred from the closer type — hstack
#1224 was closed by a commit that merged PR #1226 carried, and calling that an
unreviewed direct push was an accusation the response does not support.

NEITHER scan may truncate: the tracker search refuses a saturated window, the
closure timeline is paged to exhaustion, and a commit whose associated-PR page
fills up without a merged PR is refused rather than accused. Successful
responses are VALIDATED rather than coerced, so a shape this script cannot read
raises ``AuditError`` (the caller's exit 2, "I could not look") instead of
falling through to the exit code that means "I looked and found problems".
"""

from __future__ import annotations

import subprocess
from typing import NamedTuple

# Used HERE. The blanket unused-import suppression this statement used to carry
# claimed a re-export for ``_bool_field``, ``_int_field`` and ``_unreadable`` too,
# which nothing reaches through this module at all -- their consumers import
# them from ``deferral_audit_fields`` directly -- so it was asserting a
# re-export about names that were simply unused (round-18 review of
# hstack#1576). The ``gh issue list`` row readers moved there in round 20, when
# this file had six lines of its budget left and the label pass grew a second
# output; they are called by these names below.
from deferral_audit_fields import (
    _SCAN_LIMIT_VAR,
    _SEARCH_RESULT_CAP,
    _decode_tracker_list,
    _tracker_body,
    _tracker_number_for_dedupe,
    _tracker_title,
)

# RE-EXPORTED, and the redundant alias is what says so rather than a silenced
# warning: this module is the ONE entry point for the audit, so
# ``audit_deferral_trackers`` and ``deferral_acknowledgements`` import these
# names from here rather than learning which split module happens to define
# them.
from deferral_audit_fields import AuditError as AuditError
from deferral_audit_fields import default_scan_limit as default_scan_limit

# Every tracker title the fleet actually produces. The mixed-severity form is
# emitted by BOTH own-pr daemons -- claude-own-pr-daemon.sh and the codex
# _daemon_orchestrate_defer -- and was missing here, so those trackers came
# back from the broad search and were then filtered out before classification.
# A manually closed or stale mixed tracker therefore left the scheduled audit
# exiting 0, which is the one outcome this audit exists to prevent (review of
# hstack#1576). test_the_prefixes_cover_every_title_the_fleet_produces reads
# the producers and fails when a fourth form appears.
TRACKER_TITLE_PREFIXES = (
    "Deferred MEDIUM findings from #",
    # The THEME tracker (theme-medium-trackers): one issue per theme, a section comment per parent.
    "Deferred MEDIUM findings, theme ",
    "Deferred HIGH findings from #",
    "Deferred findings from #",
)
TRACKER_SEARCH = "Deferred in:title"
# The LABEL every deferral tracker is filed with (deferral Rule 3). Titles are
# mutable, and while a title was the only way in, renaming a tracker removed it
# from the scan entirely -- so a renamed tracker closed by hand without a fix
# read as an all-clear, which is the one outcome this audit exists to prevent
# (review of hstack#1576). Two independent signals now, unioned: a rename alone
# no longer hides a tracker, and neither does a label someone stripped.
# BOTH labels, because the canonical one is not the legacy one. Deferral
# producers file and migrate trackers as ``deferred-medium`` and explicitly
# REMOVE ``codex:fix``, so a scan that asked only for the legacy label never saw
# a current tracker by label at all -- the signal was there and pointed at the
# wrong thing, which is worse than a missing signal because it reads as covered
# (review of hstack#1576). ``codex:fix`` stays for trackers filed before the
# migration; a tracker carrying either is worth looking at.
#
# The two labels are NOT the same kind of evidence, and the scan treats them
# differently when the label is the ONLY thing that identifies an issue:
#
#   * ``deferred-medium`` is DEDICATED. Only the deferral producers apply it
#     (claude-own-pr-daemon.sh orchestrate-defer, the codex
#     _daemon_orchestrate_defer), so an issue carrying it IS a tracker, however
#     its title and body were edited since. One whose title was renamed AND
#     whose marker was edited away used to be filtered out by the predicate
#     below -- the label pass could discover nothing the title and body passes
#     would not -- and its manual closure then read as an all-clear, the one
#     outcome this audit exists to prevent (round-20 review of hstack#1576).
#     Such an issue is now returned SEPARATELY, as ``TrackerScan.label_only``,
#     for the audit to report by number and title; it is never classified,
#     because nothing but the label says what it is, and never dropped.
#   * ``codex:fix`` is SHARED: it is the auto-fixer intake label, and measured
#     on hstack 13 of the 49 issues carrying it are ordinary bug reports and
#     smoke tests. For it the label alone is NOT evidence -- an unrelated issue
#     admitted on the label reported a dropped deferral that never existed and
#     failed the scheduled job (earlier round) -- so a codex:fix issue that
#     neither a title nor the marker identifies is not a tracker and is
#     dropped, exactly as a title hit outside the prefixes is.
TRACKER_LABEL_CANONICAL = "deferred-medium"
TRACKER_LABEL_LEGACY = "codex:fix"
TRACKER_LABELS = (TRACKER_LABEL_CANONICAL, TRACKER_LABEL_LEGACY)
#: The legacy name, kept for any consumer importing it.
TRACKER_LABEL = TRACKER_LABEL_LEGACY
# What makes a LABEL-found issue a deferral tracker the scan can CLASSIFY,
# rather than merely an issue carrying a label. Deferral Rule 3 requires every
# tracking issue body to carry this line, so a RENAMED tracker still matches
# while an unrelated codex:fix issue does not -- both holes stay closed.
TRACKER_BODY_MARKER = "**Source SHA:**"
# The search that FINDS a tracker by that marker. GitHub code search does not
# index the asterisks, so the query asks for the words and the marker itself
# is re-checked against the body of every row that comes back -- the search
# widens the net, `_is_deferral_tracker` decides.
TRACKER_BODY_SEARCH = "\"Source SHA\" in:body"
# Also the precedence order used to pick the strongest evidence across a
# tracker's whole ClosedEvent history; ``open`` never competes.
CLOSURE_CATEGORIES = (
    "pull-request", "disposition", "sections-done", "commit-closer", "other-closer", "manual", "open",
)
# A reviewed disposition also accounts for a manual closure (disposition_evidence), and so do the watchdog's
# own done marks on every section of a theme tracker that it closed itself (deferral_marks_closure).
# Otherwise only a tracker closed BY a merged pull request is certainly accounted for.
#
# There used to be two commit categories, splitting on whether an associated
# pull request had merged, and "commit-in-merged-pr" counted as clean. Two
# reviews showed that split cannot be made soundly from this API, and it was
# wrong in BOTH directions:
#
#   * GitHub marks a pull request merged when its commits reach the default
#     branch, INCLUDING by a direct push. So a genuine direct push presented
#     as "carried by merged #N" and the audit exited clean -- the false CLEAN
#     this whole scan exists to prevent.
#   * The base name was compared against the repository's CURRENT default
#     branch, but a historical pull request records the branch that was
#     default THEN. After a rename, a commit genuinely introduced by review
#     was reported as an unreviewed direct push -- a false RED, which gets a
#     scheduled audit switched off.
#
# No comparison satisfies both, because the question -- did this commit reach
# the default branch through review? -- is not one the associatedPullRequests
# data answers. So the probe stops answering it. A commit closer is reported
# WITH its evidence (the oid, and every associated merged pull request with
# the branch it merged into) for a human to judge in seconds, rather than
# certified either way by an inference that has now been wrong twice
# (review of hstack#1576). The one exception asks a different question: a commit
# that IS the merge commit of a merged pull request is judged as that pull
# request's closure, the same checks included (hstack#2389).
ACCOUNTED_FOR = ("pull-request", "disposition", "sections-done")

# The ClosedEvent history is PAGED TO EXHAUSTION, never windowed: a tracker
# closed by its merged fix PR and then closed by hand N more times has that PR
# outside any tail window of N, and would report as having no fix PR at all.
# The page ceiling is only a refusal backstop against a server that never clears
# hasNextPage; 100 * 100 events is far beyond any real tracker.
_CLOSER_PAGE_SIZE = 100
_MAX_CLOSER_PAGES = 100
# One merged associated PR is all the evidence a commit closer needs, so this
# window only has to be wide enough that filling it is implausible; when it DOES
# fill with no merged PR the probe refuses rather than reporting a direct push.
ASSOCIATED_PR_PAGE_SIZE = 20

#: How many of a closing pull request's OWN commits are read. The merge commit
#: is compared against THAT set rather than against `headRefOid`, which moves:
#: a branch that receives another commit after its pull request merged changes
#: the head while the recorded merge commit stays put, and a direct push then
#: read as a merge GitHub performed (round-15 review). A truncated list is
#: reported as unverifiable rather than assumed not to contain the commit.
CLOSER_COMMIT_PAGE_SIZE = 100


class Closure(NamedTuple):
    """How one tracker was closed, plus the evidence behind that classification."""

    kind: str
    actor: str
    reference: str
    #: The ``ClosedEvent``'s own ``createdAt``. ``kind``/``actor``/``reference``
    #: describe HOW a tracker was closed and cannot separate two closures that
    #: happened the same way -- a manual close, a reopen, and a second manual
    #: close by the same person produce byte-identical triples, so an
    #: acknowledgement granted for the first silently covered the second
    #: (review of hstack#1576). Defaulted so a Closure built without one still
    #: constructs.
    closed_at: str = ""
    #: The ``ClosedEvent``'s own node id, which is what makes an event
    #: identifiable AS an event. The instant cannot: GitHub stamps the timeline
    #: at SECOND resolution and the timeline logic here explicitly supports
    #: close/reopen/re-close inside one second, so a same-actor same-second
    #: re-close matched the acknowledgement granted for the closure before it
    #: and the dropped fix went unreported (round-18 review of hstack#1576).
    #: Empty ONLY for a tracker that names no event at all -- one still open
    #: and never closed.
    event_id: str = ""


#: The audit's summary key for ``TrackerScan.label_only``. Not a closure
#: category: those issues are never classified, so they are counted beside the
#: closure counts rather than among them.
LABEL_ONLY = "label-only"


class TrackerScan(NamedTuple):
    """What the discovery passes found, split by what this scan can SAY about it.

    ``trackers`` are the issues a tracker title or the Rule 3 body marker
    identifies; their closures get classified. ``label_only`` are the issues
    carrying the DEDICATED tracker label and nothing else this scan recognises
    -- renamed AND with the marker edited away, or labelled by hand. The label
    is evidence, so they are returned for the audit to REPORT by number and
    title rather than filtered out (round-20 review of hstack#1576); they are
    not classified, because nothing establishes what they are -- that absence
    is the finding. Disjoint by construction: an issue with a title prefix or
    the marker is a tracker whichever pass found it.
    """

    trackers: list[dict[str, object]]
    label_only: list[dict[str, object]]


def _gh(args: list[str]) -> str:
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True)
    except OSError as exc:
        # An OSError from the EXEC itself -- gh absent, not executable, or the
        # PATH entry gone -- escaped past main's probe-failure handler and left
        # the audit exiting 1, the code reserved for real findings. "I could
        # not run the tool" is the definition of exit 2 (review of
        # hstack#1576).
        raise AuditError(
            f"could not run `gh {' '.join(args)}`: {exc}. The audit needs the GitHub CLI "
            "on PATH and executable; without it no tracker can be probed at all."
        ) from exc
    if result.returncode != 0:
        raise AuditError(f"gh {' '.join(args)} failed (rc={result.returncode}): {result.stderr.strip()[:300]}")
    return result.stdout


def list_trackers(repo: str, limit: int) -> TrackerScan:
    """Every deferral tracker in the repository, open or closed -- and, apart,
    every issue the dedicated tracker label names that nothing else identifies.

    Refuses loudly when the search fills its whole window: a truncated scan
    would print an all-clear for the trackers it happened to reach while other
    dropped trackers stayed unseen, which is the exact hidden failure this
    script exists to catch.
    """
    # ONE window for all three searches. ``Deferred in:title`` reads narrow but
    # is not -- it matches every issue whose title happens to begin that way --
    # and the label and body searches are wide by design, so all three saturate
    # the same way and all three are refused the same way (review of
    # hstack#1576). The prefix and marker filters below are what make the
    # results narrow, and filtering happens AFTER the window.
    by_title = _search_trackers(repo, limit, ["--search", TRACKER_SEARCH])
    named = [i for i in by_title if _tracker_title(repo, i).startswith(TRACKER_TITLE_PREFIXES)]
    # One pass PER label, not one query for both: ``gh issue list --label a
    # --label b`` is an AND, and a tracker carries one or the other. A label
    # hit the predicate cannot classify is KEPT when the label is the dedicated
    # one -- see the note on TRACKER_LABELS -- and dropped when it is the
    # shared legacy one.
    by_label: list[dict[str, object]] = []
    label_only: list[dict[str, object]] = []
    for label in TRACKER_LABELS:
        for issue in _search_trackers(repo, limit, ["--label", label]):
            if _is_deferral_tracker(repo, issue):
                by_label.append(issue)
            elif label == TRACKER_LABEL_CANONICAL:
                label_only.append(issue)
    # THIRD signal: the Rule 3 body marker. Title and label are both mutable and
    # both removable, and a tracker that lost BOTH -- renamed, and unlabelled --
    # was invisible to this scan while still carrying the marker that identifies
    # it, so its manual closure was omitted and the audit reported an all-clear
    # over a dropped deferral (review of hstack#1576). The marker is the one
    # signal a producer writes into the body and nobody curates afterwards.
    marked = _search_trackers(repo, limit, ["--search", TRACKER_BODY_SEARCH])
    by_body = [i for i in marked if _is_deferral_tracker(repo, i)]
    # Unioned on the issue NUMBER, which is the only immutable identity here.
    # ``label_only`` comes from ONE pass, so it is already unique; it is sorted
    # the same way so the report is stable.
    found: dict[int, dict[str, object]] = {}
    for issue in [*named, *by_label, *by_body]:
        found.setdefault(_tracker_number_for_dedupe(repo, issue), issue)
    trackers = [found[number] for number in sorted(found)]
    return TrackerScan(trackers, sorted(label_only, key=lambda i: _tracker_number_for_dedupe(repo, i)))


def _is_deferral_tracker(repo: str, issue: dict[str, object]) -> bool:
    """Whether a LABEL-found issue is a deferral tracker the scan can CLASSIFY.

    Title first, because a tracker that kept its name is unambiguous. Otherwise
    the Rule 3 body marker, which is what distinguishes a RENAMED tracker from
    an unrelated codex:fix issue -- the distinction the label alone cannot make.
    Deliberately NOT widened to accept the label itself: a dedicated-label issue
    this returns False for is reported as ``label_only``, not admitted silently.
    """

    if _tracker_title(repo, issue).startswith(TRACKER_TITLE_PREFIXES):
        return True
    return TRACKER_BODY_MARKER in _tracker_body(repo, issue)


#: The default window every tracker search gets, and the environment variable
#: that widens it. 100 was the old default and it WEDGED the audit: the label
#: and body-marker searches match issues that are not trackers by design -- that
#: is what makes them a safety net -- so a consumer with a hundred unrelated
#: ``codex:fix`` issues filled the window with them and every scheduled run
#: exited 2 forever, with no way to pass a bigger ``--limit`` from the rendered
#: workflow (review of hstack#1576). ``gh issue list`` paginates internally up
#: to ``--limit``, so a wide default is real coverage rather than a bigger
#: single page.
#:
#: Applied as the DEFAULT rather than as a floor, so an explicit ``--limit``
#: still means what it says: a caller asking for 1 gets 1, and gets the refusal
#: that window earns.
def _search_trackers(repo: str, limit: int, selector: list[str]) -> list[dict[str, object]]:
    """One `gh issue list` pass, refusing a window it filled completely.

    A truncated scan would print an all-clear for the trackers it happened to
    reach while other dropped ones stayed unseen. The refusal has to be measured
    on the RAW result rather than on the trackers left after filtering: the
    question is whether the search saw everything, and a window filled by rows
    that turn out not to be trackers hides the next page just as effectively.

    All three selectors share one window, defaulted wide -- see
    ``default_scan_limit``. An earlier round gave the label and body searches
    their own larger floor, which fixed the wedge but made an explicit
    ``--limit`` mean nothing for them; the default is the right place for it.
    """

    # A ``--search`` selector goes to the SEARCH API, which never returns more
    # than ``_SEARCH_RESULT_CAP`` however large the window. Comparing against
    # the requested limit then PROVED exhaustiveness it cannot have: with
    # ``--limit 2000`` the API returns 1000, ``1000 >= 2000`` is false, and the
    # scan reports clean over every tracker past the cap. Raising the limit --
    # the remedy the old message suggested -- makes it strictly worse, because
    # above the cap the check can never trip at all (review of hstack#1576).
    #
    # ``--label`` enumerates issues instead and pages without that ceiling, so
    # only the search selectors are capped here.
    effective = min(limit, _SEARCH_RESULT_CAP) if "--search" in selector else limit
    raw = _gh(
        [
            "issue", "list", "--repo", repo, "--state", "all",
            *selector, "--limit", str(effective),
            "--json", "number,title,state,createdAt,body",
        ]
    )
    issues = _decode_tracker_list(repo, raw)
    if len(issues) >= effective:
        capped = "--search" in selector and effective == _SEARCH_RESULT_CAP
        remedy = (
            "The GitHub search API returns at most "
            f"{_SEARCH_RESULT_CAP} results, so a larger --limit cannot help: narrow the "
            "query, or rely on the label enumeration, which pages without that ceiling."
            if capped
            else f"Re-run with a larger --limit, or raise {_SCAN_LIMIT_VAR} to widen the default."
        )
        raise AuditError(
            f"{repo}: the tracker search {' '.join(selector)!r} returned {len(issues)} results "
            f"and so filled its entire window of --limit {effective}. The scan may be truncated, and "
            f"an unseen tracker would read as accounted for. {remedy}"
        )
    return issues


def classify_closure(repo: str, number: int) -> Closure:
    """Re-export of the closure probe, so this module stays the ONE entry point.

    The classification moved to ``deferral_closure_probe`` when this file
    crossed its line budget (review of hstack#1576). Callers -- the audit
    script and its tests -- should not have to learn where a function lives
    because of a size limit, so the name stays here and delegates. Imported
    lazily because the closure module imports THIS one.
    """

    from deferral_closure_probe import classify_closure as _classify

    return _classify(repo, number)
