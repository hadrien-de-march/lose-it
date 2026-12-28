"""Section ``cost``: a READ-ONLY mirror of the platform-cost snapshot store.

THIS SECTION NEVER MEASURES. One ``hstack platform-cost`` run spends most of
the measuring account's hourly GitHub call budget (1,490 of 1,500 calls,
measured 2026-10-12), so the board only reads what the store already holds:
``<cost_snapshot_dir>/snapshots.json`` (what ``hstack platform-cost
--snapshot`` appends to) and ``weekly-issue-state.json`` beside it, which the
weekly timer writes after it published. An absent store is UNMEASURED, never a
failure of the board.

The last row, ``fleet_unused_boxes`` (:mod:`check_platform.fleet_boxes`), reads the document the last
``hstack compute-pool fleet status`` left in the same directory, under the same rule. Where the repository declares
a price table for its CI scaler, ``cost_pool_price_table`` (:mod:`check_platform.price_table`) compares it with the
prices in the snapshot.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import timedelta
from pathlib import Path

from check_platform import board_reader, fleet_boxes, price_table
from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "cost"
PLACE = 10
SNAPSHOTS = "snapshots.json"
WEEKLY_STATE = "weekly-issue-state.json"
# The cadence is `platform_cost.weekly_snapshot` in .hstack.yaml (weekly by
# definition). UNVALIDATED: the extra day is this board's allowance for a timer
# that fires late; no ruling sets it.
CADENCE = timedelta(days=7)
CADENCE_GRACE = timedelta(days=1)
MIRRORED = (Status.FAIL, Status.UNKNOWN, Status.WARN, Status.UNMEASURED)
TOP_FINDINGS = 3
DETAIL_CHARS = 180
#: What a cloud cost line is, by the segment of its id (``cloud/<project>/server/<name>``), in the order shown.
#: A CI box rented by the hour is ``cloud/throwaway/...``.
CLOUD_KINDS = (("throwaway", "CI boxes rented by the hour"), ("server", "permanent servers"), ("volume", "disks"),
               ("primary-ip", "IP addresses"), ("image", "images"))
OTHER_KIND = "other"
MONTHLY_AMOUNT = re.compile(r"[\d,]+\.\d+ (?:EUR|USD)/month")
MEASURE_HINT = (
    "the operator runs /check-platform-cost (`hstack platform-cost --snapshot`); it MEASURES and spends most of "
    "an hour's GitHub call budget, so this board never runs it"
)
TARGET_CADENCE = "a snapshot no older than 7 days (+1 day grace), from the weekly timer"
TARGET_MIRROR = "0 rows of this status in the newest snapshot"
TARGET_SPEND = "informational: no ruled budget"


def _newest_snapshot(path: Path) -> dict[str, object] | None:
    """The newest snapshot, ``None`` when the store is absent or empty."""
    if not path.exists():
        return None
    try:
        store = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"not readable JSON ({exc})") from exc
    if not isinstance(store, list):
        raise MeasureError(f"read {path}", f"expected a JSON array of snapshots, got {type(store).__name__}")
    for index, snap in enumerate(store):
        if not isinstance(snap, dict) or not isinstance(snap.get("at"), str):
            # Never skipped: the malformed entry could be the newest one, and its findings would vanish.
            raise MeasureError(f"read {path}", f"snapshot #{index} is not an object with an `at` instant")
    return max(store, key=lambda snap: str(snap["at"])) if store else None


def _absent(row_id: str, target: str, path: Path) -> Row:
    return Row(
        row_id, SECTION, Status.UNMEASURED, f"no snapshot in {path}", target, (str(path),),
        f"nothing to read yet: {MEASURE_HINT}",
    )


def _cadence_row(ctx: Context, snap: dict[str, object] | None) -> Row:
    store = ctx.cost_dir / SNAPSHOTS
    if snap is None:
        return _absent("cost_snapshot_cadence", TARGET_CADENCE, store)
    taken = parse_instant(str(snap["at"]))
    age = ctx.now - taken
    fired = (ctx.cost_dir / WEEKLY_STATE).exists()
    timer = "the weekly timer has published" if fired else (
        f"the weekly timer has NEVER fired (no {WEEKLY_STATE}): this snapshot is a manual run"
    )
    if ctx.board.cost_weekly_publish == "page":
        timer = "weekly publication is graded by cost_weekly_page"
    value = f"newest snapshot {ctx.when(taken)} ({age.total_seconds() / 86400:.1f} d old); {timer}"
    evidence = (str(store), f"at={snap['at']}", f"hstack {snap.get('hstack_version', '?')}")
    if age <= CADENCE + CADENCE_GRACE:
        return Row("cost_snapshot_cadence", SECTION, Status.PASS, value, TARGET_CADENCE, evidence)
    action = (
        "the weekly timer is overdue: check it is loaded and reinstall it with "
        f"`hstack platform-cost-weekly install`; else {MEASURE_HINT}"
    )
    return Row("cost_snapshot_cadence", SECTION, Status.FAIL, value, TARGET_CADENCE, evidence, action)


def _page_row(ctx: Context) -> Row:
    page = board_reader.read(ctx, "platform-cost")
    fresh, published = board_reader.published_line(ctx, page)
    return Row("cost_weekly_page", SECTION, Status.PASS if fresh else Status.FAIL, published,
               "weekly board page published within 7 days (+1 day grace)", (page.html_url, published),
               "" if fresh else "weekly timer overdue: check it and reinstall with `hstack platform-cost-weekly install`")


def _objects(snap: dict[str, object], key: str) -> list[dict[str, object]]:
    """``snap[key]`` as a list of objects; anything else is a named failure, never an empty reading."""
    raw = snap.get(key)
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise MeasureError(f"read {SNAPSHOTS}", f"the newest snapshot's `{key}` is not an array of objects")
    return raw


def _names_repo(row_id: str, repo: str) -> bool:
    """True when the snapshot row id carries ``<owner>/<repo>`` as whole path segments (``ci/x/<owner>/<repo>``)."""
    return f"/{repo}/" in f"/{row_id}/"


def _findings(snap: dict[str, object], status: Status, repo: str | None = None) -> tuple[list[dict[str, object]], int]:
    """The rows of ``status`` (sorted), and how many a ``repo`` scope left out (0 without one)."""
    rows = _objects(snap, "rows")
    if not all(isinstance(row.get("status"), str) for row in rows):
        raise MeasureError(f"read {SNAPSHOTS}", "a row of the newest snapshot carries no `status`")
    found = [row for row in rows if row.get("status") == status.value]
    kept = [row for row in found if repo is None or _names_repo(str(row.get("id", "")), repo)]
    # A recommendation is what the operator is asked about, so it is named first.
    return sorted(kept, key=lambda row: not str(row.get("id", "")).startswith("recommend/")), len(found) - len(kept)


def _named(row: dict[str, object]) -> str:
    """``<id>: <detail, cut>`` plus every monthly amount the FULL detail states."""
    detail = str(row.get("detail", "")).replace("\n", " ")
    stated = sorted(set(MONTHLY_AMOUNT.findall(detail)))
    suffix = f" [states: {'; '.join(stated)}]" if stated else ""
    return f"{row.get('id')}: {detail[:DETAIL_CHARS]}{suffix}"


def _mirror_row(ctx: Context, snap: dict[str, object] | None, status: Status) -> Row:
    row_id = f"cost_snapshot_{status.value.lower()}"
    if snap is None:
        return _absent(row_id, TARGET_MIRROR, ctx.cost_dir / SNAPSHOTS)
    scoped = ctx.board.cost_scope == "repo"
    found, left_out = _findings(snap, status, ctx.repo if scoped else None)
    evidence = tuple(_named(row) for row in found[:TOP_FINDINGS])
    value = f"{len(found)} row(s) at {snap['at']}"
    if scoped:
        note = f"cost_scope: repo ({ctx.repo}): {left_out} {status.value} row(s) out of scope, not graded"
        evidence = (*evidence, note)
        value += f"; {left_out} out of scope"
    if not found:
        return Row(row_id, SECTION, Status.PASS, value, TARGET_MIRROR, (f"at={snap['at']}", *evidence[len(found):]))
    action = (
        f"work the named finding(s), first `{found[0].get('id')}`: its detail states the cause and the fix; "
        f"the row clears at the next snapshot ({MEASURE_HINT})"
    )
    return Row(row_id, SECTION, status, value, TARGET_MIRROR, evidence, action)


def _cloud_kind(line_id: str) -> str:
    """The kind from its own place in the id, never from a project's or a resource's name."""
    segments = [*line_id.split("/"), "", ""]
    kind = segments[1] if segments[1] == "throwaway" else segments[2]
    return next((name for segment, name in CLOUD_KINDS if segment == kind), OTHER_KIND)


def _cloud_scope(kinds: Counter[str], ai_plans: float) -> str:
    """What the cloud total holds, part by part: a total without its scope was read against the fleet's, which counts
    the paid boxes alone (522 against 390 EUR on 2026-12-23)."""
    parts = ", ".join(f"{name} {kinds[name]:,.2f}" for name in (*(n for _s, n in CLOUD_KINDS), OTHER_KIND)
                      if name in kinds)
    plans = f"; AI plans billed in EUR, {ai_plans:,.2f}, are not in it" if ai_plans else ""
    return f"{parts or 'no cost line'}{plans}; `hstack compute-pool fleet status` counts the permanent servers only"


def _spend_row(ctx: Context, snap: dict[str, object] | None) -> Row:
    if snap is None:
        return _absent("cost_monthly_spend", TARGET_SPEND, ctx.cost_dir / SNAPSHOTS)
    lines = _objects(snap, "lines")
    totals: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    for line in lines:
        if line.get("currency") != "EUR" and line.get("group") != "ai":
            continue  # a hosted-CI scenario line: a what-if, not spend
        amount = line.get("monthly_amount")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise MeasureError(f"read {SNAPSHOTS}", f"cost line {line.get('id')!r} has no numeric `monthly_amount`")
        ai = line.get("group") == "ai"
        totals[f"{line.get('currency')}:{'ai' if ai else 'cloud'}"] += float(amount)
        if not ai:
            kinds[_cloud_kind(str(line.get("id", "")))] += float(amount)
    value = (
        f"cloud {totals['EUR:cloud']:,.2f} EUR/month at {ctx.when(parse_instant(str(snap['at'])))} "
        f"({_cloud_scope(kinds, totals['EUR:ai'])}); "
        f"AI API-equivalent {totals['USD:ai']:,.2f} USD/month (group `ai`); hosted-CI scenario lines excluded"
    )
    return Row("cost_monthly_spend", SECTION, Status.NA, value, TARGET_SPEND,
               (f"at={snap['at']}", f"{len(lines)} cost lines"))


def _price_row(ctx: Context, snap: dict[str, object] | None) -> Row:
    if snap is None:
        return _absent(price_table.ROW, price_table.TARGET, ctx.cost_dir / SNAPSHOTS)
    when = ctx.when(parse_instant(str(snap["at"])))
    return price_table.row(SECTION, ctx.board.pool_prices_eur_per_hour, _objects(snap, "lines"), when)


def _not_applicable(reason: str, evidence: str, only: tuple[str, ...] = ()) -> list[Row]:
    """The ``cost`` rows (or just ``only``) graded NA for ``reason``; nothing is read from the store."""
    targets = {"cost_snapshot_cadence": TARGET_CADENCE, "cost_monthly_spend": TARGET_SPEND}
    targets |= {f"cost_snapshot_{s.value.lower()}": TARGET_MIRROR for s in MIRRORED}
    targets[fleet_boxes.ROW] = fleet_boxes.TARGET
    return [Row(row_id, SECTION, Status.NA, reason, target, (evidence,))
            for row_id, target in targets.items() if not only or row_id in only]


def _fleet_owned() -> list[Row]:
    return _not_applicable("fleet-owned (cost_scope: repo)", "check_platform.cost_scope: repo",
                           ("cost_snapshot_cadence", "cost_monthly_spend", fleet_boxes.ROW))


def collect(ctx: Context) -> list[Row]:
    """Every ``cost`` row. The store is parsed once; a malformed store is one UNKNOWN per row."""
    if ctx.board.cost_scope == "none":
        return _not_applicable("not graded: check_platform.cost_scope: none", "check_platform.cost_scope: none")
    cache: dict[str, dict[str, object] | None] = {}

    def snap() -> dict[str, object] | None:
        if "snap" not in cache:
            cache["snap"] = _newest_snapshot(ctx.cost_dir / SNAPSHOTS)
        return cache["snap"]

    repo_scoped = ctx.board.cost_scope == "repo"
    rows = [] if repo_scoped else guarded("cost_snapshot_cadence", SECTION, TARGET_CADENCE,
                                          lambda: _cadence_row(ctx, snap()))
    for status in MIRRORED:
        row_id = f"cost_snapshot_{status.value.lower()}"
        rows += guarded(row_id, SECTION, TARGET_MIRROR, lambda status=status: _mirror_row(ctx, snap(), status))
    if ctx.board.pool_prices_eur_per_hour:  # the repository's own table, whatever ``cost_scope`` says of the fleet
        rows += guarded(price_table.ROW, SECTION, price_table.TARGET, lambda: _price_row(ctx, snap()))
    if repo_scoped:
        return [*_fleet_owned()[:1], *rows, *_fleet_owned()[1:]]
    rows += guarded("cost_monthly_spend", SECTION, TARGET_SPEND, lambda: _spend_row(ctx, snap()))
    if ctx.board.cost_weekly_publish == "page":
        rows += guarded("cost_weekly_page", SECTION, "weekly board page published within 7 days (+1 day grace)",
                        lambda: _page_row(ctx))
    return [*rows, *fleet_boxes.collect(ctx)]
