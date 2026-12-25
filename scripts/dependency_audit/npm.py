"""npm manifests: a ``package-lock.json`` states every version, a ``package.json`` alone does not."""

from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase

from .model import NPM, Inventory, Package

PUBLIC_REGISTRIES = ("https://registry.npmjs.org/", "https://registry.yarnpkg.com/")
LOCKS = ("package-lock.json", "npm-shrinkwrap.json")
_DECLARED = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
#: How many names of an out-of-date lock file a reason spells out.
_SHOWN = 5


def read_lock(manifest: str, text: str) -> Inventory:
    """The packages of one lock file, version 2 or 3."""
    found = Inventory(manifests=[manifest])
    entries = _entries(text)
    if isinstance(entries, str):
        found.unresolved.append((manifest, entries))
        return found
    own = {key: entry for key, entry in entries.items() if "node_modules/" not in key}
    direct = {name for entry in own.values() for name in _declared_names(entry)}
    sourceless = 0
    for key, entry in entries.items():
        if key in own or entry.get("link"):
            continue
        name = str(entry.get("name") or key.rsplit("node_modules/", 1)[1])
        source = str(entry.get("resolved") or "")
        if not entry.get("version") or not (source or entry.get("inBundle")):
            sourceless += 1
        elif source and not source.startswith(PUBLIC_REGISTRIES):
            found.left_out.append((manifest, name, "not from the public npm registry"))
        else:
            # A nested copy is another package's choice of version, even when the project also names the package.
            is_direct = key == f"node_modules/{name}" and name in direct
            found.packages.append(
                Package(NPM, name, str(entry["version"]), manifest, is_direct, not entry.get("dev")))
    if sourceless:
        found.unresolved.append((manifest, f"{sourceless} packages state no version or no registry"))
    return found


def _entries(text: str) -> dict[str, dict[str, object]] | str:
    """The lock's ``packages`` map, or why it cannot be used."""
    try:
        lock = json.loads(text)
    except ValueError as exc:
        return f"is not JSON: {exc}"
    entries = lock.get("packages") if isinstance(lock, dict) else None
    if not isinstance(entries, dict) or not all(isinstance(entry, dict) for entry in entries.values()):
        return "has no `packages` map (lock file version 1); rewrite it with npm 7 or newer"
    return entries


def _declared(entry: dict[str, object]) -> set[tuple[str, str]]:
    """Each declared name with its range, whatever the block: npm drops one that two blocks name from the first."""
    blocks = [entry.get(kind) for kind in _DECLARED]
    return {(name, str(wanted)) for block in blocks if isinstance(block, dict) for name, wanted in block.items()}


def _declared_names(entry: dict[str, object]) -> list[str]:
    blocks = [entry.get(kind) for kind in _DECLARED]
    return [name for block in blocks if isinstance(block, dict) for name in block]


def _workspaces(entry: dict[str, object]) -> list[str]:
    """The workspace patterns of a root ``package.json``, or of the root entry of its lock file, in either form."""
    listed = entry.get("workspaces")
    if isinstance(listed, dict):
        listed = listed.get("packages")
    return [one for one in listed if isinstance(one, str)] if isinstance(listed, list) else []


def _root_workspaces(lock_text: str) -> list[str]:
    """The workspace patterns a lock file holds for its own root."""
    entries = _entries(lock_text)
    return [] if isinstance(entries, str) else _workspaces(entries.get("", {}))


def _missing(data: dict[str, object], own: dict[str, object], *, is_root: bool) -> list[str]:
    """What a ``package.json`` declares otherwise than its lock file entry; npm reads only a root's workspaces.

    The patterns are compared in their order, which decides what a ``!`` takes out: others than those of the lock file
    may name packages nobody looked up."""
    names = {name for name, _ in _declared(data) - _declared(own)}
    return [*sorted(names), *(["its workspaces"] if is_root and _workspaces(data) != _workspaces(own) else [])]


def read_unlocked(manifest: str, text: str, locks: dict[str, str]) -> Inventory:
    """A ``package.json``: covered by a lock file that holds all it declares, or else unresolved."""
    found = Inventory(manifests=[manifest])
    try:
        data = json.loads(text)
    except ValueError as exc:
        found.unresolved.append((manifest, f"is not JSON: {exc}"))
        return found
    if not isinstance(data, dict):
        found.unresolved.append((manifest, "is not a JSON object"))
        return found
    covered, stale, own, roots = _against_locks(manifest, data, locks)
    # The workspace root's lock file is unresolved too, also when another one covers the package: a hole it held is not
    # known to be gone. Nor does another one answer for the workspaces this folder declares as a root of its own.
    if covered:
        return Inventory(unresolved=[*own, *roots])
    if why := stale or _unlocked(data):
        found.unresolved += [(manifest, why), *roots]
    return found


def _against_locks(
    manifest: str, data: dict[str, object], locks: dict[str, str],
) -> tuple[bool, str, list[tuple[str, str]], list[tuple[str, str]]]:
    """Whether a lock file covers the package, else why not; its own lock file's workspace mismatch; the parents' ones.

    The reason is that of the package's own lock file first: a parent's is named by its own line in any case."""
    folder = manifest.rpartition("/")[0]
    covered, mine, parents = False, "", ""
    own: list[tuple[str, str]] = []
    roots: list[tuple[str, str]] = []
    for lock, lock_text in locks.items():
        if not _covers(lock, lock_text, folder):
            continue
        if not (differs := _differs(data, lock, lock_text, folder)):
            covered = True
            continue
        reason = f"declares {differs} otherwise than {lock}, which is out of date"
        if lock.rpartition("/")[0] != folder:
            parents = reason
            roots.append((lock, f"does not hold what {manifest} declares"))
            continue
        mine = reason
        if _workspaces(data) != _root_workspaces(lock_text):
            own = [(manifest, reason)]
    return covered, mine or parents, own, roots


def _differs(data: dict[str, object], lock: str, text: str, folder: str) -> str:
    """What the package in ``folder`` declares otherwise than ``lock``; nothing when that holds all of it.

    A name that only the lock still holds is looked up all the same, so it hides nothing."""
    entries, lock_folder = _entries(text), lock.rpartition("/")[0]
    if isinstance(entries, str):
        return ""  # the lock file is itself named unresolved
    inner = folder[len(lock_folder):].strip("/")
    missing = _missing(data, entries.get(inner, {}), is_root=lock_folder == folder)
    if not missing and inner and inner not in entries:
        return "its place in the workspaces"  # it asks for no package, but the lock file does not know it
    more = f" and {len(missing) - _SHOWN} more" if len(missing) > _SHOWN else ""
    return f"{', '.join(missing[:_SHOWN])}{more}"


def _unlocked(data: dict[str, object]) -> str:
    """Why a ``package.json`` that no lock file covers is unresolved; nothing when it asks for no package."""
    declared = _declared_names(data)
    if declared:
        return f"declares {len(declared)} packages and has no package-lock.json"
    return "declares workspaces and has no package-lock.json" if data.get("workspaces") else ""


def _covers(lock: str, text: str, folder: str) -> bool:
    """Whether the package in ``folder`` is this lock file's to hold: its root, an entry or a declared workspace."""
    lock_folder = lock.rpartition("/")[0]
    if lock_folder == folder:
        return True
    prefix = f"{lock_folder}/" if lock_folder else ""
    if not folder.startswith(prefix):
        return False
    entries = _entries(text)
    if isinstance(entries, str):
        return False
    inner = folder[len(prefix):]
    # A lock file written before the workspace was added declares its pattern and holds no entry for it.
    return inner in entries or _is_workspace(inner, _workspaces(entries.get("", {})))


def _is_workspace(folder: str, patterns: list[str]) -> bool:
    """Whether the root's patterns take ``folder`` in, read in order as npm does: ``!`` takes a folder out again."""
    inside = False
    for pattern in (one for written in patterns for one in _alternatives(written)):
        steps = [step for step in pattern.removeprefix("!").split("/") if step not in ("", ".")]
        if _matches(folder.split("/"), steps):
            inside = not pattern.startswith("!")
    return inside


def _alternatives(pattern: str) -> list[str]:
    """``{apps,libs}/*`` as ``apps/*`` and ``libs/*``."""
    braces = re.search(r"\{([^{}]*,[^{}]*)\}", pattern)
    if braces is None:
        return [pattern]
    before, after = pattern[:braces.start()], pattern[braces.end():]
    return [one for part in braces.group(1).split(",") for one in _alternatives(f"{before}{part}{after}")]


def _matches(folders: list[str], steps: list[str]) -> bool:
    """Whether a glob, split at ``/``, names this folder: ``*`` stays inside one step, ``**`` is any number of them."""
    if not steps:
        return not folders
    if steps[0] == "**":
        return any(_matches(folders[skipped:], steps[1:]) for skipped in range(len(folders) + 1))
    return bool(folders) and fnmatchcase(folders[0], steps[0]) and _matches(folders[1:], steps[1:])
