#!/usr/bin/env python3
"""Render the attribution comment posted onto the main-verdict rolling issue.

Separate from the policy (:mod:`main_red_attribution`, :mod:`main_red_bisect`)
and from the driver (:mod:`main_red_attribute`): this module decides what a human READS, and it is testable without git,
without ``gh`` and without a probe.

Every rendering shows the CANDIDATE RANGE, whether or not a culprit was named.
That is the floor the alert must clear: even a declined attribution leaves the
reader with the narrowed list of landed PRs instead of the branch tip, which is
what the watchdog alert alone names.

GitHub refuses a comment over its length limit WHOLE, so a report that would be
too long is rendered again with a share of the room per list
(:data:`BOUNDED`). Every cut says how much it left out, and
:func:`render_full_lists` gives the workflow log the complete lists.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_attribution import (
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


GITHUB_COMMENT_LIMIT_CHARS = 65536
"""GitHub's own limit on one comment; a longer body is refused whole."""

COMMENT_BUDGET_BYTES = 60000
"""What a report may take, in UTF-8 BYTES.

A text never has fewer bytes than characters, whether a character is counted as
a code point or as a UTF-16 unit, so a body inside this budget is under the
limit in either count, non-ASCII text included.
"""


@dataclass(frozen=True)
class _Budgets:
    """UTF-8 bytes per part; the probe diagnostics take what is left of ``total``."""

    total: int
    node_ids: int
    candidates: int
    probes: int
    reason: int
    line: int  # one list entry, or the culprit's subject


WHOLE = _Budgets(*[sys.maxsize] * 6)
BOUNDED = _Budgets(
    total=COMMENT_BUDGET_BYTES, node_ids=24000, candidates=16000, probes=6000,
    reason=4000, line=1000,
)

_MIN_STREAM_BYTES = 200
"""Below this a stream's end says nothing, so the diagnostic is left out whole."""

_NOTICE_BYTES = 400
"""Room kept for the line that counts the diagnostics left out."""


def _bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _size(lines: Sequence[str]) -> int:
    """Bytes ``lines`` take once joined into the body."""
    return sum(_bytes(line) + 1 for line in lines)


def _shortened(text: str, *, budget: int) -> str:
    """``text`` inside ``budget`` bytes, its MIDDLE left out and counted when it is longer.

    Both ends stay: a subject ends with its PR number, and a reason that names a
    culprit starts with its SHA and ends with the number of failing tests.
    """
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text
    half = max(0, budget - _bytes(f"…[{len(text)} characters left out]…")) // 2
    head = raw[:half].decode("utf-8", errors="ignore")
    end = raw[len(raw) - half:].decode("utf-8", errors="ignore")
    return f"{head}…[{len(text) - len(head) - len(end)} characters left out]…{end}"


def _left_out(count: int, *, total: int, what: str) -> str:
    """The line that closes a cut list."""
    return (
        f"- … {count} more {what} not shown ({total} in all): a GitHub comment "
        f"holds {GITHUB_COMMENT_LIMIT_CHARS} characters. The workflow log of the "
        f"run linked below prints every one."
    )


def _bounded_items(
    items: Sequence[str], *, budget: int, line: int, what: str,
) -> list[str]:
    """``items`` inside ``budget``: all, or as many leading ones as leave room for the line counting the rest."""
    rows = [_shortened(item, budget=line) for item in items]
    if _size(rows) <= budget:
        return rows
    total = len(rows)
    room = budget - _size([_left_out(total, total=total, what=what)])
    kept = 0
    for row in rows:
        room -= _size([row])
        if room < 0:
            break
        kept += 1
    return [*rows[:kept], _left_out(total - kept, total=total, what=what)]


def _heading(outcome: Outcome) -> str:
    try:
        return _HEADINGS[outcome]
    except KeyError:  # pragma: no cover - guarded by a contract test
        raise RuntimeError(
            f"no attribution heading is defined for outcome {outcome.value!r} "
            f"— add one to _HEADINGS rather than letting it render untitled.",
        ) from None


def _culprit_lines(attribution: Attribution, budgets: _Budgets) -> list[str]:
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
        f"**{pr}** — {_shortened(culprit.subject, budget=budgets.line)}",
        "",
        "This is the FIRST commit on the branch's first-parent line at which the "
        "reported failing tests stop passing. The commit before it was probed "
        "and passed.",
    ]


def _candidate_lines(attribution: Attribution, budgets: _Budgets) -> list[str]:
    if not attribution.candidates:
        return []
    return (
        [
            "",
            f"## Candidate range ({len(attribution.candidates)} landed "
            f"change(s), oldest first)",
            "",
        ]
        + _bounded_items(
            [f"- {change.label()}" for change in attribution.candidates],
            budget=budgets.candidates, line=budgets.line, what="landed change(s)",
        )
    )


def _node_id_lines(node_ids: Sequence[str], budgets: _Budgets) -> list[str]:
    if not node_ids:
        return []
    return ["", f"## Failing tests bisected on ({len(node_ids)})", ""] + _bounded_items(
        [f"- `{node_id}`" for node_id in node_ids],
        budget=budgets.node_ids, line=budgets.line, what="failing test(s)",
    )


def _probe_lines(attribution: Attribution, budgets: _Budgets) -> list[str]:
    """Show the work: every probe, in the order it was run."""
    if not attribution.probes:
        return []
    items: list[str] = []
    for sha, result in attribution.probes:
        note = (
            " — could not be measured; the search stopped here rather than "
            "skipping it"
            if result is ProbeResult.UNRUNNABLE else ""
        )
        items.append(f"- `{sha[:9]}` → `{result.value}`{note}")
    return ["", "## Probes run", ""] + _bounded_items(
        items, budget=budgets.probes, line=budgets.line, what="probe(s)",
    )


def _stream_block(stream: str, text: str) -> list[str]:
    return [
        "", f"  <details><summary>{stream}</summary>", "",
        "  ```", *(f"  {line}" for line in text.splitlines()), "  ```",
        "", "  </details>", "",
    ]


def _fitted_stream(stream: str, text: str, *, room: int) -> list[str] | None:
    """One stream inside ``room`` bytes, cut to its END (pytest's cause), or ``None``."""
    block = _stream_block(stream, text)
    raw = text.encode("utf-8")
    keep = min(room, len(raw))
    while _size(block) > room:
        keep = keep * 3 // 4
        if keep < _MIN_STREAM_BYTES:
            return None
        end = raw[-keep:].decode("utf-8", errors="ignore")
        cut = f"…[{len(text) - len(end)} earlier characters of this tail left out]…"
        block = _stream_block(stream, cut + end)
    return block


def _one_diagnostic(diagnostic: ProbeDiagnostic, *, budget: int) -> list[str] | None:
    """One probe's label and streams inside ``budget`` bytes, or ``None``.

    Whole when it fits; otherwise the streams share the room, so a long stdout
    cannot push out the stderr that names the cause.
    """
    head = [f"- {diagnostic.label()}"]
    streams = [
        (name, text) for name, text in (
            ("stdout", diagnostic.stdout_tail), ("stderr", diagnostic.stderr_tail),
        ) if text.strip()
    ]
    whole = head + [line for name, text in streams for line in _stream_block(name, text)]
    if _size(whole) <= budget:
        return whole
    if not streams:
        return None
    room = (budget - _size(head)) // len(streams)
    for name, text in streams:
        block = _fitted_stream(name, text, room=room)
        if block is None:
            return None
        head += block
    return head


def _diagnostic_lines(
    diagnostics: Sequence[ProbeDiagnostic], *, budget: int,
) -> list[str]:
    """WHY each probe answered as it did — exit code, cause, and both streams.

    Without this the refusal says "unrunnable" and stops, which is precisely
    the diagnosis-erasing shape: the reader cannot
    tell a timeout from an import error from a rejected node id, and cannot
    reproduce the probe by hand.
    """
    if not diagnostics:
        return []
    lines = ["", "## Probe diagnostics", ""]
    for index, diagnostic in enumerate(diagnostics):
        rendered = _one_diagnostic(
            diagnostic, budget=budget - _size(lines) - _NOTICE_BYTES,
        )
        if rendered is None:
            lines.append(_left_out(
                len(diagnostics) - index, total=len(diagnostics),
                what="probe diagnostic(s)",
            ))
            break
        lines += rendered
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


def _render(
    attribution: Attribution, budgets: _Budgets, *, bad_sha: str,
    good_sha: str | None, run_url: str, diagnostics: Sequence[ProbeDiagnostic],
) -> str:
    lines = [
        MARKER.format(bad_sha=bad_sha),
        "",
        f"## {_heading(attribution.outcome)}",
        "",
        _shortened(attribution.reason, budget=budgets.reason) + ".",
        "",
        f"Range examined: {_anchors(bad_sha=bad_sha, good_sha=good_sha)}",
    ]
    lines += _culprit_lines(attribution, budgets)
    lines += _node_id_lines(attribution.node_ids, budgets)
    lines += _candidate_lines(attribution, budgets)
    lines += _probe_lines(attribution, budgets)
    footer = _footer(run_url)
    lines += _diagnostic_lines(
        diagnostics, budget=budgets.total - _size(lines) - _size(footer),
    )
    return "\n".join(lines + footer)


def render_comment(
    attribution: Attribution, *, bad_sha: str, good_sha: str | None,
    run_url: str, diagnostics: Sequence[ProbeDiagnostic] = (),
) -> str:
    """The comment body, including the idempotency marker.

    Whole when it fits :data:`COMMENT_BUDGET_BYTES`, else cut to
    :data:`BOUNDED`. A body still over the budget means a part without a share
    was added, and is refused by name here rather than by GitHub.
    """
    body = ""
    for budgets in (WHOLE, BOUNDED):
        body = _render(
            attribution, budgets, bad_sha=bad_sha, good_sha=good_sha,
            run_url=run_url, diagnostics=diagnostics,
        )
        if _bytes(body) <= COMMENT_BUDGET_BYTES:
            return body
    raise RuntimeError(
        f"the attribution comment for {bad_sha[:9]} takes {_bytes(body)} bytes "
        f"after every list was cut, over the {COMMENT_BUDGET_BYTES} that keep it "
        f"under GitHub's {GITHUB_COMMENT_LIMIT_CHARS}-character limit: a part of "
        f"render_comment has no budget (run_url takes {_bytes(run_url)} bytes).",
    )


def render_full_lists(attribution: Attribution) -> str:
    """Every failing test and every candidate, for the WORKFLOW LOG.

    The complete lists a cut comment points at; the probe runner prints each
    probe and its diagnostics there itself.
    """
    lines = [f"failing tests ({len(attribution.node_ids)}):"]
    lines += [f"  {node_id}" for node_id in attribution.node_ids]
    lines.append(f"candidate range ({len(attribution.candidates)}):")
    lines += [f"  {change.label()}" for change in attribution.candidates]
    return "\n".join(lines)


def already_posted(comment_bodies: Sequence[str], *, bad_sha: str) -> bool:
    """Has this exact red commit already been attributed on this issue?"""
    marker = MARKER.format(bad_sha=bad_sha)
    return any(marker in body for body in comment_bodies)


__all__ = [
    "COMMENT_BUDGET_BYTES",
    "GITHUB_COMMENT_LIMIT_CHARS",
    "MARKER",
    "already_posted",
    "render_comment",
    "render_full_lists",
]
