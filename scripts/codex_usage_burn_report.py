"""Per-account Codex budget tables; measured tokens and fitted percentages are distinct."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from claude_usage_burn_budget_cmd import _breakdown, _flag
from claude_usage_burn_model import BurnError
from claude_usage_burn_repo import repo_of
from codex_usage_burn_calib import fit, percentage

PARIS = ZoneInfo("Europe/Paris")


def record_parent(parents: dict, owners: dict, session: str, account: str, meta: dict, source: str) -> None:
    """Every declared root/parent must agree, including empty root identities."""
    if session in owners and owners[session][0] != account:
        raise BurnError(
            f"session {session}: conflicting configured accounts: {owners[session][1]}={owners[session][0]!r}, "
            f"{source}={account!r}; ancestry UNKNOWN"
        )
    parent = meta["parent"]
    if session in parents and parents[session] != parent:
        raise BurnError(
            f"session {session}: conflicting parent metadata: {owners[session][1]}={parents[session]!r}, "
            f"{source}={parent!r}; ancestry UNKNOWN"
        )
    owners[session] = (account, source)
    parents[session] = parent


def collect_parent(
    parents: dict, owners: dict, session: str, account: str, meta: dict, source: str, errors: list
) -> None:
    """Retain evidence on conflict; never choose between contradictory parent identities."""
    previous = parents.get(session, meta["parent"])
    try:
        record_parent(parents, owners, session, account, meta, source)
    except BurnError as exc:
        errors.append(str(exc))
        if previous != meta["parent"]:
            parents[session] = None


def attributed(results: list, config: object, errors: list | None = None) -> tuple[dict, dict, dict]:
    """Attribute by configured CODEX_HOME account, deduping copied session counter events."""
    rows, readings, parents, seen, owners = defaultdict(list), defaultdict(list), {}, {}, {}
    for result in results:
        if result.data is None:
            continue
        account = result.source.account or f"unattributed ({result.source.name})"
        for session, meta in result.data["sessions"].items():
            if errors is None:
                record_parent(parents, owners, session, account, meta, result.source.name)
            else:
                collect_parent(parents, owners, session, account, meta, result.source.name, errors)
        for row in result.data["rows"]:
            key = (account, row["event_id"])
            if duplicate_event(seen, key, row, errors):
                continue
            origin = row["origin"].removesuffix(".git")
            repo = repo_of(row["cwd"], origin, config.repo_rules, not result.source.ssh)
            rows[account].append({**row, "source": result.source.name, "repo": repo})
        readings[account].extend({**point, "source": result.source.name} for point in result.data["readings"])
        rows[account]  # retain accounts with only readings, never hide a quiet account
    metadata = review_metadata(results)
    inherit_review_context(rows, parents, metadata)
    return dict(rows), dict(readings), parents


def duplicate_event(seen: dict, key: tuple, row: dict, errors: list | None) -> bool:
    prior = seen.get(key)
    if prior is not None:
        fields = ("at", "session", "model", "input", "cache_read", "output", "reasoning", "review_id")
        if any(prior.get(k) != row.get(k) for k in fields):
            message = f"{row['where']}: conflicting copied event {row['event_id']}; usage UNKNOWN"
            if errors is None:
                raise BurnError(message)
            errors.append(message)
        return True
    seen[key] = row
    return False


def review_metadata(results: list) -> dict:
    metadata = {}
    for result in results:
        for session, meta in (result.data or {}).get("sessions", {}).items():
            prior = metadata.get(session, {})
            if (not prior or meta.get("kind") == "review"
                    and (prior.get("kind") != "review" or meta.get("usage_measured", True))):
                metadata[session] = meta
    return metadata


def inherit_review_context(rows: dict, parents: dict, metadata: dict) -> None:
    """Recorded children inherit their root's role and review, without duplicating the parent ledger total."""
    for items in rows.values():
        items[:] = [r for r in items if r.get("kind") == "review"
                    or metadata.get(r["session"], {}).get("kind") != "review"
                    or not metadata.get(r["session"], {}).get("usage_measured", True)]
        for row in items:
            try:
                meta = metadata.get(root_session(row["session"], parents), {})
            except BurnError:
                meta = {}
            row["root_kind"] = meta.get("kind", row.get("kind", "unknown"))
            if meta.get("kind") == "review":
                execution = row["event_id"] if row.get("kind") == "review" else meta.get("execution_id", "")
                row.update(review_id=meta.get("review_id", ""), label=meta.get("label", ""), execution_id=execution)


def resolve_session(rows: dict, parents: dict, prefix: str) -> set[str]:
    """One uniquely identified parent and all transitively recorded children."""
    sessions = set(parents) | {r["session"] for items in rows.values() for r in items}
    matches = [s for s in sessions if s.startswith(prefix)]
    if len(matches) != 1:
        raise BurnError(f"--session {prefix!r}: expected one session, found {len(matches)}: {matches[:5]}")
    family = {matches[0]}
    while True:
        expanded = family | {s for s, parent in parents.items() if parent in family}
        if expanded == family:
            return family
        family = expanded


def root_session(session: str, parents: dict) -> str:
    """Charge child work to its root active session; cycles are corrupt metadata."""
    seen = set()
    while True:
        if session not in parents:
            raise BurnError(f"session {session}: unresolved ancestry metadata; compliance UNKNOWN")
        if parents[session] is None:
            raise BurnError(f"session {session}: conflicting ancestry metadata; compliance UNKNOWN")
        if not parents[session]:
            return session
        if session in seen:
            raise BurnError(f"session {session}: ancestry cycle")
        seen.add(session)
        session = parents[session]


def weekly_reading(points: list[dict], now: float) -> dict:
    """Newest direct observation, with age; expired or conflicting windows are UNKNOWN."""
    recent = sorted((p for p in points if p["at"] <= now), key=lambda p: p["at"])
    if not recent:
        return dict(status="UNKNOWN", reason="no recorded weekly server snapshot")
    latest = recent[-1]
    if now - latest["at"] > 3600 or latest["resets_at"] <= now:
        return dict(status="UNKNOWN", reason="latest weekly reading stale (>1h) or expired", reading=latest)
    simultaneous = [p for p in recent if p["at"] >= latest["at"] - 300]
    if any(abs(p["resets_at"] - latest["resets_at"]) > 60 for p in simultaneous):
        return dict(status="UNKNOWN", reason="conflicting active weekly windows for configured account", reading=latest)
    return dict(status="DIRECT", **latest, age_seconds=now - latest["at"], resolution="server-reported percentage")


def sum_tokens(rows: list[dict]) -> dict:
    """Measured counters; input below is uncached, reasoning is an output subset."""
    return {k: sum(r[k] for r in rows) for k in ("input", "cache_read", "cache_write", "output", "reasoning")}


def group_tokens(rows: list[dict], key: str) -> dict:
    """Token attribution remains measured even when percentages cannot be fitted."""
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return {name: sum_tokens(items) for name, items in groups.items()}


def token_breakdowns(rows: list[dict], mine: list[dict]) -> dict:
    """Measured totals and attribution, independently of the percentage calibration."""
    return dict(
        measured_session_tokens=sum_tokens(mine),
        measured_account_tokens=sum_tokens(rows),
        measured_tokens_by_repo=group_tokens(rows, "repo"),
        measured_tokens_by_source=group_tokens(rows, "source"),
        measured_tokens_by_session=group_tokens(rows, "session"),
    )


def interactive_rows(rows: list[dict], parents: dict) -> list[dict]:
    """Known interactive roots only; generic exec and unclassified roots are excluded."""
    kinds = {r["session"]: r.get("kind", "unknown") for r in rows}
    return [r for r in rows if r.get("root_kind", kinds.get(root_session(r["session"], parents))) == "interactive"]


def review_window(rows: list[dict], calibration: dict) -> dict:
    """Measured review totals and fitted percentage points per review, without an hourly cap."""
    groups = defaultdict(list)
    unknown = [r for r in rows if r.get("root_kind", r.get("kind")) == "review" and not r.get("review_id")]
    for row in rows:
        if row.get("review_id"):
            groups[row["review_id"]].append(row)
    reviews = {}
    for identity, items in groups.items():
        values = [percentage(r, calibration) for r in items]
        pct = sum(values) if all(v is not None for v in values) else None
        reviews[identity] = dict(measured_tokens=sum_tokens(items), percentage=pct,
                                 executions=len({r.get("execution_id", r["event_id"]) for r in items}),
                                 label=items[0].get("label", identity))
    values = [r["percentage"] for r in reviews.values()]
    average = sum(values) / len(values) if values and not unknown and all(v is not None for v in values) else None
    return dict(review_count=len(reviews), by_review=reviews, unidentified_review_events=len(unknown),
                avg_pct_per_review=average, review_unit="percentage points per review within the window",
                measured_unidentified_review_tokens=sum_tokens(unknown))


def percentage_groups(rows: list[dict], values: list, hours: int, known: bool) -> dict:
    result = {"by_repo": defaultdict(float), "by_source": defaultdict(float)}
    if known:
        for row, value in zip(rows, values, strict=True):
            for key in ("repo", "source"):
                result[f"by_{key}"][row[key]] += value / hours
    return {key: dict(value) for key, value in result.items()}


def window(
    rows: list[dict], family: set[str], hours: int, now: float, calibration: dict, budget: float, parents: dict,
    ancestry_known: bool = True,
) -> dict:
    """A precisely bounded rolling window, with unknown conversion propagated."""
    inside = [r for r in rows if now - hours * 3600 < r["at"] <= now]
    mine = [r for r in inside if r["session"] in family]
    values = [percentage(r, calibration) for r in inside]
    known = ancestry_known and calibration["status"] == "FITTED" and all(v is not None for v in values)
    interactive = interactive_rows(rows, parents) if ancestry_known else []
    active = [r for r in interactive if now - hours * 3600 < r["at"] <= now and any(sum_tokens([r]).values())]
    sessions = {root_session(r["session"], parents) for r in active} if ancestry_known else None
    per_session = (sum(percentage(r, calibration) or 0 for r in active) / hours / len(sessions)
                   if sessions and known else None)
    me = sum(percentage(r, calibration) or 0 for r in mine) / hours if known else None
    return dict(
        hours=hours,
        start_epoch=now - hours * 3600,
        end_epoch=now,
        **token_breakdowns(inside, mine),
        **review_window(inside, calibration),
        active_sessions=len(sessions) if sessions is not None else None,
        this_session_pct_per_hour=me,
        avg_pct_per_hour_per_named_session=per_session,
        remaining_pct_per_hour=budget - me if me is not None else None,
        verdict=_flag(me, budget) if me is not None else "UNKNOWN",
        percentage_kind="FITTED ESTIMATE" if known else "UNCALIBRATED",
        **percentage_groups(inside, values, hours, known),
    )


def ancestry_errors(rows: dict, parents: dict) -> list[str]:
    """Inspect every measured session without letting one corrupt family hide other counters."""
    errors = set()
    for session in {r["session"] for items in rows.values() for r in items}:
        try:
            root_session(session, parents)
        except BurnError as exc:
            errors.add(str(exc))
    return sorted(errors)


def report_family(rows: dict, parents: dict, prefix: str, errors: list) -> set[str]:
    """An unreadable or ambiguous target must not discard other source evidence."""
    try:
        return resolve_session(rows, parents, prefix)
    except BurnError as exc:
        errors.append(str(exc))
        return set()


def report_window(items: list, family: set, hours: int, now: float, calibration: dict,
                  budget: float, parents: dict, errors: list) -> dict:
    """No selected family means unknown measured session usage, never zero."""
    result = window(items, family, hours, now, calibration, budget, parents, not errors)
    if not family:
        result["measured_session_tokens"] = None
    return result


def build_report(results: list, config: object, prefix: str, now: datetime, budget: float, since: float = 0,
                 *, weekly_at: float | None = None) -> dict:
    """Never combine distinct accounts, even when a session appears in more than one."""
    errors = []
    rows, readings, parents = attributed(results, config, errors)
    errors.extend(ancestry_errors(rows, parents))
    family = report_family(rows, parents, prefix, errors)
    accounts = {}
    for account, items in rows.items():
        points = [p for p in readings.get(account, []) if since <= p["at"] <= now.timestamp()]
        calibration = fit([r for r in items if r["at"] <= now.timestamp()], points)
        weekly = (weekly_reading(points, now.timestamp()) if weekly_at is None
                  else weekly_reading([p for p in readings.get(account, []) if since <= p["at"]], weekly_at))
        accounts[account] = dict(calibration=calibration, weekly=weekly)
        for hours in (1, 3):
            accounts[account][str(hours)] = report_window(
                items, family, hours, now.timestamp(), calibration, budget, parents, errors
            )
    return dict(
        measured_at=now.astimezone(PARIS).isoformat(),
        budget_pct_per_hour=budget,
        session_prefix=prefix,
        included_sessions=sorted(family),
        session_resolved=bool(family),
        attribution_complete=not errors,
        attribution_errors=sorted(set(errors)),
        accounts=accounts,
        grants="No grant applied; one-off grants are fixed percentage points, never a higher hourly cap",
    )


def rate(value: float | None, budget: float) -> str:
    return (
        f"{value:.4f} %/h {_flag(value, budget)} (fitted estimate)" if value is not None else "UNCALIBRATED / UNKNOWN"
    )


def account_text(name: str, account: dict, budget: float) -> list[str]:
    """One account's tables; shared Claude breakdown formatter keeps the table shape."""
    a, b, weekly = account["1"], account["3"], account["weekly"]
    lines = [
        f"Account: {name}",
        "| Measure | Last 1 h | Last 3 h |",
        "|---|---|---|",
        f"| Session + children | {rate(a['this_session_pct_per_hour'], budget)} | "
        f"{rate(b['this_session_pct_per_hour'], budget)} |",
        f"| Average per active interactive session "
        f"(N={a['active_sessions'] if a['active_sessions'] is not None else 'UNKNOWN'} / "
        f"{b['active_sessions'] if b['active_sessions'] is not None else 'UNKNOWN'}) | "
        f"{rate(a['avg_pct_per_hour_per_named_session'], budget)} | "
        f"{rate(b['avg_pct_per_hour_per_named_session'], budget)} |",
        f"| Remaining hourly budget | {remaining(a)} | {remaining(b)} |",
    ]
    lines.extend(review_text(account))
    lines.extend([weekly_text(weekly), "Calibration: " + str(account["calibration"])])
    for key, title in [("by_repo", "Repo"), ("by_source", "Source")]:
        lines.extend(
            _breakdown(account, key, title, {h for h in (1, 3) if account[str(h)]["verdict"] == "UNKNOWN"})
            if a["this_session_pct_per_hour"] is not None
            else [f"{title}: percentage attribution UNCALIBRATED (measured token attribution remains in JSON)."]
        )
    lines.append(
        "Measured session tokens (uncached input / cached input / cache write / output; "
        "reasoning is included in output):"
    )
    lines.extend(f"Last {h}h: {account[str(h)]['measured_session_tokens']}" for h in (1, 3))
    return lines


def review_text(account: dict) -> list[str]:
    lines = []
    for h in ("1", "3"):
        w = account[h]
        value = w["avg_pct_per_review"]
        pct = f"{value:.4f} %/review (fitted estimate)" if value is not None else "UNCALIBRATED / UNKNOWN"
        lines.append(f"CI last {h} h: {pct}; N={w['review_count']} identifiable reviews; "
                     f"{w['unidentified_review_events']} unidentified executions.")
    identities = sorted(set(account["1"]["by_review"]) | set(account["3"]["by_review"]))
    if identities:
        lines.extend(["| CI review | Last 1 h (%/review) | Last 3 h (%/review) |", "|---|---|---|"])
    for identity in identities:
        parts = [account[h]["by_review"].get(identity, {}) for h in ("1", "3")]
        cells = [f"{p['percentage']:.4f} (fitted estimate)" if p.get("percentage") is not None else "UNKNOWN"
                 for p in parts]
        lines.append(f"| {parts[1].get('label', identity)} [{identity[:8]}] | {' | '.join(cells)} |")
    return lines


def weekly_text(weekly: dict) -> str:
    """Only timestamped direct readings may claim current account usage."""
    if weekly["status"] != "DIRECT":
        return f"Weekly used: UNKNOWN — {weekly['reason']}."
    reset = datetime.fromtimestamp(weekly["resets_at"], PARIS).strftime("%Y-%m-%d %H:%M:%S Paris")
    return f"Weekly used: {weekly['used_percent']}% DIRECT, reset {reset}; reading age {weekly['age_seconds']:.0f}s."


def remaining(window: dict) -> str:
    value = window["remaining_pct_per_hour"]
    return f"{value:.4f} %/h (fitted estimate)" if value is not None else "UNKNOWN"


def render_text(report: dict) -> str:
    lines = [
        f"Codex burn measured {report['measured_at']} (Europe/Paris); "
        f"{report['sources_read']}/{report['sources_total']} sources read.",
        "INCOMPLETE / UNKNOWN; token counts are lower bounds if source coverage is incomplete"
        if report["incomplete"]
        else "All configured sources read; percentage attribution is fitted, not a direct session reading.",
    ]
    if not report.get("attribution_complete", True):
        lines.append("Attribution UNKNOWN; included sessions are only the unambiguous recorded family.")
        lines.extend("Attribution error: " + error for error in report["attribution_errors"])
    for name, account in report["accounts"].items():
        lines.extend(["", *account_text(name, account, report["budget_pct_per_hour"])])
    return "\n".join(lines)
