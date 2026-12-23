"""The ``Waits:`` line of a subagent brief: two exact forms, never Monitor (2026-12-07; retro F20261122-90d587).

The finding F20261122-90d587 (#21489) asked for ONE wait per phase with no interim stop, because every stop of an agent
wakes the main thread (41 interim wakes against 10 results on 2026-11-20). The brief line it set,
``Waits: ONE Monitor until-loop per phase on <exit condition>; no interim stop``, told SUBAGENTS to wait under Monitor.
On 2026-12-07 at least 13 subagents of Execution and Platform died with "Agent stalled: no progress for 600s": each had
started a long command under Monitor or in the background and ended its turn, and nothing wakes a subagent from its own
background wait. A foreground Bash call is itself moved to the background after about 180 s, and a bare ``sleep`` is
blocked. So a subagent waits in FOREGROUND calls of at most 150 s each, repeated until the outcome, and never ends its
turn while the command runs; that still is one wait per phase with no interim stop, the finding's intent. The main
session's rule (one wait per phase, the managed agent rules, launch sizing) is unchanged.

Since #7130 and #7139 the SubagentStop hook ``scripts/subagent_stop_wait.py`` holds a subagent's stop and wakes it when
its own background command ends, or after about 540 s while it still runs. Where that hook is registered, a second form
(``HOOK_LINE``) is accepted too: one background command, then the end of the turn, instead of a paid context re-read per
150 s chunk. :func:`stop_hook_gap` says why the hook would not wake the subagent; any doubt leaves the foreground form.

``scripts/brief_lint.py`` calls :func:`waits_defect` on the brief's ``Waits:`` value. A value that names Monitor, the
retired line included, is refused with the line to paste (the retired line's exit condition carried over), so every
existing brief has its migration printed in the refusal.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

#: The retired grammar; its exit condition is carried into the line the refusal prints.
RETIRED = re.compile(r"ONE Monitor until-loop per phase on (?P<cond>.+?); no interim stop(?:: .*)?")
MONITOR = re.compile(r"\bmonitor\b", re.IGNORECASE)  # the tool's name, any case; "monitoring" is not it
LINE = "Waits: foreground chunks of at most 150 s on {cond}; never end the turn while it runs"
HOOK_LINE = ("Waits: one background command that exits on {cond} or by {deadline}; "
             "end the turn on it, the stop hook wakes me")
_TEXT = r"\S(?:.{0,400}\S)?"  # brief_lint.py's bounded single-line value
HOOK_FORM = re.compile(rf"one background command that exits on {_TEXT} or by {_TEXT}; "
                       r"end the turn on it, the stop hook wakes me")
HOOK_SCRIPTS = ("subagent_stop_wait.py", "subagent_stop_tasks.py")  # the registered hook and the reader it imports
#: A command that RUNS the hook, as the managed settings write it. One that only names the script (an echo, a comment)
#: is no registration; an unknown wording reads as no hook, and the foreground form always works. The whole command is
#: matched from its first word, with no ``#`` or ``'`` in it, so a commented or quoted copy never passes.
RUNS_HOOK = re.compile(r"""repo_root="\$\{[A-Z][A-Z0-9_]*:-\}"; (?:[^#'\n]*; )?"""
                       rf"""hook="\$repo_root/scripts/{re.escape(HOOK_SCRIPTS[0])}"; (?:[^#'\n]*; )?"""
                       r"""python3 -I "\$hook"(?:; [^#'\n]*)?""")
HOOK_OFF_ENV = "HSTACK_SUBAGENT_STOP_WAIT"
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


def hook_commands(settings: Path) -> list[str]:
    """The SubagentStop commands ``settings`` registers for EVERY agent type (a matcher would leave some unwoken)."""
    config = json.loads(settings.read_text(encoding="utf-8"))
    groups = config["hooks"].get("SubagentStop", [])
    return [str(hook.get("command", "")) for group in groups if group.get("matcher") in (None, "", "*")
            for hook in group["hooks"] if hook.get("type") == "command"]


def stop_hook_gap(root: Path) -> str | None:
    """Why the stop hook would not wake a subagent launched from ``root``; None when it is registered and present.

    The settings are the session's project's (``$CLAUDE_PROJECT_DIR``, else ``root``); the registered command runs the
    scripts of ``root``. Settings that cannot be read count as no hook: the foreground form always works."""
    if os.environ.get(HOOK_OFF_ENV, "").lower() == "off":
        return f"${HOOK_OFF_ENV} is off"
    settings = Path(os.environ.get("CLAUDE_PROJECT_DIR") or root) / ".claude" / "settings.json"
    try:
        commands = hook_commands(settings)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return f"the hooks of {settings} cannot be read ({type(error).__name__}: {error})"
    if not any(RUNS_HOOK.fullmatch(command) for command in commands):
        return f"{settings} registers no SubagentStop hook scripts/{HOOK_SCRIPTS[0]}"
    absent = [name for name in HOOK_SCRIPTS if not (root / "scripts" / name).is_file()]
    return f"{root / 'scripts' / absent[0]} is missing" if absent else None


def waits_defect(value: str, grammar: re.Pattern[str], root: Path | None = None) -> str | None:
    """The defect of a ``Waits:`` value, naming the lines to paste; None when it is one of the two forms, without
    Monitor. ``grammar`` is the foreground form; the stop-hook form passes only where ``root`` registers the hook."""
    if MONITOR.search(value) is not None:
        why = (
            "waits under Monitor, which a subagent does not survive (it ends its turn and the 600 s stall watchdog "
            "kills it, 2026-12-07)"
        )
    elif grammar.fullmatch(value) is not None:
        return None
    elif HOOK_FORM.fullmatch(value) is not None:
        gap = stop_hook_gap(root or Path(__file__).resolve().parents[1])
        if gap is None:
            return None
        why = f"needs the SubagentStop hook, and here nothing would wake the agent: {gap}"
    else:
        why = "does not match its grammar (scripts/brief_lint.py)"
    hook_line = HOOK_LINE.format(cond="<exit condition>", deadline="<deadline>")
    return (
        f"`Waits: {value[:80]}` {why} (F20261122-90d587); paste instead: `{replacement(value)}`, "
        f"and the agent waits as the line says: {RECIPE}. Only where the SubagentStop hook "
        f"scripts/{HOOK_SCRIPTS[0]} is registered, this line passes too: `{hook_line}`"
    )
