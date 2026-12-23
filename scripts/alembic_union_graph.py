"""The alembic revision graph a tree declares, read STATICALLY, and what a merge adds to it.

Part of the alembic UNION guard — ``alembic_union_check.py`` carries the story.
This module is pure: no git, no network, no subprocess.

It reads ``revision`` / ``down_revision`` with ``ast.literal_eval`` and never
imports a migration: the sweep reads OTHER PRs' version files with a token that
can write commit statuses, so executing them (which ``ScriptDirectory`` does) is
not an option, and the runner has no project environment anyway. Any shape it cannot
read statically — a non-literal, a missing declaration, a syntax error — raises
:class:`UnionUnreadableError`, which every caller maps to exit 2 and a REFUSED
merge. A skipped file is a file that can collide undetected.

ONLY WHAT THE MERGE INTRODUCES REFUSES. A defect ``main`` already carries (the
duplicate a repair PR is in flight to fix) is announced but gates nothing:
refusing every PR while ``main`` is broken would refuse the repair too, and a
red ``main`` does not gate the repair either.

The versions directory is not a constant here: every entry point takes it as an
explicit argument (rendered from ``alembic.versions_dir`` in ``.hstack.yaml``)
and :func:`checked_versions_dir` refuses a value that is not a plain
repo-relative path.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

from alembic_union_bindings import dynamic_binding_lines
from alembic_union_cycles import cycles, cyclic_edges, parent_map

EXIT_CLEAN: Final[int] = 0
EXIT_DEFECT: Final[int] = 1
EXIT_UNREADABLE: Final[int] = 2

#: A repo-relative directory: plain path segments, no ``.``/``..``, no leading or
#: trailing ``/`` -- it is used as a git pathspec and a workflow ``paths`` filter.
_VERSIONS_DIR_RE: Final = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")

FindingKind = Literal["duplicate_revision", "multiple_heads", "dangling_parent", "cycle"]

#: Who brought a version file: "this PR #N", or "#M via <sha> on main".
Attribution = Callable[[str], str]

_DUPLICATE_REMEDY: Final[str] = (
    "  `alembic upgrade head` refuses a duplicate id, blocking every deploy.\n"
    "  Fix THIS PR before merging: give its migration the next free id and\n"
    "  re-parent it on the current head of main. (Once BOTH are on main the\n"
    "  only safe recovery is renaming one file's internal revision to '<id>b',\n"
    "  keeping both files, plus a no-op merge migration naming both. Never\n"
    "  delete one and renumber: a database stamped with it loses its history.)"
)
_HEADS_REMEDY: Final[str] = (
    "  `alembic upgrade head` refuses more than one head. Re-parent THIS\n"
    "  PR's migration on the current head of main before merging."
)


class UnionUnreadableError(RuntimeError):
    """The union could not be COMPUTED — exit 2, never reported as clean."""


def checked_versions_dir(value: str) -> str:
    """``value`` as a repo-relative versions directory, or UNREADABLE naming it."""
    segments = value.split("/")
    if not _VERSIONS_DIR_RE.fullmatch(value) or any(seg in {".", ".."} for seg in segments):
        raise UnionUnreadableError(
            f"versions directory {value!r} is not a plain repo-relative path (letters, digits, "
            "'_', '.', '-' segments joined by '/', no '.'/'..', no leading or trailing '/'); "
            "the graph it names cannot be read"
        )
    return value


@dataclass(frozen=True)
class Migration:
    """What one version file declares: its id and its parents."""

    path: str
    revision: str
    parents: tuple[str, ...]


def module_level_value(tree: ast.Module, name: str) -> ast.expr | None:
    """The value of the LAST module-level binding of ``name``, bare or annotated.

    The last binding is the one Python (and therefore alembic) sees. Both the
    bare (``revision = "0001"``) and the annotated (``revision: str = "0001"``)
    spellings exist in this repository; a reader matching only one silently
    drops the other from every scan built on it.
    """
    found: ast.expr | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
                found = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            found = node.value
    return found


def _refuse_dynamic_bindings(path: str, tree: ast.Module, name: str, allow_reflection: bool) -> None:
    """Refuse any way of writing ``name`` other than a plain top-level (annotated) assignment.

    Which id alembic sees is decided at import time; reading only the plain
    assignment would certify a value alembic may never load, so a file with any
    other binding is UNREADABLE, not clean (``alembic_union_bindings`` has the rule).
    """
    lines = dynamic_binding_lines(tree, name, allow_reflection=allow_reflection)
    if lines:
        raise UnionUnreadableError(
            f"{path}: `{name}` may be (re)bound at runtime at line(s) {', '.join(map(str, lines))} "
            "(a binding outside the plain top-level assignment, or a reflective namespace write). "
            "Which id alembic sees is decided at runtime; the union is UNREAD, not clean. Declare "
            "it once, as a plain module-level literal assignment."
        )


def _declared_literal(path: str, tree: ast.Module, name: str, why_required: str, allow_reflection: bool) -> object:
    """The static value of a REQUIRED module-level declaration, or UNREADABLE."""
    _refuse_dynamic_bindings(path, tree, name, allow_reflection)
    node = module_level_value(tree, name)
    if node is None:
        raise UnionUnreadableError(f"{path}: declares no module-level `{name}` — {why_required}")
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError) as exc:
        raise UnionUnreadableError(
            f"{path}: `{name}` is not a static literal ({ast.unparse(node)!r}: "
            f"{type(exc).__name__}). Alembic evaluates it at runtime, so it still "
            "claims a real id this check cannot see; the union is UNREAD, not clean."
        ) from exc


def _revision_of(path: str, tree: ast.Module, allow_reflection: bool) -> str:
    revision = _declared_literal(
        path,
        tree,
        "revision",
        "every *.py directly in the versions directory is a migration, and a file this "
        "check cannot key is a file that can collide undetected.",
        allow_reflection,
    )
    if not isinstance(revision, str) or not revision:
        raise UnionUnreadableError(
            f"{path}: `revision` is {revision!r} ({type(revision).__name__}), not a "
            "non-empty string — alembic keys the graph on strings."
        )
    return revision


def _parents_of(path: str, tree: ast.Module, allow_reflection: bool) -> tuple[str, ...]:
    value = _declared_literal(
        path, tree, "down_revision", "its place in the graph is unknown (alembic refuses it too).", allow_reflection
    )
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    # Only IMMUTABLE values are accepted: a list (or any container that can be
    # mutated after the literal is read -- by subscript, method or alias) may
    # hold different parents by the time alembic reads it.
    if isinstance(value, tuple) and all(isinstance(parent, str) for parent in value):
        return tuple(str(parent) for parent in value)
    raise UnionUnreadableError(
        f"{path}: `down_revision` is {value!r}; expected None, a string, or a tuple of strings "
        "(a list is mutable after the literal is read, so its runtime parents cannot be pinned)."
    )


def parse_migration(path: str, source: str, *, allow_reflection: bool = False) -> Migration:
    """Read ``revision`` and ``down_revision`` from one version file, statically.

    ``allow_reflection`` accepts a file that uses a reflective primitive (``globals()``) without spelling out a
    rebinding of either name; the merge guard leaves it off (``alembic_union_bindings.dynamic_binding_lines``)."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise UnionUnreadableError(
            f"{path}: is not valid Python ({exc.msg}, line {exc.lineno}). Alembic "
            "cannot import it either; until it parses, the revision it claims is unknown."
        ) from exc
    return Migration(path=path, revision=_revision_of(path, tree, allow_reflection),
                     parents=_parents_of(path, tree, allow_reflection))


@dataclass(frozen=True)
class RevisionGraph:
    """The alembic revision graph one tree's version files declare."""

    migrations: tuple[Migration, ...]

    def claimants(self) -> dict[str, tuple[str, ...]]:
        """Every revision id mapped to the files that claim it (sorted)."""
        claimed: dict[str, list[str]] = {}
        for migration in self.migrations:
            claimed.setdefault(migration.revision, []).append(migration.path)
        return {revision: tuple(sorted(paths)) for revision, paths in claimed.items()}

    def duplicates(self) -> dict[str, tuple[str, ...]]:
        return {rev: paths for rev, paths in self.claimants().items() if len(paths) > 1}

    def heads(self) -> tuple[str, ...]:
        """Ids no migration names as a parent — what ``alembic heads`` reports."""
        parents = {parent for migration in self.migrations for parent in migration.parents}
        return tuple(sorted({migration.revision for migration in self.migrations} - parents))

    def cycles(self) -> tuple[tuple[str, ...], ...]:
        """Every cycle of the parent relation -- found explicitly, since a cycle can
        coexist with a head elsewhere in the graph."""
        return cycles(parent_map((m.revision, m.parents) for m in self.migrations))

    def cyclic_edges(self) -> frozenset[tuple[str, str]]:
        """The ``child -> parent`` links that lie on a cycle -- what a merge adds or removes."""
        return cyclic_edges(parent_map((m.revision, m.parents) for m in self.migrations))

    def dangling(self) -> tuple[tuple[str, str], ...]:
        """``(file, parent)`` pairs whose parent no file in the tree declares."""
        known = {migration.revision for migration in self.migrations}
        return tuple(
            sorted(
                (migration.path, parent)
                for migration in self.migrations
                for parent in migration.parents
                if parent not in known
            )
        )


@dataclass(frozen=True)
class Finding:
    """One defect the merge would INTRODUCE into ``main``'s graph."""

    kind: FindingKind
    summary: str
    detail: str


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _is_inherited_duplicate(base: RevisionGraph, revision: str, paths: tuple[str, ...]) -> bool:
    """Main already carries exactly this collision (or a superset of it)."""
    return set(paths) <= set(base.claimants().get(revision, ()))


def _duplicate_findings(base: RevisionGraph, merged: RevisionGraph, attribute: Attribution) -> list[Finding]:
    findings: list[Finding] = []
    for revision, paths in sorted(merged.duplicates().items()):
        if _is_inherited_duplicate(base, revision, paths):
            continue
        findings.append(
            Finding(
                kind="duplicate_revision",
                summary=f"revision {revision} claimed {len(paths)}x: "
                + " vs ".join(f"{_basename(p)} ({attribute(p)})" for p in paths),
                detail=f"revision id {revision!r} would be claimed by {len(paths)} files:\n"
                + "".join(f"    - {p} ({attribute(p)})\n" for p in paths)
                + _DUPLICATE_REMEDY,
            )
        )
    return findings


def _head_findings(base: RevisionGraph, merged: RevisionGraph, attribute: Attribution) -> list[Finding]:
    base_heads, merged_heads = base.heads(), merged.heads()
    if len(merged_heads) <= max(1, len(base_heads)):
        return []
    claims = merged.claimants()
    lines = "".join(
        f"    - {head}: " + ", ".join(f"{p} ({attribute(p)})" for p in claims.get(head, ())) + "\n"
        for head in merged_heads
    )
    return [
        Finding(
            kind="multiple_heads",
            summary=f"{len(merged_heads)} heads after merge: " + ", ".join(merged_heads),
            detail=f"the merged graph has {len(merged_heads)} heads (main has "
            f"{len(base_heads)}):\n{lines}{_HEADS_REMEDY}",
        )
    ]


def _cycle_findings(base: RevisionGraph, merged: RevisionGraph, attribute: Attribution) -> list[Finding]:
    """A cycle refuses when one of its links is not ALREADY a cyclic link on ``main``.

    Only a link can be introduced; a cycle whose links main already closes (the
    same knot, or a smaller remnant of it after a partial repair) gates nothing.
    """
    claims = merged.claimants()
    new_edges = merged.cyclic_edges() - base.cyclic_edges()

    def members(cycle: tuple[str, ...]) -> str:
        return "".join(
            f"    - {rev}: " + ", ".join(f"{path} ({attribute(path)})" for path in claims.get(rev, ())) + "\n"
            for rev in cycle
        )

    return [
        Finding(
            kind="cycle",
            summary="revision cycle " + " -> ".join(cycle),
            detail=f"revisions {', '.join(cycle)} form a cycle through their down_revision links:\n"
            + members(cycle)
            + "  alembic cannot order a cycle; break it by re-parenting THIS PR's migration.",
        )
        for cycle in merged.cycles()
        if any(child in cycle for child, _parent in new_edges)
    ]


def _dangling_findings(base: RevisionGraph, merged: RevisionGraph, attribute: Attribution) -> list[Finding]:
    return [
        Finding(
            kind="dangling_parent",
            summary=f"{_basename(path)} names missing parent {parent}",
            detail=f"{path} ({attribute(path)}) declares down_revision {parent!r}, which no\n"
            "  file in the merged tree declares — alembic cannot load the graph.",
        )
        for path, parent in sorted(set(merged.dangling()) - set(base.dangling()))
    ]


def introduced_findings(
    base: RevisionGraph, merged: RevisionGraph, attribute: Attribution
) -> tuple[Finding, ...]:
    """Defects present in ``merged`` that ``base`` does not already carry.

    A duplicate refuses when its claimant set is not already on ``main``; heads
    refuse when they outnumber ``main``'s; a cycle refuses when ``main`` does not
    already carry it; a dangling parent refuses when ``main`` does not already
    have it.
    """
    return (
        *_duplicate_findings(base, merged, attribute),
        *_head_findings(base, merged, attribute),
        *_cycle_findings(base, merged, attribute),
        *_dangling_findings(base, merged, attribute),
    )


def inherited_defects(base: RevisionGraph, merged: RevisionGraph) -> tuple[str, ...]:
    """Defects ``main`` ALREADY carries that this merge leaves in place (announced only)."""
    notes = [
        f"main ALREADY claims revision {revision!r} in {len(paths)} files "
        f"({', '.join(paths)}) — not introduced by this PR"
        for revision, paths in sorted(merged.duplicates().items())
        if _is_inherited_duplicate(base, revision, paths)
    ]
    merged_heads, base_heads = merged.heads(), base.heads()
    if 1 < len(merged_heads) <= len(base_heads):
        notes.append(f"main ALREADY has {len(base_heads)} heads ({', '.join(base_heads)})")
    notes.extend(
        f"main ALREADY has {path} naming missing parent {parent!r}"
        for path, parent in sorted(set(merged.dangling()) & set(base.dangling()))
    )
    notes.extend(
        f"main ALREADY has the revision cycle {' -> '.join(cycle)}"
        for cycle in merged.cycles()
        if not any(child in cycle for child, _parent in merged.cyclic_edges() - base.cyclic_edges())
    )
    return tuple(notes)


def repaired_defects(base: RevisionGraph, merged: RevisionGraph) -> tuple[str, ...]:
    """Defects on ``main`` that this merge removes (informational)."""
    merged_duplicates = merged.duplicates()
    notes = [
        f"repairs the duplicate revision {revision!r} on main"
        for revision in sorted(base.duplicates())
        if revision not in merged_duplicates
    ]
    if len(base.heads()) > 1 and len(merged.heads()) == 1:
        notes.append(f"rejoins main's {len(base.heads())} heads into one")
    notes.extend(
        f"breaks main's revision cycle {' -> '.join(cycle)}"
        for cycle in base.cycles()
        if any(child in cycle for child, _parent in base.cyclic_edges() - merged.cyclic_edges())
    )
    return tuple(notes)
