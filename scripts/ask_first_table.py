"""The table of the ask-first rules (``ask_first.py``): the rows hstack ships (``ask_first_rules.json``), the rows a
repository adds and the kinds it turns off (``agent_hooks.ask_first`` of ``.hstack.yaml``, rendered into
``agent_bash_guards.json``).

A row names its ``kind``, the ``tools`` it reads, how it matches and the three lines of the question. It matches by a
pattern on the command from its first word (``command``, minus ``unless``), or by a named ``check`` of
``ask_first_checks``; a row of a connector tool with neither matches every call of the tool. ``words`` are the plain
words without which a shell command is not read at all.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

SHIPPED, CONFIG = "ask_first_rules.json", "agent_bash_guards.json"
KINDS = ("guards", "delete", "pay", "send")


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    tools: re.Pattern[str]
    changes: str
    worst: str
    undo: str
    words: tuple[str, ...] = ()
    command: re.Pattern[str] | None = None
    unless: re.Pattern[str] | None = None
    check: str = ""


@dataclass(frozen=True)
class Table:
    rules: tuple[Rule, ...]
    #: The private folders the repository declares: any delete in them is asked.
    folders: tuple[str, ...] = ()
    #: What of the repository's own configuration could not be used, for the session to read.
    note: str = ""


def _rule(row: dict[str, object]) -> Rule:
    tools = row["tools"]
    if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
        raise ValueError(f"rule {row.get('id')!r}: `tools` must be a list of tool names")
    words, command, unless = row.get("words") or [], row.get("command"), row.get("unless")
    if not isinstance(words, list):
        raise ValueError(f"rule {row.get('id')!r}: `words` must be a list")
    return Rule(str(row["id"]), str(row["kind"]), re.compile("|".join(f"(?:{tool})" for tool in tools)),
                str(row["changes"]), str(row["worst"]), str(row["undo"]), tuple(map(str, words)),
                re.compile(str(command), re.DOTALL) if command else None,
                re.compile(str(unless)) if unless else None, str(row.get("check") or ""))


def load_table(folder: Path) -> Table:
    """The shipped rows and the repository's own. A shipped table that cannot be read raises; a repository block that
    cannot be read adds nothing, turns nothing off, and is named in ``note``."""
    shipped = [_rule(row) for row in json.loads((folder / SHIPPED).read_text(encoding="utf-8"))["rules"]]
    try:
        own = json.loads((folder / CONFIG).read_text(encoding="utf-8")).get("ask_first") or {}
        off = {str(one["kind"]) for one in own.get("turned_off") or [] if str(one.get("reason") or "").strip()}
        added = [_rule(row) for row in own.get("rules") or []]
        folders = tuple(map(str, own.get("folders") or []))
    except FileNotFoundError:
        return Table(tuple(shipped))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error) as exc:
        return Table(tuple(shipped), note=f"{CONFIG}: its ask_first block is not used ({type(exc).__name__}: {exc})")
    return Table(tuple(rule for rule in shipped if rule.kind not in off) + tuple(added), folders)
