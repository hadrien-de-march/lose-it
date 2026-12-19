"""The Codex side of the AI meters: what the Codex CLI's own session logs hold (plan row 7).

Read-only and content-free. A Codex CLI session appends to ``$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl``
(``~/.codex`` without the variable). Read on Codex CLI logs of 2026-12-01, the fields this meter uses:

* ``session_meta``: ``payload.id``, ``payload.cwd`` (the session's working directory, which gives its repo) and
  ``payload.source`` / ``payload.originator`` (interactive, exec or subagent);
* ``turn_context``: ``payload.model``;
* ``event_msg`` of type ``token_count``: ``payload.info.total_token_usage`` (cumulative input, cached input and
  output tokens) and ``payload.rate_limits.primary|secondary`` with ``used_percent``, ``window_minutes`` and
  ``resets_at``: the server's own reading, the WEEKLY one when ``window_minutes`` is 10080.

They are parsed by ``codex_usage_burn_remote.Reader``, the canonical rollout reader (cumulative counters as
deltas, repeated totals and replayed snapshots dropped), never a second parser. No message, credential or
credit balance is read. The reader keeps the FIRST time each reading value was seen; this one also keeps when
a weekly reading was last seen, so a limit sitting at one value for hours of activity does not read as stale.

A token's weight is ``ai_usage_share.CODEX_WEIGHTS`` (the OpenAI API price ratios, UNVALIDATED as the plan's
own: they only shape how one conversion is split between sessions of different token mixes). An ephemeral
``codex exec --ephemeral`` run leaves no rollout: its tokens are in no session's rate, and its cost, like any
other host's, is in the weekly readings.
"""
from __future__ import annotations

import functools
import os
from pathlib import Path

import codex_usage_burn_remote as remote
from actor_resources_meters import Event, Logs, Reading
from ai_usage_share import CODEX_WEIGHTS

WEIGHT_UNIT = "weighted tokens (input 1, cached input 0.1, output 8)"
MISSING = ("a Codex CLI session logs one with every token_count record (rate_limits, window_minutes 10080), so "
           "any Codex session on this host supplies them")


class LastSeenReader(remote.Reader):
    """The canonical reader, also keeping when a weekly reading was last seen in any record."""

    last_seen: float | None = None

    def take_readings(self, payload: dict[str, object], at: float, where: str) -> None:
        if remote.weekly(payload, at, where):
            self.last_seen = at if self.last_seen is None else max(self.last_seen, at)
        super().take_readings(payload, at, where)


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()


def scan(root: Path, since: float) -> tuple[LastSeenReader, list[str]]:
    """(the reader after every rollout touched since ``since``, the directories that could not be listed)."""
    reader, errors = LastSeenReader(since), []
    for folder, dirs, names in os.walk(root, onerror=errors.append):
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(folder, name)
            if name.startswith("rollout-") and name.endswith(".jsonl") and os.stat(path).st_mtime >= since - 60:
                reader.read_file(path)
    return reader, [str(error) for error in errors]


def events_of(rows: list[dict[str, object]]) -> tuple[Event, ...]:
    """One usage event per counted token delta, with its session's working directory and kind."""
    events = []
    for row in rows:
        spent = {name: float(str(row[name])) for name in ("input", "cache_read", "output")}
        weight = sum(spent[name] * CODEX_WEIGHTS[name] for name in spent)
        events.append(Event(float(str(row["at"])), str(row["session"]), str(row.get("cwd") or ""), weight,
                            int(sum(spent.values())), str(row.get("kind") or "")))
    return tuple(events)


def read(since: float, home: Path | None = None) -> Logs:
    """The weekly readings and usage events the rollouts hold since ``since``, or the problem that hides them."""
    root = (home or codex_home()) / "sessions"
    logs = functools.partial(Logs, f"{root} (rollout-*.jsonl, token_count records)",
                             f"{root} (rate_limits of the same records)", WEIGHT_UNIT, MISSING)
    if not root.is_dir():
        return logs(problem=f"no Codex session log directory at {root} (CODEX_HOME/sessions): the Codex CLI "
                            f"writes its rollouts there, and one session on this host would create it")
    try:
        reader, unlisted = scan(root, since)
    except OSError as exc:
        return logs(problem=f"the Codex rollouts under {root} could not be read: {exc}")
    found = reader.output()
    if unlisted:
        return logs(problem=f"the Codex rollouts under {root} could not be listed: {unlisted[0]}")
    if found["malformed"]:
        return logs(problem=f"{found['malformed']} Codex rollout record(s) could not be counted, first at "
                            f"{found['malformed_at'][0]}")
    readings = tuple(Reading(point["at"], float(point["used_percent"]), float(point["resets_at"]))
                     for point in found["readings"] if point["at"] >= since)
    return logs(readings=readings, events=events_of(found["rows"]), confirmed_at=reader.last_seen)
