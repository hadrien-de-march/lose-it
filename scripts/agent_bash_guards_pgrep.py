"""Pgrep guard (hstack#4842): refuse a ``pgrep -f`` whose pattern matches the command it runs in.

The Bash tool runs each command as ``zsh -c '<the whole command>'``, so that shell's argv holds the pattern text, and
``pgrep -f`` matches full command lines. macOS ``pgrep`` skips its own ancestors, so a lone waiter works, but any OTHER
process holding the same text matches, above all a twin waiter: two copies of
``until ! pgrep -f 'pr-push.sh -u origin'; do sleep 5; done`` each see the other and neither ever exits. A consumer
measured 38 such subagent waiters still "running" days later (2026-11-21 to 11-24). Bracketing one character
(``pgrep -f '[p]r-push.sh'``) keeps matching the target process but no longer the text ``[p]r-push.sh``.

The check is exact: the pattern, after the ``VAR=value`` assignments made in the same command are substituted, is
compiled as a regular expression and searched in the command text. An unresolvable ``$VAR``, a command substitution
or a pattern Python cannot compile passes: there is nothing to prove.

``-x`` (``--exact``, hstack#5109) makes the pattern match a WHOLE command line, and the shell running this command has
more on its line than the command text (at least ``<shell> -c``). So an exact pattern is refused only when it fully
matches the command text with a shell prefix in front (``.*pytest.*`` does; ``pytest`` does not), never on a mere
search hit, which refused ``pgrep -fx pytest`` although it can only match a process whose whole line is ``pytest``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence

from agent_bash_guards_shell import Simple

OVERRIDE_KEY = "Pgrep pattern override:"
# pgrep options that take a separate value (procps and BSD/macOS pgrep).
_OPTIONS_WITH_VALUE = frozenset({"-d", "-F", "-g", "-G", "-P", "-s", "-t", "-u", "-U", "-J", "-M", "-N",
                                 "--delimiter", "--pidfile", "--pgroup", "--group", "--parent", "--session",
                                 "--terminal", "--euid", "--uid", "--ns", "--nslist"})
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
#: The ``<shell> -c`` prefixes an exact pattern is tried behind: one full match means a shell running the command, or a
#: twin of it, can match (hstack#5109).
_SHELL_PREFIXES = ("", "zsh -c ", "/bin/zsh -c ", "bash -c ", "/bin/bash -c ", "sh -c ", "/bin/sh -c ")
_ASSIGNED = re.compile(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=('[^']*'|\"[^\"$`]*\"|[^\s;&|)]+)")


def assignments(command: str) -> dict[str, str]:
    """Literal ``NAME=value`` assignments made anywhere in the command (the last one wins)."""
    found: dict[str, str] = {}
    for match in _ASSIGNED.finditer(command):
        value = match.group(2)
        if value[:1] in "'\"":
            value = value[1:-1]
        found[match.group(1)] = value
    return found


def _flag(option: str, long: str, short: str) -> bool:
    return option == long or (not option.startswith("--") and short in option[1:])


def full_match_options(words: Sequence[str]) -> tuple[str, bool] | None:
    """(pattern, exact) of a ``pgrep`` that matches full command lines (``-f`` / ``--full``), else None; ``exact``
    is ``-x`` / ``--exact`` (hstack#5109)."""
    if os.path.basename(words[0]) != "pgrep":
        return None
    full, exact, i = False, False, 1
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        option = words[i]
        if option == "--":
            i += 1
            break
        full, exact = full or _flag(option, "--full", "f"), exact or _flag(option, "--exact", "x")
        i += 2 if option in _OPTIONS_WITH_VALUE else 1
    return (words[i], exact) if full and i < len(words) else None



def _resolved(raw: str, assigned: Mapping[str, str]) -> str | None:
    """``raw`` with every ``$VAR`` substituted, or None when one is unknown or a substitution remains."""
    unknown = False

    def substitute(match: re.Match[str]) -> str:
        nonlocal unknown
        name = match.group(1) or match.group(2)
        if name not in assigned:
            unknown = True
            return ""
        return assigned[name]

    resolved = _VARIABLE.sub(substitute, raw)
    return None if unknown or "$(" in resolved or "`" in resolved else resolved


def bracketed(pattern: str) -> str:
    """The pattern with its first alphanumeric character bracketed: ``pr-push.sh`` -> ``[p]r-push.sh``."""
    for i, ch in enumerate(pattern):
        if ch.isalnum():
            return f"{pattern[:i]}[{ch}]{pattern[i + 1:]}"
    return pattern


def _self_match(pattern: str, command: str, exact: bool) -> re.Match[str] | None:
    """Where ``pattern`` matches this command's own line: anywhere in it, or, under ``-x``, a whole shell line."""
    if not exact:
        return re.search(pattern, command)
    for prefix in _SHELL_PREFIXES:
        hit = re.fullmatch(pattern, prefix + command)
        if hit is not None:
            return hit
    return None


def refusal(cmd: Simple, command: str) -> str | None:
    """Why this simple command's ``pgrep -f`` pattern matches the whole command's own text, or None."""
    found = full_match_options(cmd.words)
    if found is None:
        return None
    raw, exact = found
    pattern = _resolved(raw, assignments(command))
    if not pattern:
        return None
    try:
        hit = _self_match(pattern, command, exact)
    except re.error:
        return None
    if hit is None:
        return None
    return (f"`pgrep -f {raw}`: the Bash tool runs this command as `zsh -c '<the command>'`, so the pattern "
            f"{pattern!r} matches this command's own text (it matched {hit.group(0)!r}); a twin of this waiter, or "
            "any shell quoting it, keeps it waiting forever, and two twins deadlock each other (38 waiters were stuck "
            f"on 2026-11-24). Bracket one character, e.g. `pgrep -f '{bracketed(pattern)}'`, or wait on a PID "
            "(`while kill -0 \"$PID\"; do ...`) or on a result file. A deliberate exception: a line "
            f"`{OVERRIDE_KEY} <reason>` in the Bash call's description (logged).")
