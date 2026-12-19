"""The ONE validator of the ``conflict_autoresolve`` section of `.hstack.yaml`, run by the resolver and `hstack sync`.

The resolver (``conflict_autoresolve_registry.py``) reads the section from the BASE commit's `.hstack.yaml`;
``hstack sync`` (every ``load_config``, through ``hstack.conflict_autoresolve_policy``) reads it from the consumer's
own file, so a malformed declaration is refused where it was typed, not on the first conflicted PR. Both call
:func:`parse_section` from this file: it imports nothing from its siblings, so the packaged copy imports as
``hstack.resources.templates.scripts.conflict_autoresolve_config`` and the rendered copy as a plain module::

    conflict_autoresolve:
      registry:                     # required when the section is present; [] registers nothing
        - {path: "docs/plans/*.md", rule: markdown-as-built-sections}
      alembic_check: true           # optional, default false (plan row b3c)
    templates:
      alembic: true                 # the alembic group renders the graph reader the check runs
    alembic:
      versions_dir: backend/alembic/versions

``alembic_check: true`` makes ``--dry-run`` and ``--apply`` refuse a merge that leaves the alembic chain with more
than one head (or a missing parent, a duplicate id, a cycle). It reuses the ``alembic`` template group: its graph
reader and its ``alembic.versions_dir`` knob, never a second reader or path; ``alembic_check: true`` without the
group on and that knob set is refused.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

SECTION: Final = "conflict_autoresolve"
ALEMBIC_CHECK_KEY: Final = "alembic_check"
SECTION_KEYS: Final = frozenset({"registry", ALEMBIC_CHECK_KEY})

#: Each rule kind and the extra keys its entry carries; every extra key is a required non-empty string.
RULE_KEYS: Final[Mapping[str, frozenset[str]]] = {
    "markdown-as-built-sections": frozenset(),
    "json-list-map": frozenset(),
    "py-tuple": frozenset({"tuple", "ctor", "key_field"}),
}


class RegistryError(Exception):
    """A `.hstack.yaml` declares a ``conflict_autoresolve`` section that cannot be read; the message names the file
    and the entry."""


@dataclass(frozen=True)
class EntrySpec:
    """One validated registry entry: its fnmatch pattern, its rule kind and that kind's extra keys."""

    pattern: str
    kind: str
    options: tuple[tuple[str, str], ...] = ()

    def option(self, name: str) -> str:
        return dict(self.options)[name]


@dataclass(frozen=True)
class Section:
    """``entries`` is ``None`` when the section is absent (the resolver's default registry applies);
    ``alembic_versions_dir`` is ``None`` unless ``alembic_check: true``."""

    entries: tuple[EntrySpec, ...] | None
    alembic_versions_dir: str | None = None


def parse_entry(where: str, item: object) -> EntrySpec:
    if not isinstance(item, dict):
        raise RegistryError(f"{where}: expected a mapping with `path` and `rule`; got {item!r}")
    pattern, kind = item.get("path"), item.get("rule")
    if not isinstance(pattern, str) or not pattern:
        raise RegistryError(f"{where}: `path` must be a non-empty fnmatch pattern; got {pattern!r}")
    if not isinstance(kind, str) or kind not in RULE_KEYS:
        raise RegistryError(f"{where}: `rule` must be one of {sorted(RULE_KEYS)}; got {kind!r}")
    extra = RULE_KEYS[kind]
    unknown = sorted(str(key) for key in item if key not in {"path", "rule"} | extra)
    if unknown:
        allowed = sorted({"path", "rule"} | extra)
        raise RegistryError(f"{where}: rule {kind} takes no key(s) {unknown}; allowed: {allowed}")
    missing = sorted(name for name in extra if not isinstance(item.get(name), str) or not item.get(name))
    if missing:
        raise RegistryError(f"{where}: rule {kind} needs non-empty string(s) {missing}; got {dict(item)!r}")
    return EntrySpec(pattern, kind, tuple(sorted((name, str(item[name])) for name in extra)))


def _versions_dir(label: str, config: Mapping[object, object]) -> str:
    """The migrations directory of the ``alembic`` template group, required once ``alembic_check`` is on: the group
    renders the graph reader the check runs (``alembic_union_graph.py``), and its own loader and that reader judge
    the directory's shape."""
    templates = config.get("templates")
    if not isinstance(templates, dict) or templates.get("alembic") is not True:
        raise RegistryError(f"{label}: `{SECTION}.{ALEMBIC_CHECK_KEY}: true` needs the alembic template group "
                            f"(`templates.alembic: true`), whose alembic_union_graph.py reads the chain")
    block = config.get("alembic")
    value = block.get("versions_dir") if isinstance(block, dict) else None
    if not isinstance(value, str) or not value:
        raise RegistryError(f"{label}: `{SECTION}.{ALEMBIC_CHECK_KEY}: true` needs `alembic.versions_dir` (the "
                            f"repo-relative migrations directory, e.g. backend/alembic/versions); got {block!r}")
    return value


def _alembic_dir(label: str, config: Mapping[object, object], section: Mapping[object, object]) -> str | None:
    flag = section.get(ALEMBIC_CHECK_KEY, False)
    if not isinstance(flag, bool):
        raise RegistryError(f"{label}: `{SECTION}.{ALEMBIC_CHECK_KEY}` must be true or false; got {flag!r}")
    return _versions_dir(label, config) if flag else None


def parse_section(label: str, config: Mapping[object, object]) -> Section:
    """The validated section of a parsed `.hstack.yaml` (``label`` names it in every error)."""
    if SECTION not in config:  # only an ABSENT key means the default; an explicit null is malformed
        return Section(None)
    section = config[SECTION]
    if not isinstance(section, dict) or "registry" not in section or not set(section) <= SECTION_KEYS:
        raise RegistryError(f"{label}: `{SECTION}` must be a mapping holding exactly `registry`, and optionally "
                            f"`{ALEMBIC_CHECK_KEY}`; got {section!r}")
    entries = section["registry"]
    if not isinstance(entries, list):
        raise RegistryError(f"{label}: `{SECTION}.registry` must be a list of entries; got {entries!r}")
    specs = tuple(parse_entry(f"{label}: `{SECTION}.registry[{index}]`", item) for index, item in enumerate(entries))
    return Section(specs, _alembic_dir(label, config, section))
