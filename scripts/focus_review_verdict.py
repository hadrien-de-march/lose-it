"""Is a focus-deferred head's review block one the deferral rule LANDS?

Ported from QTP ``scripts/focus_review.py`` (``_verdict_is_deferrable`` and
helpers) for the opt-in ``focus_review.deferral_route_skips_pending_lanes``
knob (see ``hstack.focus_review_knobs``).

THE DEADLOCK THIS CLOSES, when a consumer opts in. At restoration,
``focus_review.py`` resolves a deferred head whose review BLOCKED its CI by
writing ``pr-ci/expected=failure``. ``agent-review/verdict`` carries only
PASS/FAIL, never a severity, so a MEDIUM-only verdict -- the one the
``medium_only_defer`` rule exists to land -- produced a terminal FAILURE row
that the tests-green gate never waives: the deferral could never merge. With
the deferral route on, ``focus-aware-merge.sh`` merges such a head without
waiting on lanes that have not reported, so the restoration must not write that
failure for a deferrable verdict. With the knob OFF (the canonical default)
nothing here is consulted and the failure is written exactly as before.

Everything here is pure. Unreadable counts are NOT deferrable: an unparseable
verdict keeps the blocking behaviour, the direction that refuses a merge.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

#: The only actors whose comment may be read as an Agent Review verdict -- the
#: same set ``own_pr_review_state.py`` trusts. A user comment shaped like a
#: verdict must never suppress the failure row (agent-review HIGH on QTP #8312).
TRUSTED_REVIEW_LOGINS: Final = frozenset({"github-actions[bot]", "github-actions"})
REVIEW_BODY_RE: Final = re.compile(r"^## Agent Review", re.MULTILINE)
#: Binding to the ``**SHA:**`` line stops a genuine verdict about an OLDER head
#: being replayed to clear a block on this one.
REVIEW_BODY_SHA_RE: Final = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-f]{7,40})`")
DEFERRAL_ROUTE_KNOB: Final = "deferral_route_skips_pending_lanes"


class VerdictConfigError(ValueError):
    """The deferral-route knob could not be read from the repository config."""


def trusted_review_author(comment: Mapping[str, Any]) -> bool:
    """Was this comment posted by the Agent Review actor?"""

    actor = comment.get("author") or comment.get("user")
    login = actor.get("login") if isinstance(actor, dict) else ""
    return str(login or "") in TRUSTED_REVIEW_LOGINS


def body_is_for_head(body: str, head_sha: str) -> bool:
    """Does this verdict body name the head it is being applied to?"""

    match = REVIEW_BODY_SHA_RE.search(body)
    if match is None:
        return False
    claimed = match.group(1)
    return head_sha.startswith(claimed) or claimed.startswith(head_sha)


def review_severity_counts(body: str) -> dict[str, int] | None:
    """``{"HIGH": n, "DESIGN_CONFLICT": n}`` from the section HEADERS, or None.

    Anchored at line start exactly as the merge gate reads them, so a body
    quoting "### HIGH (1)" mid-prose cannot forge a count.
    """

    counts: dict[str, int] = {}
    for severity in ("HIGH", "DESIGN_CONFLICT"):
        match = re.search(rf"^### {severity} \((?P<n>\d+)\)", body, re.MULTILINE)
        if match is None:
            return None
        counts[severity] = int(match.group("n"))
    return counts


def latest_head_verdict(comments: Sequence[Mapping[str, Any]], head_sha: str) -> str | None:
    """The newest trusted Agent Review verdict body about ``head_sha``."""

    for comment in reversed(list(comments)):
        body = str(comment.get("body") or "")
        if trusted_review_author(comment) and REVIEW_BODY_RE.search(body) and body_is_for_head(body, head_sha):
            return body
    return None


def verdict_is_deferrable(
    comments: Sequence[Mapping[str, Any]], labels: Sequence[str], *, head_sha: str
) -> bool:
    """HIGH=0 and DESIGN_CONFLICT=0 (or HIGH under ``ultramerge``) on this head's newest verdict."""

    body = latest_head_verdict(comments, head_sha)
    counts = None if body is None else review_severity_counts(body)
    if counts is None or counts["DESIGN_CONFLICT"] > 0:
        return False
    if counts["HIGH"] > 0:
        return "ultramerge" in {name.strip().lower() for name in labels}
    return True


def deferral_route_enabled(config_text: str, source: str) -> bool:
    """``focus_review.deferral_route_skips_pending_lanes`` from a .hstack.yaml text (default false)."""

    import yaml  # PyYAML ships with every consumer's hstack scripts (focus_merge_knobs.py)

    try:
        raw = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise VerdictConfigError(f"could not parse {source}: {exc}") from exc
    block = raw.get("focus_review") if isinstance(raw, dict) else None
    value = block.get(DEFERRAL_ROUTE_KNOB, False) if isinstance(block, dict) else False
    if not isinstance(value, bool):
        raise VerdictConfigError(f"{source}: focus_review.{DEFERRAL_ROUTE_KNOB} must be a boolean; got {value!r}")
    return value
