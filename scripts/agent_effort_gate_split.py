#!/usr/bin/env python3
"""The pool-split state reader of ``agent_effort_gate.py`` (hstack#4508, #4523), moved out of the gate to keep it under
the 400-line file cap when the runway guard was added. The gate keeps ``read_split`` as a thin wrapper and owns the
constants (``scripts/claude_usage_burn_split.py`` writes the state and tests/test_pool_split_constants_parity.py pins
them), so the two ages arrive as arguments."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

PREFIX = "hstack/agent-effort-gate"


def split_age(entry: object, now: float, skew: float) -> float:
    """Seconds since ``entry``'s window end; ``ValueError`` names what is malformed. ``skew`` is how far ahead of the
    hook's clock a window end may sit (two hosts' clocks drift) before it is corrupt."""
    if not isinstance(entry, dict) or not isinstance(entry.get("window_end"), str):
        raise ValueError("an entry is not an object with a `window_end` string")
    text = str(entry["window_end"])
    end = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)  # Python < 3.11 lacks "Z"
    if end.tzinfo is None:
        raise ValueError(f"`window_end` {entry['window_end']!r} has no time zone")
    age = now - end.timestamp()
    if age < -skew:
        raise ValueError(f"`window_end` {entry['window_end']!r} is in the future")
    return age


def read_split(path: Path, session: object, now: float, max_age: float,
               skew: float) -> tuple[dict[str, object] | None, str]:
    """The freshest usable split (this session's own first, then the average) and a stderr note for a bad file: a
    missing or stale file is no measurement, ``(None, "")``; a corrupt or unreadable one is ``(None, note)``. Each entry
    is judged on its own (hstack#4523): a malformed session entry is noted and the average still counts."""
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"expected a JSON object, got {type(payload).__name__}")
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError) as error:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        return None, f"{PREFIX}: pool split state {path} is unreadable ({error}); no pool-split warning."
    sessions: object = payload.get("sessions")
    own = sessions.get(session) if isinstance(sessions, dict) and isinstance(session, str) else None
    notes: list[str] = []
    for label, entry in (("session", own), ("average", payload.get("average"))):
        try:
            fresh = entry is not None and split_age(entry, now, skew) <= max_age
        except ValueError as error:
            notes.append(f"{PREFIX}: pool split state {path}: its {label} entry is ignored ({error}).")
            continue
        if fresh and isinstance(entry, dict):
            return {str(key): value for key, value in entry.items()}, " ".join(notes)
    return None, " ".join(notes)
