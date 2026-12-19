#!/usr/bin/env python3
"""Every PR merged into the Main CI branch in a window — EXHAUSTIVELY.

A single ``--limit``-capped ``gh pr list`` cannot say "there were more than
this many": its JSON carries no cursor and no total. Completeness is proven
the other way. A page SHORTER than the limit is the whole window; a page AT
the limit is provably incomplete, so the window is split in two at its
midpoint second and each half is collected the same way, recursively, until
every leaf returns short. A still-saturated one-second leaf is a merge rate
this cannot page through and fails LOUD — a truncated page is never accepted,
because truncation silently drops exactly the merges this sweep exists for.

The branch is the Main CI slot's own (``main_ci_slot.default_target()``,
``main`` unless configured), never a literal.

Split out of ``main_ci_merge_reconcile.py`` on the 400-line cap. Ported from
the porting program's donor ``main_ci_merge_reconcile.py``.

Guard test: tests/test_main_ci_merge_reconcile.py
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_slot  # noqa: E402
from main_ci_gh import ProbeError  # noqa: E402
from main_ci_merge_hwm import iso_timestamp, parse_iso  # noqa: E402
from main_ci_merge_reconcile import MergedPR, MergeListError  # noqa: E402

#: The PAGE SIZE asked of ``gh pr list`` — a page this full proves the window
#: saturated, never "that is everything".
RECONCILE_PR_LIMIT = 200
#: Below this width a still-saturated window is refused rather than split.
_MIN_WINDOW_SECONDS = 1
_PR_FIELDS = "number,mergeCommit,headRefOid,mergedAt"


def _pr_list_window(lo_iso: str, hi_iso: str) -> list[object]:
    """ONE ``gh pr list`` page for the CLOSED range ``[lo_iso, hi_iso]``."""
    search = f"merged:{lo_iso}..{hi_iso}"
    branch = main_ci_slot.default_target().branch
    try:
        raw = main_ci_slot.gh([
            "pr", "list", "--state", "merged", "--base", branch, "--search", search,
            "--json", _PR_FIELDS, "--limit", str(RECONCILE_PR_LIMIT),
        ])
    except ProbeError as exc:
        raise MergeListError(f"`gh pr list --state merged --base {branch} --search {search!r}` failed: {exc}") from exc
    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MergeListError(
            f"gh pr list --search {search!r} returned unparseable JSON: {exc}; got {raw[:300]!r}"
        ) from exc
    if not isinstance(data, list):
        raise MergeListError(f"gh pr list --search {search!r} did not return a JSON list: {data!r}")
    return data


def split_window(lo_iso: str, hi_iso: str) -> tuple[str, str]:
    """The midpoint second and the second after it: two disjoint halves that
    together cover ``[lo_iso, hi_iso]`` with no gap and no double count."""
    lo_dt, hi_dt = parse_iso(lo_iso), parse_iso(hi_iso)
    mid_dt = lo_dt + dt.timedelta(seconds=int((hi_dt - lo_dt).total_seconds()) // 2)
    return iso_timestamp(mid_dt), iso_timestamp(mid_dt + dt.timedelta(seconds=1))


def collect_merged_rows(lo_iso: str, hi_iso: str) -> list[object]:
    """Every merged-PR row in ``[lo_iso, hi_iso]``, bisecting saturated pages."""
    page = _pr_list_window(lo_iso, hi_iso)
    if len(page) < RECONCILE_PR_LIMIT:
        return page
    if (parse_iso(hi_iso) - parse_iso(lo_iso)).total_seconds() < _MIN_WINDOW_SECONDS:
        raise MergeListError(
            f"gh pr list returned {len(page)} row(s) for the single-second window merged:{lo_iso}..{hi_iso} — "
            f"AT the --limit {RECONCILE_PR_LIMIT} cap, and this window cannot be split any further; this "
            "merge rate is outside anything this reconciliation can page through"
        )
    mid_iso, right_lo_iso = split_window(lo_iso, hi_iso)
    return collect_merged_rows(lo_iso, mid_iso) + collect_merged_rows(right_lo_iso, hi_iso)


def merged_pr_from_row(row: dict[object, object]) -> MergedPR:
    """One ``gh pr list`` row, or :class:`MergeListError` naming it.

    A malformed row FAILS the listing rather than being skipped: a skipped
    row is a merge whose obligation nobody judged, and the incremental sweep
    would then report success and move its high-water mark past it for good
    (review HIGH on #2307)."""
    number = row.get("number")
    merge_commit = row.get("mergeCommit")
    merge_sha = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
    head_sha, merged_at = row.get("headRefOid"), row.get("mergedAt")
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(merge_sha, str) or not merge_sha:
        raise MergeListError(f"gh pr list returned a merged-PR row with no usable number/mergeCommit.oid: {row!r}")
    return MergedPR(
        number=number, merge_sha=merge_sha,
        head_sha=head_sha if isinstance(head_sha, str) else "",
        merged_at=merged_at if isinstance(merged_at, str) else "",
    )


def rows_to_merged_prs(data: Sequence[object]) -> list[MergedPR]:
    """Parsed rows, each PR number once (a duplicate means the windowing broke,
    never a reason to double count a merge). Any malformed row raises."""
    merged: list[MergedPR] = []
    seen_numbers: set[int] = set()
    for row in data:
        if not isinstance(row, dict):
            raise MergeListError(f"gh pr list returned a non-object merged-PR row: {row!r}")
        pr = merged_pr_from_row(row)
        if pr.number not in seen_numbers:
            seen_numbers.add(pr.number)
            merged.append(pr)
    return merged


def list_recently_merged_since(since: dt.datetime, now: dt.datetime | None = None) -> list[MergedPR]:
    """Every PR merged at or after ``since``. Raises :class:`MergeListError`
    on any failure; never returns ``[]`` to mean "the read failed"."""
    now = now or dt.datetime.now(dt.UTC)
    return rows_to_merged_prs(collect_merged_rows(iso_timestamp(since), iso_timestamp(now)))


def list_recently_merged(since_hours: int) -> list[MergedPR]:
    """Every PR merged in the last ``since_hours`` hours, exhaustively."""
    return list_recently_merged_since(dt.datetime.now(dt.UTC) - dt.timedelta(hours=since_hours))
