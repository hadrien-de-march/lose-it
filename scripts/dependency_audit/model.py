"""The facts the dependency audit passes between its parts, and how versions compare (scripts/dependency_audit)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

PYPI = "PyPI"
NPM = "npm"
#: From least to most severe.
SEVERITIES = ("low", "medium", "high", "critical")
#: Counts as at every threshold: nothing proves that such a hole is below it.
UNKNOWN = "unknown"


class AuditError(Exception):
    """The audit cannot run as asked: bad settings, or a tree that cannot be read."""


@dataclass(frozen=True)
class Package:
    """One resolved package of a public registry, as one manifest brings it in."""

    ecosystem: str
    name: str
    version: str
    manifest: str
    direct: bool
    runtime: bool


@dataclass
class Inventory:
    """What the manifests of one tree declare, and what of it could not be looked at."""

    packages: list[Package] = field(default_factory=list)
    #: Every manifest looked at, with or without packages.
    manifests: list[str] = field(default_factory=list)
    #: ``(manifest, why)``: its packages are unknown, so it is never clean.
    unresolved: list[tuple[str, str]] = field(default_factory=list)
    #: ``(manifest, package, why)``: not from a public registry, so its name is never sent.
    left_out: list[tuple[str, str, str]] = field(default_factory=list)
    #: ``(file, what)``: installs outside the manifests, which this check does not look up.
    not_covered: list[tuple[str, str]] = field(default_factory=list)

    def add(self, other: Inventory) -> None:
        """Take in what another manifest declares."""
        self.packages += other.packages
        self.manifests += other.manifests
        self.unresolved += other.unresolved
        self.left_out += other.left_out
        self.not_covered += other.not_covered


@dataclass(frozen=True)
class Advisory:
    """One known hole of one package version, its aliases merged."""

    id: str
    aliases: tuple[str, ...]
    severity: str
    fixed: str | None
    summary: str

    def names(self) -> frozenset[str]:
        """Every id this hole is known by."""
        return frozenset({self.id, *self.aliases})


@dataclass(frozen=True)
class Hole:
    """An advisory that applies to a package of the tree; ``accepted`` says until when and why it is tolerated."""

    package: Package
    advisory: Advisory
    accepted: str = ""

    def step(self) -> str:
        """How far the version that fixes it is."""
        return upgrade_step(self.package.version, self.advisory.fixed)


def at_or_over(severity: str, threshold: str) -> bool:
    """Whether ``severity`` reaches ``threshold``; an unknown severity always does."""
    return severity == UNKNOWN or SEVERITIES.index(severity) >= SEVERITIES.index(threshold)


def canonical_name(name: str) -> str:
    """The one spelling of a PyPI name (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


_PRE_RANK = {"dev": -4, "a": -3, "alpha": -3, "b": -2, "beta": -2, "c": -1, "rc": -1, "pre": -1, "preview": -1}


def version_key(version: str) -> tuple[tuple[int, ...], tuple[tuple[int, int, str], ...]]:
    """An ordering of PEP 440 and semver versions: the release numbers, then what follows them.

    A pre-release sorts before its release, a post-release after it. A local or build part (``+cu121``) is ignored.
    """
    text = version.strip().lower().lstrip("v=").split("+", 1)[0]
    match = re.match(r"(?:\d+!)?(\d+(?:\.\d+)*)", text)
    if match is None:
        return (0,), ((-9, 0, text),)
    release = tuple(int(part) for part in match.group(1).split("."))
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    suffix = text[match.end():]
    rest = re.findall(r"[a-z]+|\d+", suffix)
    if not rest:
        return release, ((0, 0, ""),)
    word_rank = -1 if suffix.startswith("-") and rest[0] != "post" else 1
    return release, tuple(_tail_part(part, word_rank) for part in rest)


def _tail_part(part: str, word_rank: int) -> tuple[int, int, str]:
    if part.isdigit():
        return word_rank, int(part), ""
    return _PRE_RANK.get(part, word_rank), 0, part


def upgrade_step(current: str, fixed: str | None) -> str:
    """``patch``, ``minor`` or ``major``: how far the fixed version is; ``none`` when no version fixes it."""
    if not fixed:
        return "none"
    old, new = (version_key(value)[0] + (0, 0) for value in (current, fixed))
    if old[0] != new[0]:
        return "major"
    return "minor" if old[1] != new[1] else "patch"
