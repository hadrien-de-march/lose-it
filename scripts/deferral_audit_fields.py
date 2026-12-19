#!/usr/bin/env python3
"""The error type, the field readers and the scan bounds every module shares.

Split out when ``deferral_tracker_probe`` crossed the 400-line budget for the
second time (review of hstack#1576). It is the one seam that creates no import
cycle: this module imports nothing local, and the probe, the closure classifier
and the timeline fetcher all import IT. Anything else worth extracting from the
probe needs ``AuditError`` and would have to import back.

Every reader here refuses rather than coerces. A field this audit cannot read is
the failure the whole scan exists to surface, so turning one into a default
would report an all-clear over a tracker nobody could examine.

The ``gh issue list`` ROW readers -- title, body, number, and the list decoder
-- live here too since the round-20 review of hstack#1576: the probe had six
lines of its 400-line budget left when the label pass grew a second output, and
these are readers of exactly the kind this module collects.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable


class AuditError(RuntimeError):
    """A probe failed, so the audit cannot speak for the trackers it covers."""


def _unreadable(repo: str, number: int, what: str) -> AuditError:
    """One message shape for every successful response this script cannot trust."""
    return AuditError(
        f"{repo}#{number}: the ClosedEvent probe (`gh api graphql`) returned a response "
        f"this script cannot read, so how the tracker was closed is unknown: {what}"
    )


def _int_field(repo: str, number: int, payload: dict[str, object], key: str) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise _unreadable(repo, number, f"{key} is {value!r}, expected an integer")
    return value


def _nullable_field(
    payload: dict[str, object], key: str, refuse: Callable[[str], AuditError]
) -> object:
    """A requested field whose ``null`` is an answer -- but whose ABSENCE is not.

    GitHub spells "none" as ``null`` for several fields this audit reads: an
    issue with no body, a manual close (no ``closer``), a deleted or app actor,
    a pull request with no merge commit. ``payload.get(key)`` read an OMITTED
    field as that same ``null``, so a response missing a field the query
    requested was fabricated into an answer about the tracker -- a manual
    close, an unknown actor, a markerless issue -- instead of the probe
    failure it is (hstack#1713). Every such field is read through here, so
    the distinction has one definition.
    """

    if key not in payload:
        raise refuse(f"{key} is absent although the query requested it, so it is not a null answer")
    return payload[key]


def _bool_field(repo: str, number: int, payload: dict[str, object], key: str) -> bool:
    """A boolean field, or an unreadable-response error naming what arrived.

    Reading ``hasNextPage`` for truthiness turns every malformed value --
    ``null``, ``0``, an absent key -- into "no next page", which is not an
    answer this probe is entitled to infer: it makes an unreadable timeline
    look exhausted, and an exhausted timeline is what a closure classification
    rests on. The associated-PR reader already validated its own copy of this
    field; the timeline reader did not, so the rule lives in one place now
    (review of hstack#1576).
    """

    value = payload.get(key)
    if not isinstance(value, bool):
        raise _unreadable(repo, number, f"{key} is {value!r}, expected a boolean")
    return value


#: What the GitHub SEARCH API will return, at most, however large the window
#: (https://docs.github.com/en/graphql/reference/search). It is a property of
#: the forge, not a tunable: a window wider than this cannot be filled, so a
#: saturation check measured against the WINDOW would silently stop being able
#: to fire. Label enumeration is a different endpoint and is not capped.
_SEARCH_RESULT_CAP = 1000
_SCAN_LIMIT_VAR = "HSTACK_DEFERRAL_AUDIT_LIMIT"
_SCAN_LIMIT_DEFAULT = 1000


def default_scan_limit() -> int:
    """The ``--limit`` default, overridable for a repository that outgrows it.

    Validated rather than coerced: a misspelled value must not silently
    reinstate the narrow window it was set to widen.
    """

    raw = os.environ.get(_SCAN_LIMIT_VAR)
    if raw is None or not raw.strip():
        return _SCAN_LIMIT_DEFAULT
    try:
        configured = int(raw)
    except ValueError:
        raise AuditError(
            f"{_SCAN_LIMIT_VAR}={raw!r} is not an integer, so the tracker scan has no "
            "window it can trust. Unset it or give it a positive count."
        ) from None
    if configured < 1:
        raise AuditError(
            f"{_SCAN_LIMIT_VAR}={raw!r} is not a positive count; a window of that size "
            "would refuse every scan or scan nothing at all."
        )
    return configured


# ---- ``gh issue list`` row readers -------------------------------------------
# Moved verbatim from ``deferral_tracker_probe`` (round-20 review of
# hstack#1576); the probe calls them by these names.


def _tracker_title(repo: str, issue: dict[str, object]) -> str:
    """The issue title, refusing anything that is not a string.

    ``str(title)`` turned a malformed ``null`` into the literal ``"None"``,
    which matches no prefix, so the row dropped OUT of the audit and the run
    reported all-clear. A tracker this scan could not read is exactly what it
    must not stay quiet about (review of hstack#1576).
    """

    title = issue.get("title")
    if not isinstance(title, str):
        raise AuditError(
            f"{repo}: a tracker search result has title {title!r}, which is not a string, "
            "so this scan cannot tell whether it is a deferral tracker. Refusing to report "
            "an all-clear that may be hiding it."
        )
    return title


def _tracker_body(repo: str, issue: dict[str, object]) -> str:
    """The issue body, refusing anything that is not a string.

    Same discipline as :func:`_tracker_title`: an unreadable body must stop the
    scan rather than silently answer "no marker", which would drop a real
    tracker out of the audit and report an all-clear over it. An issue with no
    body is readable and simply carries no marker -- ``gh`` returns ``""``,
    the API ``null``. A row that OMITS the requested field is not such an
    issue: it is a row this scan could not read (hstack#1713).
    """

    body = _nullable_field(issue, "body", lambda what: AuditError(f"{repo}: a tracker search result's {what}"))
    if body is None:
        return ""
    if not isinstance(body, str):
        raise AuditError(
            f"{repo}: a tracker search result has body {body!r}, which is not a string, "
            "so this scan cannot tell whether it is a deferral tracker. Refusing to report "
            "an all-clear that may be hiding it."
        )
    return body


def _tracker_number_for_dedupe(repo: str, issue: dict[str, object]) -> int:
    """The issue number, refusing anything that is not one.

    Two searches can return the same tracker, and merging them on a coerced
    number would silently drop one of a colliding pair.
    """

    number = issue.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        raise AuditError(
            f"{repo}: a tracker search result has number {number!r}, which is not an integer, "
            "so this scan cannot tell which tracker it is. Refusing to report an all-clear."
        )
    return number


def _decode_tracker_list(repo: str, raw: str) -> list[dict[str, object]]:
    try:
        issues = json.loads(raw)
    except ValueError as exc:
        raise AuditError(
            f"{repo}: `gh issue list` returned a body that is not JSON, so the tracker "
            f"list could not be read: {exc}"
        ) from exc
    if not isinstance(issues, list):
        raise AuditError(f"{repo}: `gh issue list` returned {type(issues).__name__}, expected a JSON array")
    for issue in issues:
        if not isinstance(issue, dict) or "title" not in issue or "number" not in issue:
            raise AuditError(
                f"{repo}: a `gh issue list` row is missing 'number'/'title' and cannot be "
                f"classified: {issue!r}"
            )
    return issues
