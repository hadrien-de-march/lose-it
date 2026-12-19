#!/usr/bin/env python3
"""Render the attribution comment posted onto the main-verdict rolling issue.

Separate from the policy (:mod:`main_red_attribution`, :mod:`main_red_bisect`)
and from the driver (:mod:`main_red_attribute`): this module decides what a human READS, and it is testable without git,
without ``gh`` and without a probe.

Every rendering shows the CANDIDATE RANGE, whether or not a culprit was named.
That is the floor the alert must clear: even a declined attribution leaves the
reader with the narrowed list of landed PRs instead of the branch tip, which is
what the watchdog alert alone names.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_attribution import (  # noqa: E402
    Attribution,
    Outcome,
    ProbeDiagnostic,
    ProbeResult,
)

MARKER = "<!-- main-red-attribution:{bad_sha} -->"
"""Identifies an attribution ALREADY posted for one red commit.

Keyed on the red SHA, not on the issue: the rolling issue is long-lived and
each new red on a new tip deserves its own attribution, while re-running the
watchdog against the SAME red must not comment again. It lives in a COMMENT
because the issue BODY is re-rendered from scratch by the watchdog on every
tick, so a body marker would be erased on the next tick.
"""

_HEADINGS: dict[Outcome, str] = {
    Outcome.ATTRIBUTED: "Attributed by bisect over landed commits",
    Outcome.NO_NODE_IDS: "NOT attributed — this red names no failing test",
    Outcome.NO_GOOD_ANCHOR: "NOT attributed — no usable known-good commit",
    Outcome.NO_CANDIDATES: "NOT attributed — nothing landed in the range",
    Outcome.PROBE_UNSOUND: "NOT attributed — the probe could not decide",
    Outcome.LOG_UNAVAILABLE: (
        "NOT attributed — the failing job's log is no longer available"
    ),
}
"""One heading per outcome, by explicit dispatch.

No default: an outcome added later must be given a heading deliberately rather
than inheriting a wrong one, which is the failure mode the fleet's
"explicit enum dispatch, no silent fallback" rule names.
"""


def _heading(outcome: Outcome) -> str:
    try:
        return _HEADINGS[outcome]
    except KeyError:  # pragma: no cover - guarded by a contract test
        raise RuntimeError(
            f"no attribution heading is defined for outcome {outcome.value!r} "
            f"— add one to _HEADINGS rather than letting it render untitled.",
        ) from None


def _culprit_lines(attribution: Attribution) -> list[str]:
    if attribution.culprit is None:
        return []
    culprit = attribution.culprit
    pr = (
        f"PR #{culprit.pr_number}" if culprit.pr_number is not None
        else "**no PR number in the subject** — this landed outside the PR flow"
    )
    return [
        "",
        f"**Merge SHA: `{culprit.sha}`**",
        f"**{pr}** — {culprit.subject}",
        "",
        "This is the FIRST commit on the branch's first-parent line at which the "
        "reported failing tests stop passing. The commit before it was probed "
        "and passed.",
    ]


def _candidate_lines(attribution: Attribution) -> list[str]:
    if not attribution.candidates:
        return []
    return (
        [
            "",
            f"## Candidate range ({len(attribution.candidates)} landed "
            f"change(s), oldest first)",
            "",
        ]
        + [f"- {change.label()}" for change in attribution.candidates]
    )


def _node_id_lines(node_ids: Sequence[str]) -> list[str]:
    if not node_ids:
        return []
    return ["", "## Failing tests bisected on", ""] + [
        f"- `{node_id}`" for node_id in node_ids
    ]


def _probe_lines(attribution: Attribution) -> list[str]:
    """Show the work: every probe, in the order it was run."""
    if not attribution.probes:
        return []
    lines = ["", "## Probes run", ""]
    for sha, result in attribution.probes:
        note = (
            " — could not be measured; the search stopped here rather than "
            "skipping it"
            if result is ProbeResult.UNRUNNABLE else ""
        )
        lines.append(f"- `{sha[:9]}` → `{result.value}`{note}")
    return lines


def _diagnostic_lines(diagnostics: Sequence[ProbeDiagnostic]) -> list[str]:
    """WHY each probe answered as it did — exit code, cause, and both streams.

    Without this the refusal says "unrunnable" and stops, which is precisely
    the diagnosis-erasing shape: the reader cannot
    tell a timeout from an import error from a rejected node id, and cannot
    reproduce the probe by hand.
    """
    if not diagnostics:
        return []
    lines = ["", "## Probe diagnostics", ""]
    for diagnostic in diagnostics:
        lines.append(f"- {diagnostic.label()}")
        for stream, text in (
            ("stdout", diagnostic.stdout_tail), ("stderr", diagnostic.stderr_tail),
        ):
            if text.strip():
                lines += [
                    "", f"  <details><summary>{stream}</summary>", "",
                    "  ```", *(f"  {line}" for line in text.splitlines()), "  ```",
                    "", "  </details>", "",
                ]
    return lines


def _anchors(*, bad_sha: str, good_sha: str | None) -> str:
    """The range the attribution examined, named for a human."""
    if good_sha is None:
        return f"`{bad_sha[:9]}` (failed) — no known-good anchor was found"
    return f"`{good_sha[:9]}` (last passing verdict) → `{bad_sha[:9]}` (failed)"


def _footer(run_url: str) -> list[str]:
    """The standing caveat: a declined attribution is a refusal, not a pass."""
    return [
        "",
        "---",
        f"Attributed by [`main-verdict-watchdog`]({run_url}). The bisect runs "
        "ONLY the reported failing node ids, and it refuses to name a commit "
        "it could not measure — a declined attribution above is a refusal, "
        "not an all-clear.",
    ]


def render_comment(
    attribution: Attribution, *, bad_sha: str, good_sha: str | None,
    run_url: str, diagnostics: Sequence[ProbeDiagnostic] = (),
) -> str:
    """The comment body, including the idempotency marker."""
    lines = [
        MARKER.format(bad_sha=bad_sha),
        "",
        f"## {_heading(attribution.outcome)}",
        "",
        attribution.reason + ".",
        "",
        f"Range examined: {_anchors(bad_sha=bad_sha, good_sha=good_sha)}",
    ]
    lines += _culprit_lines(attribution)
    lines += _node_id_lines(attribution.node_ids)
    lines += _candidate_lines(attribution)
    lines += _probe_lines(attribution)
    lines += _diagnostic_lines(diagnostics)
    lines += _footer(run_url)
    return "\n".join(lines)


def already_posted(comment_bodies: Sequence[str], *, bad_sha: str) -> bool:
    """Has this exact red commit already been attributed on this issue?"""
    marker = MARKER.format(bad_sha=bad_sha)
    return any(marker in body for body in comment_bodies)


__all__ = ["MARKER", "already_posted", "render_comment"]
