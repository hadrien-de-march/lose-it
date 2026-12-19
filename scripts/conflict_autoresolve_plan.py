"""The read-only PLAN of ``conflict_autoresolve`` for one PR head against main.

Ported from lose-it ``scripts/conflict_autoresolve_plan.py`` (origin/main d793aac); the registry is no
longer hardcoded here but read from the base's `.hstack.yaml` (``conflict_autoresolve_registry``).

A file is resolved ONLY when the registry lists it with its merge rule. Every other conflicted path, and every
conflict kind other than a content or add/add conflict on a regular file, refuses the whole PR: the resolver
never resolves part of a merge, and never a file it does not know (the owner does).

When the base opts in (``conflict_autoresolve.alembic_check: true``, plan row b3c), an otherwise resolvable merge
is also refused when its merged tree leaves the alembic chain of ``alembic.versions_dir`` with more than one head
(``conflict_autoresolve_alembic.py``); ``--apply`` checks the merge commit itself again before the push.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from conflict_autoresolve_alembic import alembic_refusal
from conflict_autoresolve_blocks import MergeRefusedError
from conflict_autoresolve_git import (
    DECIDABLE_KINDS,
    REGULAR_FILE_MODE,
    Conflict,
    MergeReading,
    blob,
    file_at,
    read_merge,
)
from conflict_autoresolve_registry import CONFIG_PATH, Entry, Settings, load_settings, rule_for


@dataclass(frozen=True)
class FilePlan:
    path: str
    rule: str
    text: str


@dataclass(frozen=True)
class Plan:
    head: str
    main: str
    files: tuple[FilePlan, ...]
    refusals: tuple[str, ...]
    #: The migrations directory whose chain must keep one head, when the base opts in; else ``None``.
    alembic_versions_dir: str | None = None

    @property
    def clean(self) -> bool:
        """No conflict at all: nothing to resolve, nothing to push."""
        return not self.files and not self.refusals

    @property
    def resolvable(self) -> bool:
        return bool(self.files) and not self.refusals


def base_settings(repo: Path, main: str) -> Settings:
    """The registry and alembic opt-in main's own `.hstack.yaml` declares: never the PR head's. Raises
    ``RegistryError``."""
    return load_settings(f"{main[:12]}:{CONFIG_PATH}", file_at(repo, main, CONFIG_PATH))


def _kind_refusals(reading: MergeReading) -> list[str]:
    return [f"git reports a {kind} conflict, which no rule decides: {line}"
            for kind, line in reading.kinds if kind not in DECIDABLE_KINDS]


def resolve_conflict(repo: Path, registry: tuple[Entry, ...], conflict: Conflict) -> FilePlan:
    rule = rule_for(registry, conflict.path)
    if rule is None:
        raise MergeRefusedError(f"{conflict.path}: not in the append-only registry; its owner resolves it")
    if conflict.modes != {REGULAR_FILE_MODE}:
        raise MergeRefusedError(f"{conflict.path}: mode(s) {sorted(conflict.modes)} are not a regular file")
    if 2 not in conflict.stages or 3 not in conflict.stages:
        raise MergeRefusedError(f"{conflict.path}: one side deleted the file (modify/delete); not an append")
    base = blob(repo, conflict.stages[1]) if 1 in conflict.stages else None
    text = rule.resolve(conflict.path, base, blob(repo, conflict.stages[2]), blob(repo, conflict.stages[3]))
    return FilePlan(conflict.path, rule.name, text)


def build_plan(repo: Path, head: str, main: str) -> Plan:
    """Every conflicted path resolved by its rule, or the reasons the PR is left to its owner."""
    settings = base_settings(repo, main)  # validated on every run, a clean merge included
    reading = read_merge(repo, head, main)
    refusals = _kind_refusals(reading)
    files: list[FilePlan] = []
    for conflict in reading.conflicts:
        try:
            files.append(resolve_conflict(repo, settings.registry, conflict))
        except MergeRefusedError as exc:
            refusals.append(str(exc))
    versions_dir = settings.alembic_versions_dir
    if files and not refusals and versions_dir is not None:  # only a merge that would be pushed is read
        chain = alembic_refusal(repo, reading.tree, versions_dir)
        if chain is not None:
            refusals.append(chain)
    return Plan(head, main, tuple(files), tuple(refusals), versions_dir)


def render_plan(pr: int, plan: Plan) -> str:
    lines = [f"conflict-autoresolve: PR #{pr} head {plan.head[:12]} against main {plan.main[:12]}"]
    if plan.clean:
        return "\n".join([*lines, "  no conflict with main: nothing to do"])
    lines += [f"  RESOLVE {file.path} by {file.rule}" for file in plan.files]
    lines += [f"  REFUSED {reason}" for reason in plan.refusals]
    verdict = "resolvable: one merge commit" if plan.resolvable else "left to the owner (nothing would be pushed)"
    return "\n".join([*lines, f"  verdict: {verdict}"])
