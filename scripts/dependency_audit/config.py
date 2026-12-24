"""The ``dependency_audit`` settings of the audited tree's ``.hstack.yaml``.

Read from the file itself, not from a rendered copy, so that accepting an advisory is one change that takes effect at
the next run. ``hstack sync`` validates the section with this same parser (``src/hstack/dependency_audit_policy.py``).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .model import SEVERITIES, Advisory, AuditError
from .tree import Tree

CONFIG = ".hstack.yaml"
SECTION = "dependency_audit"
KEYS = ("enabled", "fail_on", "accepted")
ACCEPTED_KEYS = ("id", "reason", "until")
DEFAULT_FAIL_ON = "high"


@dataclass(frozen=True)
class Accepted:
    """One advisory tolerated until the end of a day."""

    id: str
    reason: str
    until: dt.date


@dataclass(frozen=True)
class Settings:
    """The validated settings."""

    enabled: bool = True
    fail_on: str = DEFAULT_FAIL_ON
    accepted: tuple[Accepted, ...] = ()

    def expired(self, today: dt.date) -> list[Accepted]:
        """The entries whose end date has passed: they accept nothing any more."""
        return [entry for entry in self.accepted if entry.until < today]

    def acceptance(self, advisory: Advisory, today: dt.date) -> str:
        """Why and until when this advisory is accepted, or nothing."""
        for entry in self.accepted:
            if entry.id in advisory.names() and entry.until >= today:
                return f"until {entry.until}: {entry.reason}"
        return ""


def load(tree: Tree) -> Settings:
    """The settings of the audited tree; the defaults where it has no ``.hstack.yaml`` or no section."""
    if CONFIG not in tree.files:
        return Settings()
    try:
        import yaml
    except ImportError as exc:
        raise AuditError(f"{CONFIG}: this Python cannot read YAML (pip install PyYAML): {exc}") from exc
    try:
        config: object = yaml.safe_load(tree.read(CONFIG))
    except yaml.YAMLError as exc:
        raise AuditError(f"{CONFIG}: is not YAML: {exc}") from exc
    if not isinstance(config, dict):
        raise AuditError(f"{CONFIG}: is not a mapping")
    return parse(config)


def parse(config: dict[object, object], where: str = CONFIG) -> Settings:
    """The settings a parsed ``.hstack.yaml`` declares; ``where`` names that file in every error."""
    if SECTION not in config:
        return Settings()
    block = _mapping(config[SECTION], where, SECTION, KEYS)
    enabled, fail_on = block.get("enabled", True), block.get("fail_on", DEFAULT_FAIL_ON)
    if not isinstance(enabled, bool):
        raise AuditError(f"{where}: `{SECTION}.enabled` must be true or false; got {enabled!r}")
    if fail_on not in SEVERITIES:
        raise AuditError(f"{where}: `{SECTION}.fail_on` must be one of {', '.join(SEVERITIES)}; got {fail_on!r}")
    entries = block.get("accepted", [])
    if not isinstance(entries, list):
        raise AuditError(f"{where}: `{SECTION}.accepted` must be a list; got {entries!r}")
    return Settings(enabled, str(fail_on), tuple(_accepted(entry, where, n) for n, entry in enumerate(entries)))


def _mapping(value: object, where: str, key: str, allowed: tuple[str, ...]) -> dict[object, object]:
    if not isinstance(value, dict):
        raise AuditError(f"{where}: `{key}` must be a mapping; got {value!r}")
    unknown = sorted(str(name) for name in value if name not in allowed)
    if unknown:
        raise AuditError(f"{where}: `{key}` has unknown keys {unknown}; allowed: {', '.join(allowed)}")
    return value


def _accepted(value: object, where: str, position: int) -> Accepted:
    key = f"{SECTION}.accepted[{position}]"
    entry = _mapping(value, where, key, ACCEPTED_KEYS)
    advisory, reason, until = (entry.get(name) for name in ACCEPTED_KEYS)
    for name, text in (("id", advisory), ("reason", reason)):
        if not isinstance(text, str) or not text.strip():
            raise AuditError(f"{where}: `{key}.{name}` must be a non-empty string; got {text!r}")
    return Accepted(str(advisory).strip(), " ".join(str(reason).split()), _day(until, f"{where}: `{key}.until`"))


def _day(value: object, named: str) -> dt.date:
    # YAML reads an unquoted 2027-01-31 as a date, and a quoted one as a string.
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    try:
        return dt.date.fromisoformat(value if isinstance(value, str) else "")
    except ValueError:
        raise AuditError(f"{named} must be the last accepted day, YYYY-MM-DD; got {value!r}") from None
