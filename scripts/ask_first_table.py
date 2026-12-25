"""The table of the ask-first rules (``ask_first.py``): the rows hstack ships (``ask_first_rules.json``), the rows a
repository adds and the kinds it turns off (``agent_hooks.ask_first`` of ``.hstack.yaml``, rendered into
``agent_bash_guards.json``).

A row names its ``kind``, the ``tools`` it reads, how it matches and the three lines of the question. It matches by a
pattern on the command from its first word (``command``, minus ``unless``), or by a named ``check`` of
``ask_first_checks``; a row of a connector tool with neither matches every call of the tool. ``words`` are the plain
words without which a shell command is not read at all.

Two kinds do not ask, and only shipped rows have them: a match of ``refuse`` is refused, and its row says what to do
instead; a match of ``report`` runs, and ``ask_first_report.py`` tells the user after it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

SHIPPED, CONFIG = "ask_first_rules.json", "agent_bash_guards.json"
REFUSED, REPORTED = "refuse", "report"
KINDS = ("guards", "delete", "pay", "send", REFUSED, REPORTED)
# What an entry that cannot be used raises; `re` answers a huge repeat or a deep nesting with the last two.
_UNUSABLE = (KeyError, TypeError, ValueError, AttributeError, re.error, OverflowError, RecursionError)
Read = TypeVar("Read")


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    tools: tuple[re.Pattern[str], ...]
    changes: str
    worst: str
    undo: str
    words: tuple[str, ...] = ()
    command: re.Pattern[str] | None = None
    unless: re.Pattern[str] | None = None
    check: str = ""
    #: What to do instead, of a refused command.
    instead: str = ""


@dataclass(frozen=True)
class Production:
    """What the repository declares as production; empty, no rule about production matches."""

    servers: tuple[str, ...] = ()
    databases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Table:
    rules: tuple[Rule, ...]
    #: The private folders the repository declares: any delete in them is asked.
    folders: tuple[str, ...] = ()
    #: What of the repository's own configuration could not be used, for the session to read.
    note: str = ""
    production: Production = Production()


def _rule(row: dict[str, object]) -> Rule:
    tools = row["tools"]
    if not isinstance(tools, list) or not tools or not all(isinstance(tool, str) for tool in tools):
        raise ValueError("`tools` must be a list of tool names")
    words, command, unless = row.get("words") or [], row.get("command"), row.get("unless")
    if not isinstance(words, list):
        raise ValueError("`words` must be a list")
    return Rule(str(row["id"]), str(row["kind"]), tuple(re.compile(tool) for tool in tools),
                str(row["changes"]), str(row["worst"]), str(row["undo"]), tuple(map(str, words)),
                re.compile(str(command), re.DOTALL) if command else None,
                re.compile(str(unless)) if unless else None, str(row.get("check") or ""),
                str(row.get("instead") or ""))


def _mapping(row: object) -> dict[str, object]:
    if not isinstance(row, dict):
        raise ValueError("is not a mapping")
    return row


def _own_rule(row: object) -> Rule:
    """A row of the repository. What would make it silent, or fail while a call is judged, is refused here."""
    rule = _rule(_mapping(row))
    if rule.check or rule.kind in (REFUSED, REPORTED):
        raise ValueError(f"`check` and the kinds `{REFUSED}` and `{REPORTED}` are for the shipped rules")
    if any(tool.fullmatch("Bash") for tool in rule.tools) and not (rule.command and rule.words):
        raise ValueError("a rule on `Bash` needs `command` and `words`")
    return rule


def _kind_off(row: object) -> str:
    one = _mapping(row)
    if one["kind"] not in KINDS or not str(one.get("reason") or "").strip():
        raise ValueError(f"needs a `kind` of {', '.join(KINDS)} and a `reason`")
    return str(one["kind"])


def _named(one: object) -> str:
    if not isinstance(one, str) or not one.strip():
        raise ValueError("is not a name")
    return one


def _production(own: dict[str, object], faults: list[str]) -> Production:
    block = own.get("production", {})
    if not isinstance(block, dict):
        faults.append("all of `production` (not a mapping)")
        return Production()
    return Production(tuple(_usable(block, "servers", _named, faults)),
                      tuple(_usable(block, "databases", _named, faults)))


def _usable(  # noqa: UP047 -- a hook runs on the python3 of the host, which may not read `def f[T]`
        own: dict[str, object], name: str, read: Callable[[object], Read], faults: list[str]) -> list[Read]:
    """The entries of one list of the block, each read alone: one that cannot be used is left out and named."""
    entries, found = own.get(name, []), []
    if not isinstance(entries, list):
        faults.append(f"all of `{name}` (not a list)")
        return []
    for at, entry in enumerate(entries, start=1):
        try:
            found.append(read(entry))
        except _UNUSABLE as exc:
            called = (entry.get("id") or entry.get("kind")) if isinstance(entry, dict) else entry
            faults.append(f"`{name}` entry {at}, {called!r} ({type(exc).__name__}: {exc})")
    return found


def load_table(folder: Path) -> Table:
    """The shipped rows and the repository's own. A shipped table that cannot be read raises. An entry of the
    repository that cannot be used is left out alone, and a block that cannot be read adds nothing and turns nothing
    off; ``note`` names either."""
    shipped = [_rule(row) for row in json.loads((folder / SHIPPED).read_text(encoding="utf-8"))["rules"]]
    try:
        own = json.loads((folder / CONFIG).read_text(encoding="utf-8")).get("ask_first", {})
        if not isinstance(own, dict):
            raise ValueError("it is not a mapping")
    except FileNotFoundError:
        return Table(tuple(shipped))
    except (OSError, ValueError, AttributeError, RecursionError) as exc:
        return Table(tuple(shipped), note=f"{CONFIG}: its ask_first block is not used ({type(exc).__name__}: {exc})")
    faults: list[str] = []
    off = _usable(own, "turned_off", _kind_off, faults)
    added = _usable(own, "rules", _own_rule, faults)
    folders = _usable(own, "folders", _named, faults)
    production = _production(own, faults)
    note = f"{CONFIG}: not used in its ask_first block: {'; '.join(faults)}. The rest is in force." if faults else ""
    return Table(tuple(rule for rule in shipped if rule.kind not in off) + tuple(added), tuple(folders), note,
                 production)
