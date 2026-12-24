"""The narrow markdown tables of ``disk_sources.py``: one per command, short cells, numbers right-aligned."""

from __future__ import annotations

from typing import Any

Row = dict[str, Any]
GIB = 1024**3
RECONCILE = (("measured_gib", "= measured (private)"), ("used_gib", "= volume used"),
             ("unattributed_gib", "= unattributed"), ("shared_upper_gib", "= shared by clones (upper bound)"),
             ("residual_gib", "= RESIDUAL"))


def _cell(value: Any, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}" if isinstance(value, float) else str(value)


def _short(text: str, width: int = 44) -> str:
    return text if len(text) <= width else "…" + text[-(width - 1):]


def markdown(header: list[str], body: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    return "\n".join(lines + ["| " + " | ".join(row) + " |" for row in body])


def _rate_cell(rate: float | None) -> str:
    return "unrated" if rate is None else f"{rate:+.3f}"


def _class_rows(rows: list[Row], label: str) -> list[list[str]]:
    classes: dict[str, list[Row]] = {}
    for row in rows:
        classes.setdefault(row["class"], []).append(row)
    out = []
    for klass, members in sorted(classes.items(), key=lambda kv: -sum(m["gib"] or 0.0 for m in kv[1])):
        rates = [m["rate"] for m in members if m["rate"] is not None]  # No rated member: unrated, never +0.000.
        # The rises alone, and named so: a source's own row shows its signed net rate in the same column.
        rise = f"{_rate_cell(sum(max(0.0, value) for value in rates))} rises only" if rates else _rate_cell(None)
        sizes = [member["gib"] for member in members if member["gib"] is not None]
        size = _cell(sum(sizes)) if sizes else "unmeasured"  # Never a bare 0 for unread members (#5881).
        missing = len(members) - len(sizes)
        size += f" ({missing}/{len(members)} sizes unmeasured)" if sizes and missing else ""
        size += " (includes lower bounds)" if any(member.get("lower_bound") for member in members) else ""
        out.append([f"Σ {klass} ({len(members)})", label, size, f"{rise} ({len(rates)}/{len(members)} rated)", klass,
                    ""])
    return out


def _gib_cell(row: Row) -> str:
    """A source's size; one an earlier census read says so, with the age of its bytes, never like a fresh one."""
    if row["gib"] is None:
        return "null"
    if not row.get("carried"):
        return _size_cell(row)
    age = row.get("age_h")
    return f"{_size_cell(row)} (carried, {'age unknown' if age is None else f'{age:.1f} h old'})"


def _size_cell(row: Row) -> str:
    if not row.get("lower_bound"):
        return _cell(row["gib"], 2)
    size = row.get("private_bytes")  # a lower bound is rounded DOWN, from the bytes counted
    if not isinstance(size, int):  # an older census rounded it, and kept no bytes: no guaranteed minimum to print
        return f"{_cell(row['gib'], 2)} (rounded lower bound)"
    hundredths = size * 100 // GIB
    return f">={hundredths // 100:,}.{hundredths % 100:02d}"


def census(rows: list[Row], reconcile: Row, label: str, top: int) -> str:
    """One host's census: its ``top`` largest sources, one Σ row per class, then the reconciliation."""
    body = [[_short(row["source"]), label, _gib_cell(row),
             _rate_cell(row["rate"]), row["class"], _short(row["owner"], 22)] for row in rows[:top]]
    body += _class_rows(rows, label)
    body += [[text, label, _cell(reconcile.get(key)), "", "", ""] for key, text in RECONCILE]
    counts = (f"= unmeasured sources: {len(reconcile['unmeasured'])}, carried: {reconcile['carried']}, "
              f"lower bounds: {reconcile.get('lower_bounds', 0)}")
    body.append([counts, label, "", "", "", ""])
    return markdown(["Source", "Host", "GiB", "GiB/h", "Class", "Owner"], body)


def _bound_cell(row: Row, key: str) -> str:
    """A figure summed from the matching sizes, marked when one of them is a lower bound."""
    return _cell(row[key]) + (" (includes lower bounds)" if row.get("lower_bounds") else "")


def optimizations(ranked: list[Row], label: str, horizon_h: float) -> str:
    """The optimizations of one host, the most GiB over the horizon per AI % first."""
    body = [[row["id"], label, str(row["sources"]), _bound_cell(row, "once_gib"),
             f"{row['gib_per_h']:+.3f}" + (f" ({row['unrated']} unrated)" if row["unrated"] else ""),
             _bound_cell(row, "horizon_gib"), f"{row['ai_pct']:.2f}", _bound_cell(row, "gib_per_ai_pct"),
             _short(row["executor"], 30)]
            for row in ranked]
    header = ["Optimization", "Host", "Sources", "GiB once", "GiB/h", f"GiB {horizon_h:g} h", "AI %", "GiB/AI%",
              "Executor"]
    return markdown(header, body)
