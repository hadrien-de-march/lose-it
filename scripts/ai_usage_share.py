"""Instant burn from the transcripts, with no stored readings.

Each provider reports its current used % and when its window started: Codex gives ``resetsAt`` and the
window length, Grok gives ``currentPeriod.start``. This machine's transcripts cover that whole window, so::

    burn %/h over h hours = used % x (weighted tokens in the last h hours / weighted tokens since the window
                            started) / h

Codex uses UNVALIDATED GPT-5 API price ratios, not measured subscription-quota weights.
Grok uses the costUsdTicks recorded by xAI on each completed turn.
Codex rollouts are local; configured local and SSH review ledgers add ephemeral CI executions.
Missing ledgers and unrecorded children prevent proof of complete accounting. The share estimate
assumes this machine's share of the account stayed steady; it is never calibrated compliance.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import codex_usage_burn_remote as remote
from ai_usage_common import CI, SERVER, SESSION

# PROVENANCE: OpenAI API prices per M tokens, GPT-5 family: input $1.25, cached input $0.125, output $10.
# UNVALIDATED as the Codex plan limit's own weights; the share method only needs them to be proportional.
CODEX_WEIGHTS = {"input": 1.0, "cache_read": 0.1, "output": 8.0}
# v5 adds measured reasoning output to complete file rows; older entries are rebuilt, never guessed.
CACHE_FILE = "codex-transcript-cache-v5.json"
ROW_FIELDS = 10  # at, input, cache_read, output, event_id, session, parent, kind, cwd, reasoning
HOURS = (1, 3)
ASSUMPTION = "share of this window's transcript tokens; assumes this machine's share stayed steady"


class Event(NamedTuple):
    at: float
    weight: float
    session: str  # the top-level session: a subagent's tokens belong to its parent
    group: str  # SESSION, CI (identified review), exec, or unknown
    label: str = ""  # what a reader recognises the session by: its repo or title
    review: str = ""
    event_id: str = ""
    tokens: dict | None = None
    origin_session: str = ""


def _by_session(recent: list[Event], rate: Callable[[float], float]) -> dict[str, dict]:
    """Each session's own %/h with its group and label: the per-session breakdown of the same share."""
    weights: dict[str, float] = {}
    first: dict[str, Event] = {}
    for event in recent:
        weights[event.session] = weights.get(event.session, 0.0) + event.weight
        first.setdefault(event.session, event)
    return {s: dict(group=first[s].group, label=first[s].label, rate=rate(w), review=first[s].review)
            for s, w in weights.items()}


def _split(used_percent: float, recent: list[Event], total: float, span: float) -> dict:
    """The account %/h, its interactive part PER ACTIVE SESSION, its CI part and each session's own, by share."""
    def rate(weight: float) -> float:
        return used_percent * weight / total / span
    reviews = review_summary(recent, lambda w: rate(w) * span)
    recent = [e for e in recent if e.weight > 0]  # a zero-cost event is not activity: it never makes a session active
    sessions = {e.session for e in recent if e.group == SESSION}
    mine, ci = (sum(e.weight for e in recent if e.group == group) for group in (SESSION, CI))
    return dict(method="share", estimate=rate(sum(e.weight for e in recent)), sessions=len(sessions), ci=rate(ci),
                per_session=rate(mine) / len(sessions) if sessions else None, reason=ASSUMPTION,
                window_weight=total, recent_weight=sum(e.weight for e in recent), by_session=_by_session(recent, rate),
                **reviews)


def review_summary(events: list[Event], percentage: Callable[[float], float]) -> dict:
    """Per-review percentage points in the window, never divided by hours or compared to a session cap."""
    groups: dict[str, list[Event]] = {}
    unknown = sum(e.group == CI and not e.review for e in events)
    for event in events:
        if event.review:
            groups.setdefault(event.review, []).append(event)
    reviews = {}
    for identity, parts in groups.items():
        tokens = {k: sum((e.tokens or {}).get(k, 0) for e in parts)
                  for k in ("input", "cached", "output", "reasoning")}
        reviews[identity] = dict(percent=percentage(sum(e.weight for e in parts)), tokens=tokens,
                                 label=parts[0].label, executions=len({e.event_id for e in parts if e.event_id}))
    average = sum(r["percent"] for r in reviews.values()) / len(reviews) if reviews and not unknown else None
    return dict(reviews=len(reviews), per_review=average, by_review=reviews, unidentified_review_events=unknown)


def share_burn(used_percent: float, window_start: float, now: float, events: list[Event]) -> dict:
    """The %/h over 1 h and 3 h: the used % spread by when, and by whom, this window's weighted tokens were spent."""
    total = sum(e.weight for e in events if window_start <= e.at <= now)
    burn = {}
    for hours in HOURS:
        # Clipped to the window on both sides: tokens from before the window began belong to no part of this
        # used %, and a window younger than `hours` spreads its share over the time it has actually run.
        start = max(window_start, now - hours * 3600)
        span = (now - start) / 3600
        if total > 0 and span > 0:
            burn[f"{hours}h"] = _split(used_percent, [e for e in events if start <= e.at <= now], total, span)
        else:
            burn[f"{hours}h"] = dict(method="share", estimate=None,
                                     reason="no transcript tokens since the window started")
    return burn


def _walk(root: Path, wanted: Callable[[str], bool]) -> list[str]:
    """Every file under ``root`` whose name ``wanted`` accepts. A missing root is an empty list (no transcripts,
    which the share then reports as UNKNOWN); an unreadable directory below it is an error naming it."""
    if not root.is_dir():
        return []
    errors: list[OSError] = []
    found = [os.path.join(folder, name) for folder, _dirs, names in os.walk(root, onerror=errors.append)
             for name in names if wanted(name)]
    if errors:
        raise OSError(f"cannot list transcripts under {root}: {errors[0]}")
    return sorted(found)


def _recent(paths: list[str], since: float) -> list[str]:
    return [path for path in paths if os.stat(path).st_mtime >= since - 60]


def _codex_file_rows(path: str) -> list[list]:
    """EVERY token row of one rollout, whatever window asked: a cached entry then covers any later cutoff (a
    5 h reading followed by a weekly one must not reuse a 5 h-filtered file). The share filters by window.
    A malformed record refuses the file, so a partial file is never cached as whole; a torn LAST line is a line
    still being written, not damage, and the file's next size change re-reads it."""
    reader = remote.Reader(0.0)
    reader.read_file(path)
    out = reader.output()
    if out["malformed"]:
        raise ValueError(f"{path}: {out['malformed']} malformed record(s), first: {out['malformed_at'][0]}")
    return [[r["at"], r["input"], r["cache_read"], r["output"], r["event_id"], r["session"], r["parent"], r["kind"],
             str(r.get("cwd") or ""), r["reasoning"]] for r in out["rows"]]


def _roots(rows: list[list]) -> dict[str, str]:
    """Each session's top-level ancestor, through ANY number of subagent generations (a cycle stops the walk;
    an ancestor whose own rows were not read is still the best-known root)."""
    parent = {row[5]: row[6] for row in rows if row[6]}
    roots = {}
    for session in {row[5] for row in rows}:
        node, seen = session, {session}
        while node in parent and parent[node] not in seen:
            node = parent[node]
            seen.add(node)
        roots[session] = node
    return roots


def _codex_event_list(rows: list[list]) -> list[Event]:
    """Only explicitly interactive roots enter the session average; a ledger identifies CI reviews."""
    kinds, roots = {row[5]: row[7] for row in rows if not row[6]}, _roots(rows)
    cwds = {row[5]: row[8] for row in rows if row[8]}
    w, events = CODEX_WEIGHTS, []
    for at, i, c, o, _, session, _parent, kind, cwd, reasoning in rows:
        root = roots[session]
        weight = i * w["input"] + c * w["cache_read"] + o * w["output"]
        label = os.path.basename(cwds.get(root, cwd).rstrip("/"))
        root_kind = kinds.get(root, kind)
        group = SESSION if root_kind == "interactive" else "exec" if root_kind == "exec" else "unknown"
        events.append(Event(at, weight, root, group, label,
                            tokens=dict(input=i, cached=c, output=o, reasoning=reasoning), origin_session=session))
    return events


def _load_cache(path: Path) -> tuple[dict, list[str]]:
    """The parsed-rows cache, and a notice when it had to be dropped. A torn or foreign cache is rebuilt from the
    transcripts, so nothing is lost, but the row still says it happened."""
    if not path.is_file():
        return {}, []
    try:
        loaded = json.loads(path.read_text())
    except ValueError as exc:
        return {}, [f"cache {path} unreadable ({exc}); rebuilt from the transcripts"]
    if not isinstance(loaded, dict):
        return {}, [f"cache {path} holds a {type(loaded).__name__}, not a mapping; rebuilt from the transcripts"]
    return loaded, []


def _cached(hit: object, key: list) -> list[list] | None:
    """The cached rows when the entry matches the file's size and mtime AND has the row shape this version
    writes; anything else is ``None``, so the file is re-read rather than trusted (never an IndexError)."""
    if not (isinstance(hit, list) and len(hit) == 3 and hit[:2] == key and isinstance(hit[2], list)):
        return None
    numeric = (int, float)
    for row in hit[2]:
        if not (isinstance(row, list) and len(row) == ROW_FIELDS and all(isinstance(x, numeric) for x in row[:4])
                and all(isinstance(x, str) for x in row[4:9]) and isinstance(row[9], int)):
            return None
    return hit[2]


def codex_events(homes: list[str], since: float, cache_dir: Path) -> tuple[list[Event], list[str]]:
    """Weighted token events from every rollout touched since ``since``, and any cache notice. A file is re-read
    only when its size or mtime changed (the cache holds parsed rows, not readings); events are deduplicated."""
    cache_path, fresh = cache_dir / CACHE_FILE, {}
    cache, notices = _load_cache(cache_path)
    for home in homes:
        wanted = lambda name: name.startswith("rollout-") and name.endswith(".jsonl")  # noqa: E731
        for path in _recent(_walk(Path(home) / "sessions", wanted), since):
            stat = os.stat(path)
            key, hit = [stat.st_size, stat.st_mtime], cache.get(path)
            rows = _cached(hit, key)
            if rows is None:
                if isinstance(hit, list) and hit[:2] == key:
                    notices.append(f"cache {cache_path}: malformed entry for {path}; re-read from the transcript")
                rows = _codex_file_rows(path)
            fresh[path] = key + [rows]
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(fresh))
    unique = {row[4]: row for entry in fresh.values() for row in entry[2]}
    return _codex_event_list(list(unique.values())), notices


def _mapping(value: object, what: str) -> dict:
    """An absent field is empty; any other non-object is damage, refused by name (never an AttributeError)."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{what} is a {type(value).__name__}, not an object")
    return value


def _grok_turn(raw: bytes) -> tuple[float, float] | None:
    line = _mapping(json.loads(raw), "line")
    update = _mapping(_mapping(line.get("params"), "params").get("update"), "params.update")
    if update.get("sessionUpdate") != "turn_completed":
        return None  # the substring prefilter also matches lines that only mention the word
    cost = _mapping(update.get("usage"), "turn_completed usage").get("costUsdTicks")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0:
        raise ValueError(f"turn_completed costUsdTicks {cost!r} is not a non-negative number")
    return float(line["timestamp"]), float(cost)


def _grok_identity(folder: Path) -> tuple[str, str]:
    """The session's group and label. A `headless` session (grok -p: Agent Review, daemons) is CI; any other kind
    is an interactive session. The label is its generated title, else its git root's name."""
    summary = folder / "summary.json"
    if not summary.is_file():
        return SESSION, ""
    try:
        meta = _mapping(json.loads(summary.read_text()), "summary")
    except ValueError as exc:
        raise ValueError(f"{summary}: unreadable session summary ({exc})") from exc
    title, root = meta.get("generated_title"), meta.get("git_root_dir")
    label = title if isinstance(title, str) and title else os.path.basename(str(root or "").rstrip("/"))
    return (CI if meta.get("session_kind") == "headless" else SESSION), label


def grok_events(home: str, since: float) -> list[Event]:
    """Every completed turn's ``costUsdTicks`` from the session logs touched since ``since``, with its session."""
    events = []
    for path in _recent(_walk(Path(home, "sessions"), lambda name: name == "updates.jsonl"), since):
        folder = Path(path).parent
        group, label = _grok_identity(folder)
        with open(path, "rb") as handle:
            for number, raw in enumerate(handle, 1):
                if b'"turn_completed"' not in raw:
                    continue
                try:
                    turn = _grok_turn(raw)
                except (ValueError, KeyError, TypeError) as exc:
                    raise ValueError(f"{path}:{number}: unreadable turn_completed line ({exc})") from exc
                if turn:
                    events.append(Event(turn[0], turn[1], folder.name, group, label))
    return events


Loaded = tuple[list[Event] | None, list[str], list[str]]  # (events, notices, problems)


#: Extra CI events for one account (account id, since, its local homes) -> (events, notices, problems): the
#: Agent Review ledgers
#: (``ai_usage_ledger.ledger_events``, hstack#3436). Passed in, so this module never reaches over SSH itself.
#: A PROBLEM (an unreachable ledger, a review without or with partial usage) makes the reading incomplete.
Extra = Callable[[str, float, list[str]], tuple[list[Event], list[str], list[str]]]


def charge_review_children(events: list[Event], reviews: list[Event]) -> list[Event]:
    """The ledger covers the root execution; recorded child rollouts add their own measured usage."""
    roots = {e.session: e for e in reviews}
    result = []
    for event in events:
        root = roots.get(event.session)
        if root is None:
            result.append(event)
        elif event.origin_session != event.session:
            result.append(event._replace(group=CI, review=root.review, label=root.label, event_id=root.event_id))
    return result


def _load(provider: str, account: str, homes: list[str], since: float, cache_dir: Path,
          extra: Extra | None = None) -> Loaded:
    """The account's events, notices and problems; a reader failure is ``None`` with the failure as its only
    notice."""
    try:
        if provider == "codex":
            events, notices = codex_events(homes, since, cache_dir)
            reviews, said, problems = extra(account, since, homes) if extra is not None else ([], [], [])
            events = charge_review_children(events, reviews)
            reviews = [e for e in reviews if e.at >= since]  # old roots supply identity, never current-window charges
            unknown = [e for e in events if e.group == "unknown"]
            if unknown:
                problems.append("interactive classification UNKNOWN for some rollout sessions")
            return events + reviews, notices + said, problems
        if provider == "grok":
            return [event for home in homes for event in grok_events(home, since)], [], []
        raise ValueError(f"no transcript reader for provider {provider!r}")
    except (OSError, ValueError) as exc:
        return None, [f"{type(exc).__name__}: {exc}"], []


def _flag(row: dict, share: dict, notices: list[str], problems: tuple[str, ...] | list[str] = ()) -> None:
    """Any UNKNOWN share, or any review-accounting PROBLEM, marks the row incomplete with its reason, which the
    CLI names on stderr before exiting 2: partial accounting never reads as success (hstack#3459 review). A
    rebuilt cache is only a notice, since nothing was lost."""
    reasons = sorted({part["reason"] for part in share.values() if part["estimate"] is None})
    if reasons or problems:
        row["incomplete"] = True
    extra = [f"share burn UNKNOWN: {reason}" for reason in reasons] + [n for n in notices if n not in reasons]
    extra += [f"review accounting INCOMPLETE: {'; '.join(problems)}"] if problems else []
    row["note"] = "; ".join(part for part in [row["note"], *extra] if part)


def apply(rows: list[dict], homes: dict[tuple[str, str], list[str]], cache_dir: Path, now: float,
          extra: Extra | None = None) -> None:
    """Put the share burn in each server row's 1h/3h; a history bound already there moves to ``<h>h_measured``."""
    loaded: dict[tuple[str, str], Loaded] = {}
    for row in rows:
        start, account = row.get("window_start"), (row["provider"], row["account"])
        if row["kind"] != SERVER or row["used_percent"] is None or account not in homes:
            continue
        if start is None:  # a transcript-backed reading with no window start is flagged, never skipped (#3452)
            _flag(row, {"1h": dict(estimate=None, reason=f"no window start: the server omitted "
                                                         f"{row.get('missing') or 'its window metadata'}")}, [])
            continue
        if account not in loaded:
            earliest = min(r["window_start"] for r in rows if (r["provider"], r["account"]) == account
                           and r.get("window_start") is not None)
            loaded[account] = _load(row["provider"], row["account"], homes[account], earliest, cache_dir, extra)
        found, notices, problems = loaded[account]
        share = (share_burn(row["used_percent"], start, now, found) if found is not None else
                 {f"{h}h": dict(method="share", verdict="UNKNOWN", estimate=None, reason=notices[0]) for h in HOURS})
        _flag(row, share, notices, problems)
        burn = row.setdefault("burn", {})
        for key, part in share.items():
            if key in burn:
                burn[f"{key}_measured"] = burn[key]
            burn[key] = part
