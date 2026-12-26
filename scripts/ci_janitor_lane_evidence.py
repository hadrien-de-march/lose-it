#!/usr/bin/env python3
"""Is a head's red REPEATABLE, or did one lane fail once?

THE INFERENCE THIS EXISTS TO STOP (agent-review HIGH on #8408). The first
revision of the janitor's cause-aware rerun gate read a ``ci-lane-failure``
commit status on the head and called it DETERMINISTIC. That status records
THAT a lane failed. It does not record that the lane fails REPEATABLY, and the
two are different propositions — the same distinction #7379 draws between a
load-driven flake (a rerun genuinely helps) and a base defect (it cannot).

Reading determinism out of a single failure inverts the very defect the gate
was written for. #8356 measured "the janitor reruns into a wall 50 times"; a
one-observation refusal produces the mirror image — a test that flakes ONCE
leaves a permanent status on that exact head, and sweep 2 then refuses the
rerun that would have passed, stranding a landable head until an unrelated
commit is pushed. Trading a wasteful loop for a silent stall is not a fix.

WHAT ACTUALLY SHOWS REPETITION, and it was already in the payload. The status
list endpoint returns EVERY status ever posted for a context on that commit,
newest first — not just the current one — and ``scripts/ci-lane-fail-fast.sh``
posts one per failing lane per RUN ATTEMPT. So N attempts that failed the same
way leave N entries naming the same test — but several LANES of ONE attempt also
leave several entries, which is why rows are grouped by attempt identity
(``run_identity``) before anything is counted. Repetition is directly observable,
and requiring it makes #8356's case fire at the SECOND attempt instead of the
fiftieth while leaving a first-time flake rerunnable.

THE STALENESS RULE. ``ci.yml``'s "Resolve ci-lane-failure" step clears the
context with a ``success`` status when a rerun goes green. Everything older
than the newest ``success`` therefore describes a red the head has already
left behind, and counting it would resurrect a resolved failure forever. The
walk stops at the first success, newest-first.

VERDICTS (one ``<verdict>|<detail>`` token on stdout, the same contract the
sweeps' other bash-called oracles use — a non-zero return would abort the tick
under ``set -e``):

  ``deterministic``  the same named test failed on >= MIN_OBSERVATIONS separate
                     attempts on this EXACT head. A rerun replays it.
  ``single``         a lane failed, ONCE. Not proof of anything repeatable;
                     the caller must still rerun, and the exact-head attempt
                     ceiling is what bounds the retries.
  ``timeout``        a ``ci-lane-timeout`` and no lane failure. Explicitly NOT
                     deterministic: a lane hitting its cap on a shared 16-core
                     host is the capacity shape and a quiet pool can pass it.
  ``none``           no durable failure evidence on this head.
  ``indeterminate``  the payload could not be read. No new information.

THE UNCAPPED CHANNEL. The ``all failing tests:`` list inside a
``deterministic`` verdict reads the capped status description by default. When
the caller also supplies the check-runs payload (``classify``'s
``check_runs_payload``; the CLI's ``{"statuses": ..., "check_runs": ...}``
object), both enumeration AND repetition read the uncapped id list published
per (attempt, lane) instead — see ``ci_janitor_lane_evidence_channel``. A lane
the channel does not cover is ``Unresolved``, never silently read from its
capped description. Omitting the payload reproduces the description-only
behaviour exactly.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest_node_id  # noqa: E402 — sys.path bootstrap must precede the import
from ci_janitor_lane_attempt_identity import (  # noqa: E402
    DROPPED_UNPARSEABLE,
    MIN_OBSERVATIONS,
    group_by_attempt,
    repeated_signature,
    run_identity,
    signatures,
)
from ci_janitor_lane_evidence_channel import (  # noqa: E402
    UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME,
    Channel,
    build_full_id_channel,
    check_run_attempt_key,
    check_run_coverage_key,
    coverage_key,
    enumerate_from_channel,
    flatten_check_run_pages,
    lane_identity_from_url,
    parse_id_list,
    status_coverage_key,
    uncapped_view,
)
from ci_janitor_lane_payload_shape import (  # noqa: E402
    first_malformed_entry,
    first_unreadable_item,
    flatten_pages,
)

#: The public surface callers import FROM THIS MODULE, including the names that
#: live in its split-out siblings. Consumers and their tests import these from
#: ``ci_janitor_lane_evidence`` by name, so a split must never move them out
#: of reach.
__all__ = [
    "FAILING_STATES", "LANE_FAILURE_CONTEXT", "LANE_TIMEOUT_CONTEXT", "MIN_OBSERVATIONS",
    "UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME", "UNRESOLVED_IDS", "Verdict", "build_full_id_channel",
    "check_run_attempt_key", "check_run_coverage_key", "classify", "classify_verdict",
    "coverage_key", "enumerate_failing_ids", "flatten_check_run_pages", "flatten_pages",
    "group_by_attempt", "lane_identity_from_url", "live_failures", "repeated_signature",
    "run_identity", "signatures", "status_coverage_key",
]

#: The context `scripts/ci-lane-fail-fast.sh` writes BEFORE it cancels the run.
LANE_FAILURE_CONTEXT = "ci-lane-failure"
#: The distinct context `scripts/ci-lane-timeout-classify.sh` writes.
LANE_TIMEOUT_CONTEXT = "ci-lane-timeout"

#: GitHub status states that mean the lane FAILED, as opposed to `pending`
#: (still running) or `success` (the aggregate's clearer resolved it).
FAILING_STATES = frozenset({"failure", "error"})

#: A pytest node id inside a commit-status description, e.g.
#: `tests/test_x.py::test_y`. `ci-publish-pytest-failed-labels.sh` puts these
#: there; a lane that died before the short summary contributes none, which is
#: why the description itself is the fallback signature.
#: Emitted in place of the failing-test list when the ids could not all be
#: resolved. The ownership check MUST read this as indeterminate: it cannot
#: prove the head innocent of a failure it was unable to enumerate.
UNRESOLVED_IDS = "UNRESOLVED"


class Verdict(NamedTuple):
    """The ``<verdict>|<detail>`` token, and whether it reports evidence that
    could not be fully read.

    ``incomplete`` is decided where the evidence is read, not recovered later
    by grepping the token for a word: the grep read ``unreadable`` out of prose,
    so any wording that happened to contain it -- or stopped containing it --
    silently changed what reached stderr (agent-review MEDIUM, #1873).
    """

    token: str
    incomplete: bool


def live_failures(entries: list[dict[str, Any]], context: str) -> list[dict[str, Any]]:
    """Failing entries for ``context`` NEWER than its most recent success.

    ``entries`` must be newest-first, which is what the statuses endpoint
    documents. Stopping at the first success is the staleness rule: a green
    rerun's clearer resolves the head, and everything behind it describes a red
    that has already been left behind.
    """
    live: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("context") != context:
            continue
        state = entry.get("state")
        if state == "success":
            break
        if state in FAILING_STATES:
            live.append(entry)
    return live


def classify(payload: object, check_runs_payload: object | None = None) -> str:
    """The ``<verdict>|<detail>`` token. Never raises on shape.

    ``check_runs_payload`` is the uncapped channel (``commits/<sha>/check-runs
    --paginate`` output). ``None`` means the caller never fetched it and
    reproduces the description-only reading; ANY other value, an empty list
    included, switches to channel mode, where an uncovered lane is
    ``Unresolved`` rather than read from its capped description.
    """
    return classify_verdict(payload, check_runs_payload).token


def classify_verdict(payload: object, check_runs_payload: object | None = None) -> Verdict:
    """``classify``'s token together with its ``incomplete`` state."""
    unreadable = first_unreadable_item(payload)
    if unreadable is not None:
        return Verdict(f"indeterminate|{unreadable}", True)
    entries = flatten_pages(payload)
    malformed = first_malformed_entry(entries)
    if malformed is not None:
        return Verdict(f"indeterminate|{malformed}", True)
    failures = live_failures(entries, LANE_FAILURE_CONTEXT)
    if failures:
        channel = None if check_runs_payload is None else build_full_id_channel(check_runs_payload)
        return _classify_failures(failures, channel)
    timeouts = live_failures(entries, LANE_TIMEOUT_CONTEXT)
    if timeouts:
        return Verdict(f"timeout|{timeouts[0].get('description') or '<no description>'}", False)
    return Verdict(f"none|no live {LANE_FAILURE_CONTEXT} status on this head", False)


def enumerate_failing_ids(
    failures: list[dict[str, Any]], channel: Channel | None = None
) -> pytest_node_id.ParseResult:
    """Every node id named across EVERY live failure — or ``Unresolved``.

    THE ONE CONSTRUCTOR, and it REFUSES to build a complete set out of an
    incomplete input. That refusal is the whole point: rounds 2, 3, 5 and 6 of
    #8408's review were all the same class, because "was the failure set fully
    enumerated?" was carried by a boolean beside the data that each new call
    site had to remember to consult. ``ambiguous = ambiguous or …`` is a line
    anyone can forget to write; a constructor that cannot return ``Resolved``
    from an unenumerable input is not.

    TWO ways an input is unenumerable, and the second is the one that bit:

    * a description whose parse is ``Unresolved`` — a split parameter suffix;
    * a description that resolved but named NO test at all (``FAILED: quality``
      — a lane that died before pytest's short summary). It contributes zero
      ids, so the aggregate LOOKED complete while carrying nothing about that
      failure. If it came from the head's own change, ownership would clear the
      head on a set that never mentioned it and prescribe a base merge for a
      regression the head introduced (agent-review HIGH, #8408 round 6).

    So a zero-id failure is an unresolved CONTRIBUTION, not an empty one. The
    caller gets ``Resolved`` only when every failure named at least one test and
    every one of them was readable.

    A THIRD way (agent-review HIGH, #1873): a bare file beside a real node id
    (``t[foo] tests/owned.py``) is silently DROPPED by the default parse, so the
    set looks complete while one entry vanished. ``parse_id_list`` reports it as
    ``Unresolved`` instead, and is shared with the uncapped channel so the two
    readings cannot drift.

    ``channel``, WHEN GIVEN, takes over the WHOLE enumeration
    (``enumerate_from_channel``): once the uncapped list is in hand the capped
    text is never consulted for this call, because mixing "trust the channel"
    with "trust the description" per lane is the per-call-site boolean this
    constructor exists to remove.
    """
    if not failures:
        return pytest_node_id.Unresolved("there are no live failures to enumerate")
    if channel is not None:
        return enumerate_from_channel(failures, channel)
    ids: set[str] = set()
    for entry in failures:
        description = str(entry.get("description") or "")
        parsed = parse_id_list(description)
        if isinstance(parsed, pytest_node_id.Unresolved):
            return pytest_node_id.Unresolved(
                f"a failing status could not be read in full: {parsed.reason}"
            )
        if not parsed.ids:
            return pytest_node_id.Unresolved(
                f"the failing status {description!r} names no test at all, so "
                f"the failure it reports cannot be attributed to any file"
            )
        ids |= parsed.ids
    return pytest_node_id.Resolved(frozenset(ids))


def _single_verdict(
    newest: str, attempts: list[tuple[str, frozenset[str], bool]]
) -> Verdict:
    """The ``single|...`` verdict, naming any attempt with UNPARSEABLE evidence
    mixed into it — fully elided, or partially (agent-review MEDIUM, round
    8): a truncated lane sitting beside a readable one in the SAME attempt
    left no trace once ``group_by_attempt`` unioned them, so ``had_unreadable``
    is what actually answers "could this attempt's history hide a repeat?",
    not merely "is this attempt's signature set empty?"

    A lane that named no test (``FAILED: quality``) is NOT unparseable: its
    exact text is its signature and was compared in full, so it adds no note
    (agent-review MEDIUM, #1873). The synthetic ``DROPPED_UNPARSEABLE`` entry
    is not an attempt, so it is kept out of the attempt count an operator
    reads and reported in its own clause (agent-review LOW, #1873).
    """
    real = [entry for entry in attempts if entry[0] != DROPPED_UNPARSEABLE]
    dropped = len(real) != len(attempts)
    partial = sum(1 for _key, observed, had_unreadable in real if had_unreadable or not observed)
    note = (
        f"; {partial} of {len(real)} attempt(s) had at least one lane whose "
        f"description could not be parsed into certain node ids (producer-elided, "
        f"blank, not a well-formed node-id list, or bracketed ids side by side that "
        f"could be one id) and could not be fully checked for repetition"
        if partial
        else ""
    )
    if dropped:
        note += (
            "; a status with no attempt identity, which could not be told apart "
            "from these attempts, also had a description that could not be parsed"
        )
    token = (
        f"single|{newest} — {len(real)} failing attempt(s) on this head "
        f"with no signature repeating across them, which is not evidence "
        f"the failure repeats{note}; a rerun may still pass"
    )
    return Verdict(token, bool(partial) or dropped)


def _classify_failures(failures: list[dict[str, Any]], channel: Channel | None = None) -> Verdict:
    newest = failures[0].get("description") or "<no description>"
    # Repetition reads the uncapped list where the channel covers a lane: an
    # elided description contributes no signature on its own, so without this
    # a head failing the same large set on every attempt could never repeat.
    attempts = group_by_attempt(failures if channel is None else uncapped_view(failures, channel))
    if attempts and all(not observed for _key, observed, _had_unreadable in attempts):
        # Every attempt's ONLY evidence was elided (or blank) — `signatures`
        # deliberately returns nothing for those, so `single` would misreport
        # "one real, unrepeated failure" when the truth is "no attempt's
        # description could be trusted to identify a specific test at all"
        # (agent-review HIGH on this PR).
        return Verdict(
            f"indeterminate|every failing attempt's description was "
            f"producer-elided (truncated before this text was written) or "
            f"blank, so none of them can be used to tell a repeating failure "
            f"from a one-off one; newest status: {newest}",
            True,
        )
    repeated = repeated_signature([observed for _key, observed, _h in attempts])
    if repeated is None:
        return _single_verdict(newest, attempts)
    enumerated = enumerate_failing_ids(failures, channel)
    # An UNRESOLVED list is not an empty one. The constructor above returns
    # `Resolved` only when the whole failure set was enumerable, so this branch
    # cannot be skipped by forgetting a flag — there is no id set to reach for
    # on the other side. The UNRESOLVED_IDS marker itself must stay a literal
    # PREFIX (ci_janitor_head_ownership.unenumerable_reason greps for it as a
    # substring) — the reason is appended, never substituted for it, so the
    # marker check keeps working while the cause is no longer silently
    # dropped (agent-review MEDIUM: hiding both the cause and the offending
    # evidence left an operator nothing to act on).
    listed = (
        " ".join(sorted(enumerated.ids))
        if isinstance(enumerated, pytest_node_id.Resolved)
        else f"{UNRESOLVED_IDS} ({enumerated.reason})"
    )
    # Count the attempts that CARRIED the repeated signature, not every row in
    # the grouping: the synthetic run-less diagnostic entry appended by
    # _finalize_groups has an empty signature and corroborates nothing, and an
    # operator reads this number as the observation count (agent-review LOW).
    corroborating = sum(1 for _key, observed, _had_unreadable in attempts if repeated in observed)
    return Verdict(
        f"deterministic|{repeated} failed on {corroborating} separate "
        f"attempt(s) on this exact head; all failing tests: {listed}; "
        f"newest status: {newest}",
        not isinstance(enumerated, pytest_node_id.Resolved),
    )


def _split_stdin_payload(payload: object) -> tuple[object, object | None]:
    """``(statuses, check_runs)`` from either stdin shape.

    The bare statuses-pages list is the description-only shape. An OBJECT
    carrying a ``statuses`` key is the channel shape; its ``check_runs`` may be
    absent (``None`` — channel off, exactly the bare-list behaviour). An object
    WITHOUT ``statuses`` is passed through untouched, so the payload-shape
    check reads it as the single status it claims to be and refuses it by name.
    """
    if isinstance(payload, dict) and "statuses" in payload:
        return payload["statuses"], payload.get("check_runs")
    return payload, None


def main(argv: list[str] | None = None) -> int:
    """Exit ALWAYS 0 — the sweeps run this under ``set -e``, so a non-zero
    return would abort the whole tick rather than let the janitor's OTHER
    arms proceed (agent-review MEDIUM asked for a non-zero exit here; every
    docstring in this module cluster documents this as the deliberate,
    load-bearing contract). A detected failure still gets a SECOND, louder
    channel: the same detail is also written to stderr, so process
    supervision and logs can surface it without the tick aborting.
    """
    raw = sys.stdin.read()
    if not raw.strip():
        token = "indeterminate|stdin was empty — no statuses payload was ever provided"
        print(token, end="")
        print(token, file=sys.stderr)
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        token = f"indeterminate|ci-lane status payload is not JSON: {exc}"
        print(token, end="")
        print(token, file=sys.stderr)
        return 0
    result = classify_verdict(*_split_stdin_payload(payload))
    print(result.token, end="")
    if result.incomplete:
        print(result.token, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
