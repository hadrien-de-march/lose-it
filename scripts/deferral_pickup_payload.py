#!/usr/bin/env python3
"""The ``gh`` PAYLOADS ``deferral_pickup.py`` reads, validated as a whole shape.

Split out of ``deferral_pickup.py`` by RESPONSIBILITY: this module turns what
``gh`` printed into values the pickup decision can trust, or refuses; the
decision itself lives in ``deferral_pickup.py``. Every reader here fails CLOSED,
because this checker's green AUTHORISES a second session to start the same work,
so an unread or malformed answer must never become an empty one.

Ported from the reference consumer repository; ``#NNNN`` numbers in these
comments are that repository's issues and PRs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deferral_tracker_listing as listing  # noqa: E402 — the ONE gh boundary
import deferral_tracker_match as match  # noqa: E402 — the shared tracker model

#: A page this size means the answer may be TRUNCATED: an owning PR beyond the
#: cap would be invisible and the check would report a green it cannot support.
#: Reported as a refusal, exactly like the tracker-list cap in the filing mode.
_OPEN_PR_LIMIT = 200

#: The fields each ``gh --json`` query REQUESTS. ``gh`` returns every key it is
#: asked for, so a MISSING key is not an empty value — it is a response this
#: checker does not understand, and answering "nobody owns this" from a payload
#: we cannot read is the one mistake that authorises duplicate work.
#:
#: Named here and asserted as a SET at each fetch boundary because three
#: consecutive review rounds each found a DIFFERENT lenient path to the same
#: idea — malformed rows filtered, `or []` on a falsy container, `None -> ""`.
#: Three patches of one defect is a lenient INSTRUMENT, not three mistakes; a
#: boundary that validates the whole shape makes the leniency inexpressible
#: field by field.
_TRACKER_FIELDS = ("number", "title", "body", "state", "labels", "assignees")
_PR_ROW_FIELDS = ("number", "title", "body")


class PickupCheckError(match.DuplicateCheckError):
    """The pickup question could not be answered — the caller must not proceed.

    Subclasses the filing error on purpose: ``check_deferral_duplicate.main``
    already catches ``DuplicateCheckError`` and turns it into exit 1, so the pickup mode
    inherits the same fail-closed contract instead of growing a second one that
    could drift out of step with it.
    """


def _decode_gh_json(raw: str, what: str) -> object:
    """Decode ``gh`` stdout, REFUSING an empty body instead of defaulting it.

    Both call sites used to open with ``json.loads(raw or "[]")`` / ``or "{}"``.
    That default is the same lenient shape three earlier review rounds found in
    this module, one layer lower down: it does not repair a malformed FIELD, it
    invents the whole PAYLOAD. ``gh`` can exit 0 and print nothing when a
    wrapper, a proxy or an auth refresh intercepts the call, and the invented
    empty container makes the ownership search look complete when it never ran.

    A green from this checker AUTHORISES a second session to start the same
    work, so an UNREAD answer must surface as an error and never as an empty
    one. There is deliberately no default parameter: the leniency has to be
    unavailable, not merely unused, which is why every ``json.loads`` in this
    module is required by test to sit inside this function.
    """
    if not raw.strip():
        raise PickupCheckError(
            f"{what} exited successfully but produced EMPTY output — refusing "
            "to read an unanswered query as an empty answer, because this "
            "check's green authorises a second session to start the same work. "
            "Check `gh auth status` and any `gh` wrapper on PATH, then retry."
        )
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PickupCheckError(
            f"could not parse {what} output as JSON: {exc}"
        ) from exc


def fetch_tracker(repo: str, issue_number: int) -> dict[str, object]:
    """The named issue as GitHub reports it, or raise.

    Fetched by NUMBER rather than filtered out of the label-scoped tracker list
    the filing mode builds: a pickup must be able to inspect a tracker that is
    CLOSED, or that lost its labels, and the list query would silently drop
    both — turning "this tracker is already resolved" into "nothing found",
    which reads as a green.
    """
    raw = listing.run_gh([
        "issue", "view", str(issue_number), "--repo", repo,
        "--json", "number,title,body,state,labels,assignees",
    ])
    parsed = _decode_gh_json(raw, f"`gh issue view {issue_number}` (repo {repo})")
    if not isinstance(parsed, dict) or not parsed:
        raise PickupCheckError(
            f"`gh issue view {issue_number}` in {repo} returned no issue "
            f"object: {parsed!r}"
        )
    missing = [field for field in _TRACKER_FIELDS if field not in parsed]
    if missing:
        raise PickupCheckError(
            f"`gh issue view {issue_number}` in {repo} omitted requested "
            f"field(s) {missing} — refusing to answer the ownership question "
            f"from a payload this checker cannot read. Got keys: "
            f"{sorted(parsed)}"
        )
    _require_requested_issue(parsed, issue_number, repo)
    return parsed


def _require_requested_issue(
    parsed: dict[str, object], issue_number: int, repo: str
) -> None:
    """The payload must be the issue we ASKED for (agent-review HIGH).

    Everything downstream substitutes ``issue_number`` into its own messages
    and its own matching, so the identity of the returned object is never
    re-checked after this point. A wrapper or proxy answering with a DIFFERENT
    tracker — a cached response, a redirect, a stale object for another tracker
    citing the same parent and Source SHA — is then read as if it were this
    one. If that stranger happens to be unassigned and PR-free, the checker
    prints "OK — yours to work" about an issue it never looked at: the
    duplicate-work authorization this module exists to withhold.

    ``bool`` is rejected explicitly because it is an ``int`` subclass, so
    ``number: true`` would otherwise compare equal to issue 1.
    """
    number = parsed.get("number")
    if isinstance(number, bool) or not isinstance(number, int):
        raise PickupCheckError(
            f"`gh issue view {issue_number}` in {repo} returned a payload whose "
            f"'number' is not an integer ({number!r}) — refusing to read an "
            "unidentifiable object as the tracker that was asked for."
        )
    if number != issue_number:
        raise PickupCheckError(
            f"`gh issue view {issue_number}` in {repo} returned issue #{number} "
            f"instead — refusing to answer the ownership question for "
            f"#{issue_number} from a DIFFERENT tracker's payload. Everything "
            "below substitutes the requested number into its own matching, so "
            "an unassigned, PR-free stranger would read as 'yours to work'."
        )


def as_tracker_issue(tracker: dict[str, object], issue_number: int) -> match.TrackerIssue:
    """The fetched payload in the shape the shared matchers already speak."""
    # FOURTH site of the same shape the tracker named three of (#7134), and it
    # is not cosmetic: ``labels`` feeds ``_TRACKER_LABEL not in i.labels``, so a
    # dropped label makes a GENUINE tracker read as unlabelled and flips the
    # verdict. ``title``/``body`` were ``str(... or "")``, which coerces a
    # schema-shifted value into its repr — and the Source-SHA matcher reads
    # exactly those two fields.
    # Same ruling: ``null`` refuses here too (#7183).
    labels = _label_names(tracker, issue_number)
    return match.TrackerIssue(
        number=issue_number,
        title=_require_str(tracker, "title", f"#{issue_number}"),
        body=_require_str(tracker, "body", f"#{issue_number}"),
        labels=tuple(labels),
    )


def _label_names(tracker: dict[str, object], issue_number: int) -> list[str]:
    """Every label name, or REFUSE: an unreadable label is not an absent one.

    ``labels`` feeds the ``deferred-medium`` membership test, so a dropped label
    makes a GENUINE tracker read as unlabelled and flips the verdict (#7134);
    a present-but-``null`` field refuses too (#7183).
    """
    raw_labels = tracker.get("labels")
    if not isinstance(raw_labels, list):
        raise PickupCheckError(
            f"#{issue_number} has a 'labels' field that is not a JSON array "
            f"({raw_labels!r}) — a label set this checker cannot read must not "
            "be reported as a label set that lacks the tracker label."
        )
    labels: list[str] = []
    for index, entry in enumerate(raw_labels):
        if not isinstance(entry, dict):
            raise PickupCheckError(
                f"#{issue_number} label row {index} is not a JSON object "
                f"({entry!r}) — refusing to drop it."
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise PickupCheckError(
                f"#{issue_number} label row {index} has no usable 'name' "
                f"({entry!r}) — an unreadable label is not an absent label."
            )
        labels.append(name)
    return labels


def _assignee_logins(tracker: dict[str, object], issue_number: int) -> list[str]:
    """Every assignee login, or REFUSE. Reading is separate from deciding.

    Split out to keep ``assignee_signal`` under the 30-line cap: this half
    VALIDATES the payload, that half decides what the result means. Slicing at
    the line count instead would have put the shape checks and the refusal
    messages in different functions, which is how the two list validators in
    this module drifted apart in the first place.
    """
    entries = tracker.get("assignees")
    if not isinstance(entries, list):
        raise PickupCheckError(
            f"#{issue_number} has an 'assignees' field that is not a JSON array "
            f"({entries!r}) — refusing to report a green from a shape this "
            "checker does not understand, because 'no assignee' is exactly the "
            "answer that authorises duplicate work."
        )
    named: list[str] = []
    for index, entry in enumerate(entries):
        # Malformed entries were previously FILTERED. A dropped assignee reads
        # as "nobody owns this" — the one answer that lets a second session
        # start duplicate work (#7134). Fail closed and name the row instead.
        if not isinstance(entry, dict):
            raise PickupCheckError(
                f"#{issue_number} assignee row {index} is not a JSON object "
                f"({entry!r}) — refusing to guess whether this tracker is owned."
            )
        login = entry.get("login")
        if not isinstance(login, str) or not login.strip():
            raise PickupCheckError(
                f"#{issue_number} assignee row {index} has no usable 'login' "
                f"({entry!r}) — an unreadable owner is not an absent owner."
            )
        named.append(login)
    return named


def _require_str(mapping: dict[str, object], key: str, where: str) -> str:
    """A REQUIRED string field. Absent, null and non-string are ALL schema shifts.

    The ``None -> ""`` fallback this replaces was the third lenient path found
    in this module by three consecutive review rounds. It mattered for exactly
    the same reason as the other two: an invented empty string cannot match the
    ``#<issue>`` needle, so the owning PR goes unseen and the checker answers
    "yours to work".

    There is no "optional" case to preserve — ``gh`` returns every key named in
    ``--json``, and an issue or PR with no body returns ``""``, not ``null``.
    """
    if key not in mapping:
        raise PickupCheckError(
            f"{where} has no {key!r} field — `gh` returns every key it is "
            "asked for, so an absent one is a schema shift, not an empty value."
        )
    value = mapping[key]
    if not isinstance(value, str):
        raise PickupCheckError(
            f"{where} has a non-string {key!r} ({value!r}) — refusing to "
            f"coerce it, because a mangled {key} silently fails the "
            "issue-reference match."
        )
    return value


def _parse_pr_rows(raw: str, repo: str) -> list[dict[str, object]]:
    rows = _decode_gh_json(raw, f"the open-PR list for {repo}")
    if not isinstance(rows, list):
        raise PickupCheckError(
            f"the open-PR list for {repo} is not a JSON array: {rows!r}"
        )
    if len(rows) >= _OPEN_PR_LIMIT:
        raise PickupCheckError(
            f"the open-PR list for {repo} hit the {_OPEN_PR_LIMIT}-row page cap, "
            "so an owning PR beyond it would be invisible — refusing to report a "
            "green. Raise the cap or narrow the query."
        )
    for index, row in enumerate(rows):
        # Previously ``[row for row in rows if isinstance(row, dict)]``. A
        # dropped row shrinks the owner search, and this checker's green means
        # "nobody is working it" — so filtering here manufactures the exact
        # authorisation the check exists to withhold (#7134).
        if not isinstance(row, dict):
            raise PickupCheckError(
                f"open-PR row {index} for {repo} is not a JSON object "
                f"({row!r}) — refusing to report a green computed from a "
                "partial list."
            )
        missing = [field for field in _PR_ROW_FIELDS if field not in row]
        if missing:
            raise PickupCheckError(
                f"open-PR row {index} for {repo} omitted requested field(s) "
                f"{missing} — refusing to search a row this checker cannot "
                f"read. Got keys: {sorted(row)}"
            )
    return list(rows)
