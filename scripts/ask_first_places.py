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
from collections.abc import Iterable, Iterator
from fnmatch import fnmatchcase
from functools import lru_cache
from itertools import islice
from pathlib import Path

_SETTINGS = ("settings.json", "settings.local.json")
# Hook modules a registered program imports: the settings name only the program.
_GUARD_MODULE = re.compile(r"(?:agent_bash_guards|agent_effort_gate|ask_first|claude-block-dangerous)[\w.-]*")
_KEPT_COPY = re.compile(r"\.(?:bak|orig|retired|replaced)\b|__pycache__|\.log$")
_NAMED_PROGRAM = re.compile(r"(?:~|\$\{?\w+\}?)?/[\w.@+/-]+|\bscripts/[\w.-]+")
# How a registered hook line spells the top of its own checkout.
_CHECKOUT_TOP = re.compile(r"^\$\{?(?:repo_root|CLAUDE_PROJECT_DIR)\}?/")
# Outside a synced folder these names are never asked about, although git ignores them. In a synced folder a name is not
# enough: ``made_by_a_tool`` looks at the folder.
_REBUILT = frozenset({
    "node_modules", ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist",
    "build", "target", ".next", ".turbo", ".cache", "coverage", "htmlcov", ".coverage", ".tox", ".nox", "tmp", "temp",
    ".tmp", "logs", ".eggs", "test-results", "playwright-report", ".gradle", ".parcel-cache", ".hypothesis"})
_SYNCED = ("Dropbox", "Documents", "Library/CloudStorage", "Library/Mobile Documents")
_GIT_TIMEOUT_S = 10
# What ``made_by_a_tool`` knows a tool's folder by. A kind missing here costs a question, never a file.
_VENV_FOLDERS = frozenset({"bin", "lib", "lib64", "include", "share", "etc", "man", "Scripts", "Lib", "Include"})
_VENV_FILES = frozenset({"pyvenv.cfg", ".gitignore", ".lock", "CACHEDIR.TAG"})
_CACHE_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"  # bford.info/cachedir
_CACHE_FILES = frozenset({"CACHEDIR.TAG", "README.md", ".gitignore", "missing_stubs", ".lock", ".rustc_info.json",
                          ".rustdoc_fingerprint.json"})
# The folders of mypy, ruff, pytest and Cargo: a version, `v`, a build profile or a target platform.
_CACHE_FOLDER = re.compile(r"v|\d+(?:\.\d+)+|debug|release|doc|package|"
                           r"(?:x86_64|aarch64|arm\w*|i686|riscv\w+|wasm32)-[a-z0-9_]+(?:-[a-z0-9_]+)*")
_INSTALL_FOLDERS = frozenset({".bin", ".cache", ".pnpm", ".store", ".vite", ".prisma"})
_INSTALL_RECORDS = frozenset({".package-lock.json", ".yarn-integrity", ".yarn-state.yml", ".modules.yaml",
                              ".pnpm-workspace-state.json", ".pnpm-workspace-state-v1.json"})
_BUILD_MANIFESTS = ("package.json", "pyproject.toml", "setup.py", "setup.cfg")
_BUILT = (".js", ".mjs", ".cjs", ".css", ".map", ".html", ".json", ".d.ts", ".d.mts", ".d.cts", ".wasm", ".svg", ".png",
          ".ico", ".webp", ".gif", ".woff", ".woff2", ".ttf", ".license.txt", ".whl", ".so", ".o", ".pyc")
_BUILT_NAMES = frozenset({".DS_Store", "robots.txt", "py.typed"})
_MOST_ENTRIES = 20_000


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


def main_checkout(path: str) -> str:
    """The main checkout that ``path`` belongs to, also from a linked worktree; ``""`` outside git."""
    root, linked = checkout_of(path)
    if not linked:
        return root
    main = re.match(r"gitdir:\s*(.+?)/\.git/worktrees/", Path(root, ".git").read_text(encoding="utf-8"))
    return os.path.normpath(os.path.join(root, main[1])) if main else ""  # git can write it relative to the worktree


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
        spelled = _CHECKOUT_TOP.sub("", re.sub(r"^(?:~|\$HOME|\$\{HOME\})(?=/)", home, word))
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


def live_guards(root: str, home: str, notes: list[str]) -> list[str]:
    """Each live guard that is there now and holds something: of the main checkout ``root``, or of the home folder when
    ``root`` is ``""``."""
    base = root or home
    folder = os.path.join(base, ".claude")
    named = _named_in(folder, base, home, notes)
    if root:
        below = {os.path.join(root, ".safety-hooks")}
        named |= {entry.path for entry in _listed(os.path.join(root, "scripts")) if _GUARD_MODULE.fullmatch(entry.name)}
    else:
        below = {os.path.join(folder, "hooks"), *(top for top in map(os.path.dirname, named) if top.endswith("/hooks"))}
    found = [os.path.join(folder, name) for name in _SETTINGS] + sorted(named)
    found += [os.path.join(here, name) for top in sorted(below) for here, _, names in os.walk(top) for name in names
              if os.path.basename(here) != "__pycache__"]
    return [path for path in dict.fromkeys(found) if os.path.isfile(path) and os.path.getsize(path)
            and guard_file(path, home, notes) == path]


def _listed(folder: str) -> Iterator[os.DirEntry[str]]:
    if os.path.isdir(folder):
        with os.scandir(folder) as entries:
            yield from entries


def guards_taken(path: str, whole: bool, home: str, notes: list[str]) -> list[str]:
    """The live guards that a delete or a move of ``path``, a name or a pattern, takes along; ``whole``: a folder goes
    with all it holds. A whole checkout takes its own guards along unasked: no session runs them then."""
    found: list[str] = []
    for spelled in dict.fromkeys((os.path.normpath(path), os.path.realpath(path))):
        root, linked = checkout_of(spelled)
        bases = ("",) if linked or root in ("", spelled) else ("", root)
        found += [guard for base in bases for guard in live_guards(base, home, notes) if _taken(guard, spelled, whole)]
    return list(dict.fromkeys(found))


def _taken(guard: str, pattern: str, whole: bool) -> bool:
    """Like in the shell, ``*`` leaves out a name that starts with a dot."""
    parts, named = guard.split("/"), pattern.split("/")
    if len(named) > len(parts) or len(named) < len(parts) and not whole:
        return False
    return all(fnmatchcase(part, name) and (part[:1] != "." or name[:1] == ".") for part, name in zip(parts, named))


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
    in a main checkout, a folder git ignores; never what a tool rebuilds. A path that is not there loses nothing."""
    real = os.path.realpath(path)
    if not os.path.lexists(path) or inside(real, scratch_folders()):
        return False
    if any(inside(spelled, declared) for spelled in (path, real)):
        return True
    root, linked = checkout_of(real)
    if root and linked:
        return False
    synced = any(inside(spelled, (os.path.join(home, name) for name in _SYNCED)) for spelled in (path, real))
    inner = Path(os.path.relpath(real, root)) if root else Path()
    if not synced and (not inner.parts or _REBUILT.intersection(inner.parts)):
        return False
    holds_declared = any(inside(folder, (path, real)) for folder in declared)
    if inner.parts and not holds_declared and rebuilt(real, root, notes):
        return False
    return synced or ignored_by_git(root, str(inner), notes)


def rebuilt(path: str, root: str, notes: list[str]) -> bool:
    """Whether ``path`` is, or lies in, a folder of the checkout ``root`` that an install or a build makes again: the
    folder shows which tool made it, git ignores it and holds nothing in it. What cannot be read is not rebuilt."""
    for folder in (Path(path), *Path(path).parents):
        if str(folder) == root:
            return False
        try:
            made = folder.is_dir() and made_by_a_tool(folder)
        except OSError as exc:
            notes.append(f"Not checked: whether a tool rebuilds {folder} ({type(exc).__name__}: {exc}).")
            return False
        if made:
            return _git_holds_nothing(root, os.path.relpath(folder, root), notes)
    return False


def _git_holds_nothing(root: str, inner: str, notes: list[str]) -> bool:
    """Whether git ignores the folder and tracks no file in it, one added by force included."""
    ignored = _ask_git(root, inner, notes, "check-ignore", "-q")
    if ignored is None or ignored.returncode != 0:
        return False
    held = _ask_git(root, inner, notes, "--literal-pathspecs", "ls-files")
    return held is not None and held.returncode == 0 and not held.stdout


def made_by_a_tool(folder: Path) -> bool:
    """Whether the folder is what an install or a build leaves, by what is in it and beside it, with no file of
    another kind. A name alone proves nothing: people keep files in a ``build`` or an ``env`` too."""
    entries = _entries(folder)
    if _own_file(folder / "pyvenv.cfg"):
        return all(_own_file(entry) if entry.name in _VENV_FILES else entry.name in _VENV_FOLDERS and entry.is_dir()
                   for entry in entries)
    if _own_file(folder / "CACHEDIR.TAG"):
        return (folder / "CACHEDIR.TAG").read_bytes().startswith(_CACHE_SIGNATURE) and all(
            _own_file(entry) if entry.name in _CACHE_FILES else entry.is_dir() and _CACHE_FOLDER.fullmatch(entry.name)
            for entry in entries)
    if folder.name == "__pycache__":
        return all(entry.name.endswith(".pyc") and _own_file(entry) for entry in entries)
    if folder.name == "node_modules":
        return _own_file(folder.parent / "package.json") and all(map(_is_package, _with_scopes(entries)))
    return (folder.name in ("dist", "build") and any(_own_file(folder.parent / name) for name in _BUILD_MANIFESTS)
            and _only_built(folder))


def _own_file(path: Path) -> bool:
    """Whether a file itself is there: a folder or a link of that name proves nothing."""
    return path.is_file() and not path.is_symlink()


def _entries(folder: Path) -> list[Path]:
    """What the folder holds. One too large to look through raises, so its delete is asked and the reason said."""
    found = list(islice(folder.iterdir(), _MOST_ENTRIES + 1))
    _refuse_too_many(len(found))
    return [entry for entry in found if entry.name != ".DS_Store" or not _own_file(entry)]


def _refuse_too_many(seen: int) -> None:
    if seen > _MOST_ENTRIES:
        raise OSError(f"it holds more than {_MOST_ENTRIES} entries")


def _with_scopes(entries: list[Path]) -> list[Path]:
    """The entries of ``node_modules``, with the packages of each scope (``@types``) in its place. The limit counts them
    all."""
    found: list[Path] = []
    for entry in entries:
        scope = entry.name.startswith("@") and not entry.is_symlink() and entry.is_dir()
        found += _entries(entry) if scope else [entry]
        _refuse_too_many(len(found))
    return found


def _is_package(entry: Path) -> bool:
    """Whether an entry of ``node_modules`` is the installer's: a package, a link or its record. A package with a
    ``.git`` is somebody's clone."""
    if entry.is_symlink():
        return True
    if not entry.is_dir():
        return entry.name in _INSTALL_RECORDS
    return entry.name in _INSTALL_FOLDERS or _own_file(entry / "package.json") and not (entry / ".git").exists()


def _only_built(folder: Path) -> bool:
    """Whether every file below is of a kind a build writes. Any other kind may be somebody's."""
    seen = 0
    for here, folders, files in os.walk(folder, onerror=_raise):
        seen += len(folders) + len(files)
        _refuse_too_many(seen)
        library = Path(here).relative_to(folder).parts[:1] == ("lib",)  # where setuptools copies the sources
        for name in files:
            sdist = name.endswith(".tar.gz") and any(
                one.endswith(".whl") and one.startswith(name.removesuffix(".tar.gz") + "-") for one in files)
            if not (name in _BUILT_NAMES or name.lower().endswith(_BUILT) or sdist or library and name.endswith(".py")):
                return False
    return True


def _raise(fault: OSError) -> None:
    raise fault


def ignored_by_git(root: str, inner: str, notes: list[str]) -> bool:
    """Whether git ignores ``inner``. A git that does not answer counts as yes, and ``notes`` says so: the question is
    then asked, as one about a delete that nobody could check."""
    done = _ask_git(root, inner, notes, "check-ignore", "-q")
    return done is None or done.returncode == 0


def _ask_git(root: str, inner: str, notes: list[str], *command: str) -> subprocess.CompletedProcess[bytes] | None:
    """What git answers about ``inner``, or None when it does not answer, which ``notes`` then says."""
    try:
        done = subprocess.run(["git", "-C", root, *command, "--", inner], capture_output=True,
                              check=False, timeout=_GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        fault = f"{type(exc).__name__}: {exc}"
    else:
        if done.returncode in (0, 1):
            return done
        fault = f"exit {done.returncode}: {done.stderr.decode('utf-8', 'replace').strip()}"
    notes.append(f"Not checked: whether git holds {inner} in {root} (git {' '.join(command)}, {fault}).")
    return None
