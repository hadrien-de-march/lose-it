"""Section ``ci``: what the pool's throwaway boxes cost each member repository (hstack#4121).

The pool's scaler records which member each billed box-hour is charged to (``hcloud_ci_scaler_charges.py``,
hstack#4157): ``hcloud-ci-scaler.charges.jsonl`` beside its served ledger, one line per (box, billed hour), and a
note (``hcloud-ci-scaler.charges.holders.json``) it rewrites on every tick that read the fleet. This row sums the
lines per member over the last 24 hours and the last 7 days, in box-hours and in EUR at the scaler's own prices
(``linux_runners.price_table_eur_per_hour``, rendered into this board's config as ``pool_prices_eur_per_hour``).

It is the spend-per-member row the operator asked for before any fleet ceiling (ruling of 2026-11-10 on hstack#4121:
a spend-per-repo row first, and a figure after four weeks of it). Until that figure exists it grades the RECORD,
not the amounts:

* PASS: the note is current and every line reads and is priced; the value is the spend per member;
* UNMEASURED: no note beside the ledger (the running scaler does not record charges), or a note last written
  over ``STALE_SECONDS`` ago (the scaler is not ticking);
* UNKNOWN: a file cannot be read, a line is malformed, or a charged server type has no rendered price (named);
* NA: no ``check_platform.pool_served_ledger`` is declared.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_spend_by_member"
#: The two files' names; equal to the scaler's ``CHARGES_NAME`` and ``HOLDERS_NAME`` (a test pins both).
CHARGES_NAME = "hcloud-ci-scaler.charges.jsonl"
HOLDERS_NAME = "hcloud-ci-scaler.charges.holders.json"
WINDOWS: tuple[tuple[str, timedelta], ...] = (("24 h", timedelta(hours=24)), ("7 d", timedelta(days=7)))
#: The scaler ticks every minute and rewrites the note on each tick that read the fleet.
STALE_SECONDS = 1800
TARGET = ("every billed box-hour of the pool is charged to a member repository, and the record is current (a spend "
          "figure per member follows after four weeks of this row: operator ruling 2026-11-10 on hstack#4121)")


@dataclass(frozen=True)
class Charge:
    """One line of the charge file, as far as the row reads it."""

    member: str
    hour_start: datetime
    server_type: str
    cause: str


def _charge(raw: str, where: str) -> Charge:
    try:
        node = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where} is not JSON ({exc}): {raw[:120]!r}") from exc
    if not isinstance(node, dict):
        raise ValueError(f"{where}: expected a JSON object, got {raw[:120]!r}")
    texts = {key: node.get(key) for key in ("member", "hour_start", "server_type", "cause")}
    missing = [key for key, value in texts.items() if not isinstance(value, str) or not value]
    if missing:
        raise ValueError(f"{where}: {missing} must be non-empty text, got {raw[:160]!r}")
    return Charge(str(texts["member"]), parse_instant(str(texts["hour_start"])), str(texts["server_type"]),
                  str(texts["cause"]))


def _read(path: Path) -> list[Charge]:
    """Every line of the charge file; an absent file is none. A bad line raises naming the file and the line."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        return [_charge(raw, f"{path} line {number}") for number, raw in enumerate(lines, 1) if raw.strip()]
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _note_seen_at(path: Path) -> datetime:
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(node, dict) or not isinstance(node.get("seen_at"), str):
            raise ValueError(f"expected an object with 'seen_at', got {str(node)[:160]}")
        return parse_instant(str(node["seen_at"]))
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _window(charges: Sequence[Charge], prices: Mapping[str, Decimal], *, since: datetime, until: datetime) -> str:
    """``member EUR x (n box-h[, w warm])`` for the hours that started in ``(since, until]``, dearest member first."""
    spend: dict[str, list[Decimal | int]] = {}
    for charge in (charge for charge in charges if since < charge.hour_start <= until):
        if charge.server_type not in prices:
            raise MeasureError("price the charge lines", f"server type {charge.server_type!r} has no price in the "
                                                         f"board config's pool_prices_eur_per_hour ({sorted(prices)})")
        row = spend.setdefault(charge.member, [Decimal("0"), 0, 0])
        row[0] = Decimal(row[0]) + prices[charge.server_type]
        row[1], row[2] = int(row[1]) + 1, int(row[2]) + (charge.cause == "warm")
    if not spend:
        return "nothing charged"
    ordered = sorted(spend.items(), key=lambda item: (-Decimal(item[1][0]), item[0]))
    return ", ".join(f"{member} EUR {Decimal(eur):.3f} ({hours} box-h" + (f", {warm} warm)" if warm else ")")
                     for member, (eur, hours, warm) in ordered)


def _row(ctx: Context, ledger: Path) -> Row:
    charges_path, note_path = ledger.with_name(CHARGES_NAME), ledger.with_name(HOLDERS_NAME)
    evidence = (str(charges_path), str(note_path))
    if not note_path.exists():
        return Row(ROW, SECTION, Status.UNMEASURED, f"no charge record at {note_path}: the pool's scaler on this host "
                                                    "does not record charges", TARGET, evidence,
                   action="run a scaler that carries hstack#4157 (a live scaler switch is the operator's to "
                          "approve); its first tick writes the note, and the next one the first charge lines")
    seen_at = _note_seen_at(note_path)
    age = (ctx.now - seen_at).total_seconds()
    charges = _read(charges_path)
    windows = "; ".join(f"last {name}: {_window(charges, ctx.board.pool_prices_eur_per_hour, since=ctx.now - span, until=ctx.now)}"
                        for name, span in WINDOWS)
    if age > STALE_SECONDS:
        return Row(ROW, SECTION, Status.UNMEASURED, f"note last written {ctx.when(seen_at)} ({age / 60.0:.0f} min "
                                                    f"ago); {windows}", TARGET, evidence,
                   action="the scaler stopped recording, so it is not ticking or its ticks die before they list: "
                          "read its launchd log for FATAL and bring it back")
    # Never clipped: a member cut from the value would read as charged nothing (review of #4166). The renderer
    # wraps a long value.
    return Row(ROW, SECTION, Status.PASS, windows, TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    ledger = ctx.board.pool_served_ledger
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset",
                    "no target")]
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, expand(ledger, ctx.home)))
