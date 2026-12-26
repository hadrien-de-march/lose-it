"""The UNCAPPED failing-id channel: a check run carrying the COMPLETE id list.

Split out of ``ci_janitor_lane_evidence.py`` (the 400-line file cap). That
module answers "is this head's red repeatable?"; this one answers a narrower
question it asks along the way: "which tests does each live failing LANE
actually name, in full?"

WHY A SECOND CHANNEL. The ``ci-lane-failure`` commit-status description is
capped twice before it exists: the pytest failed-label publisher keeps the
first few ids and appends ``(+N more)``, and the lane fail-fast step caps the
whole description at 140 characters. ``pytest_node_id.elision_reason`` makes
both shapes read ``Unresolved`` instead of silently complete, but that means
ANY head with more than a handful of failing tests can never be enumerated,
which is the common case for the stale-base escalation. The producer therefore
ALSO publishes the complete list as the ``output.text`` of a check run named
``UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME`` (a 65535-character ceiling, not 140).

MATCHING A STATUS TO ITS CHECK RUN is by (ATTEMPT, LANE), never by attempt
alone. Several lanes of one attempt can each fail and each publish their own
row, so the producer stamps the SAME ``#lane=<lane>`` URL fragment on the
status's ``target_url`` and the check run's ``details_url``. Keying on the
attempt only let one lane's ids stand in for a different lane's failure and
report the union ``Resolved`` while missing everything the uncovered lane
failed on. A row whose lane cannot be determined is never matched to anything.

The donor's issue and PR numbers cited in this cluster (#8408, #8595, #10633)
are the consumer repository's incident records this module was ported from.
"""

from __future__ import annotations

import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest_node_id  # noqa: E402 — sys.path bootstrap must precede the import
from ci_janitor_lane_attempt_identity import attempt_key_from_url  # noqa: E402

#: Name of the check run carrying the UNCAPPED failing-id list. Producer and
#: consumer must agree on it byte for byte, or the channel goes silently dark.
UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME = "ci-lane-failure-ids"

#: ``#lane=<percent-encoded lane[:shard]>`` — a URL FRAGMENT, never sent to any
#: server, stamped identically on a failing status and its check run.
_LANE_FRAGMENT = re.compile(r"#lane=([^&#]*)")

#: (attempt, lane) coverage key -> the parsed uncapped id list for that lane.
Channel = dict[str, pytest_node_id.ParseResult]


def parse_id_list(text: str) -> pytest_node_id.ParseResult:
    """``text`` as a COMPLETE node-id list, or ``Unresolved``.

    The ONE reader for both the capped description and the uncapped channel,
    so a producer-side truncation of either is caught by the same
    ``elision_reason`` marker match. Parsed with ``require_test_part=False``:
    the default parse silently DROPS a bare file (no ``::test``) that sits
    beside a real node id, so the list would look complete while one entry
    vanished. A bare file is therefore reported as ``Unresolved`` rather than
    dropped. An EMPTY resolved list is returned as-is; whether "names no test"
    is acceptable is the caller's question.
    """
    parsed = pytest_node_id.parse(text, require_test_part=False)
    if isinstance(parsed, pytest_node_id.Unresolved):
        return parsed
    bare = sorted(node_id for node_id in parsed.ids if "::" not in node_id)
    if bare:
        return pytest_node_id.Unresolved(
            f"{text!r} names a bare file with no test part ({bare!r}); node-only "
            f"parsing would silently drop it alongside any other id in the same "
            f"text, so the failure set cannot be enumerated in full"
        )
    return parsed


def lane_identity_from_url(url: str) -> str | None:
    """The ``#lane=`` fragment's decoded value, or ``None`` when ABSENT.

    ``None`` is not "one shared unknown-lane bucket": a row written before the
    fragment existed must never be matched against, or stand in for, any other
    row's coverage.
    """
    match = _LANE_FRAGMENT.search(url or "")
    if match is None:
        return None
    return urllib.parse.unquote(match.group(1))


def coverage_key(url: str) -> str | None:
    """The (ATTEMPT, LANE) identity that matches a failing status to its
    channel check run — ``None`` when the lane cannot be determined.

    Deliberately SEPARATE from ``run_identity``, which stays attempt-only: that
    one answers the REPETITION question, where several lanes of one attempt
    are correctly one observation. Coverage asks whether EVERY failing lane is
    accounted for, and collapsing lanes there is the defect this key closes.
    """
    lane = lane_identity_from_url(url)
    if lane is None:
        return None
    return f"{attempt_key_from_url(url)}::lane={lane}"


def status_coverage_key(entry: dict[str, Any]) -> str | None:
    """``coverage_key`` for a ``ci-lane-failure`` commit-status row."""
    return coverage_key(str(entry.get("target_url") or ""))


def check_run_coverage_key(entry: dict[str, Any]) -> str | None:
    """``coverage_key`` for a channel check-run row (``details_url``)."""
    return coverage_key(str(entry.get("details_url") or ""))


def check_run_attempt_key(entry: dict[str, Any]) -> str:
    """The SAME attempt identity as ``run_identity``, for a check-run row."""
    return attempt_key_from_url(str(entry.get("details_url") or ""))


def flatten_check_run_pages(payload: object) -> list[dict[str, Any]]:
    """Every check-run row across every page.

    Each page of ``commits/<sha>/check-runs --paginate`` is an OBJECT,
    ``{"total_count": N, "check_runs": [...]}`` — unlike the statuses endpoint,
    the array is one level down. Anything else contributes no row, which can
    only make a lane read uncovered (``Unresolved``), never covered.
    """
    pages = payload if isinstance(payload, list) else [payload]
    out: list[dict[str, Any]] = []
    for page in pages:
        runs = page.get("check_runs") if isinstance(page, dict) else None
        if isinstance(runs, list):
            out.extend(run for run in runs if isinstance(run, dict))
    return out


def _check_run_text(run: dict[str, Any]) -> str:
    output = run.get("output")
    text = output.get("text") if isinstance(output, dict) else None
    return text if isinstance(text, str) else ""


def build_full_id_channel(payload: object) -> Channel:
    """(ATTEMPT, LANE) coverage key -> that lane's parsed uncapped id list.

    Only rows named ``UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME`` are read, and a row
    with no ``#lane=`` fragment is SKIPPED rather than folded into an unknown
    bucket. A repeat key (the SAME lane publishing twice for one attempt, e.g.
    a retried step) is MERGED, never assigned, so a retry cannot evict the ids
    an earlier publish reported.
    """
    channel: Channel = {}
    for run in flatten_check_run_pages(payload):
        if run.get("name") != UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME:
            continue
        key = check_run_coverage_key(run)
        if key is None:
            continue
        parsed = parse_id_list(_check_run_text(run))
        channel[key] = merge_channel_entries(channel.get(key), parsed)
    return channel


def _describe(result: pytest_node_id.ParseResult) -> str:
    if isinstance(result, pytest_node_id.Unresolved):
        return result.reason
    return f"a resolved set of {len(result.ids)} id(s)"


def merge_channel_entries(
    existing: pytest_node_id.ParseResult | None, new: pytest_node_id.ParseResult
) -> pytest_node_id.ParseResult:
    """Two publishes for ONE (attempt, lane) key: the union, or ``Unresolved``.

    The aggregate is exactly as incomplete as its worst contributor: a partial
    set from one publish cannot repair, or be repaired by, a complete one.
    """
    if existing is None:
        return new
    if isinstance(existing, pytest_node_id.Resolved) and isinstance(new, pytest_node_id.Resolved):
        return pytest_node_id.Resolved(existing.ids | new.ids)
    return pytest_node_id.Unresolved(
        f"two {UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME!r} check runs share this "
        f"attempt and lane and at least one could not be read in full: first: "
        f"{_describe(existing)}; second: {_describe(new)}"
    )


def channel_record_for_key(
    key: str, result: pytest_node_id.ParseResult | None
) -> pytest_node_id.ParseResult:
    """Whether ONE (attempt, lane) record is usable as that lane's COMPLETE
    id set: absent, unreadable and empty are each ``Unresolved``, by name."""
    where = f"the uncapped failing-id channel ({UNCAPPED_ID_CHANNEL_CHECK_RUN_NAME!r} check run)"
    if result is None:
        return pytest_node_id.Unresolved(
            f"{where} carries no entry for lane {key!r}; the capped "
            f"ci-lane-failure description cannot be trusted as a complete list "
            f"on its own, so this failure cannot be enumerated"
        )
    if isinstance(result, pytest_node_id.Unresolved):
        return pytest_node_id.Unresolved(
            f"{where} for lane {key!r} could not be read in full: {result.reason}"
        )
    if not result.ids:
        return pytest_node_id.Unresolved(
            f"{where} for lane {key!r} named no test at all, so the failure it "
            f"reports cannot be attributed to any file"
        )
    return result


def channel_answer_for_status(
    entry: dict[str, Any], channel: Channel
) -> pytest_node_id.ParseResult:
    """The channel's answer for ONE failing status row."""
    key = status_coverage_key(entry)
    if key is None:
        return pytest_node_id.Unresolved(
            f"the failing status {entry.get('description')!r} carries no "
            f"'#lane=' fragment in its target_url, so which lane it belongs to "
            f"cannot be determined; it can neither be matched to a channel "
            f"entry nor assumed covered by another lane's"
        )
    return channel_record_for_key(key, channel.get(key))


def enumerate_from_channel(
    failures: list[dict[str, Any]], channel: Channel
) -> pytest_node_id.ParseResult:
    """Every LIVE failing (attempt, lane) resolved from the channel, or the
    whole set ``Unresolved`` — never "channel where present, description where
    not", because the capped description is lossy for exactly the failure
    counts this channel exists to recover."""
    ids: set[str] = set()
    for entry in failures:
        result = channel_answer_for_status(entry, channel)
        if isinstance(result, pytest_node_id.Unresolved):
            return result
        ids |= result.ids
    return pytest_node_id.Resolved(frozenset(ids))


def uncapped_view(failures: list[dict[str, Any]], channel: Channel) -> list[dict[str, Any]]:
    """The failure rows as the REPETITION check should see them.

    A row whose lane the channel covers completely has its capped description
    replaced by the uncapped id list — the text the producer would have written
    without its cap. Without this, an elided description contributes NO
    signature (``signatures`` refuses to let a truncation self-corroborate), so
    a head whose every attempt failed the same large set could never be called
    deterministic even though the channel names every test. A row the channel
    does NOT cover keeps its own description, and with it the refusal.

    A covered row whose own description is readable keeps it as a SECOND row of
    the same attempt. Two parametrised ids on a line are compared by the whole
    text (``signatures``), and the uncapped list has no ``FAILED: <lane>:`` in
    front, so the list alone would not match the same failure on an attempt that
    has no check run. Rows are counted per attempt, so the pair is one observation.
    """
    view: list[dict[str, Any]] = []
    for entry in failures:
        answer = channel_answer_for_status(entry, channel)
        if isinstance(answer, pytest_node_id.Resolved):
            view.append({**entry, "description": " ".join(sorted(answer.ids))})
            own = parse_id_list(str(entry.get("description") or ""))
            if isinstance(own, pytest_node_id.Unresolved) or not own.ids:
                continue  # cut, unreadable or naming no test: the list replaces it
        view.append(entry)
    return view
