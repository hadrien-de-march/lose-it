# Source part of ``_daemon_orchestrate_defer``: validating gh issue rows and pages, refusing anything that is
# not a clean answer.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import OrchestrateDeferError
    from codex_own_pr._daemon_defer_review import _run_gh

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# Every WHOLE ``#<digits>`` reference in a title that names an issue in THIS
# repository. Digit-bounded on both sides so ``#2315`` is never read out of
# ``#23150`` or ``#123150``; see ``_title_crosslinks_parent`` for why a
# substring test is destructive here.
#
# Also bounded against a repository qualifier. GitHub spells a cross-repo
# reference ``owner/repo#2315``, and reading that as a LOCAL ``#2315`` let a
# title about somebody else repository count as cross-linking our parent -- so
# with a matching label and Source SHA the fallback could adopt and overwrite an
# unrelated issue, and the shared pre-merge gate accepted the foreign
# cross-link too (round-14 review of hstack#1566). A ``#`` preceded by a word
# character, a slash, or any other character a repository NAME may end in
# belongs to a qualifier, not to us. GitHub repository names admit ``-``, ``.``
# and ``_``, so checking only for a word character accepted ``other/repo-#2315``
# as a local reference (round-15 review of hstack#1566).
# Bounded on BOTH sides by non-word characters: ``#2315abc`` is not a
# reference to 2315 any more than ``#23150`` is (round-25 review of
# hstack#1566).
# A QUALIFIED reference (``owner/repo#N``) is captured with its repository, so
# the caller can accept the one naming the CURRENT repository -- a genuine
# cross-link GitHub renders the same way -- while a reference into another
# repository stays what it is (round-40 review of hstack#1566).
_ISSUE_REFERENCE_RE = re.compile(r"(?<![\w./-])(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<number>\d+)(?![\w])")

# The type each ``gh issue list`` field must have, and the two request shapes
# this module asks for. ``number`` is absent: it is validated FIRST and
# separately, being the field every other refusal quotes to name the issue.
_ISSUE_FIELD_TYPES: dict[str, type] = {
    "state": str,
    "title": str,
    "body": str,
    "labels": list,
}
_TITLE_PASS_FIELDS = ("number", "state", "title")
_TRACKER_PASS_FIELDS = ("number", "state", "title", "labels", "body")

# How many issues each query reads. ``gh`` paginates internally up to the limit,
# so a label scan really does walk past the first API page. A FULL page is a
# REFUSAL, not a warning: at that point a tracker beyond the window cannot be
# ruled out, and proceeding files the duplicate this path exists to prevent.
# Same values, same reasoning, as the watchdog's ``_TRACKER_LABEL_SCAN_LIMIT``
# and ``_TRACKER_SEARCH_LIMIT``.
_TRACKER_LABEL_SCAN_LIMIT = 1000
_TRACKER_SEARCH_LIMIT = 20
# A saturated exact-title page is re-asked ONCE this many times wider before
# the pass refuses: twenty same-title issues is a race's worth, two hundred is
# not a state this producer should read as exhaustive either way.
_TRACKER_SEARCH_WIDEN_FACTOR = 10


# Every field this path reads out of a ``gh issue list`` row BESIDES ``number``,
# with the type it must have. A dict alone is not enough: ``{"state": 1}`` is an
# object, so a shape-only check passed it and every downstream guard then skipped
# it quietly — a malformed payload read as "no tracker" and filed a duplicate
# (hstack#1517 review MEDIUM).
#
# ``number`` is validated FIRST and separately (``_validated_issue_number``)
# rather than as another row here, because it is the field every other refusal
# quotes to name the issue to repair.
_REQUIRED_ISSUE_FIELDS: tuple[tuple[str, type], ...] = (
    ("state", str),
    ("title", str),
    ("body", str),
    ("labels", list),
)


def _validate_issue_labels(
    labels: list[object], *, context: str, issue_number: int
) -> None:
    """Every label entry must be able to name itself.

    ``("labels", list)`` validates only the OUTER container, so a row carrying
    ``labels: [null]`` passed and was then read downstream as unlabelled. If that
    row is the existing current-SHA tracker, the malformed response is reported
    as "no tracker" and a duplicate is filed (hstack#1517 review MEDIUM).

    "Able to name itself" means a NON-BLANK name. ``{"name": ""}`` is a str and
    passed the type check, but the matcher then compares ``""`` against the
    tracker labels, misses, and reads the row as unlabelled — the identical
    duplicate-filing outcome as ``labels: [null]``, reached one line later
    (hstack#1517 review round 25 MEDIUM). A bare ``""`` string entry is refused
    by the same rule, because the matcher reads that one as unlabelled too.

    An ABSENT label is not this: a row whose ``labels`` is ``[]``, or which
    carries only labels that are not tracker labels, is an ordinary non-match and
    never reaches the raise. Only an entry that EXISTS and cannot name itself is
    malformed.

    ``issue_number`` is threaded in because the repo, the query and the bad value
    do not identify WHICH row was bad: a label scan returns up to
    ``_TRACKER_LABEL_SCAN_LIMIT`` rows and every one of them produces the same
    three, so the log could not name the issue to repair (hstack#1517 review
    round 24 MEDIUM).
    """
    for label in labels:
        # ``gh`` emits objects; a bare string is accepted because the matcher
        # downstream accepts one too, and the two must not disagree about what
        # counts as a label.
        name = (
            label
            if isinstance(label, str)
            else (label.get("name") if isinstance(label, dict) else None)
        )
        if not isinstance(name, str) or not name.strip():
            raise OrchestrateDeferError(
                f"{context} issue #{issue_number} with a malformed label entry "
                f"({label!r:.80}); a label entry names itself with a non-blank "
                "string. Refusing to read it as unlabelled, which would hide an "
                "existing tracker and file a duplicate"
            )


def _validated_issue_number(
    row: dict[str, object], *, context: str, position: str
) -> int:
    """The row's own issue number, refused loudly when it cannot name itself.

    Validated before any other field because every later refusal quotes it: a
    label scan returns up to ``_TRACKER_LABEL_SCAN_LIMIT`` rows, so a message
    carrying only the repo, the query and the bad value cannot say WHICH issue
    to repair (hstack#1526, and hstack#1517 review round 24 for the label half).

    When the NUMBER itself is the malformed field there is nothing truthful to
    quote, so this refusal says exactly that and falls back to the row's
    position in the payload rather than printing a misleading issue number.

    ``bool`` is a subclass of ``int``, so ``{"number": true}`` would otherwise
    satisfy the type check.
    """
    number = row.get("number")
    if isinstance(number, bool) or not isinstance(number, int):
        raise OrchestrateDeferError(
            f"{context} a row{position} whose own 'number' is "
            f"{type(number).__name__} ({number!r:.80}), not int, so nothing can "
            "name the issue to repair; refusing to skip a malformed row, which "
            "would leave the query looking empty and file a duplicate"
        )
    return number


def _validate_issue_row(
    row: object,
    *,
    context: str,
    position: str = "",
    required_fields: tuple[tuple[str, type], ...] = _REQUIRED_ISSUE_FIELDS,
) -> dict[str, object]:
    """Refuse a row whose shape or field types this path cannot rely on.

    Returns the row so a single-issue read (``_reread_issue_row``) gets the same
    guarantees as a list page without a second narrowing step.

    ``position`` names the row inside its payload and is supplied only by the
    list path, where a row that cannot name itself is otherwise unfindable among
    a thousand others. A single-issue re-read leaves it empty: its ``context``
    already carries the issue number it asked for.

    ``required_fields`` is the subset of ``_REQUIRED_ISSUE_FIELDS`` the caller
    actually ASKED gh for: a query selecting ``number,state,title`` gets no
    ``body``/``labels`` back, and demanding them would refuse every well-formed
    row. It defaults to the full set, which is what every caller reading a row
    for tracker identity requests.
    """
    if not isinstance(row, dict):
        raise OrchestrateDeferError(
            f"{context} a {type(row).__name__} row{position} ({row!r:.120}) "
            "inside the list; refusing to skip it silently, which would leave "
            "the query looking empty and file a duplicate"
        )
    number = _validated_issue_number(row, context=context, position=position)
    for field, expected in required_fields:
        value = row.get(field)
        if not isinstance(value, expected):
            raise OrchestrateDeferError(
                f"{context} issue #{number} with a {field!r} that is "
                f"{type(value).__name__} ({value!r:.80}), not "
                f"{expected.__name__}; refusing to skip a malformed row, which "
                "would leave the query looking empty and file a duplicate"
            )
    labels = row.get("labels")
    # Narrowing for the type checker, not a runtime condition: the loop above
    # already refused every row whose ``labels`` is not a list, so this call
    # cannot be skipped.
    if isinstance(labels, list):
        _validate_issue_labels(labels, context=context, issue_number=number)
    return row


def _validated_issue_rows(
    rows: object,
    *,
    repo: str,
    query: Sequence[str],
    required_fields: tuple[tuple[str, type], ...] = _REQUIRED_ISSUE_FIELDS,
) -> list[dict[str, object]]:
    """Refuse a payload that is not a clean list of issue objects.

    Both shapes would otherwise read as "no candidates", which is
    indistinguishable from "no tracker exists" and files a duplicate: a parsed
    scalar (``null``, an object, a string) is not a list, and a top-level list
    can still carry a ``null`` row that a shape filter would drop in silence.

    Blank stdout no longer reaches here -- ``_gh_json`` refuses an empty
    response at ingest (hstack#1614) rather than parsing it as ``None``, so
    this guard covers what gh actually SAID, not what it failed to say.

    ``required_fields`` is threaded through to ``_validate_issue_row`` so a
    query selecting fewer fields is judged against the fields it asked for.
    """
    # Built once and passed down so every refusal names the repo and query that
    # produced the payload, from helpers that no longer receive them.
    context = f"gh issue list for {repo} with {list(query)!r} returned"
    if not isinstance(rows, list):
        raise OrchestrateDeferError(
            f"{context} {type(rows).__name__}, not a list ({rows!r:.200}); "
            "refusing to read that as 'no existing tracker', which would file a "
            "duplicate"
        )
    for index, row in enumerate(rows):
        _validate_issue_row(
            row,
            context=context,
            position=f" at index {index}",
            required_fields=required_fields,
        )
    return rows


def _bounded_sha_matches(candidate: str, head_sha: str) -> bool:
    """Match the guarded-merge 7–40 character Source-SHA contract."""
    candidate_lower = candidate.strip().lower()
    head_lower = head_sha.strip().lower()
    if re.fullmatch(r"[0-9a-f]{7,40}", candidate_lower) is None:
        return False
    if re.fullmatch(r"[0-9a-f]{7,64}", head_lower) is None:
        return False
    return head_lower.startswith(candidate_lower) or candidate_lower.startswith(
        head_lower
    )


def _validated_page_rows(
    *, repo: str, query: Sequence[str], fields: Sequence[str], limit: int
) -> list[dict[str, object]]:
    """One ``gh issue list`` page, validated row by row or refused loudly.

    Unparseable, non-list, or malformed-row JSON must never read as "no rows":
    that is indistinguishable from "no tracker exists" and files a duplicate,
    which is the whole defect class here (hstack#1516).
    """
    raw = _run_gh([
        "issue", "list", "--repo", repo, *query,
        "--json", ",".join(fields), "--limit", str(limit),
    ])
    rows = _parsed_issue_list_page(raw, repo=repo, query=query)
    required = tuple(
        (name, _ISSUE_FIELD_TYPES[name])
        for name in fields
        if name in _ISSUE_FIELD_TYPES
    )
    return _validated_issue_rows(
        rows, repo=repo, query=query, required_fields=required
    )


def _parsed_issue_list_page(raw: str, *, repo: str, query: Sequence[str]) -> object:
    """The JSON a ``gh issue list`` page printed, refusing a blank or unparseable answer."""
    if not raw.strip():
        raise OrchestrateDeferError(
            f"gh issue list for {repo} with {list(query)!r} exited 0 but wrote "
            "NOTHING to stdout; a command that succeeded and said nothing is "
            "not the same fact as a page with no rows. Refusing to read a blank "
            "response as 'no existing tracker', which would file a duplicate"
        )
    try:
        rows: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"gh issue list for {repo} with {list(query)!r} returned unparseable "
            f"JSON ({raw[:200]!r}): {exc}. Refusing to read that as 'no existing "
            "tracker', which would file a duplicate"
        ) from exc
    return rows


def _refuse_saturated_page(
    *, repo: str, query: Sequence[str], limit: int, what: str
) -> NoReturn:
    """A page that filled its window has not answered the question asked.

    Reached only from a page whose completeness would have DECIDED the question
    and did not: the exact-title search (which is the title pass's whole
    predicate) and a tracker-label enumeration (clause 2 of the
    title-independent predicate). Never from the corroborating SHA-in-body
    search, and never once a match is already in hand -- neither can cause the
    duplicate filing this guards, so the refusal stays proportionate to the risk
    (the shape hstack#1517 settled on for the watchdog).

    Reading a truncated page as the whole set is the hidden-failure class this
    repo forbids -- it is exactly how a tracker at position 25 of a 20-row
    window becomes a duplicate.
    """
    raise OrchestrateDeferError(
        f"the {list(query)!r} search of {repo} for {what} filled its "
        f"{limit}-issue window, so a tracker beyond it cannot be ruled out. "
        "Refusing to read a truncated page as the whole set, which would file a "
        "duplicate tracker beside an existing one. Raise "
        "_TRACKER_LABEL_SCAN_LIMIT / _TRACKER_SEARCH_LIMIT so the window covers "
        "this repo's tracker history; do NOT strip the tracker label from "
        "resolved trackers to shrink the scan, because the label is part of "
        "tracker identity"
    )
