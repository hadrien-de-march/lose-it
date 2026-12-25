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
branch cannot switch the guard off for itself. An issue filed in ANOTHER repository (``-R``/``--repo``, else
``GH_REPO``) is judged by the ``.hstack.yaml`` on that repository's default branch, read through the real gh; when
that one cannot be read, the guard says so and judges by the checkout's own base (hstack#5736).

The reader is stdlib only: the wrapper runs under whichever
``python3`` is on PATH, which may have no PyYAML. Anything outside the narrow block shape it reads is reported
as unreadable and allowed, since ``per_parent`` is the default.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Sequence

PER_PARENT_PREFIX = "deferred medium findings from #"
# How long one local git read may take. On a loaded host a plain ``git symbolic-ref`` took over 20 s (2026-12-23).
GIT_TIMEOUT_S = 120
THEME_MODULE = "PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker"
# ``gh issue create`` flags that take a value as the next token; every other flag is a switch.
_TITLE, _REPO = ("--title", "-t"), ("--repo", "-R")
_VALUE_FLAGS = frozenset(
    {*_TITLE, *_REPO, "-a", "--assignee", "-b", "--body", "-F", "--body-file", "-l", "--label", "-m", "--milestone",
     "-p", "--project", "-T", "--template", "--recover", "--hostname"}
)
# The one-letter switches of ``gh issue create`` (editor, web), which gh lets run into the next flag: -wR other/app.
_SWITCHES = re.compile(r"\A-[ew]+(?=[A-Za-z])")
# What gh accepts as a repository: [HOST/]OWNER/REPO, a URL, or git@HOST:OWNER/REPO.git.
_REPOSITORY = re.compile(
    r"(?:[a-z+]+://(?:[^@/]+@)?(?P<url>[^/:]+)(?::\d+)?/|[^@/:]+@(?P<scp>[^:/]+):|(?:(?P<plain>[^/:@]+)/)?)"
    r"(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?", re.IGNORECASE | re.ASCII)


class UnreadableBase(Exception):
    """The base ``.hstack.yaml`` cannot be read; the message names the cause."""


class GitTimeout(Exception):
    """A git (or gh) read gave no answer in :data:`GIT_TIMEOUT_S`; the message names the command and the seconds."""


def _flag_value(names: tuple[str, str], token: str, following: str | None) -> str | None:
    """The value ``token`` gives the ``(long, short)`` flag ``names``, or ``None``. gh strips one ``=`` after an
    attached short flag (``-t=Title``), so the title judged here is the one gh files (hstack#5536)."""
    long, short = names
    if token in names:
        return following
    if token.startswith(f"{long}="):
        return token[len(long) + 1:]
    if token.startswith(short) and not token.startswith("--"):
        return token[len(short):].removeprefix("=")
    return None


def issue_create_title(argv: Sequence[str]) -> str | None:
    """The title of a ``gh issue create`` argv (the last one wins, as in gh), or ``None``."""
    return _issue_create(argv)[0]


def _issue_create(argv: Sequence[str]) -> tuple[str | None, str | None]:
    """The title and the ``--repo`` value of a ``gh issue create`` argv (the last of each wins, as in gh);
    ``(None, None)`` for any other command."""
    positionals: list[str] = []
    title: str | None = None
    repo: str | None = None
    index = 0
    while index < len(argv):
        token = _SWITCHES.sub("-", argv[index])
        if token == "--":
            positionals.extend(argv[index + 1:])
            break
        if token.startswith("-") and token != "-":
            following = argv[index + 1] if index + 1 < len(argv) else None
            found, named = _flag_value(_TITLE, token, following), _flag_value(_REPO, token, following)
            title = found if found is not None else title
            repo = named if named is not None else repo
            index += 2 if token in _VALUE_FLAGS else 1
            continue
        positionals.append(token)
        index += 1
    creates = positionals[:1] == ["issue"] and positionals[1:2] in (["create"], ["new"])
    return (title, repo) if creates else (None, None)


def is_per_parent_title(title: str) -> bool:
    """Does ``title`` open a per-parent tracker? Case is ignored, so a recased title is no way round."""
    return title.strip().casefold().startswith(PER_PARENT_PREFIX)


def _read(program: str, name: str, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """``<program> <args>``, called ``name`` in messages. No answer in time raises :class:`GitTimeout`, which every
    caller turns into a refusal, never into a default; a program that cannot start, or answers undecodable text, is
    :class:`UnreadableBase`."""
    try:
        return subprocess.run([program, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise GitTimeout(f"`{name} {' '.join(args)}` gave no answer in {GIT_TIMEOUT_S} s (busy host?), so the base "
                         "config was not read; run the command again") from exc
    except (OSError, UnicodeError) as exc:
        raise UnreadableBase(f"{name} {' '.join(args)} failed to run: {exc}") from exc


def _git(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """``git <args>``, under the rules of :func:`_read`."""
    return _read("git", "git", args)


def base_ref() -> str:
    """``origin/<default branch>``: ``origin/HEAD`` when the clone records it, else ``origin/main``."""
    done = _git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"])
    ref = done.stdout.strip()
    return ref if done.returncode == 0 and ref.startswith("origin/") else "origin/main"


def base_config_text(ref: str) -> str:
    """``<ref>:.hstack.yaml``; raises :class:`UnreadableBase` naming git's own words."""
    done = _git(["show", f"{ref}:.hstack.yaml"])
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1:] or ["no output"]
        raise UnreadableBase(f"git show {ref}:.hstack.yaml exited {done.returncode}: {detail[0]}")
    return done.stdout


def _repository(text: str) -> tuple[str, str] | None:
    """``(host, owner/repo)`` of a repository as gh or git spells it, the host ``""`` when none is written."""
    match = _REPOSITORY.fullmatch(text.strip())
    if match is None:
        return None
    host = match["url"] or match["scp"] or match["plain"] or ""
    return host.casefold().removeprefix("www."), f"{match['owner']}/{match['name']}"


def _other_repository(flag: str | None) -> tuple[str, str] | None:
    """The repository the issue goes to (``--repo``, else ``GH_REPO``, as in gh), ``None`` when it is the checkout's
    ``origin``, when neither names one, or when gh itself would refuse the spelling. An ``origin`` that cannot be read
    is said and is not the destination, whose own config then decides; no answer in time still refuses."""
    named = _repository(flag or os.environ.get("GH_REPO", ""))
    if named is None:
        return None
    try:
        done = _git(["remote", "get-url", "origin"])
        failure = "" if done.returncode == 0 else (
            f"git remote get-url origin exited {done.returncode} ({done.stderr.strip() or 'no output'})")
    except UnreadableBase as exc:
        failure = str(exc)
    if failure:
        print(f"hstack/gh: WARNING - {failure}; reading the config of {named[1]} through gh (hstack#5736).",
              file=sys.stderr)
        return named
    origin = _repository(done.stdout)
    host = named[0] or os.environ.get("GH_HOST", "").casefold() or "github.com"
    same = origin is not None and (host, named[1].casefold()) == (origin[0], origin[1].casefold())
    return None if same else named


def _remote_config_text(real_gh: str, host: str, repo: str) -> str:
    """``.hstack.yaml`` on the default branch of ``repo``, asked of GitHub through the real gh; raises
    :class:`UnreadableBase` naming gh's own words."""
    args = ["api", f"repos/{repo}/contents/.hstack.yaml", "-H", "Accept: application/vnd.github.raw+json"]
    done = _read(real_gh, "gh", [*args, "--hostname", host] if host else args)
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1:] or ["no output"]
        raise UnreadableBase(f"gh api {args[1]} exited {done.returncode}: {detail[0]}")
    if not done.stdout.strip():
        raise UnreadableBase(f"gh api {args[1]} answered an empty file")
    return done.stdout


def _destination_mode(flag: str | None, real_gh: str) -> tuple[str, str]:
    """``(where the config was read, its tracker mode)`` for the repository the issue goes to. Another repository
    whose config cannot be read is judged by the checkout's own base, after a warning: a failed read never allows
    what the checkout's config refuses (hstack#5736)."""
    destination = flag or os.environ.get("GH_REPO", "")
    try:
        other = _other_repository(flag)
        if other is not None:
            return other[1], tracker_mode(_remote_config_text(real_gh, *other))
    except UnreadableBase as exc:
        print(f"hstack/gh: WARNING - cannot read review.medium_trackers of {destination}:.hstack.yaml ({exc}); "
              "judging by this checkout's own base (hstack#5736).", file=sys.stderr)
    ref = base_ref()
    return ref, tracker_mode(base_config_text(ref))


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
    """``review.medium_trackers.mode`` of ``config_text``; absent means ``per_parent``. A value that is neither mode
    (a block scalar ``>-``, a value on the next line) raises :class:`UnreadableBase`: it is not an absent one."""
    lines = [strip_comment(line) for line in config_text.splitlines()]
    mode = _scalar(child_block(child_block(lines, "review"), "medium_trackers"), "mode")
    if mode is None:
        return "per_parent"
    if mode not in ("theme", "per_parent"):
        raise UnreadableBase(f"review.medium_trackers.mode is written as {mode!r}, not a plain theme or per_parent")
    return mode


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
    """``gh_theme_tracker_guard.py <allow-var> [<real-gh>] -- <gh argv>``: 0 allows, 1 refuses."""
    argv = list(argv)  # a slice of a tuple never equals ["--"]
    cut = argv.index("--") if "--" in argv[:3] else min(len(argv), 1)
    head = argv[:cut]
    allow_var = head[0] if head else "ALLOW_DANGEROUS"
    real_gh = head[1] if len(head) > 1 else "gh"
    title, repo = _issue_create(argv[cut + 1:] if argv[cut:cut + 1] == ["--"] else argv[cut:])
    if title is None or not is_per_parent_title(title):
        return 0
    try:
        ref, mode = _destination_mode(repo, real_gh)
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
