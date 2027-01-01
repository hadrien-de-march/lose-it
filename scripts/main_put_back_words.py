"""Where ``main_put_back.py`` wants an undo declared, and what it says when it refuses a push. Each refusal is ONE
line: the pre-flight shows it whole."""

from __future__ import annotations

import shlex
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pr_push_base_ref import BaseUnanswered
from push_lane_settings import ConfigUnavailableError, parse_yaml_text

if TYPE_CHECKING:
    from main_put_back import Undone

CHECK = "main_put_back"
TOOL = Path(__file__).resolve().with_name("main_put_back.py")
#: The file with the text that this push gives its pull request. The push queue sets it; a person may, for a first push.
BODY_FILE_ENV = "PR_PUSH_BODY_FILE"
SETTING = "undo_declared_in"
#: ``any``: a commit message or the text of the pull request. The same names as ``hstack.pr_push_policy``'s.
DECLARED_IN = ("any", "pull_request")
#: The files, or commits, one line names before it only counts the rest.
SHOWN = 10


#: How the reason of a setting nobody can read starts, in a refusal and in the note of a push that passes.
ONLY_TEXT = "only the text of the pull request counts"


def only_the_text(settings: str, base: str) -> tuple[bool, str]:
    """Whether the base's ``settings`` count the pull request's text alone. Without the word no parser is asked. A
    setting nobody can read counts as the stricter rule, with the reason: an undo that repairs it can still say so."""
    if SETTING not in settings:
        return False, ""
    try:
        block = parse_yaml_text(settings, f"{base}:.hstack.yaml").get("pr_push")
    except ConfigUnavailableError as exc:
        return True, f"{ONLY_TEXT}, because this check {' '.join(str(exc).split())}"
    if block is not None and not isinstance(block, dict):
        return True, f"{ONLY_TEXT}, because `pr_push` of {base} is a {type(block).__name__}, not a mapping"
    value = (block or {}).get(SETTING, "any")
    if value not in DECLARED_IN:
        return True, f"{ONLY_TEXT}, because `pr_push.{SETTING}` of {base} is {value!r}, no known value"
    return value == "pull_request", ""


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


def _where(strict: bool) -> str:
    """The places that count, for the one who wants the undo."""
    if strict:
        return f"the text of the pull request (a push that opens it or renews that text names it in {BODY_FILE_ENV})"
    return "a commit message or to the text of the open pull request"


def refusal(items: Sequence[Undone], declared: Sequence[Undone], since: str, wrong: str, strict: bool) -> str:
    """The undone commits nobody declared: the files, the command that restores them, the line that allows the undo."""
    files, base = gone_back(items), since[:10]
    silent = "the text of the pull request does not say so" if strict else (
        "no commit message and no open pull request says so")
    but = "".join(f" --but {item.commit.sha[:10]}" for item in declared)
    mixed = sorted({path for item in items for path in item.rewritten if path not in files})
    shared = sorted(files.keys() & gone_back(declared).keys())
    named = [f"{path} (undoes {item.commit.label}, equals {item.back[path][:10]})" for path, item in files.items()]
    parts = [
        f"{CHECK}: {len(files)} file(s) of main go back to an older version, ",
        f"which undoes {len(items)} whole commit(s): ",
        f"{first(named)}; {silent}{f' ({wrong})' if wrong else ''}. ",
        f"NOT WANTED: python3 {shlex.quote(str(TOOL))} --base {base} --files{but} | ",
        f"xargs -0 git --literal-pathspecs restore --source={base} --staged --worktree --",
        f", look for lost lines in {first(mixed)}" if mixed else "",
        f", REDO BY HAND the declared undo in {first(shared)}: this command cancels it there" if shared else "",
        ", then commit; to squash, FETCH FIRST: git fetch origin main, then squash against the merge base: ",
        "git reset --soft $(git merge-base HEAD origin/main). ",
        f"WANTED: add {_wanted(items)}, to {_where(strict)}",
    ]
    return "".join(parts)


def unread(items: Sequence[Undone], why: Exception, strict: bool) -> str:
    """The loss is proven, and only the text that did not come can say that it is wanted."""
    said, cure = "the text of the pull request could not be read", "repair that, then push again"
    if isinstance(why, BaseUnanswered):
        said, cure = "GitHub did not give the text of the pull request", "push again in a minute"
    nobody = "" if strict else "no commit message says that this is wanted, and "
    named = [
        f"{item.commit.sha[:10]} {item.commit.subject!r} ({len(item.back)} file(s): {first(item.back)})"
        for item in items
    ]
    return (
        f"{CHECK}: this push would undo {len(items)} whole commit(s) of main: {first(named)}; {nobody}{said}: "
        f"{' '.join(str(why).split())}. NOT PUSHED: {cure}; if it is wanted, "
        f"say so in {'the text of the pull request' if strict else 'a commit message'}: {_wanted(items)}"
    )
