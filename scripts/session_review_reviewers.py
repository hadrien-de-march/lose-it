"""Which server reviewers may answer a second look now, read from their own weekly meters before a model is started.

The review script asks the same two programs before it calls a reviewer: Codex only with more than 5 % of its week left,
Grok only while more than 30 % stays free. Neither starts a model. A reviewer whose meter gives no reading is left out:
the review script would ask Grok all the same when nobody else answers, and a second look is not worth that. An earlier
reading that stands in for one that failed now is none either.
Python 3.8 and the standard library only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from grok_weekly_headroom import FRESH_SECONDS

#: Never Claude, which reviewed for the session already, and never an API key.
SERVER_REVIEWERS = ("codex", "grok")
#: Longer than either program's own time limit.
SECONDS, SAID_CHARS = 60, 160


def _reported(code: int, said: str) -> tuple[int, str]:
    """What the JSON report of Grok's meter says. When the meter gets no reading it lets the last good one decide, for
    hours; that one is older than any it uses unasked. What else it notes goes to the log: the reading holds."""
    try:
        report = json.loads(said)
        summary, age = str(report["summary"]), int(report["age_seconds"])
    except (KeyError, TypeError, ValueError):
        return (code, said) if code else (-1, f"its report cannot be read: {said}")
    note = str(report.get("note") or "")
    if code == 0 and age >= FRESH_SECONDS:
        return -1, note or summary
    if note:
        print(f"Grok's weekly meter: {note}", file=sys.stderr)
    return code, summary


def run_meter(argv: Sequence[str]) -> tuple[int, str]:
    """The exit code of one meter and what it said; -1 when it did not run to its end."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False, timeout=SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, f"its meter did not run to its end ({type(error).__name__})"
    said = " ".join((done.stdout or done.stderr).split())
    return _reported(done.returncode, said) if argv[-1] == "json" else (done.returncode, said)


def meters(folder: Path) -> dict[str, list[str]]:
    """The command that reads each reviewer's week on this machine; it exits 0 when the reviewer may be used."""
    codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    codex, grok = (str(folder / f"{name}_weekly_headroom.py") for name in SERVER_REVIEWERS)
    return {"codex": [sys.executable, codex, "--codex-home", codex_home, "--format", "summary"],
            "grok": [sys.executable, grok, "--format", "json"]}


def answering(folder: Path, disabled: str = "",
              ran: Callable[[Sequence[str]], tuple[int, str]] = run_meter) -> tuple[list[str], str]:
    """The reviewers that may be asked, in order, and why each other one may not. *disabled*: the names that the
    repository took out of its reviews (``AGENT_REVIEW_DISABLED_REVIEWERS``)."""
    may, why, out = [], [], set(re.split(r"[\s,]+", disabled))
    for name, argv in meters(folder).items():
        if name in out:
            why.append(f"{name}: switched off for this repository")
            continue
        code, said = ran(argv)
        if code == 0:
            may.append(name)
        else:
            why.append(f"{name}: {said[:SAID_CHARS] or f'its meter ended with status {code}'}")
    return may, "; ".join(why)
