"""Claude provider: the statusline ``rate_limits`` snapshot when present, else local tokens (fitted/uncalibrated).

Claude Code writes no weekly percentage to disk (``claude_usage_burn.py`` measured this). Recent versions put a
``rate_limits`` object (``five_hour`` / ``seven_day``, each with ``used_percentage`` and ``resets_at``) in the
JSON a configured ``statusLine`` command receives on stdin. Point a statusline command at a file (for example
``cat > "$HSTACK_CLAUDE_STATUSLINE_FILE"``) and ``--claude-statusline-file`` reads it as a ``server`` row, aged by
its mtime. That payload shape is documented by Claude Code, not measured here: a file in any other shape is an
UNKNOWN row naming the problem. No OAuth token is read and no Anthropic endpoint is called.

Without it, the transcripts under ``~/.claude/projects`` give the tokens of THIS machine only. With a configured
``tokens_per_percent`` they become a ``fitted`` %/h estimate, otherwise raw effective tokens, ``uncalibrated``.
Either way it is a LOWER bound on the account's burn (other machines and CI reviewers are not seen), so its
verdict is UNKNOWN, never UNDER.

With a fresh weekly reading the fit is computed LIVE: this machine's effective tokens since the week
began over the server's weekly percent, nothing written. Its %/h is an ESTIMATE, never graded (``scale`` ``live``).
"""

from __future__ import annotations

import math
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ai_usage_common import (
    CI,
    FITTED,
    NS,
    SCALE_LIVE,
    SERVER,
    SESSION,
    SNAPSHOT_SLOTS,
    UNCALIBRATED,
    Options,
    clock_ns,
    expanded,
    fallback_wording,
    finite,
    fit_text,
    floor_us_ns,
    freshness_problem,
    label_problem,
    make_row,
    no_slot_text,
    percent,
    read_snapshot,
    scale_source,
    session_display_keys,
    slot_object,
    slot_reset,
    snapshot_limits,
    unknown_row,
)
from ai_usage_weekly import (
    NOTHING_SKIPPED,
    WEEK_NS,
    LiveFit,
    Skipped,
    WeeklyReading,
    accounts_seen,
    after,
    judge_row,
    live_fields,
    recency,
    skipped_of,
    weekly_server_rows,
    with_skipped,
    without_weekly,
)
from claude_usage_burn_aggregate import contributing, effective
from claude_usage_burn_labels import NameReads, resolve_labels
from claude_usage_burn_model import FITTED_TOKENS_PER_PERCENT, BurnError, Call, ScanResult, Weights, parse_weights
from claude_usage_burn_scan import CallKey, Merge, drop_conflicts, paris_label, read_into, scan

SLOTS = tuple(zip(SNAPSHOT_SLOTS, ("5h", "weekly"), strict=True))  # common names them, for the document check
LOWER_BOUND = "this machine's transcripts only (other machines and CI reviewers unseen): a lower bound"
LIVE_ESTIMATE = ("estimate (live fit), not graded: the token weights are empirical and other machines share the "
                 "account, so it cannot establish OVER or UNDER")
HOUR_NS = 3600 * NS
# The scanner counts [start, end) in microseconds: one past the floored snapshot makes "at or before" it inclusive.
INCLUSIVE = timedelta(microseconds=1)


def _slot_row(label: str, path: Path, limit: dict, key: str, name: str, at_ns: int) -> dict:
    """A server row, its instants in integer nanoseconds; a reset that is no usable instant leaves no reset, its
    ``reset_problem`` the note."""
    limit = slot_object(limit, f"rate_limits.{key}")  # an object; a NaN or Infinity ANYWHERE refuses it whole
    used = percent(limit["used_percentage"], f"rate_limits.{key}.used_percentage")  # main's order: percent first
    resets, problem = slot_reset(limit, at_ns, f"rate_limits.{key}.resets_at")
    # A refused reset keeps the percent; its diagnostic is the note AND a stderr warning.
    told = f"{problem}, from statusline snapshot {path}" if problem else ""  # the weekly selection's own wording
    return make_row("claude", label, name, SERVER, at_ns / NS, at_ns=at_ns, used_percent=used, resets_ns=resets,
                    resets_at=None if resets is None else resets / NS, reset_problem=problem, note=told,
                    warning=told, where=f"statusline snapshot {path}")


#: What one malformed slot can raise (``repr`` of a deep value can recurse): that slot's UNKNOWN row.
SLOT_ERRORS = (OverflowError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


def slot_rows(label: str, path: Path, limits: object, at_ns: int, now: float) -> list[dict]:
    """One row per slot present, each built under its OWN handler: a malformed slot is an UNKNOWN row naming it,
    and a valid sibling slot is still its server row."""
    rows = []
    for key, name in SLOTS:
        if not (isinstance(limits, dict) and key in limits):
            continue
        try:
            rows.append(_slot_row(label, path, limits[key], key, name, at_ns))
        except SLOT_ERRORS as exc:
            rows.append(unknown_row("claude", label, now, f"statusline file {path}: rate_limits.{key}: "
                                                          f"{type(exc).__name__}: {exc}"))
    return rows


def statusline_rows(options: Options, now: float) -> list[dict]:
    """``server`` rows from the statusline snapshot, read at its mtime; a stale, future-dated or malformed one is an
    UNKNOWN row naming the file and the reason, never a guess."""
    configured, label = options.claude_statusline, options.claude_account
    try:
        path = expanded(configured, "statusline file")
        mtime_ns, text = read_snapshot(path)
        limits = snapshot_limits(text)
        problem = freshness_problem(path, mtime_ns, clock_ns(now), options.claude_statusline_max_age)
        if problem:
            return [unknown_row("claude", label, now, problem)]
        rows = slot_rows(label, path, limits, mtime_ns, now)
    except (OSError, ValueError, AttributeError) as exc:  # the file, its expansion, its text or its JSON
        return [unknown_row("claude", label, now, f"statusline file {configured}: {type(exc).__name__}: {exc}")]
    return rows or [unknown_row("claude", label, now, f"{configured} {no_slot_text(limits)}")]


def scale_for(options: Options) -> float | None:
    """The explicit calibration, else the repo fit -- which describes the DEFAULT weights only."""
    if options.claude_tokens_per_percent:
        return options.claude_tokens_per_percent
    return None if options.claude_weights else FITTED_TOKENS_PER_PERCENT


def named_sessions(options: Options, calls: list[Call], read: Read) -> tuple[dict[tuple[str, str], str], str]:
    """Sessions with a real name (title, agent name, metadata) and that name: the operator's "active named
    sessions", the set `claude_usage_burn.py budget` averages over. Unnamed one-shot runs are not sessions. The
    second item: why the names are incomplete (``label_problem``), "" when every label source was read.
    ``read``: its counted sessions and the names its own pass collected (a main transcript is read once)."""
    if not calls:  # no contributing session: no label-only setup runs, so none can fail
        return {}, ""
    labels = resolve_labels(expanded(options.claude_root, "claude transcript root"),
                            lambda: expanded(options.claude_sessions_dir, "claude sessions directory"),
                            {(c.project, c.session) for c in calls}, read.names)
    return {key: labels.labels[key] for key, src in labels.sources.items() if src != "fallback"}, label_problem(labels)


def by_session(calls: list[Call], named: dict[tuple[str, str], str], weights: Weights, scale: float | None,
               hours: int, shown: dict[tuple[str, str], str]) -> dict[str, dict]:
    """Each session's %/h by its FULL (project, session) key, shown under ``shown``: the display keys rendered ONCE
    from every window's sessions, so both windows name one session alike."""
    groups: dict[tuple[str, str], list[Call]] = {}
    for call in calls:
        groups.setdefault((call.project, call.session), []).append(call)
    return {shown[k]: dict(group=SESSION if k in named else CI, label=named.get(k) or k[0],
                           rate=effective(group, weights) / scale / hours if scale else None)
            for k, group in groups.items()}


def window_burn(calls: list[Call], named: dict[tuple[str, str], str], weights: Weights, scale: float | None, hours: int,
                reason: str = LOWER_BOUND, *, shown: dict[tuple[str, str], str]) -> dict:
    tokens = effective(calls, weights)
    calls = contributing(calls, weights)  # the ONE rule the session labels also take
    mine = [c for c in calls if (c.project, c.session) in named]
    sessions = len({(c.project, c.session) for c in mine})
    per_session = effective(mine, weights) / scale / hours / sessions if scale and sessions else None
    # CI: the direct sum of the UNNAMED calls, never total minus named, so no small figure cancels.
    ci = (effective([c for c in calls if (c.project, c.session) not in named], weights) / scale / hours
          if scale else None)
    return dict(effective_tokens=tokens, reason=reason, sessions=sessions, ci=ci,
                estimate=tokens / scale / hours if scale else None, per_session=per_session,
                by_session=by_session(calls, named, weights, scale, hours, shown))


@dataclass(frozen=True)
class WeekScan:
    """The week's part of the ONE scan of a read: what it counted, and the uncounted report ("" when none)."""

    tokens: float
    uncounted: str
    span: str
    calls: int  # the week's merged calls: 0 is no usage at all, unlike calls whose classes all weigh 0
    weights: str  # the weights the tokens were counted at, as ``Weights.describe`` names them


def live_plan(rows: list[dict], options: Options,
              now_ns: int) -> tuple[WeeklyReading | None, LiveFit | None, Skipped]:
    """``(weekly reading, None, skipped)`` when this read attempts a live fit, ``(None, why not, …)`` when no
    reading can, ``(None, None, …)`` (main's) without a weekly row or with ``--claude-tokens-per-percent``."""
    candidates = weekly_server_rows(rows)
    if options.claude_tokens_per_percent:
        return None, None, NOTHING_SKIPPED
    if not candidates:
        return None, without_weekly(rows, options), NOTHING_SKIPPED
    # EVERY candidate is judged IN ISOLATION (``judge_row``); the account's newest eligible reading is used.
    judged = [judge_row(row, options, now_ns) for row in candidates]
    mine = [j for j in judged if j.account == options.claude_account]
    if not mine:  # the note lists every row's account or reason; a malformed one still warns (``skipped_of``)
        return None, LiveFit(None, f"no live fit: no weekly reading for account {options.claude_account!r} (only "
                                   f"{accounts_seen(judged)}); {fallback_wording(options)}"), Skipped(
            "", skipped_of(judged, None, options.claude_account).warning)
    eligible = [j.reading for j in mine if j.reading is not None and not j.reason]
    chosen = max(eligible, key=recency) if eligible else None
    if chosen is not None:
        return chosen, None, skipped_of(judged, chosen, options.claude_account)
    read = [(j.reading, j.reason) for j in mine if j.reading is not None]
    reason = max(read, key=lambda pair: recency(pair[0]))[1] if read else "; ".join(sorted({j.reason for j in mine}))
    return None, LiveFit(None, f"no live fit: {reason}; {fallback_wording(options)}"), skipped_of(
        judged, None, options.claude_account, reason)


def week_start_ns(row: WeeklyReading) -> int:
    """The week's START in integer nanoseconds: ``resets_ns`` minus 7 days (an eligible reading has a reset)."""
    if row.resets_ns is None:
        raise ValueError(f"the weekly reading {row.where} names no reset, so no week start")
    return row.resets_ns - WEEK_NS


def scan_span(weekly: WeeklyReading | None, end: datetime) -> tuple[datetime, datetime]:
    """``(start, stop)`` of the read's ONE pass: main's last 3 h, or a live fit's week start (or 3 h earlier) to
    the snapshot INCLUSIVE, rounded from nanoseconds in the safe direction."""
    if weekly is None:
        return end - timedelta(hours=3), end
    at = weekly.at_ns
    return floor_us_ns(min(week_start_ns(weekly), at - 3 * HOUR_NS)), floor_us_ns(at) + INCLUSIVE


@dataclass(frozen=True)
class Read:
    """The read's ONE pass over the transcripts and the merged calls of each window cut from it."""

    result: ScanResult
    windows: dict[int, list[Call]]  # the 1 h and 3 h windows, each ending at the windows' end
    week: list[Call]  # the week, start to snapshot (live path only; empty on main's)
    names: NameReads  # the session names collected from this same pass


def one_read(root: Path, weekly: WeeklyReading | None, end: datetime) -> Read:
    """ONE pass for every figure: main's ``scan``, or each record merged as read into every window it falls in."""
    start, stop, names = *scan_span(weekly, end), NameReads(root)
    if weekly is None:
        result = scan(root, start, stop, stop, names.line)  # usage only: an empty limit interval
        names.record_listing(result.listed)  # the labels read THIS listing, never a second one
        return Read(result, {h: [c for c in result.calls if c.ts > end - timedelta(hours=h)] for h in (1, 3)}, [],
                    names)
    starts = {h: floor_us_ns(weekly.at_ns - h * HOUR_NS) for h in (1, 3)} | {0: floor_us_ns(week_start_ns(weekly))}
    merges = {h: Merge() for h in starts}

    def sink(key: CallKey, call: Call) -> None:
        for h, begin in starts.items():
            if begin <= call.ts:
                merges[h].add(key, call)

    result = read_into(root, start, stop, stop, sink, names.line)  # usage only: an empty limit interval
    drop_conflicts(result, list(merges.values()))
    names.record_listing(result.listed)
    calls = {h: merge.calls() for h, merge in merges.items()}  # each window sorted once
    widest = min(starts, key=lambda h: starts[h])  # it starts where the pass starts: it holds every record
    result.calls, result.duplicates_merged = calls[widest], merges[widest].duplicates
    return Read(result, {h: calls[h] for h in (1, 3)}, calls[0], names)


def week_of(read: Read, row: WeeklyReading, weights: Weights, root: Path, end: datetime) -> WeekScan:
    """The week's tokens; an uncounted record makes the fit UNKNOWN, naming the interval actually scanned."""
    start, at = floor_us_ns(week_start_ns(row)), floor_us_ns(row.at_ns)
    span = f"under {root} from the week start {paris_label(start)} to {paris_label(at)}"
    first, stop = scan_span(row, end)
    scanned = f"transcripts under {root} scanned from {paris_label(first)} to {paris_label(stop)}"
    # A partial tail (a truncated last line) may hold usage of the window: the week total is then incomplete too.
    # Main's path keeps it the non-blocking ``partial_tail`` counter.
    incomplete = read.result.uncounted() or read.result.partial_tail
    uncounted = read.result.uncounted_report(scanned) if incomplete else ""
    return WeekScan(effective(read.week, weights), uncounted, span, len(read.week), weights.describe())


def fit_from(week: WeekScan, row: WeeklyReading, options: Options) -> LiveFit:
    """The fit of the CURRENT reading from the week's scan; a partial count is never a fit."""
    if week.uncounted:
        return LiveFit(None, "live fit UNKNOWN: " + week.uncounted, partial=True)
    if not math.isfinite(week.tokens):
        return LiveFit(None, f"no live fit: the week's effective tokens {week.span} are not finite ({week.tokens!r}) "
                             f"at these weights; {fallback_wording(options)}", partial=True)
    if week.tokens <= 0:  # no call at all, or calls whose every token class weighs 0: two different causes
        why = (f"no transcript usage {week.span}" if week.calls == 0 else f"the {week.calls} call(s) {week.span} "
               f"have zero effective tokens at weights {week.weights}")
        return LiveFit(None, f"no live fit: {why}; {fallback_wording(options)}")
    pct = row.used_percent
    fit = week.tokens / pct
    if not (math.isfinite(fit) and fit >= sys.float_info.min):  # a subnormal scale has lost its precision
        return LiveFit(None, f"no live fit: the fit {fit!r} is not a finite, normal, positive number; "
                             f"{fallback_wording(options)}", partial=True)
    at = floor_us_ns(row.at_ns)
    return LiveFit(fit, f"live fit from the server reading at {paris_label(at)}: {fit_text(fit)} effective tokens per "
                        f"weekly % ({fit_text(week.tokens)} {week.span} / {pct:g}%; the transcripts `calibrate` scans; "
                        f"the 1 h and 3 h windows end at that snapshot instant; its %/h is an {LIVE_ESTIMATE})")


def scale_of(options: Options, live: LiveFit | None) -> tuple[float | None, str | None]:
    """The row's scale and where it comes from: the live fit when there is one, else ``scale_for``'s."""
    if live is not None and live.tokens_per_percent:
        return live.tokens_per_percent, SCALE_LIVE
    return scale_for(options), scale_source(options)


def _scale_where(scale: float | None, live: LiveFit | None) -> str:
    if live is not None and live.tokens_per_percent:
        return f"; live fit {fit_text(live.tokens_per_percent)} tokens per weekly %"
    return f"; {scale:,.0f} tokens per weekly %" if scale else "; no calibration"


def live_burn(options: Options, read: Read, weights: Weights, scale: float | None,
              reason: str) -> tuple[dict, int, str]:
    """The 1 h and 3 h burn, sessions named from the UNION of both windows' merged calls; on every path a non-finite
    figure becomes None, counted. The third item: the label problem."""
    counted = contributing(read.windows[1] + read.windows[3], weights)  # only the sessions the rows sum over
    named, unnamed = named_sessions(options, counted, read)
    shown = session_display_keys({(c.project, c.session) for c in counted})  # ONCE, from the same calls
    burn = {f"{h}h": window_burn(read.windows[h], named, weights, scale, h, reason, shown=shown) for h in (1, 3)}
    cleaned, unfinite = finite(burn)
    return (cleaned if isinstance(cleaned, dict) else burn), unfinite, unnamed


def live_read(options: Options, weights: Weights, rows: list[dict],
              now: float) -> tuple[Read, WeeklyReading | None, LiveFit | None]:
    """``(read, weekly row if the live fit is USED, live fit or why not)``; only a USED live fit cuts the windows
    at the snapshot, any other outcome is main's ONE 3 h read ending now plus a note."""
    # expanded(): an unknown ~user is a ValueError naming the root, so ``read`` keeps the server rows
    end, root = datetime.fromtimestamp(now, UTC), expanded(options.claude_root, "claude transcript root")
    weekly, live, skipped = live_plan(rows, options, clock_ns(now))
    if weekly is not None:
        try:
            read = one_read(root, weekly, end)
            live = fit_from(week_of(read, weekly, weights, root, end), weekly, options)
        except (BurnError, OSError, ValueError) as exc:
            why = f"the week's read failed ({type(exc).__name__}: {exc})"
            # OPERATOR RULING 2026-11-19 (hstack#4580): "DECIDED: A. Keep exit 0". The failure marks the output
            # incomplete through ``weekly_read_why``, never ``partial`` (which makes the CLI exit 2).
            live = LiveFit(None, f"no live fit: {why}; {fallback_wording(options)}", warning=f"no live fit: {why}",
                           weekly_read_why=why)
    live = with_skipped(live, skipped)
    if weekly is not None and live is not None and live.tokens_per_percent:
        return read, weekly, live
    try:
        return one_read(root, None, end), None, live
    except (BurnError, OSError) as exc:  # main's own read failed too: its error names BOTH causes, the week's first
        raise after(live, exc, "main's read failed") from exc


def token_row(options: Options, now: float, rows: list[dict] | None = None) -> dict:
    """The local-token row: %/h over 1 h and 3 h when calibrated, raw effective tokens otherwise. ``rows`` (the
    statusline rows) may give a live fit; without one the row is exactly main's."""
    weights = parse_weights(options.claude_weights) if options.claude_weights else Weights()
    read, weekly, live = live_read(options, weights, rows or [], now)
    result = read.result
    skipped = result.skipped_malformed + result.skipped_bad_timestamp + result.skipped_bad_usage
    # Main's 3 h read that read nothing is main's UNKNOWN row, whatever the live plan said; its reason is added.
    if skipped and not result.calls:
        why = f"; {live.note}" if live is not None else ""
        return unknown_row("claude", options.claude_account, now,  # the plan's warning kept too
                           f"no readable usage record; {result.uncounted_report('transcripts')}{why}") | dict(
            warning=live.warning if live is not None else "") | live_fields(live)
    try:  # a later failure (the sessions dir, the labels) APPENDS its cause to the plan's
        scale, source = scale_of(options, live)
        burn, unfinite, unnamed = live_burn(options, read, weights, scale,
                                            LIVE_ESTIMATE if source == SCALE_LIVE else LOWER_BOUND)
    except (BurnError, OSError, ValueError) as exc:
        raise after(live, exc, "the burn failed") from exc
    kind = FITTED if scale else UNCALIBRATED
    # Skipped records, here or in the week's scan, make the figures partial: the row says so and the CLI exits 2.
    notes = ([f"INCOMPLETE: {result.uncounted_report('transcripts')}"] if skipped else []) + (
        [live.note] if live is not None else [])
    notes += [f"INCOMPLETE: {unfinite} figure(s) not finite at weights {weights.describe()}; shown as UNKNOWN"
              ] if unfinite else []
    notes += [f"INCOMPLETE: {unnamed}"] if unnamed else []  # an unreadable label source: the named/CI split
    warning = "\n".join(text for text in (live.warning if live is not None else "", unnamed) if text)
    at = weekly.at if weekly is not None else now
    return make_row("claude", options.claude_account, "weekly (local tokens)", kind, at, burn=burn, scale=source,
                    **live_fields(live), warning=warning,
                    incomplete=bool(skipped or unfinite or unnamed) or (live is not None and live.partial),
                    note="; ".join(notes),
                    where=f"{options.claude_root}; weights {weights.describe()}" + _scale_where(scale, live))


def read(options: Options) -> list[dict]:
    now = time.time()
    rows = statusline_rows(options, now) if options.claude_statusline else []
    try:
        return rows + [token_row(options, now, rows)]
    except (BurnError, OSError, ValueError) as exc:
        return rows + [unknown_row("claude", options.claude_account, now, f"{type(exc).__name__}: {exc}")]
