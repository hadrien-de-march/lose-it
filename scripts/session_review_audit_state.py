"""What the audit remembers between two passes: how often it saw each run so, and what it wrote.

One file beside the runs, replaced whole. After a lost or broken file every run is judged again from its log, and
an audit record from before ``began`` accuses nobody.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import TypeVar

from session_review_run import root, write_atomic

SCHEMA = 1
Kept = TypeVar("Kept")


@dataclass
class RunState:
    """One run. ``key`` names what was judged: the evidence's tag, the verdicts and the end. ``seen``: its session ran
    on this machine. ``looked``: when it was last compared."""

    key: str = ""
    result: str = ""
    passes: int = 0
    posted: str = ""
    wrote: list[str] = field(default_factory=list)
    tag_deleted: bool = False
    seen: bool = False
    looked: float = 0.0


@dataclass
class State:
    """All of it, as the file holds it."""

    began: float
    schema: int = SCHEMA
    #: When a pass last read every record from GitHub alone, without this machine's copy; 0 before the first one.
    read_whole: float = 0.0
    runs: dict[str, RunState] = field(default_factory=dict)


def path_of(repo: str) -> Path:
    """The state file of one repository."""
    return root() / f"audit.{repo.replace('/', '.')}.json"


def _parsed(text: str) -> State:
    document = json.loads(text)
    names = {one.name for one in fields(State)}
    if not isinstance(document, dict) or set(document) != names or document["schema"] != SCHEMA:
        raise ValueError(f"expected the keys {sorted(names)} of schema {SCHEMA}")
    runs = {str(run): RunState(**kept) for run, kept in document.pop("runs").items()}
    return State(runs=runs, **document)


def load_or_new(path: Path, parse: Callable[[str], Kept], new: Kept, now: float,  # noqa: UP047 -- older Pythons
                dry: bool) -> Kept:
    """What a file holds, or *new* when there is none; a broken file is named, and moved aside unless *dry*."""
    try:
        return parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return new
    except (ValueError, TypeError, AttributeError, KeyError) as error:
        aside = path if dry else path.replace(path.with_name(f"{path.name}.broken-{int(now)}"))
        print(f"session-review-audit: {path} is unreadable ({error}); kept as {aside}, starting anew", file=sys.stderr)
        return new


def load(path: Path, now: float, dry: bool = False) -> State:
    """The audit's state, or a new one that begins now."""
    return load_or_new(path, _parsed, State(began=now), now, dry)


def save(path: Path, state: State) -> None:
    """The whole file or none of it."""
    write_atomic(path, json.dumps(asdict(state), indent=1, sort_keys=True).encode())
