"""The ``Waits:`` line of a subagent brief: foreground chunks, never Monitor (2026-12-07; retro F20261122-90d587).

The finding F20261122-90d587 (#21489) asked for ONE wait per phase with no interim stop, because every stop of an agent
wakes the main thread (41 interim wakes against 10 results on 2026-11-20). The brief line it set,
``Waits: ONE Monitor until-loop per phase on <exit condition>; no interim stop``, told SUBAGENTS to wait under Monitor.
On 2026-12-07 at least 13 subagents of Execution and Platform died with "Agent stalled: no progress for 600s": each had
started a long command under Monitor or in the background and ended its turn, and nothing wakes a subagent from its own
background wait. A foreground Bash call is itself moved to the background after about 180 s, and a bare ``sleep`` is
blocked. So a subagent waits in FOREGROUND calls of at most 150 s each, repeated until the outcome, and never ends its
turn while the command runs; that still is one wait per phase with no interim stop, the finding's intent. The main
session's rule (one wait per phase, the managed agent rules, launch sizing) is unchanged.

``scripts/brief_lint.py`` calls :func:`waits_defect` on the brief's ``Waits:`` value. A value that names Monitor, the
retired line included, is refused with the line to paste (the retired line's exit condition carried over), so every
existing brief has its migration printed in the refusal.
"""

from __future__ import annotations

import re

#: The retired grammar; its exit condition is carried into the line the refusal prints.
RETIRED = re.compile(r"ONE Monitor until-loop per phase on (?P<cond>.+?); no interim stop(?:: .*)?")
MONITOR = re.compile(r"\bmonitor\b", re.IGNORECASE)  # the tool's name, any case; "monitoring" is not it
LINE = "Waits: foreground chunks of at most 150 s on {cond}; never end the turn while it runs"
RECIPE = (
    "start a long command with run_in_background writing a log, then wait in foreground Bash calls of at most 150 s "
    "each, e.g. `for i in $(seq 1 9); do grep -qE '<end markers>' <log> && break; "
    "perl -e 'select(undef,undef,undef,14)'; done`, repeated until the log ends"
)


def replacement(value: str) -> str:
    """The ``Waits:`` line to paste for ``value``: the retired line's exit condition when it has one without Monitor."""
    retired = RETIRED.fullmatch(value)
    cond = retired.group("cond") if retired is not None else ""
    return LINE.format(cond=cond if cond and MONITOR.search(cond) is None else "<exit condition>")


def waits_defect(value: str, grammar: re.Pattern[str]) -> str | None:
    """The defect of a ``Waits:`` value, naming the line to paste; None when it matches ``grammar`` without Monitor."""
    if MONITOR.search(value) is not None:
        why = (
            "waits under Monitor, which a subagent does not survive (it ends its turn and the 600 s stall watchdog "
            "kills it, 2026-12-07)"
        )
    elif grammar.fullmatch(value) is None:
        why = "does not match its grammar (scripts/brief_lint.py)"
    else:
        return None
    return (
        f"`Waits: {value[:80]}` {why} (F20261122-90d587); paste instead: `{replacement(value)}`, "
        f"and the agent waits as the line says: {RECIPE}"
    )
