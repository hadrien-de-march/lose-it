"""What a person reads (markdown tables, times in the configured zone) and what is stored (JSON, times in UTC)."""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo

from .flow import BoardRow, Flow
from .model import Issue, Source
from .scope import ScopeReading


def cell(text: str) -> str:
    """``text`` inside a markdown table: a pipe or a line break would cut the row."""
    return text.replace("|", "\\|").replace("\n", " ")


def local(instant: datetime, zone: tzinfo) -> str:
    """``2026-12-01 01:10 Paris``: never a bare UTC time."""
    return f"{instant.astimezone(zone):%Y-%m-%d %H:%M} {str(zone).rsplit('/', 1)[-1].replace('_', ' ')}"


def utc(instant: datetime) -> str:
    return instant.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}"


def _cap(source: Source) -> str:
    return "none" if source.cap is None else str(source.cap)


def sources_table(sources: tuple[Source, ...]) -> str:
    lines = ["| Source | Kind | Owner | Close path | Closes when | Cap | Basis |", "|---|---|---|---|---|---:|---|"]
    lines += [f"| `{s.id}` | {s.kind.value} | {cell(s.owner)} | {s.close.value} | {cell(s.condition)} | {_cap(s)} "
              f"| {cell(s.basis)} |" for s in sources]
    return "\n".join(lines)


def flow_tables(flow: Flow) -> str:
    lines = ["| Day | Opened | Closed | Net |", "|---|---:|---:|---:|"]
    for day in flow.days:
        so_far = " (so far)" if day is flow.days[-1] else ""
        lines.append(f"| {day.day}{so_far} | {day.opened} | {day.closed} | {day.opened - day.closed:+d} |")
    opened, closed = sum(day.opened for day in flow.days), sum(day.closed for day in flow.days)
    lines += [f"| **Σ** | {opened} | {closed} | {opened - closed:+d} |", "",
              "| Source | Opened | Closed | Open now | Median h to close | Close paths |",
              "|---|---:|---:|---:|---:|---|"]
    for row in flow.rows:
        if row.opened or row.closed or row.open_now:
            paths = ", ".join(f"{name} {count}" for name, count in row.paths.most_common()) or "none closed"
            lines.append(f"| `{row.source}` | {row.opened} | {row.closed} | {row.open_now} "
                         f"| {_number(row.median_close_hours)} | {paths} |")
    lines.append(f"| **Σ** | {opened} | {closed} | {sum(row.open_now for row in flow.rows)} | | |")
    return "\n".join(lines)


def board_table(rows: list[BoardRow], strays: list[Issue]) -> str:
    lines = ["| Source | Owner | Open | Cap | Oldest d | Close path | State |", "|---|---|---:|---:|---:|---|---|"]
    for row in rows:
        state = "FAIL: " + cell("; ".join(row.failures)) if row.failures else "PASS"
        lines.append(f"| `{row.source.id}` | {cell(row.source.owner)} | {row.open_now} | {_cap(row.source)} "
                     f"| {_number(row.oldest_days)} | {row.source.close.value} | {state} |")
    named = ", ".join(f"#{issue.number}" for issue in strays)
    state = f"FAIL: no source claims {named}; declare it in issue_flow.sources" if strays else "PASS"
    lines.append(f"| **unregistered** | none | {len(strays)} | 0 | | none | {state} |")
    lines.append(f"| **Σ** | | {sum(row.open_now for row in rows) + len(strays)} | | | | |")
    return "\n".join(lines)


def scope_table(readings: list[ScopeReading], days: int) -> str:
    missing = [reading for reading in readings if reading.problem is not None]
    head = (f"Remaining scope: {len(missing)} of {len(readings)} task(s) and finding(s) open more than {days} days "
            "do not state it.")
    if not missing:
        return head
    lines = [head, "", "| Issue | Source | Age d | Why |", "|---|---|---:|---|"]
    lines += [f"| #{r.issue.number} {cell(r.issue.title[:80])} | `{r.source.id}` | {r.age_days:.1f} "
              f"| {cell(r.problem or '')} |" for r in missing]
    return "\n".join(lines)


def flow_json(flow: Flow, repo: str, since: datetime, now: datetime) -> dict[str, object]:
    return {
        "schema_version": 1, "repo": repo, "since": utc(since), "read_at": utc(now),
        "days": [{"day": day.day, "opened": day.opened, "closed": day.closed} for day in flow.days],
        "sources": [{"id": row.source, "opened": row.opened, "closed": row.closed, "open": row.open_now,
                     "median_close_hours": row.median_close_hours, "close_paths": dict(row.paths)}
                    for row in flow.rows],
    }


def board_json(rows: list[BoardRow], strays: list[Issue], readings: list[ScopeReading], repo: str,
               now: datetime) -> dict[str, object]:
    return {
        "schema_version": 1, "repo": repo, "read_at": utc(now),
        "sources": [{"id": row.source.id, "owner": row.source.owner, "open": row.open_now, "cap": row.source.cap,
                     "oldest_days": row.oldest_days, "failures": row.failures} for row in rows],
        "unregistered": [{"number": issue.number, "title": issue.title, "created_at": utc(issue.created_at)}
                         for issue in strays],
        "remaining_scope": [{"number": r.issue.number, "source": r.source.id, "created_at": utc(r.issue.created_at),
                             "problem": r.problem} for r in readings],
    }
