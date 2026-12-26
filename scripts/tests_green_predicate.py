"""The tests-green merge predicate (hstack#1182), defined exactly ONCE.

Two callers must reach the same answer about one rollup:

* ``guarded-gh-pr-merge.sh`` -- the merge gate, which is the authority; and
* the pre-push hook's unconsummatable-deferral probe, which asks "can the merge
  gate EVER accept this reviewed head without a push?" and opens the defer gate
  when the answer is no.

The probe used to carry a hand-maintained mirror of the gate's predicate. It
diverged from the gate four times during hstack#1649 alone, and again when
same-head twin supersession (hstack#1879) landed in the gate only: a stale
CANCELLED ``ci`` beside its newer SUCCESS rerun was mergeable to the gate and
UNCONSUMMATABLE to the probe, which then opened a push the gate did not need
(hstack#1651). Both callers now load THIS file by path, so a change here reaches
both at once and the two cannot disagree.

Stdlib only, no side effects at import. Callers load it with
``importlib.util.spec_from_file_location`` from the directory they themselves
live in (the gate) or from the consumer repo's ``scripts/`` (the hook), never
from ``sys.path``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence

ALLOWED_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
# The review rows. Their verdict is adjudicated by the review/deferral gates,
# never re-enforced as a test row. Kept EQUAL to _AGENT_REVIEW_CHECK_NAMES /
# _MANUAL_AGENT_REVIEW_CHECK_NAMES in guarded-gh-pr-merge.sh (a test compares
# them), because that gate also selects the authoritative review row by them.
AGENT_REVIEW_CHECK_NAMES = frozenset({"agent pr review", "agent-review", "agent review"})
MANUAL_AGENT_REVIEW_CHECK_NAMES = frozenset({"agent pr review / review", "agent pr review (manual)"})
# ``review`` is the manual-dispatch job; ``agent-review/verdict`` is the UI-only
# commit-status mirror of the verdict (hstack#1275).
REVIEW_EXEMPT_CHECK_NAMES = AGENT_REVIEW_CHECK_NAMES | {"review", "agent-review/verdict"}
# Rows the focus waive-FAILED knob can never waive, matched by PREFIX so a
# resharded spelling cannot slip past (operator ruling 2026-09-16, #1855).
# hstack#2748: GitHub reports a reusable-workflow job as "<caller> / <called>".
# A declared execution-graph job with ``check_name: N`` reports as this prefix
# plus ``N``; the caller's ``name:`` lives in ``ci.yml.j2`` and
# ``hstack.ci_execution_check_name.PR_CALLER_NAME`` (a test pins all copies).
EXECUTION_CALLER_PREFIX = "declared pr lane execution / "
WAIVE_FAILED_PROTECTED_PREFIXES = ("managed-drift-guard", "agent-review", "agent pr review")

Row = Mapping[str, str]
RowTriple = tuple[str, str, str]


def parse_name_list(raw: str) -> tuple[set[str], list[str]]:
    """Split a comma-separated knob into (exact names, trailing-"/" prefixes), lower-cased."""
    exact: set[str] = set()
    prefixes: list[str] = []
    for entry in raw.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if entry.endswith("/"):
            prefixes.append(entry)
        else:
            exact.add(entry)
    return exact, prefixes


def rollup_row_state(item: Mapping[str, object]) -> tuple[str, str, str, str] | None:
    """Return (typename, name, status, conclusion) for one rollup entry, or None to skip it.

    A StatusContext publishes a ``state`` enum instead of the CheckRun
    status/conclusion pair; it is translated to the CheckRun shape so a green
    commit status is not rejected and a pending one reads as NOT COMPLETED. An
    unknown state fails closed: it becomes a COMPLETED row whose conclusion is
    that state, which no allowlist accepts. An entry of any other type is not a
    check and is skipped.
    """
    typename = str(item.get("__typename") or "")
    if typename == "CheckRun":
        return typename, str(item.get("name") or ""), str(item.get("status") or ""), str(item.get("conclusion") or "")
    if typename != "StatusContext":
        return None
    name = str(item.get("context") or "")
    state = str(item.get("state") or "")
    if state in ("EXPECTED", "PENDING"):
        return typename, name, "IN_PROGRESS", ""
    if state == "SUCCESS":
        return typename, name, "COMPLETED", "SUCCESS"
    if state in ("ERROR", "FAILURE"):
        return typename, name, "COMPLETED", "FAILURE"
    return typename, name, "COMPLETED", state


def rollup_rows(rollup: Iterable[object]) -> list[dict[str, str]]:
    """Normalise a raw ``statusCheckRollup`` into the row dicts ``classify_rows`` reads.

    ``started_at`` is a CheckRun attempt start only: a StatusContext timestamp is
    its publication time, so it never takes part in twin supersession.
    """
    rows: list[dict[str, str]] = []
    for item in rollup:
        if not isinstance(item, Mapping):
            continue
        state = rollup_row_state(item)
        if state is None:
            continue
        typename, name, status, conclusion = state
        started_at = str(item.get("startedAt") or "") if typename == "CheckRun" else ""
        rows.append(
            {"name": name, "status": status, "conclusion": conclusion, "typename": typename, "started_at": started_at}
        )
    return rows


def is_review_exempt(name: str, typename: str) -> bool:
    """True for a review row, matched on the whole name AND its last "/"-segment.

    A consumer can post the dispatched review as the composite
    ``Agent PR Review / review`` (QTP#1155, hstack#1323). A manual-dispatch name
    is exempt only as a CheckRun: a StatusContext carrying it is not a review
    authority and stays subject to the tests-green gate (hstack#1392 HIGH 2).
    """
    normalized = name.strip().lower()
    if normalized in MANUAL_AGENT_REVIEW_CHECK_NAMES:
        return typename == "CheckRun"
    if normalized in REVIEW_EXEMPT_CHECK_NAMES:
        return True
    return normalized.rsplit("/", 1)[-1].strip() in REVIEW_EXEMPT_CHECK_NAMES


def name_matches(name: str, exact: Iterable[str], prefixes: Sequence[str]) -> bool:
    """Whole-name match, or a configured trailing-"/" prefix match (hstack#1414)."""
    normalized = name.strip().lower()
    return normalized in exact or any(normalized.startswith(prefix) for prefix in prefixes)


def consumer_waivable(status: str, conclusion: str) -> bool:
    """SAFETY INVARIANT (hstack#1414): a consumer exemption never waives a genuinely failing row."""
    return status != "COMPLETED" or conclusion in ALLOWED_CONCLUSIONS


def is_waive_failed(name: str, exact: Iterable[str], prefixes: Sequence[str]) -> bool:
    """Named by the focus waive-FAILED knob (hstack#1919) and not a protected row."""
    if name.strip().lower().startswith(WAIVE_FAILED_PROTECTED_PREFIXES):
        return False
    return name_matches(name, exact, prefixes)


def lane_matches(name: str, lane: str) -> bool:
    """True when ``name`` is ``lane`` or its ``<lane> (<shard>)`` matrix spelling.

    The grammar of ``merge_gate.never_waived_checks`` and
    ``merge_gate.advisory_check_patterns``: an exact name, or the name followed
    by a matrix suffix, nothing wider -- ``quality`` never matches ``quality-x``.
    A name carrying ``EXECUTION_CALLER_PREFIX`` is ALSO read without it, so a
    declared graph job's ``check_name`` is read as the bare name (hstack#2748).
    """
    wanted = lane.strip().lower()
    return bool(wanted) and any(item == wanted or item.startswith(wanted + " (") for item in name_candidates(name))


def name_candidates(name: str) -> tuple[str, ...]:
    """The normalized check name, plus its bare form when it carries ``EXECUTION_CALLER_PREFIX``."""
    normalized = name.strip().lower()
    if normalized.startswith(EXECUTION_CALLER_PREFIX):
        return normalized, normalized[len(EXECUTION_CALLER_PREFIX):]
    return (normalized,)


def matches_any_lane(name: str, lanes: Iterable[str]) -> bool:
    """True when ``name`` matches one of ``lanes`` under ``lane_matches``."""
    return any(lane_matches(name, lane) for lane in lanes)


def parse_lane_list(raw: str) -> tuple[str, ...]:
    """Split a comma-separated lane knob into trimmed, lower-cased, non-empty names."""
    return tuple(entry.strip().lower() for entry in raw.split(",") if entry.strip())


def is_green(row: Row) -> bool:
    """COMPLETED with an allowed conclusion."""
    return row["status"] == "COMPLETED" and row["conclusion"] in ALLOWED_CONCLUSIONS


def split_advisory(
    rows: Sequence[Row], advisory: Sequence[str], never_waived: Sequence[str] = ()
) -> tuple[list[Row], list[RowTriple]]:
    """Return (gating rows, non-green ADVISORY rows) for ``merge_gate.advisory_check_patterns``.

    An advisory row never gates, in ANY state: it is removed from the rows the
    gate judges and, when it is not green after twin supersession, reported so
    the merge log names it. A never-waived row is never advisory, whatever the
    patterns say. Empty ``advisory`` returns ``rows`` unchanged.
    """
    gating: list[Row] = []
    advisory_rows: list[Row] = []
    for row in rows:
        if matches_any_lane(row["name"], advisory) and not matches_any_lane(row["name"], never_waived):
            advisory_rows.append(row)
        else:
            gating.append(row)
    reported = [
        (row["name"], row["status"], row["conclusion"])
        for row in supersede_completed_twins(advisory_rows)
        if not is_green(row)
    ]
    return gating, reported


# OPERATOR RULING 2026-11-10 changed the rule: a CANCELLED check that never started is did-not-run, like
# SKIPPED, so an executed SUCCESS of the same name on the same head stands (hstack#4129).
def never_executed(row: Row) -> bool:
    """A COMPLETED row that did not run its lane: SKIPPED, or a CheckRun CANCELLED before it started.

    A run cancelled while its job was still QUEUED leaves a CANCELLED CheckRun with no ``started_at``.
    Measured on QTP #18844, #18825 and #18823 (2026-11-10): the draft-time run of a PR, cancelled by the
    supersede canceller when the PR was marked ready, beside the SUCCESS rows of the run that event started on
    the same head. Like a SKIPPED row it carries no verdict, so it can neither veto nor supersede an executed
    row of the same name. A CANCELLED row WITH a start time did run; it carries no verdict either, so it never
    overrides a non-cancelled row of the same name (``supersede_completed_twins``, hstack#4609). A
    StatusContext never qualifies: it has no attempt start by construction and no CANCELLED state.
    """
    if row["conclusion"] == "SKIPPED":
        return True
    return row["conclusion"] == "CANCELLED" and row.get("typename") == "CheckRun" and not row["started_at"]


def supersede_completed_twins(rows: Sequence[Row]) -> list[Row]:
    """Resolve same-name COMPLETED twins on one head (hstack#1879).

    A row that is not COMPLETED is never grouped, so a running lane can never be
    masked by a green twin (the hstack#1182 property). Among COMPLETED rows
    sharing a normalized name, only the newest survives, and only when EVERY row
    in the group has a ``started_at`` and the maximum is unique; otherwise the
    whole group is evaluated, failing closed exactly as before supersession.
    Rows that did not execute the lane (:func:`never_executed`: SKIPPED, hstack#2377,
    and a CheckRun CANCELLED before it started) are not results: when the name has
    an executed row, the newest EXECUTED row decides, and the timestamps that must
    be present and unique are the executed rows' own. A name with no executed row
    is judged whole, as before. A CANCELLED row, started or not, never overrides a
    non-cancelled executed row of the same name: the newest NON-cancelled executed
    row decides, so a newer FAILURE still wins and a SUCCESS is never hidden by a
    cancelled twin (hstack#4609); a name whose executed rows are all CANCELLED is
    read from them, as before.
    """
    selected = [row for row in rows if row["status"] != "COMPLETED"]
    groups: dict[str, list[Row]] = {}
    for row in rows:
        if row["status"] == "COMPLETED":
            groups.setdefault(row["name"].strip().lower(), []).append(row)
    for group in groups.values():
        if len(group) > 1:
            executed = [row for row in group if not never_executed(row)]
            # OPERATOR RULING 2026-11-21 (hstack#4609, DECIDED): a CANCELLED row never beats a SUCCESS.
            decisive = [row for row in executed if row["conclusion"] != "CANCELLED"]
            candidates = decisive or executed or group
            if all(row["started_at"] for row in candidates):
                latest = max(row["started_at"] for row in candidates)
                newest = [row for row in candidates if row["started_at"] == latest]
                if len(newest) == 1:
                    selected.extend(newest)
                    continue
        selected.extend(group)
    return selected


def classify_rows(
    rows: Sequence[Row],
    exempt: tuple[Iterable[str], Sequence[str]] = ((), ()),
    waive_failed: tuple[Iterable[str], Sequence[str]] = ((), ()),
    never_waived: Sequence[str] = (),
) -> tuple[list[RowTriple], list[RowTriple], list[RowTriple]]:
    """Return (blocking, consumer-waived, focus-waived) rows as (name, status, conclusion).

    The review exemption applies BEFORE twin supersession, so supersession never
    reaches the review selection path. A row blocks unless it is COMPLETED with
    an allowed conclusion, consumer-exempt while still waivable, or named by the
    focus waive-FAILED knob -- and a row matching ``never_waived``
    (``merge_gate.never_waived_checks``) is offered to neither waiver, so a
    non-green one always blocks. ``blocking`` empty means the all-rows half of
    the gate passes; the presence half is ``presence_satisfied``.
    """
    blocking: list[RowTriple] = []
    consumer_waived: list[RowTriple] = []
    failed_waived: list[RowTriple] = []
    candidates = [row for row in rows if not is_review_exempt(row["name"], row["typename"])]
    for row in supersede_completed_twins(candidates):
        triple = (row["name"], row["status"], row["conclusion"])
        if is_green(row):
            continue
        if matches_any_lane(row["name"], never_waived):
            blocking.append(triple)
            continue
        if name_matches(row["name"], *exempt) and consumer_waivable(row["status"], row["conclusion"]):
            consumer_waived.append(triple)
        elif is_waive_failed(row["name"], *waive_failed):
            failed_waived.append(triple)
        else:
            blocking.append(triple)
    return blocking, consumer_waived, failed_waived


def never_waived_vetoes(
    blocking: Sequence[RowTriple],
    never_waived: Sequence[str],
    exempt: tuple[Iterable[str], Sequence[str]] = ((), ()),
    waive_failed: tuple[Iterable[str], Sequence[str]] = ((), ()),
) -> list[RowTriple]:
    """The blocking rows a waiver knob NAMED but ``never_waived`` refused to waive.

    Evidence for the merge log, so an operator who configured a waiver sees why
    it did not apply instead of reading the refusal as a gate bug.
    """
    return [
        triple
        for triple in blocking
        if matches_any_lane(triple[0], never_waived)
        and (name_matches(triple[0], *exempt) or name_matches(triple[0], *waive_failed))
    ]


def index_status_descriptions(payload: str) -> tuple[dict[str, str], str]:
    """``({lowercased context: description}, error)`` from a commit-statuses payload.

    The statuses endpoint answers NEWEST-FIRST, so the first row of a context
    is its current description. A payload that is not a JSON list yields
    ``({}, why)`` -- the caller renders that as UNREADABLE, never as "none".
    """
    try:
        rows = json.loads(payload or "[]")
    except json.JSONDecodeError as exc:
        return {}, "unparseable statuses payload: " + str(exc)
    if not isinstance(rows, list):
        return {}, "statuses payload is not a list"
    index: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        context = str(row.get("context") or "").strip().lower()
        if context and context not in index:
            index[context] = str(row.get("description") or "").strip()
    return index, ""


def describe_row(name: str, index: Mapping[str, str], error: str) -> str:
    """The row's own commit-status description, or WHY it cannot be shown.

    ``gh pr view --json statusCheckRollup`` omits a StatusContext description, so
    the culprit text a lane wrote is only on the statuses endpoint. An unreadable
    description is said to be unreadable, naming the cause; it is never rendered
    as an empty string that reads like "nothing to see".
    """
    description = index.get(name.strip().lower(), "")
    if description:
        return description
    if error:
        return "<description UNREADABLE: " + error + ">"
    return "<no description on the commit status for this head>"


def presence_satisfied(rows: Iterable[Row], presence_names: Iterable[str]) -> bool:
    """True when some row named in ``presence_names`` is COMPLETED+SUCCESS.

    Computed over the UNFILTERED rollup: an exemption excuses a row from
    blocking, it never removes that row from the search for the aggregate. A
    declared graph job is found under its bare ``check_name`` (hstack#2748).
    """
    names = {name.strip().lower() for name in presence_names}
    return any(
        not names.isdisjoint(name_candidates(row["name"]))
        and row["status"] == "COMPLETED"
        and row["conclusion"] == "SUCCESS"
        for row in rows
    )
