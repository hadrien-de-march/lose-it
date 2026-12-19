"""The catalogue of ``disk_sources.py``: the hosts, the partition of each volume, the class rules and the optimizations.

The catalogue is data, never code: a new source split, class rule or optimization is a JSON edit. Which file is read:

1. ``--catalog <file>`` when given;
2. else the host-local ``<state>/catalog.json`` when it exists (``<state>`` is ``--state``, default
   ``~/.hstack/disk-sources``): the directories that fill a disk are the host's, like the runway recorder's
   growers file;
3. else the generic default shipped beside this script (``disk_sources_catalog.json``, managed: edit a copy, never it).

This module loads it, refuses a malformed one by naming the file and the broken key, and answers two questions: which
paths split a host's volume, and which class and owner a source's display path carries.

Display paths: a path under the home folder reads ``~/...``; every other path is absolute from the volume's data root.
Every ancestor of a split is a split too (added when the catalogue does not list it), else the split's
bytes would be counted twice; a split that does not exist on this host holds nothing and yields no source.
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

DEFAULT_CATALOG: Final = Path(__file__).with_name("disk_sources_catalog.json")
DEFAULT_STATE: Final = "~/.hstack/disk-sources"
LOCAL_CATALOG: Final = "catalog.json"
CLASSES: Final = ("SOURCE", "REPORT", "RECOMPUTABLE", "CACHE", "LOG", "TRANSCRIPT", "WORKTREE", "CONTAINER", "USER",
                  "SYSTEM")
UNCLASSED: Final = "UNCLASSED"  # No rule matches: named in the table, never folded silently into a class.
TOP_FILES: Final = "(top files)"
MACOS_DATA_ROOT: Final = "/System/Volumes/Data"  # macOS firmlinks make `/` a union; the data volume is not.
EFFECT_KINDS: Final = ("share_of_sources", "rate_cut")


class CatalogError(ValueError):
    """The catalogue is malformed; the message names the file and the key."""


@dataclass(frozen=True)
class Host:
    name: str
    label: str
    home: str
    data_root: str
    splits: tuple[str, ...]

    def real(self, canonical: str) -> str:
        """The path to read for a canonical one: under the data root."""
        root = self.data_root.rstrip("/")
        return canonical if not root else (root + canonical if canonical != "/" else root)

    def display(self, canonical: str) -> str:
        home = self.home.rstrip("/")
        return "~" + canonical[len(home):] if canonical == home or canonical.startswith(home + "/") else canonical


@dataclass(frozen=True)
class Catalog:
    path: Path
    hosts: dict[str, Host]
    rules: tuple[dict[str, str], ...]
    optimizations: tuple[dict[str, Any], ...]

    def classify(self, display: str) -> tuple[str, str]:
        """(class, owner) of a display path: the first rule whose glob matches; UNCLASSED when none does."""
        for rule in self.rules:
            if fnmatch.fnmatchcase(display, rule["glob"]):
                return rule["class"], rule["owner"]
        return UNCLASSED, "unknown"


def expand(text: str, home: str) -> str:
    """``~`` and ``~/x`` against ``home`` (the caller's, so a test names its own); every other path unchanged."""
    return home if text == "~" else (home.rstrip("/") + text[1:] if text.startswith("~/") else text)


def state_dir(state: str | None, home: str) -> Path:
    return Path(expand(state or DEFAULT_STATE, home))


def catalog_path(explicit: str | None, state: Path) -> Path:
    """The catalogue to read: ``--catalog``, else the host-local one in the state folder, else the shipped default."""
    if explicit:
        return Path(explicit)
    local = state / LOCAL_CATALOG
    return local if local.exists() else DEFAULT_CATALOG


def data_root(raw: Any) -> str:
    """The host's data root: ``auto`` (the default) is the macOS data volume where it exists, else ``/``."""
    if raw in (None, "auto"):
        return MACOS_DATA_ROOT if os.path.isdir(MACOS_DATA_ROOT) else "/"
    return str(raw)


def _ancestors(path: str) -> list[str]:
    out = []
    while path != "/":
        path = os.path.dirname(path) or "/"
        out.append(path)
    return out[::-1]


def _split(name: str, value: Any, home: str, where: Path) -> str:
    """One declared split as a canonical absolute path: a nonempty string, ``~`` expanded, with no empty, ``.`` or
    ``..`` component (``//cache`` would make ``_ancestors`` loop; ``/../x`` would leave the data root)."""
    if not isinstance(value, str) or not value:
        raise CatalogError(f"{where}: hosts.{name}.splits holds {value!r}; each split is a nonempty path string")
    path = expand(value, home)
    pieces = path.rstrip("/").split("/")[1:] if path.rstrip("/") else []
    if not path.startswith("/") or any(piece in ("", ".", "..") for piece in pieces):
        raise CatalogError(f"{where}: hosts.{name}.splits holds {value!r}; splits must be absolute paths or ~ paths "
                           "with no empty, `.` or `..` component")
    return path.rstrip("/") or "/"


def _splits(name: str, raw: dict[str, Any], home: str, where: Path) -> tuple[str, ...]:
    """The host's splits, each preceded by its ancestors (a child of an ancestor that is not itself a split would
    count the split's bytes twice), ``/`` first."""
    values = raw.get("splits")
    if not isinstance(values, list) or not values:
        raise CatalogError(f"{where}: hosts.{name}.splits must be a nonempty list of absolute paths or ~ paths, "
                           f"got {values!r}")
    declared = [_split(name, value, home, where) for value in values]
    return tuple(dict.fromkeys(p for split in declared for p in (*_ancestors(split), split)))


def _host(name: str, raw: Any, home: str, where: Path) -> Host:
    if not isinstance(raw, dict) or raw.get("kind", "local") != "local":
        kind = raw.get("kind") if isinstance(raw, dict) else raw
        raise CatalogError(f"{where}: hosts.{name}.kind is {kind!r}; this census reads local hosts only (\"local\")")
    splits = _splits(name, raw, home, where)
    return Host(name, str(raw.get("label", name)), home, data_root(raw.get("data_root")), splits)


def _rules(raw: Any, where: Path) -> tuple[dict[str, str], ...]:
    out = []
    for index, rule in enumerate(raw or ()):
        valid = isinstance(rule, dict) and rule.get("glob") and rule.get("owner") and rule.get("class") in CLASSES
        if not valid:
            raise CatalogError(f"{where}: rules[{index}] = {rule!r}: needs glob, owner and a class among {CLASSES}")
        out.append({"glob": str(rule["glob"]), "class": str(rule["class"]), "owner": str(rule["owner"])})
    return tuple(out)


def _optimization(index: int, item: Any, where: Path) -> dict[str, Any]:
    keys = ("id", "title", "effect", "ai_pct", "ai_basis", "executor")
    missing = [key for key in keys if not isinstance(item, dict) or key not in item]
    if missing:
        raise CatalogError(f"{where}: optimizations[{index}] misses {missing}")
    effect = item["effect"]
    kind_ok = isinstance(effect, dict) and effect.get("kind") in EFFECT_KINDS
    kind, share = (effect.get("kind"), effect.get("share")) if isinstance(effect, dict) else (None, None)
    if not kind_ok or not _finite(share) or not 0 < share <= 1:
        raise CatalogError(f"{where}: optimizations[{index}].effect needs a kind among {EFFECT_KINDS} "
                           f"and a share in (0, 1], got kind {kind!r} and share {share!r}")
    cost = item["ai_pct"]
    if not _finite(cost) or not cost > 0:
        raise CatalogError(f"{where}: optimizations[{index}].ai_pct must be a finite number above 0 "
                           f"(nothing is free), got {cost!r}")
    return dict(item)


def _finite(value: Any) -> bool:
    """A JSON number that is finite: never a string, ``null``, a boolean, ``Infinity`` or ``NaN``."""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer past the float range, such as 10 ** 309
        return False


def load(path: Path, home: str | None = None) -> Catalog:
    """The catalogue at ``path``; ``home`` replaces the process's home folder (tests). Malformed raises CatalogError."""
    home = home or os.path.expanduser("~")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CatalogError(f"{path}: cannot be read as JSON: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("hosts"), dict) or not raw["hosts"]:
        raise CatalogError(f"{path}: `hosts` is missing or empty")
    hosts = {name: _host(name, body, home, path) for name, body in raw["hosts"].items()}
    optimizations = tuple(_optimization(i, item, path) for i, item in enumerate(raw.get("optimizations") or ()))
    return Catalog(path, hosts, _rules(raw.get("rules"), path), optimizations)
