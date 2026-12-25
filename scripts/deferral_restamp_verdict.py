#!/usr/bin/env python3
"""The parent's CURRENT head and CURRENT verdict — read through the CLASSIFIER.

Two failure modes share one shape: the re-stamp believing something about the
parent that it never read from the parent.

WHERE THE VERDICT LIVES — a reader that selects only canonical top-level
COMMENTS and parses only ``### MEDIUM (n)`` sections misses a verdict published
as a SUBMITTED PR REVIEW carrying INLINE severity tags (``- [MEDIUM] …``), which
``scripts/own_pr_review_state.py`` — the classifier that ROUTES the round —
reads and parses. A real repeat round then classifies ``medium_only_defer`` and
the tool exits 1 with "no Agent Review verdict": one workflow with two answers
to "where does the verdict live?".

This module removes the disagreement BY CONSTRUCTION rather than by copying the
second parser across: the trusted-publication filter
(``trusted_publications``), the current-head locator (``latest_review_at_head``)
and the inline severity parser (``automated_inline_findings``) are the
CLASSIFIER's OWN functions, imported and called. The canonical-comment shape
still goes through the defer producer's ``_findings_blocks``, so a re-stamped
tracker stays byte-identical to a first-round filing for the same canonical
findings.

WHICH HEAD — a TRUSTED ``--head`` lets a re-run with an older, already-reviewed
SHA after the parent advanced move the tracker's stamp BACKWARDS onto a head
that is no longer the parent's, post a stale cross-link, and return success —
leaving the merge gate matching a stamp the PR head does not carry. The head is
read from the SAME ``gh pr view`` payload the verdict
comes from, and a mismatch REFUSES (exit 5) before either write, on the default
AND the ``--issue`` path.

PURE: everything here reads an already-fetched payload; the fetch itself lives
in ``scripts/deferral_restamp.py``. So every refusal is reachable in a unit test
without a single ``gh`` call, and all of them run before the tool's two writes.
"""

from __future__ import annotations

from _own_pr_review_state_policy import ReviewKnobError
from _own_pr_review_state_test_high_route import deferrable_pr_data
from deferral_restamp_gates import (
    FULL_SHA_RE,
    NotDeferrableError,
    RestampError,
    load_script_module,
)

#: The ``gh pr view --json`` fields this module needs. ``reviews`` is the one
#: a comments-only reader never asks for, and the one a submitted-review
#: verdict actually arrives in; ``headRefOid`` is the current head
#: the supplied ``--head`` is proven against. Kept identical to the classifier's
#: own request so both halves see one payload shape.
PR_DATA_FIELDS = "comments,reviews,headRefOid,headRefName,baseRefName,title,url"


class HeadNotCurrentError(RuntimeError):
    """``--head`` is not the parent's CURRENT head (exit 5). Nothing written."""


_CLASSIFIER = load_script_module("_restamp_own_pr_review_state", "own_pr_review_state.py")
_DEFER = load_script_module(
    "_restamp_daemon_orchestrate_defer", "codex_own_pr/_daemon_orchestrate_defer.py"
)

#: The severity sections a medium-only deferral owes, taken from the producer's
#: own mode spec so this tool and the first-round filing defer the same set.
MEDIUM_ONLY_SECTIONS: tuple[str, ...] = tuple(
    str(section) for section in _DEFER._MODE_SPECS["medium-only"].verdict_sections
)

#: The severities a medium-only deferral may NOT carry. Derived rather than
#: typed twice: whatever the medium-only mode does not defer, and that a
#: verdict is blocked by, must refuse — so if the mode spec ever grows a
#: section, this shrinks by construction.
NON_DEFERRABLE_SECTIONS: tuple[str, ...] = tuple(
    section for section in ("DESIGN_CONFLICT", "HIGH") if section not in MEDIUM_ONLY_SECTIONS
)


def current_head(pr_data: dict[str, object], *, parent_pr: int) -> str:
    """The parent's head as GitHub reports it RIGHT NOW, lowercased, or RAISE.

    An unreadable ``headRefOid`` is a refusal, never a fallback to the supplied
    value: "which head am I stamping?" unproven is exactly the state the
    supplied-vs-current check exists to stop.
    """
    observed = str(pr_data.get("headRefOid") or "").strip().lower()
    if not FULL_SHA_RE.match(observed):
        raise RestampError(
            f"`gh pr view {parent_pr}` reported no full head SHA "
            f"(headRefOid={pr_data.get('headRefOid')!r}), so which head this "
            "re-stamp would name cannot be PROVEN. Refusing rather than "
            "trusting --head."
        )
    return observed


def require_current_head(
    pr_data: dict[str, object], *, parent_pr: int, head: str
) -> None:
    """Refuse a ``--head`` that is not the parent's current head (exit 5).

    Without it, an older, already-reviewed SHA re-ran clean —
    the tracker's ``**Source SHA:**`` moved BACKWARDS, the cross-link named a
    head the PR had left behind, and the command returned 0. Both writes are
    downstream of this gate, so a stale re-run now changes nothing.
    """
    observed = current_head(pr_data, parent_pr=parent_pr)
    if observed == head.lower():
        return
    raise HeadNotCurrentError(
        f"--head {head} is NOT PR #{parent_pr}'s current head: GitHub reports "
        f"{observed}. Re-stamping would move the tracker's **Source SHA:** "
        "BACKWARDS onto a head the PR has left behind and post a cross-link the "
        "merge gate cannot match against the live head. Re-read the head and "
        f"re-run: gh api repos/<owner>/<repo>/pulls/{parent_pr} -q .head.sha"
    )


def deferrable_payload(pr_data: dict[str, object], state: str, parent_pr: int) -> dict[str, object]:
    """*pr_data* as a *state* head's deferral reads it: ``test_only_high_defer`` moves the test-only HIGHs into the
    MEDIUM section, by the base's ``review.test_only_high``; any other state is returned unchanged."""
    try:
        return deferrable_pr_data(pr_data, state)
    except ReviewKnobError as exc:
        raise RestampError(f"PR #{parent_pr}: {exc}") from exc


def verdict_body(pr_data: dict[str, object], *, parent_pr: int, head: str) -> str:
    """The CURRENT-head Agent Review body, via the CLASSIFIER's own locator.

    ``trusted_publications`` + ``latest_review_at_head`` are imported from
    ``own_pr_review_state.py``, so this tool sees every publication the
    classifier routes on — a canonical ``## Agent Review`` comment AND a
    submitted PR review in the automated inline-tag shape — and neither can start
    recognising a verdict the other misses.
    """
    publications = _CLASSIFIER.trusted_publications(pr_data)
    body = _CLASSIFIER.latest_review_at_head(publications, head)
    if not body:
        raise RestampError(
            f"PR #{parent_pr} has no Agent Review verdict at head {head} — "
            "neither a canonical `## Agent Review` comment nor a submitted PR "
            "review — so there are no findings to append, and this tool never "
            "invents any. Read through own_pr_review_state.py's OWN locator, so "
            "a verdict the classifier can see is never missed here."
        )
    return str(body)


def _inline_findings_block(body: str, sections: tuple[str, ...]) -> str:
    """Rebuild a markdown block from the CLASSIFIER's inline severity tags.

    ``automated_inline_findings`` returns ``(severity, text)`` for each
    ``- [MEDIUM] …`` line, with the ``[path:line]`` citation preserved in the
    text — so the appended round section keeps the citations the tracker's
    reader (and ``own_pr_review_state.py``'s own citation extractor) needs.
    Section order follows *sections*, not the verdict, so round sections read
    the same way whichever shape produced them.
    """
    grouped: dict[str, list[str]] = {}
    for severity, text in _CLASSIFIER.automated_inline_findings(body):
        finding = str(text).strip()
        if str(severity) not in sections or not finding:
            continue
        grouped.setdefault(str(severity), []).append(f"- {finding}")
    present = [section for section in sections if section in grouped]
    if len(sections) == 1:
        # Single-section callers get the raw block, matching the producer's
        # ``_findings_blocks``: the scaffolding already writes the header.
        return "\n".join(grouped.get(sections[0], []))
    return "\n\n".join(
        f"### {section}\n" + "\n".join(grouped[section]) for section in present
    )


def _sections_block(body: str, sections: tuple[str, ...]) -> str:
    """This verdict's block for *sections*, parsed the way the CLASSIFIER parses.

    ONE dispatch for both questions the tool asks of a verdict body — "what is
    deferrable here?" and "what BLOCKS a deferral here?" — so the severities
    that get appended and the severities that refuse are read by the same
    parsers off the same bytes. Two dispatches would be two answers to "what
    does this verdict contain".
    """
    if bool(_CLASSIFIER.is_automated_review_body(body)):
        return _inline_findings_block(body, sections)
    return str(_DEFER._findings_blocks(body, sections))


def _has_findings(block: str) -> bool:
    """True when *block* carries a REAL finding — a placeholder is not one.

    ``_findings_blocks`` returns ``FALLBACK_FINDINGS_TEXT`` (not an empty
    string) when every requested section is absent or holds the canonical
    ``_None._`` placeholder, so "is this section populated?" cannot be asked
    with a truth test. Asked here once, for both the block that gets APPENDED
    and the sections that REFUSE: reading the placeholder as content made a
    ``### HIGH (0)\n_None._`` section look like a HIGH finding and refused
    every legitimate re-stamp.
    """
    text = block.strip()
    return bool(text) and text != str(_DEFER.FALLBACK_FINDINGS_TEXT).strip()


def require_deferrable_verdict(body: str, *, parent_pr: int, head: str) -> None:
    """Refuse a verdict body that carries a HIGH or a DESIGN_CONFLICT (exit 6).

    The classifier-state gate in ``deferral_restamp_gates`` reads a SEPARATE
    ``own_pr_review_state.py`` invocation; this reads the very bytes whose
    MEDIUM sections are about to be appended. Both are wanted: the state gate
    names the sanctioned route and its remedy, and this one closes the window
    where the classifier's answer and the verdict actually being copied
    describe two different moments — a verdict published between the two reads
    would otherwise have its blocking findings silently dropped — the
    eligibility failure again, with a race instead of a stale state.
    """
    blocking = [
        section
        for section in NON_DEFERRABLE_SECTIONS
        if _has_findings(_sections_block(body, (section,)))
    ]
    if not blocking:
        return
    raise NotDeferrableError(
        f"the current-head verdict for PR #{parent_pr} at {head} carries "
        f"{'/'.join(blocking)} findings, so it is NOT a medium-only deferral. "
        "Re-stamping would append its MEDIUM sections only and post a `MEDIUMs "
        "deferred to issue #<n>` cross-link, dropping those findings from every "
        "artifact while the parent read as sanctioned. Nothing has been written."
    )


def findings_block(pr_data: dict[str, object], *, parent_pr: int, head: str) -> str:
    """This round's MEDIUM+LOW block, parsed the way the CLASSIFIER parses.

    Dispatch on the classifier's own ``is_automated_review_body`` predicate
    (:func:`_sections_block`): the submitted-review shape through its
    inline-tag parser, the canonical comment shape through the producer's
    ``_findings_blocks``. A placeholder is not a finding, so an empty result
    REFUSES instead of appending noise — and a body carrying a HIGH or a
    DESIGN_CONFLICT refuses BEFORE any block is built at all.
    """
    body = verdict_body(pr_data, parent_pr=parent_pr, head=head)
    require_deferrable_verdict(body, parent_pr=parent_pr, head=head)
    block = _sections_block(body, MEDIUM_ONLY_SECTIONS)
    if not _has_findings(block):
        raise RestampError(
            f"the verdict for PR #{parent_pr} at {head} yielded no "
            f"{'/'.join(MEDIUM_ONLY_SECTIONS)} findings: nothing to defer, and a "
            "placeholder is not a finding."
        )
    if not _has_findings(_sections_block(body, ("MEDIUM",))):
        # The classifier routes a LOW-only verdict to clean_pass (a deferral
        # opens only on MEDIUM); one published between the classifier read and
        # this one must refuse here too, or a clean pass gets deferral artifacts.
        raise NotDeferrableError(
            f"the current-head verdict for PR #{parent_pr} at {head} carries no "
            "MEDIUM finding (LOW only), which the classifier routes as clean_pass, "
            "not a deferral. Nothing has been written."
        )
    return block
