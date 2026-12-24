"""npm manifests: a ``package-lock.json`` states every version, a ``package.json`` alone does not."""

from __future__ import annotations

import json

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


def read_unlocked(manifest: str, text: str, locks: dict[str, str]) -> Inventory:
    """A ``package.json``: covered by a lock file that holds all it declares, or else unresolved."""
    folder = manifest.rpartition("/")[0]
    found = Inventory(manifests=[manifest])
    try:
        data = json.loads(text)
    except ValueError as exc:
        found.unresolved.append((manifest, f"is not JSON: {exc}"))
        return found
    if not isinstance(data, dict):
        found.unresolved.append((manifest, "is not a JSON object"))
        return found
    why, roots = _unlocked(data), []
    for lock, lock_text in locks.items():
        if not _covers(lock, lock_text, folder):
            continue
        entries = _entries(lock_text)
        if isinstance(entries, str):
            return Inventory()  # the lock file is itself named unresolved
        own = entries.get(folder[len(lock.rpartition("/")[0]):].strip("/"), {})
        # One that only the lock still holds is looked up all the same, so it hides nothing.
        missing = sorted({name for name, _ in _declared(data) - _declared(own)})
        if not missing:
            return Inventory()
        more = f" and {len(missing) - _SHOWN} more" if len(missing) > _SHOWN else ""
        why = f"declares {', '.join(missing[:_SHOWN])}{more} otherwise than {lock}, which is out of date"
        if lock.rpartition("/")[0] != folder:
            roots.append((lock, f"does not hold what {manifest} declares"))
    if why:
        # The workspace root's lock file is unresolved too: a hole it held is not known to be gone.
        found.unresolved += [(manifest, why), *roots]
    return found


def _unlocked(data: dict[str, object]) -> str:
    """Why a ``package.json`` that no lock file covers is unresolved; nothing when it asks for no package."""
    declared = _declared_names(data)
    if declared:
        return f"declares {len(declared)} packages and has no package-lock.json"
    return "declares workspaces and has no package-lock.json" if data.get("workspaces") else ""


def _covers(lock: str, text: str, folder: str) -> bool:
    lock_folder = lock.rpartition("/")[0]
    if lock_folder == folder:
        return True
    prefix = f"{lock_folder}/" if lock_folder else ""
    if not folder.startswith(prefix):
        return False
    entries = _entries(text)
    return isinstance(entries, dict) and folder[len(prefix):] in entries
