"""Which files the ask-first rules protect (``ask_first.py``): the live guards of the sessions, and the files that no
git history holds.

A LIVE guard is a file that sessions run now: the Claude Code settings of the home folder and the hook programs they
name, and, in a repository's main checkout, its settings, the hook programs those name, their sibling modules and
``.safety-hooks``. The same files in a linked worktree are a proposal that a pull request reviews, so they are not
protected; a scratch folder is not either.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

_SETTINGS = ("settings.json", "settings.local.json")
# Hook modules a registered program imports: the settings name only the program.
_GUARD_MODULE = re.compile(r"(?:agent_bash_guards|agent_effort_gate|ask_first|claude-block-dangerous)[\w.-]*")
_KEPT_COPY = re.compile(r"\.(?:bak|orig|retired|replaced)\b|__pycache__|\.log$")
_NAMED_PROGRAM = re.compile(r"(?:~|\$HOME|\$\{HOME\})?/[\w.@+/-]+|\bscripts/[\w.-]+")
# Rebuilt by a command, so a delete loses nothing: never asked about, although git ignores them.
_REBUILT = frozenset({
    "node_modules", ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist",
    "build", "target", ".next", ".turbo", ".cache", "coverage", "htmlcov", ".coverage", ".tox", ".nox", "tmp", "temp",
    ".tmp", "logs", ".eggs", "test-results", "playwright-report", ".gradle", ".parcel-cache", ".hypothesis"})
_SYNCED = ("Dropbox", "Documents", "Library/CloudStorage", "Library/Mobile Documents")
_GIT_TIMEOUT_S = 10


def scratch_folders() -> tuple[str, ...]:
    """The temporary folders: nothing in them is kept by anyone."""
    named = os.environ.get("TMPDIR", "").rstrip("/")
    return ("/tmp", "/private/tmp", "/var/tmp", "/var/folders", "/private/var/folders", *((named,) if named else ()))


def inside(path: str, folders: Iterable[str]) -> bool:
    return any(path == folder or path.startswith(folder.rstrip("/") + "/") for folder in folders)


@lru_cache(maxsize=64)
def checkout_of(path: str) -> tuple[str, bool]:
    """``(root, linked)`` of the git checkout around ``path``; ``("", False)`` outside git."""
    here = Path(path)
    for folder in (here, *here.parents):
        mark = folder / ".git"
        if mark.is_file():
            return str(folder), True
        if mark.is_dir():
            return str(folder), False
    return "", False


@lru_cache(maxsize=8)
def _programs_named(settings: str, base: str, home: str) -> tuple[frozenset[str], str]:
    """``(the programs the hooks of one settings file run, as absolute paths, why they could not be read)``; an absent
    file names none, which is no fault."""
    try:
        hooks = json.dumps(json.loads(Path(settings).read_text(encoding="utf-8")).get("hooks"))
    except FileNotFoundError:
        return frozenset(), ""
    except (OSError, ValueError, AttributeError) as exc:
        return frozenset(), f"Not checked: the hook programs {settings} names ({type(exc).__name__}: {exc})."
    found = set()
    for word in _NAMED_PROGRAM.findall(hooks):
        spelled = re.sub(r"^(?:~|\$HOME|\$\{HOME\})", home, word)
        if not inside(spelled, ("/usr", "/bin", "/dev", "/opt")):
            found.add(os.path.normpath(os.path.join(base, spelled)))
    return frozenset(found), ""


def _named_in(folder: str, base: str, home: str, notes: list[str]) -> set[str]:
    """The hook programs both settings files of ``folder`` name; ``notes`` gets what could not be read."""
    named: set[str] = set()
    for name in _SETTINGS:
        programs, fault = _programs_named(os.path.join(folder, name), base, home)
        named |= programs
        notes += [fault] if fault else []
    return named


def guard_file(path: str, home: str, notes: list[str]) -> str:
    """``path`` when it is a live guard, else ``""``. A link is followed: writing to it writes what it leads to."""
    for spelled in dict.fromkeys((os.path.normpath(path), os.path.realpath(path))):
        if _KEPT_COPY.search(os.path.basename(spelled)) or inside(spelled, scratch_folders()):
            continue
        if _home_guard(spelled, home, notes) or _checkout_guard(spelled, home, notes):
            return spelled
    return ""


def _home_guard(path: str, home: str, notes: list[str]) -> bool:
    folder = os.path.join(home, ".claude")
    if path in {os.path.join(folder, name) for name in _SETTINGS}:
        return True
    named = _named_in(folder, home, home, notes)
    hook_folders = {os.path.dirname(program) for program in named if os.path.dirname(program).endswith("/hooks")}
    return path in named or path.endswith((".py", ".sh")) and inside(path, {os.path.join(folder, "hooks"),
                                                                           *hook_folders})


def _checkout_guard(path: str, home: str, notes: list[str]) -> bool:
    if not (_GUARD_MODULE.fullmatch(os.path.basename(path)) or "/.claude/" in path or "/.safety-hooks/" in path
            or "/scripts/" in path):
        return False
    root, linked = checkout_of(os.path.dirname(path))
    if not root or linked:
        return False
    inner = os.path.relpath(path, root)
    if inner in {f".claude/{name}" for name in _SETTINGS} or inner.startswith(".safety-hooks/"):
        return True
    if os.path.dirname(inner) == "scripts" and _GUARD_MODULE.fullmatch(os.path.basename(inner)):
        return True
    return path in _named_in(os.path.join(root, ".claude"), root, home, notes)


def private_place(path: str, home: str, declared: tuple[str, ...], notes: list[str]) -> bool:
    """Whether a delete at ``path`` loses what git does not hold: a declared folder, a synced or Documents folder, or,
    in a main checkout, a folder git ignores that no command rebuilds. A path that is not there loses nothing."""
    real = os.path.realpath(path)
    if not os.path.lexists(path) or inside(real, scratch_folders()):
        return False
    if any(inside(spelled, declared) for spelled in (path, real)):
        return True
    root, linked = checkout_of(real)
    if root and linked:
        return False
    if any(inside(spelled, (os.path.join(home, name) for name in _SYNCED)) for spelled in (path, real)):
        return True
    inner = Path(os.path.relpath(real, root)) if root else Path()
    if not root or not inner.parts or _REBUILT.intersection(inner.parts):
        return False
    return ignored_by_git(root, str(inner), notes)


def ignored_by_git(root: str, inner: str, notes: list[str]) -> bool:
    """Whether git ignores ``inner``. A git that does not answer counts as yes, and ``notes`` says so: the question is
    then asked, as one about a delete that nobody could check."""
    try:
        done = subprocess.run(["git", "-C", root, "check-ignore", "-q", "--", inner], capture_output=True, check=False,
                              timeout=_GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        fault = f"{type(exc).__name__}: {exc}"
    else:
        if done.returncode in (0, 1):
            return done.returncode == 0
        fault = f"exit {done.returncode}: {done.stderr.decode('utf-8', 'replace').strip()}"
    notes.append(f"Not checked: whether git holds {inner} in {root} (git check-ignore, {fault}).")
    return True
