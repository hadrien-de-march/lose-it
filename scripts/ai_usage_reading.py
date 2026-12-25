"""The reading `ai_usage.py now` shows and its API returns: one flat row per provider account and per session.

Both levels share one schema (``FIELDS``), so a consumer filters either with the same ``field=value`` test.
The text tables are rendered FROM these rows, so the table and the JSON cannot disagree.
"""

from __future__ import annotations

import time
from datetime import datetime, tzinfo

from ai_usage_common import FITTED, SCALE_EXPLICIT, SCALE_LIVE, SESSION, UNCALIBRATED, shown

FIELDS = ("level", "provider", "account", "window", "session", "label", "group", "used_percent", "resets_at",
          "sessions_1h", "sessions_3h", "per_session_1h", "per_session_3h", "rate_1h", "rate_3h", "ci_1h", "ci_3h",
          "vs_budget", "budget", "kind", "incomplete", "note", "at", "review", "unit",
          "reviews_1h", "reviews_3h", "per_review_1h", "per_review_3h", "percent_1h", "percent_3h",
          "tokens_1h", "tokens_3h", "executions_1h", "executions_3h",  # gitleaks:allow (field names)
          "scale", "live_note", "weekly_read")
# Fields added after a row format was saved: a saved row may lack them, which reads as None.
ADDED_FIELDS = ("scale", "live_note", "weekly_read")
PROVIDER_LEVEL, SESSION_LEVEL = "provider", "session"
NOTES = ["- Codex / Grok: the server's used % spread by each session's share of this window's transcript tokens "
         "(Codex by OpenAI price ratios, Grok by xAI's per-turn cost), estimated on every run; "
         "Codex quota weights remain UNCALIBRATED.",
         "- Claude: named sessions at the repo fit (3.40 M effective tokens per weekly %).",
         "- Review rows use explicit workflow identity; generic exec and unknown sessions "
         "stay outside the interactive average. "
         "Review percentages use uncalibrated price weights, not a measured session quota; "
         "missing history remains unknown."]


LIVE_ESTIMATE_NOTE = ("live fit: an estimate, not graded; the token weights are empirical and other machines share "
                      "the account, so it cannot establish OVER or UNDER")


def verdict(window: str, value: float | None, budget: float, *, lower_bound: bool = False) -> str | None:
    """OVER or UNDER the per-session budget, for a weekly window's interactive figure only.

    A lower bound (a ``fitted`` row: this machine's transcripts only) proves OVER when it is over, but under the
    budget it says nothing about the machines and reviewers it does not see: UNKNOWN, never UNDER.
    """
    if not window.startswith("weekly") or value is None:
        return None
    if value > budget:
        return "OVER"
    return "UNKNOWN" if lower_bound else "UNDER"


def graded(row: dict, value: float | None, budget: float) -> str | None:
    """``verdict`` for a repo-fit or explicit row; a LIVE-fit row shows its estimate but is never
    graded: UNKNOWN wherever a verdict would be given."""
    if row.get("scale") == SCALE_LIVE:
        return None if verdict(row["window"], value, budget) is None else "UNKNOWN"
    return verdict(row["window"], value, budget, lower_bound=row["kind"] == FITTED)


def bound_note(out: dict, note: str | None) -> str | None:
    """``note``, plus why a live-fit row's UNKNOWN grade is no verdict."""
    if out["vs_budget"] != "UNKNOWN" or out.get("scale") != SCALE_LIVE:
        return note
    return f"{note}; {LIVE_ESTIMATE_NOTE}" if note else LIVE_ESTIMATE_NOTE


def weekly_read(row: dict) -> dict | None:
    """``{"complete": False, "why": ...}`` when the weekly transcript read failed (hstack#4871), else None. Distinct
    from ``incomplete``, which exits 2: the operator ruled the exit stays 0 (hstack#4580, 2026-11-19)."""
    why = row.get("weekly_read_why")
    return dict(complete=False, why=why) if why else None


def _base(row: dict, budget: float) -> dict:
    out: dict = dict.fromkeys(FIELDS)
    out.update(provider=row["provider"], account=row["account"], window=row["window"], budget=budget,
               kind=row["kind"], incomplete=bool(row.get("incomplete")), at=row["at"], scale=row.get("scale"),
               live_note=row.get("live_note") or None,  # why the live fit is absent ("Keep exit 0" ruling)
               weekly_read=weekly_read(row))
    if row["provider"] == "codex" and any(p.get("method") == "share" for p in (row.get("burn") or {}).values()):
        out["kind"] = "UNCALIBRATED ESTIMATE"
    return out


def provider_row(row: dict, budget: float) -> dict:
    """The provider account's line: per ACTIVE session with N, and CI apart."""
    h1, h3 = ((row.get("burn") or {}).get(h) or {} for h in ("1h", "3h"))
    out = _base(row, budget)
    out.update(level=PROVIDER_LEVEL, used_percent=row["used_percent"], resets_at=row["resets_at"],
               sessions_1h=h1.get("sessions"), sessions_3h=h3.get("sessions"), note=row["note"],
               per_session_1h=h1.get("per_session"), per_session_3h=h3.get("per_session"),
               ci_1h=h1.get("ci"), ci_3h=h3.get("ci"),
               vs_budget=graded(row, h1.get("per_session"), budget))
    for h, data in (("1h", h1), ("3h", h3)):
        out[f"reviews_{h}"] = data.get("reviews")
        out[f"per_review_{h}"] = data.get("per_review")
    if out["incomplete"] or out["kind"] == "UNCALIBRATED ESTIMATE":
        out["vs_budget"] = None
    out["note"] = bound_note(out, out["note"])
    return out


def session_rows(row: dict, budget: float) -> list[dict]:
    """One row per session active in the last 3 h, over the UNION of both windows' sessions."""
    burn = row.get("burn") or {}
    one, three = ((burn.get(h) or {}).get("by_session") or {} for h in ("1h", "3h"))
    rows = []
    for session in sorted(three.keys() | one.keys()):
        info = three[session] if session in three else one[session]
        if info.get("review"):
            continue
        # Absent from a window is a rate of 0 there when the row has a scale; without one, unknown (main).
        idle = 0.0 if info["rate"] is not None or row.get("scale") is not None else None
        rate_1h = (one.get(session) or {}).get("rate", idle)
        out = _base(row, budget)
        out.update(level=SESSION_LEVEL, session=session, label=info["label"], group=info["group"],
                   rate_1h=rate_1h, rate_3h=(three.get(session) or {}).get("rate", idle),
                   vs_budget=(graded(row, rate_1h, budget)
                              if info["group"] == SESSION and not out["incomplete"]
                              and out["kind"] != "UNCALIBRATED ESTIMATE" else None))
        # The token row's note travels with each session row on the live path and whenever the row is
        # INCOMPLETE, so a session-only view explains it; otherwise None, as on main.
        carried = row.get("live_note") or out["incomplete"]
        out["note"] = bound_note(out, (row["note"] or None) if carried else None)
        rows.append(out)
    return rows


def review_rows(row: dict, budget: float) -> list[dict]:
    """CI review rows share the API schema but have percentage-per-review units and no session cap verdict."""
    one, three = ((row.get("burn", {}).get(h) or {}).get("by_review") or {} for h in ("1h", "3h"))
    result = []
    for identity, info in three.items():
        out = _base(row, budget)
        first = one.get(identity)
        out.update(level="review", group="ci", review=identity, label=info["label"],
                   unit="percentage points per review within the window", kind="UNCALIBRATED ESTIMATE", budget=None,
                   percent_1h=first["percent"] if first else 0.0, percent_3h=info["percent"],
                   tokens_1h=first["tokens"] if first else {}, tokens_3h=info["tokens"],
                   executions_1h=first["executions"] if first else 0, executions_3h=info["executions"])
        result.append(out)
    return result


def reading(rows: list[dict], budget: float) -> list[dict]:
    """Every provider row followed by its sessions: exactly what the tables show."""
    out = []
    for row in rows:
        out.append(provider_row(row, budget))
        out.extend(session_rows(row, budget))
        out.extend(review_rows(row, budget))
    return out


def _text(value: object) -> str:
    if value is None:
        return "none"
    return str(value).lower() if isinstance(value, bool) else str(value)


def select(rows: list[dict], where: list[str]) -> list[dict]:
    """The rows matching EVERY ``field=value`` pair, compared as text (``none``, ``true``/``false``). Two pairs on
    one field must both hold, so contradictory pairs match nothing. An unknown field or a missing ``=`` is
    refused by name rather than matching nothing."""
    wanted: list[tuple[str, str]] = []
    for item in where:
        field, sep, value = item.partition("=")
        if not sep or field not in FIELDS:
            raise ValueError(f"--where {item!r}: expected <field>=<value> with a field among {', '.join(FIELDS)}")
        wanted.append((field, value))
    return [row for row in rows if all(_text(row.get(field) if field in ADDED_FIELDS else row[field]) == value
                                       for field, value in wanted)]


def when(epoch: object, zone: tzinfo | None) -> str:
    # zone None = the system's own rules AT that instant, so a time after a DST change reads right.
    if not isinstance(epoch, (int, float)):
        return "-"
    try:  # never raises on file data: an instant the zone cannot show is a marked invalid value
        return datetime.fromtimestamp(epoch, zone).strftime("%m-%d %H:%M")
    except (OverflowError, ValueError, OSError):
        return f"<invalid instant {shown(epoch)}>"


def number(value: float | None) -> str:
    return "UNKNOWN" if value is None else f"{value:.2f}"


def per_session(value: float | None, sessions: int | None) -> str:
    if value is not None:
        return f"{value:.2f} (N={sessions})"
    return "no active session" if sessions == 0 else "UNKNOWN"


def review_average(value: float | None, count: int | None) -> str:
    return f"{number(value)} (N={count if count is not None else 'UNKNOWN'})"


def _provider_cells(row: dict, zone: tzinfo | None) -> list[str]:
    used = "-" if row["used_percent"] is None else f"{row['used_percent']:g}%"
    return [row["provider"], row["account"][:12], row["window"], used, when(row["resets_at"], zone),
            per_session(row["per_session_1h"], row["sessions_1h"]),
            per_session(row["per_session_3h"], row["sessions_3h"]), row["vs_budget"] or "-",
            number(row["ci_1h"]), number(row["ci_3h"]),
            review_average(row["per_review_1h"], row["reviews_1h"]),
            review_average(row["per_review_3h"], row["reviews_3h"]),
            row["note"] or row["kind"]]


#: The label reader's truncation mark (``clean_label``, main's ``…``), shown as ASCII by this table.
LABEL_CUT_MARK = "\u2026"


def _session_cells(row: dict, shown: str) -> list[str]:
    label = (row["label"] or "-")[:40]
    label = label[:-1] + "..." if label.endswith(LABEL_CUT_MARK) else label  # the table's literals are ASCII
    return [row["provider"], row["group"], shown, label,
            number(row["rate_1h"]), number(row["rate_3h"]), row["vs_budget"] or "-"]


def session_columns(keys: list[str], width: int = 12) -> list[str]:
    """The session column: each key cut from the MIDDLE to ``width`` (joined by an ASCII ``...``); when two cut
    keys would read the same, every key is shown whole."""
    head, tail = (width - 3) // 2, width - 3 - (width - 3) // 2
    cut = [key if len(key) <= width else f"{key[:head]}...{key[-tail:]}" for key in keys]
    return cut if len(set(cut)) == len(set(keys)) else keys


def _table(head: list[str], cells: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + ["| " + " | ".join(c) + " |" for c in cells]


def render(rows: list[dict], zone: tzinfo | None, budget: float, *,
           weekly_read_rows: list[dict] | None = None) -> str:
    """The provider table, then the per-session breakdown (sessions first, busiest first), from the same rows.
    ``weekly_read_rows`` (the unfiltered reading) feeds the failed-weekly-read footer, so a ``--where`` that drops
    every marked row still says the output is incomplete (hstack#5189)."""
    providers = [r for r in rows if r["level"] == PROVIDER_LEVEL]
    sessions = sorted((r for r in rows if r["level"] == SESSION_LEVEL),
                      key=lambda r: (r["provider"], r["group"] != SESSION, -(r["rate_1h"] or 0.0), r["session"]))
    lines = [f"AI usage at {when(time.time(), zone)} ({zone or time.strftime('%Z')}): burn per ACTIVE session, "
             "CI runs apart"]
    if providers:
        lines += _table(["provider", "account", "window", "used", "resets", "per session 1h %/h", "per session 3h %/h",
                         f"1h vs {budget:g}", "CI 1h %/h", "CI 3h %/h",
                         "review 1h %/review", "review 3h %/review", "note"],
                        [_provider_cells(r, zone) for r in providers])
    if sessions:
        lines += ["", "Per session (active in the last 3 h)"]
        lines += _table(["provider", "group", "session", "label", "1h %/h", "3h %/h", f"1h vs {budget:g}"],
                        [_session_cells(r, s) for r, s in zip(sessions, session_columns(
                            [r["session"] for r in sessions]), strict=True)])
    reviews = [r for r in rows if r["level"] == "review"]
    if reviews:
        lines += ["", "CI per review (estimated % of weekly limit within each window; measured tokens in JSON)"]
        lines += _table(["provider", "account", "review", "label", "1h %/review", "3h %/review"],
                        [[r["provider"], r["account"][:12], r["review"][:12], r["label"],
                          number(r["percent_1h"]), number(r["percent_3h"])] for r in reviews])
    return "\n".join(lines + notes_for(rows, weekly_read_rows=weekly_read_rows))


LIVE_FIT_NOTE = "- Claude: named sessions at the LIVE fit from a fresh server weekly reading (the row's note)."
EXPLICIT_NOTE = "- Claude: named sessions at the explicit --claude-tokens-per-percent scale."
UNCALIBRATED_NOTE = "- Claude: UNCALIBRATED effective tokens (custom weights have no repo fit), no %/h."


def claude_note(rows: list[dict]) -> str | None:
    """The footer's Claude line from the scale the rendered Claude token rows used (``scale``, ``kind``); None keeps
    the repo-fit line. A row with no ``scale`` (an older ``--json``) is not live."""
    used = [r for r in rows if r["provider"] == "claude" and r["kind"] in (FITTED, UNCALIBRATED)]
    if any(r.get("scale") == SCALE_LIVE for r in used):
        return LIVE_FIT_NOTE
    if any(r.get("scale") == SCALE_EXPLICIT for r in used):
        return EXPLICIT_NOTE
    return UNCALIBRATED_NOTE if any(r["kind"] == UNCALIBRATED for r in used) else None


def notes_for(rows: list[dict], *, weekly_read_rows: list[dict] | None = None) -> list[str]:
    """The footer; its Claude line says which scale the Claude rows used: live, explicit,
    uncalibrated, or the repo fit. The weekly-read line reads ``weekly_read_rows`` when given, else ``rows``."""
    line = claude_note(rows)
    notes = [line if line and note.startswith("- Claude:") else note for note in NOTES]
    diagnostics = rows if weekly_read_rows is None else weekly_read_rows
    return notes + session_notes(rows) + weekly_read_notes(diagnostics)


def weekly_read_notes(rows: list[dict]) -> list[str]:
    """One footer line per distinct failed weekly read: the output is incomplete, the exit status stays 0."""
    seen = dict.fromkeys(r["weekly_read"]["why"] for r in rows if r.get("weekly_read"))
    note = "- Claude: WEEKLY READ INCOMPLETE: {} (figures come from the 3 h read, not the weekly fit; exit unchanged)"
    return [note.format(why) for why in seen]


def session_notes(rows: list[dict]) -> list[str]:
    """Each distinct Claude session note (the live fit's interval, why it or a grade is UNKNOWN), printed once
    under the session table, which has no note column."""
    seen = dict.fromkeys(r["note"] for r in rows
                         if r["level"] == SESSION_LEVEL and r["provider"] == "claude" and r["note"])
    return [f"- Claude session note: {note}" for note in seen]
