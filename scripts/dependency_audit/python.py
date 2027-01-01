"""Python manifests of the audited tree: ``uv.lock``, ``pyproject.toml`` and requirements files.

A lock file states every version. The others are resolved by ``resolve.py`` from the requirement lines
kept here: a path, URL or git requirement, or one with its own source, is left out before the public index is asked
anything, so its name never leaves the machine.
"""

from __future__ import annotations

import posixpath
import re
import tomllib
from dataclasses import dataclass, field

from .model import PYPI, AuditError, Inventory, Package, canonical_name
from .tree import Tree

#: The oldest Python a set is resolved for when its manifest states none.
DEFAULT_PYTHON = "3.12"
PUBLIC_INDEXES = ("https://pypi.org/simple", "https://pypi.org/simple/")
_DEV_WORDS = re.compile(r"(?:^|[-_./])(dev|develop|development|tests?|testing|lint|linting|docs?|typing|types|ci)"
                        r"(?:$|[-_./])")
_REQUIREMENT = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(.*)")
_INDEX_OPTION = re.compile(r"(-i|-f|--index-url|--extra-index-url|--find-links|--no-index)(\s|=|$)")
#: What may follow a name: a version, a marker or nothing. Anything else is a path or a URL (``git+https://...``).
_AFTER_NAME = re.compile(r"[<>=!~;(]|$")
_ARCHIVES = (".whl", ".zip", ".tar.gz")
_OWN_INDEX = "names its own package index, so which packages are public is unknown"


@dataclass
class Wanted:
    """One set of requirement lines that installs together."""

    manifest: str
    label: str
    runtime: bool
    python: str = DEFAULT_PYTHON
    lines: list[str] = field(default_factory=list)
    #: The systems the project states for itself (``[tool.uv] environments``); empty is every system.
    environments: list[str] = field(default_factory=list)


def is_development(name: str) -> bool:
    """Whether an extra, a group or a file of this name is only for development."""
    return _DEV_WORDS.search(name.lower()) is not None


def requirement_name(line: str) -> str:
    """The canonical name a requirement line asks for, or nothing when it names a path or a URL."""
    match = _REQUIREMENT.match(line)
    if match is None or match.group(1).endswith(_ARCHIVES) or not _AFTER_NAME.match(match.group(3)):
        return ""
    return canonical_name(match.group(1))


def keep_public(found: Inventory, wanted: Wanted, lines: list[str], private: set[str]) -> None:
    """Move the public requirements of ``lines`` into ``wanted``; name the rest as left out."""
    for line in lines:
        name = requirement_name(line)
        if name and name not in private:
            wanted.lines.append(line)
            continue
        why = "has its own source in [tool.uv.sources]" if name else "is a path, URL or git requirement"
        found.left_out.append((wanted.manifest, name or line.split("@")[0].strip(), why))


def read_pyproject(manifest: str, text: str) -> tuple[Inventory, list[Wanted]]:
    """The requirement sets of one ``pyproject.toml``: its base, each extra, each group, its build system."""
    found = Inventory(manifests=[manifest])
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        found.unresolved.append((manifest, f"is not TOML: {exc}"))
        return found, []
    problem = _pyproject_problem(data)
    if problem:
        found.unresolved.append((manifest, problem))
        return found, []
    private = {canonical_name(name) for name in _table(data, "tool", "uv", "sources")}
    oldest = re.search(r">=\s*(3\.\d+)", str(_table(data, "project").get("requires-python", "")))
    systems = _table(data, "tool", "uv").get("environments")
    systems = [systems] if isinstance(systems, str) else _lines(systems)
    sets = []
    for label, runtime, lines in _pyproject_sets(data):
        wanted = Wanted(manifest, label, runtime, oldest.group(1) if oldest else DEFAULT_PYTHON, environments=systems)
        keep_public(found, wanted, lines, private)
        sets.append(wanted)
    found.left_out = list(dict.fromkeys(found.left_out))
    return found, [wanted for wanted in sets if wanted.lines]


def _table(data: dict[str, object], *keys: str) -> dict[str, object]:
    value: object = data
    for key in keys:
        value = value.get(key, {}) if isinstance(value, dict) else {}
    return value if isinstance(value, dict) else {}


def _pyproject_problem(data: dict[str, object]) -> str:
    dynamic = _table(data, "project").get("dynamic", [])
    if isinstance(dynamic, list) and ("dependencies" in dynamic or "optional-dependencies" in dynamic):
        return "computes its dependencies when it is built (`dynamic`), so the file does not state them"
    if _table(data, "tool", "poetry", "dependencies"):
        return "declares its dependencies for Poetry, which this check does not read"
    uv = _table(data, "tool", "uv")
    index = uv.get("index", [])
    shared = isinstance(index, list) and any(isinstance(one, dict) and not one.get("explicit") for one in index)
    return _OWN_INDEX if shared or {"index-url", "extra-index-url", "find-links"} & set(uv) else ""


def _pyproject_sets(data: dict[str, object]) -> list[tuple[str, bool, list[str]]]:
    project = _table(data, "project")
    own, extras = canonical_name(str(project.get("name", ""))), _table(project, "optional-dependencies")
    base = _lines(project.get("dependencies"))
    sets = [("", True, base)]
    # An extra never installs without the base, whose bounds hold for the extra's packages too.
    sets += [(extra, not is_development(extra), [*base, *_expand(own, extras, extra, set())]) for extra in extras]
    groups = _table(data, "dependency-groups")
    sets += [(f"group {name}", False, _lines(groups[name])) for name in groups]
    sets.append(("build system", False, _lines(_table(data, "build-system").get("requires"))))
    return sets


def _lines(value: object) -> list[str]:
    # A group includes another one with a table, not a string; that other group is read under its own name.
    return [line for line in value if isinstance(line, str)] if isinstance(value, list) else []


def _expand(own: str, extras: dict[str, object], extra: str, seen: set[str]) -> list[str]:
    """The lines of one extra, with ``own-project[other]`` replaced by what that other extra asks for."""
    if extra in seen:
        return []
    seen.add(extra)
    lines = []
    for line in _lines(extras.get(extra)):
        match = _REQUIREMENT.match(line)
        if not own or requirement_name(line) != own or match is None:
            lines.append(line)
            continue
        for other in (match.group(2) or "[]")[1:-1].split(","):
            lines += _expand(own, extras, other.strip(), seen)
    return lines


def read_requirements(tree: Tree, manifest: str) -> tuple[Inventory, list[Wanted]]:
    """One requirements file, with the files it includes by ``-r``."""
    found = Inventory(manifests=[manifest])
    try:
        lines = _requirement_lines(tree, manifest, set())
    except AuditError as exc:
        found.unresolved.append((manifest, str(exc)))
        return found, []
    wanted = Wanted(manifest, "", not is_development(manifest.rpartition("/")[2]))
    keep_public(found, wanted, lines, set())
    return found, [wanted] if wanted.lines else []


def _requirement_lines(tree: Tree, manifest: str, seen: set[str]) -> list[str]:
    seen.add(manifest)
    kept: list[str] = []
    for raw in tree.read(manifest).replace("\\\n", " ").splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        included = re.match(r"(?:-r|--requirement)[\s=]*(\S+)", line)
        if included:
            path = posixpath.normpath(posixpath.join(posixpath.dirname(manifest), included.group(1)))
            if path not in tree.files:
                raise AuditError(f"includes {included.group(1)}, which the tree does not hold")
            kept += _requirement_lines(tree, path, seen) if path not in seen else []
        elif _INDEX_OPTION.match(line):
            raise AuditError(_OWN_INDEX)
        elif re.match(r"(-c|--constraint)", line):
            raise AuditError("uses a constraints file, which this check does not read")
        elif re.match(r"(-e|--editable)", line):
            kept.append(re.sub(r"^(-e|--editable)[\s=]*", "./", line))
        elif line and not line.startswith("-"):
            kept.append(re.split(r"\s--", line, maxsplit=1)[0].strip())
    return kept


def read_uv_lock(manifest: str, text: str) -> Inventory:
    """The packages of one ``uv.lock``; runtime ones are those the project's own dependencies and extras reach."""
    found = Inventory(manifests=[manifest])
    try:
        entries = [entry for entry in tomllib.loads(text).get("package", []) if isinstance(entry, dict)]
    except tomllib.TOMLDecodeError as exc:
        found.unresolved.append((manifest, f"is not TOML: {exc}"))
        return found
    own = [entry for entry in entries if {"editable", "virtual", "directory"} & set(_table(entry, "source"))]
    wanted = {name for entry in own for name in _edges(entry, runtime_only=True)}
    direct = wanted | {name for entry in own for name in _edges(entry, runtime_only=False)}
    runtime = _reach(wanted, entries)
    for entry in entries:
        name = str(entry.get("name"))
        if entry in own:
            continue
        if _table(entry, "source").get("registry") not in PUBLIC_INDEXES:
            found.left_out.append((manifest, name, "not from the public Python index"))
            continue
        found.packages.append(
            Package(PYPI, name, str(entry.get("version")), manifest, name in direct, name in runtime))
    return found


def _edges(entry: dict[str, object], *, runtime_only: bool) -> list[str]:
    lists: list[object] = [entry.get("dependencies")]
    extras = _table(entry, "optional-dependencies")
    lists += [extras[name] for name in extras if not (runtime_only and is_development(name))]
    if not runtime_only:
        lists += _table(entry, "dev-dependencies").values()
    return [str(one["name"]) for edges in lists if isinstance(edges, list) for one in edges]


def _reach(start: set[str], entries: list[dict[str, object]]) -> set[str]:
    edges: dict[str, set[str]] = {}
    for entry in entries:
        edges.setdefault(str(entry.get("name")), set()).update(_edges(entry, runtime_only=True))
    reached, todo = set(start), list(start)
    while todo:
        new = edges.get(todo.pop(), set()) - reached
        reached |= new
        todo += new
    return reached
