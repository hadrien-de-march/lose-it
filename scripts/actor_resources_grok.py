"""The Grok side of the AI meters: what Grok sessions record locally, and what they do not (plan row 7).

Read-only and content-free. The Grok CLI keeps one directory per session,
``$GROK_HOME/sessions/<percent-encoded working directory>/<session id>/`` (``~/.grok`` without the variable; a
launcher such as ``grok-safe.sh`` only sets guards and starts ``grok``: it writes no record of its own). Read on
Grok CLI logs of 2026-12-01, the fields this meter uses, all in ``updates.jsonl``:

* each line's ``timestamp`` (epoch seconds);
* the ``turn_completed`` update's ``usage.totalTokens`` and ``usage.costUsdTicks``: the tokens of the turn and
  xAI's own cost of it, which is the weight here, so no price is assumed.

The session's working directory is its parent directory's name, decoded; that gives its repo. No message, prompt
or credential is read.

What Grok does NOT record locally is a limit reading: no file under ``$GROK_HOME`` holds the weekly percent. It
exists only as the server's ``_x.ai/billing`` answer, which ``ai_usage.py now`` reads and appends to hstack's
readings history (``ai_usage_common.history_path``). Those rows are the weekly readings here. Without enough of
them the Grok cells read UNMEASURED with their measured token rate, naming that command.
"""
from __future__ import annotations

import functools
import json
import os
import urllib.parse
from pathlib import Path

import ai_usage_history
from actor_resources_meters import LOOKBACK_DAYS, Event, Logs, Reading
from ai_usage_common import history_path
from claude_usage_burn_model import BurnError

LOG_NAME = "updates.jsonl"
WEIGHT_UNIT = "costUsdTicks (xAI's own cost of each turn)"
_NUMBERS = ("timestamp", "costUsdTicks", "totalTokens")


class MixedAccounts(ValueError):
    """The history holds Grok weekly readings of several accounts, which no session log can be matched to."""


def grok_home() -> Path:
    return Path(os.environ.get("GROK_HOME") or "~/.grok").expanduser()


def session_logs(root: Path, since: float) -> list[tuple[Path, str]]:
    """(``updates.jsonl``, working directory) of every session touched since ``since``."""
    found = []
    for folder in sorted(os.scandir(root), key=lambda entry: entry.name):
        if not folder.is_dir():
            continue
        for session in sorted(os.scandir(folder.path), key=lambda entry: entry.name):
            log = Path(session.path, LOG_NAME)
            if session.is_dir() and log.is_file() and log.stat().st_mtime >= since - 60:
                found.append((log, urllib.parse.unquote(folder.name)))
    return found


def _object(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{what} is a {type(value).__name__}, not an object")
    return value


def turn(raw: bytes) -> tuple[float, float, int] | None:
    """(epoch seconds, costUsdTicks, total tokens) of a ``turn_completed`` line; ``None`` for any other line."""
    line = _object(json.loads(raw), "line")
    update = _object(_object(line.get("params"), "params").get("update"), "params.update")
    if update.get("sessionUpdate") != "turn_completed":
        return None  # the substring prefilter also matches a line that only mentions the word
    usage = _object(update.get("usage"), "turn_completed usage")
    values = [line.get("timestamp"), usage.get("costUsdTicks"), usage.get("totalTokens")]
    for name, value in zip(_NUMBERS, values, strict=True):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"turn_completed {name} {value!r} is not a non-negative number")
    return float(values[0]), float(values[1]), int(values[2])


def turns(path: Path, cwd: str, since: float) -> list[Event]:
    """The completed turns of one session since ``since``. A LAST line with no newline that does not decode is a
    line still being written; any other unreadable ``turn_completed`` line, a complete JSON last line with invalid
    usage included, is refused, naming it."""
    events = []
    with open(path, "rb") as handle:
        for number, raw in enumerate(handle, 1):
            if b'"turn_completed"' not in raw:
                continue
            try:
                found = turn(raw)
            except (ValueError, TypeError) as exc:
                torn = isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError))
                if torn and not raw.endswith(b"\n"):
                    continue
                raise ValueError(f"{path}:{number}: unreadable turn_completed line ({exc})") from exc
            if found is not None and found[0] >= since:
                events.append(Event(found[0], path.parent.name, cwd, found[1], found[2]))
    return events


def weekly_readings(history: Path, since: float, *, now: float | None = None) -> tuple[Reading, ...]:
    """The Grok weekly readings ``ai_usage.py now`` recorded since ``since`` and, given ``now``, no later than it;
    none when it never ran.

    A Grok session log names no account, so rows of several accounts cannot be told apart: they are refused
    (``MixedAccounts`` naming the history and the accounts), never mixed and never picked by recency. A row logged
    after the sample time ``now`` is dropped BEFORE the accounts are counted (hstack#5622)."""
    rows = [row for row in ai_usage_history.load(history)
            if row["provider"] == "grok" and row["window"] == "weekly" and row["at"] >= since
            and (now is None or row["at"] <= now)]
    accounts = sorted({str(row["account"]) for row in rows})
    if len(accounts) > 1:
        raise MixedAccounts(f"{history} holds Grok weekly readings of {len(accounts)} accounts {accounts!r} over "
                            f"the scanned days, and a Grok session log names no account: no reading can be matched "
                            f"to the sessions")
    return tuple(Reading(row["at"], row["used_percent"], float(row["resets_at"])) for row in rows)


def read(since: float, home: Path | None = None, history: Path | None = None, *, now: float | None = None) -> Logs:
    """The usage events of the Grok sessions since ``since`` and the recorded weekly readings since ``since``, or
    since ``LOOKBACK_DAYS`` before ``now`` when that is later (the readings ``build`` keeps), or the problem."""
    root = (home or grok_home()) / "sessions"
    history = history or history_path()
    missing = (f"the Grok CLI logs no limit reading of its own; `python3 scripts/ai_usage.py now` reads the "
               f"server's weekly percent (grok agent stdio, _x.ai/billing) and appends it to {history}: run on a "
               f"schedule, it keeps the Grok cells measured")
    logs = functools.partial(Logs, f"{root} (*/*/{LOG_NAME}, turn_completed usage)",
                             f"{history} (grok weekly rows written by ai_usage.py now)", WEIGHT_UNIT, missing)
    if not root.is_dir():
        return logs(problem=f"no Grok session log directory at {root} (GROK_HOME/sessions): the Grok CLI writes "
                            f"its session records there, and one session on this host would create it")
    try:
        events = tuple(event for log, cwd in session_logs(root, since) for event in turns(log, cwd, since))
        readings_since = since if now is None else max(since, now - LOOKBACK_DAYS * 86400)
        readings = weekly_readings(history, readings_since, now=now)
    except MixedAccounts as exc:  # the usage stands: its token rates are still measured
        return logs(events=events, readings_problem=str(exc))
    except (OSError, ValueError, BurnError) as exc:
        return logs(problem=f"the Grok records could not be read: {exc}")
    return logs(readings=readings, events=events)
