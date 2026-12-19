"""The REGISTRY of append-only files ``conflict_autoresolve`` may merge, declared in `.hstack.yaml`.

The donor (lose-it ``scripts/conflict_autoresolve_plan.py``, origin/main d793aac) hardcodes its
registry; here every consumer declares its own, so ONE canonical resolver serves every repository::

    conflict_autoresolve:
      registry:
        - {path: "docs/plans/*.md", rule: markdown-as-built-sections}
        - {path: "data/coverage.d/*.json", rule: json-list-map}
        - path: scripts/declarations.py
          rule: py-tuple
          tuple: DECLARATIONS      # the module-level tuple
          ctor: Declaration        # each entry is a Declaration(...) call
          key_field: revision      # keyed by this literal string argument

``path`` is an ``fnmatch`` pattern (case-sensitive; ``*`` also matches ``/``); the FIRST matching entry decides.
The registry is read from the BASE commit's `.hstack.yaml` (main's, never the PR head's: a PR may not widen what
the resolver touches). No `.hstack.yaml`, or no ``conflict_autoresolve`` key, means :data:`DEFAULT_REGISTRY`;
``registry: []`` registers nothing, so every conflict is left to its owner. Anything else that does not parse
raises :class:`RegistryError` naming the file, the entry and what was expected: never a silent default.

The section is validated by ``conflict_autoresolve_config.parse_section``, the ONE validator `hstack sync` runs
too (plan row b3c); this module only builds each validated entry's rule.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from conflict_autoresolve_config import SECTION, EntrySpec, RegistryError, Section, parse_section
from conflict_autoresolve_json import JsonFragmentRule
from conflict_autoresolve_rules import AsBuiltSectionsRule, PyTupleRule, Rule

CONFIG_PATH: Final = ".hstack.yaml"
__all__ = ["CONFIG_PATH", "DEFAULT_REGISTRY", "SECTION", "Entry", "RegistryError", "Settings", "load_registry",
           "load_settings", "parse_registry", "rule_for"]


@dataclass(frozen=True)
class Entry:
    pattern: str
    rule: Rule


@dataclass(frozen=True)
class Settings:
    """What the base's `.hstack.yaml` declares for the resolver: its registry and, when ``alembic_check`` is on,
    the migrations directory whose chain a merge must keep at one head."""

    registry: tuple[Entry, ...]
    alembic_versions_dir: str | None = None


#: Plan docs whose PRs only ever ADD `## PR <N> ... as built` sections: any other change merges only when one side
#: alone made it, so the default can never merge a real conflict.
DEFAULT_REGISTRY: Final[tuple[Entry, ...]] = (Entry("docs/plans/*.md", AsBuiltSectionsRule()),)

#: How each rule kind the shared validator accepts is built; ``RULE_KEYS`` there and this map name the same kinds.
BUILDERS: Final[Mapping[str, Callable[[EntrySpec], Rule]]] = {
    "markdown-as-built-sections": lambda _spec: AsBuiltSectionsRule(),
    "json-list-map": lambda _spec: JsonFragmentRule(),
    "py-tuple": lambda spec: PyTupleRule(f"py-tuple:{spec.option('tuple')}", spec.option("tuple"),
                                         spec.option("ctor"), spec.option("key_field")),
}


def _settings(section: Section) -> Settings:
    if section.entries is None:
        return Settings(DEFAULT_REGISTRY, section.alembic_versions_dir)
    entries = tuple(Entry(spec.pattern, BUILDERS[spec.kind](spec)) for spec in section.entries)
    return Settings(entries, section.alembic_versions_dir)


def parse_registry(label: str, config: Mapping[object, object]) -> tuple[Entry, ...]:
    """The registry a parsed `.hstack.yaml` declares (``label`` names it in errors)."""
    return _settings(parse_section(label, config)).registry


def load_settings(label: str, text: str | None) -> Settings:
    """The settings of a `.hstack.yaml` text; ``None`` (the base has no such file) means the default registry and
    no alembic check."""
    if text is None:
        return Settings(DEFAULT_REGISTRY)
    try:
        import yaml

        config: object = yaml.safe_load(text)
    except Exception as exc:  # PyYAML missing or bad YAML: one answer, with the cause named
        raise RegistryError(f"{label}: cannot be read: {type(exc).__name__}: {exc}") from exc
    if config is None:
        return Settings(DEFAULT_REGISTRY)
    if not isinstance(config, dict):
        raise RegistryError(f"{label}: is not a mapping")
    return _settings(parse_section(label, config))


def load_registry(label: str, text: str | None) -> tuple[Entry, ...]:
    """The registry of a `.hstack.yaml` text; ``None`` (the base has no such file) means the default."""
    return load_settings(label, text).registry


def rule_for(registry: tuple[Entry, ...], path: str) -> Rule | None:
    for entry in registry:
        if fnmatch.fnmatchcase(path, entry.pattern):
            return entry.rule
    return None
