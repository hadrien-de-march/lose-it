#!/usr/bin/env python3
"""Refuse a hand-made per-parent MEDIUM tracker where the BASE batches trackers by theme (hstack#5531).

Under ``review.medium_trackers.mode: theme`` deferred MEDIUMs go into one ``Deferred MEDIUM findings, theme
<theme>`` tracker per theme, and each parent is a section comment that ``codex_own_pr.deferral_theme_tracker``
writes. A ``gh issue create --title "Deferred MEDIUM findings from #<pr>"`` filed by hand bypasses it (seen in a
consumer on 2026-11-30), so the gh wrapper calls this helper on every ``gh issue create``:

* exit 0: allowed (another title, ``per_parent`` mode, no knob, or a base config it cannot read, which it says);
* exit 1: refused, with a message naming the module to use instead, or the git read that gave no answer within
  :data:`GIT_TIMEOUT_S` (a busy host is no proof that the base allows it).

The mode is read from the BASE branch (``origin/<default>:.hstack.yaml``), the reading the merge gate uses, so a
branch cannot switch the guard off for itself. The reader is stdlib only: the wrapper runs under whichever
``python3`` is on PATH, which may have no PyYAML. Anything outside the narrow block shape it reads is reported
as unreadable and allowed, since ``per_parent`` is the default.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence

PER_PARENT_PREFIX = "deferred medium findings from #"
# How long one local git read may take. On a loaded host a plain ``git symbolic-ref`` took over 20 s (2026-12-23).
GIT_TIMEOUT_S = 120
THEME_MODULE = "PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker"
# ``gh issue create`` flags that take a value as the next token; every other flag is a switch.
_VALUE_FLAGS = frozenset(
    {"-a", "--assignee", "-b", "--body", "-F", "--body-file", "-l", "--label", "-m", "--milestone",
     "-p", "--project", "-T", "--template", "-R", "--repo", "--recover", "--hostname"}
)


class UnreadableBase(Exception):
    """The base ``.hstack.yaml`` cannot be read; the message names the cause."""


class GitTimeout(Exception):
    """A git read gave no answer in :data:`GIT_TIMEOUT_S`; the message names the command and the seconds."""


def _flag_title(token: str, following: str | None) -> tuple[str | None, int]:
    """The title ``token`` carries (``None`` if none) and how many tokens it consumed."""
    if token in ("--title", "-t"):
        return following, 2
    if token.startswith("--title="):
        return token[len("--title="):], 1
    if token.startswith("-t") and not token.startswith("--"):
        return token[2:], 1
    return None, 2 if token in _VALUE_FLAGS else 1


def issue_create_title(argv: Sequence[str]) -> str | None:
    """The title of a ``gh issue create`` argv (the last one wins, as in gh), or ``None``."""
    positionals: list[str] = []
    title: str | None = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            positionals.extend(argv[index + 1:])
            break
        if token.startswith("-") and token != "-":
            found, step = _flag_title(token, argv[index + 1] if index + 1 < len(argv) else None)
            title = found if found is not None else title
            index += step
            continue
        positionals.append(token)
        index += 1
    return title if positionals[:1] == ["issue"] and positionals[1:2] in (["create"], ["new"]) else None


def is_per_parent_title(title: str) -> bool:
    """Does ``title`` open a per-parent tracker? Case is ignored, so a recased title is no way round."""
    return title.strip().casefold().startswith(PER_PARENT_PREFIX)


def _git(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """``git <args>``; raises :class:`GitTimeout`, which every caller turns into a refusal, never into a default."""
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise GitTimeout(f"`git {' '.join(args)}` gave no answer in {GIT_TIMEOUT_S} s (busy host?), so the base "
                         "config was not read; run the command again") from exc


def base_ref() -> str:
    """``origin/<default branch>``: ``origin/HEAD`` when the clone records it, else ``origin/main``."""
    done = _git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"])
    ref = done.stdout.strip()
    return ref if done.returncode == 0 and ref.startswith("origin/") else "origin/main"


def base_config_text(ref: str) -> str:
    """``<ref>:.hstack.yaml``; raises :class:`UnreadableBase` naming git's own words."""
    try:
        done = _git(["show", f"{ref}:.hstack.yaml"])
    except OSError as exc:
        raise UnreadableBase(f"git show {ref}:.hstack.yaml failed to run: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1:] or ["no output"]
        raise UnreadableBase(f"git show {ref}:.hstack.yaml exited {done.returncode}: {detail[0]}")
    return done.stdout


def strip_comment(line: str) -> str:
    """``line`` without a trailing ``# comment`` (a ``#`` after whitespace) and trailing blanks."""
    for index, char in enumerate(line):
        if char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index].rstrip()
    return line.rstrip()


def child_block(lines: Sequence[str], key: str) -> list[str]:
    """The lines of the block under the ``key:`` row at the shallowest indent of ``lines``."""
    rows = [line for line in lines if line.strip()]
    if not rows:
        return []
    indent = min(len(row) - len(row.lstrip()) for row in rows)
    block: list[str] = []
    inside = False
    for row in rows:
        depth = len(row) - len(row.lstrip())
        if depth == indent:
            head, _, rest = row.strip().partition(":")
            if inside or head.strip("'\"") != key:
                inside = False
                continue
            if rest.strip():
                raise UnreadableBase(f"{key}: is written inline ({rest.strip()!r}); only a block mapping is read")
            inside = True
        elif inside and depth > indent:
            block.append(row)
    return block


def _scalar(lines: Sequence[str], key: str) -> str | None:
    """The value of the ``key:`` row at the shallowest indent of ``lines``, unquoted; ``None`` when absent."""
    rows = [line for line in lines if line.strip()]
    indent = min((len(row) - len(row.lstrip()) for row in rows), default=0)
    for row in rows:
        head, _, value = row.strip().partition(":")
        if len(row) - len(row.lstrip()) == indent and head.strip("'\"") == key:
            return value.strip().strip("'\"")
    return None


def tracker_mode(config_text: str) -> str:
    """``review.medium_trackers.mode`` of ``config_text``; absent means ``per_parent``."""
    lines = [strip_comment(line) for line in config_text.splitlines()]
    mode = _scalar(child_block(child_block(lines, "review"), "medium_trackers"), "mode")
    return mode or "per_parent"


def refusal(title: str, ref: str, allow_var: str) -> str:
    """The message of a refused ``gh issue create``."""
    return "\n".join((
        f"hstack/gh: BLOCKED - gh issue create --title {title!r} hand-files a per-parent MEDIUM tracker,",
        f"hstack/gh: but {ref}:.hstack.yaml sets review.medium_trackers.mode: theme (hstack#5531).",
        "hstack/gh: Deferred MEDIUMs batch into one 'Deferred MEDIUM findings, theme <theme>' tracker per theme,",
        "hstack/gh: and the parent's section is posted by the theme module, never by hand:",
        f"hstack/gh:   {THEME_MODULE}",
        f"hstack/gh: Operator override (also disables the MERGE gate): export {allow_var}=1.",
    ))


def main(argv: Sequence[str]) -> int:
    """``gh_theme_tracker_guard.py <allow-var> -- <gh argv>``: 0 allows, 1 refuses."""
    allow_var = argv[0] if argv else "ALLOW_DANGEROUS"
    gh_argv = list(argv[2:]) if len(argv) > 1 and argv[1] == "--" else list(argv[1:])
    title = issue_create_title(gh_argv)
    if title is None or not is_per_parent_title(title):
        return 0
    try:
        ref = base_ref()
        mode = tracker_mode(base_config_text(ref))
    except GitTimeout as exc:
        print(f"hstack/gh: BLOCKED - {exc} (theme-tracker guard, hstack#5531).", file=sys.stderr)
        return 1
    except UnreadableBase as exc:
        print(f"hstack/gh: WARNING - cannot read review.medium_trackers at the base ({exc}); "
              "allowing the per-parent tracker, since per_parent is the default (hstack#5531).", file=sys.stderr)
        return 0
    if mode != "theme":
        return 0
    print(refusal(title, ref, allow_var), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
