"""What ``main_put_back.py`` says when it refuses a push. Each refusal is ONE line: the pre-flight shows it whole."""

from __future__ import annotations

import shlex
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pr_push_base_ref import BaseUnanswered

if TYPE_CHECKING:
    from main_put_back import Undone

CHECK = "main_put_back"
TOOL = Path(__file__).resolve().with_name("main_put_back.py")
#: The files, or commits, one line names before it only counts the rest.
SHOWN = 10


def first(items: Collection[str]) -> str:
    more = f" and {len(items) - SHOWN} more" if len(items) > SHOWN else ""
    return ", ".join(list(items)[:SHOWN]) + more


def gone_back(items: Sequence[Undone]) -> dict[str, Undone]:
    """Each file that goes back, and the newest commit it undoes."""
    found: dict[str, Undone] = {}
    for item in reversed(items):
        found.update(dict.fromkeys(item.back, item))
    return found


def _wanted(items: Sequence[Undone]) -> str:
    return ", ".join(f"'Undoes: {item.commit.sha[:10]} <why>'" for item in items) + ", each alone on its line"


def refusal(items: Sequence[Undone], declared: Sequence[Undone], since: str, wrong: str) -> str:
    """The undone commits nobody declared: the files, the command that restores them, the line that allows the undo."""
    files, base = gone_back(items), since[:10]
    but = "".join(f" --but {item.commit.sha[:10]}" for item in declared)
    mixed = sorted({path for item in items for path in item.rewritten if path not in files})
    shared = sorted(files.keys() & gone_back(declared).keys())
    named = [f"{path} (undoes {item.commit.label}, equals {item.back[path][:10]})" for path, item in files.items()]
    parts = [
        f"{CHECK}: {len(files)} file(s) of main go back to an older version, ",
        f"which undoes {len(items)} whole commit(s): ",
        f"{first(named)}; no commit message and no open pull request says so{f' ({wrong})' if wrong else ''}. ",
        f"NOT WANTED: python3 {shlex.quote(str(TOOL))} --base {base} --files{but} | ",
        f"xargs -0 git --literal-pathspecs restore --source={base} --staged --worktree --",
        f", look for lost lines in {first(mixed)}" if mixed else "",
        f", REDO BY HAND the declared undo in {first(shared)}: this command cancels it there" if shared else "",
        ", then commit; to squash, FETCH FIRST: git fetch origin main, then squash against the merge base: ",
        "git reset --soft $(git merge-base HEAD origin/main). ",
        f"WANTED: add {_wanted(items)}, to a commit message or to the text of the open pull request",
    ]
    return "".join(parts)


def unread(items: Sequence[Undone], why: Exception) -> str:
    """The loss is proven, and only the text that did not come can say that it is wanted."""
    said, cure = "the text of the pull request could not be read", "repair that, then push again"
    if isinstance(why, BaseUnanswered):
        said, cure = "GitHub did not give the text of the pull request", "push again in a minute"
    named = [
        f"{item.commit.sha[:10]} {item.commit.subject!r} ({len(item.back)} file(s): {first(item.back)})"
        for item in items
    ]
    return (
        f"{CHECK}: this push would undo {len(items)} whole commit(s) of main: {first(named)}; no commit message says "
        f"that this is wanted, and {said}: {' '.join(str(why).split())}. NOT PUSHED: {cure}; if it is wanted, "
        f"say so in a commit message: {_wanted(items)}"
    )
