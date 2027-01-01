"""The optional post-merge alembic check of ``conflict_autoresolve``: the merged chain keeps ONE head.

Ported from lose-it ``scripts/conflict_autoresolve_git.py`` (``alembic_graph``, ``alembic_refusal``),
origin/main d793aac (plan row b3c). The donor hardcodes its migrations directory; here the base's `.hstack.yaml`
opts in with ``conflict_autoresolve.alembic_check: true``, which needs the ``alembic`` template group and its
``alembic.versions_dir`` (``conflict_autoresolve_config.py``). Off, the resolver runs nothing here;
``check_alembic_migrations.py`` reads version files through :func:`version_files` and :func:`batch_sources`.

Why it exists: two PRs that each add a migration onto the same parent merge without any textual conflict in the
version files, yet leave alembic with two heads, and ``alembic upgrade head`` then refuses every deploy. A resolver
must not hand its owner a merge commit that does that.

The graph is read by ``alembic_union_graph.py`` beside this file, the static reader the alembic UNION guard uses:
``revision`` / ``down_revision`` come from ``ast.literal_eval`` and no migration is ever imported (its file is the PR
author's). A shape it cannot read statically, or a missing reader, raises :class:`GitUnreadableError` (unknown, exit
2), never clean. A migration that only uses ``globals()`` is read, as ``check_alembic_migrations.py`` reads it: one
applied migration that does would otherwise make every merge of the repository unreadable. One that spells out a
rebinding of ``revision`` or ``down_revision`` stays unreadable.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import ModuleType

from conflict_autoresolve_git import GitUnreadableError, git


def _graph_reader() -> ModuleType:
    """The ``alembic_union_graph`` module, imported only once the check is on."""
    try:
        import alembic_union_graph  # type: ignore[import-not-found, unused-ignore]
    except ModuleNotFoundError as exc:
        raise GitUnreadableError("conflict_autoresolve.alembic_check is on but alembic_union_graph.py is "
                                 "not beside conflict_autoresolve.py; re-run `hstack sync`") from exc
    reader: ModuleType = alembic_union_graph
    return reader


def batch_sources(repo: Path, entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``(path, text)`` of every ``(path, blob oid)``, in one ``git cat-file --batch``."""
    stdin = "".join(f"{oid}\n" for _path, oid in entries)
    raw = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input=stdin.encode(), capture_output=True,
                         check=False)
    if raw.returncode != 0:
        raise GitUnreadableError(f"git cat-file --batch exited {raw.returncode}: {raw.stderr.decode().strip()}")
    out, offset, sources = raw.stdout, 0, []
    for path, oid in entries:
        header_end = out.index(b"\n", offset)
        header = out[offset:header_end].split()
        if len(header) != 3 or header[1] != b"blob":
            raise GitUnreadableError(f"{path}: git cat-file --batch did not return blob {oid}: {header!r}")
        size = int(header[2])
        try:
            sources.append((path, out[header_end + 1:header_end + 1 + size].decode("utf-8")))
        except UnicodeDecodeError as exc:
            raise GitUnreadableError(f"{path}: blob {oid} is not UTF-8 text") from exc
        offset = header_end + 1 + size + 1
    return sources


def version_files(repo: Path, tree: str, versions_dir: str) -> list[tuple[str, str]]:
    """``(path, blob oid)`` of the ``.py`` version files directly under ``versions_dir`` of ``tree``.

    NUL-delimited (``ls-tree -z``): even with ``core.quotePath=false`` git C-quotes a name holding ``"``, ``\\`` or a
    tab, and a quoted ``"0002\\"pr.py"`` no longer ends in ``.py``, so its migration would silently drop out of the
    head count (hstack#6499). ``-z`` prints every name verbatim."""
    entries = []
    for line in git(repo, "ls-tree", "-z", f"{tree}:{versions_dir}").split("\0"):
        if not line:
            continue
        meta, name = line.split("\t", 1)
        _mode, kind, oid = meta.split(" ")
        if kind == "blob" and name.endswith(".py") and name != "__init__.py":
            entries.append((f"{versions_dir}/{name}", oid))
    return entries


def _chain_refusal(dangling: tuple[tuple[str, str], ...], heads: tuple[str, ...],
                   duplicates: dict[str, tuple[str, ...]], cycles: tuple[tuple[str, ...], ...],
                   versions_dir: str) -> str | None:
    """Why the merged chain is not ONE pushable chain, or ``None``."""
    if dangling:
        return (f"the merged alembic chain in {versions_dir} names parents no migration declares (file, missing "
                f"parent): {list(dangling)}; a side deleted or renamed a revision another one still chains onto")
    if len(heads) > 1:
        return (f"the merge leaves alembic in {versions_dir} with {len(heads)} heads {list(heads)}: the PR's "
                "migration must be re-chained onto main's head by its owner")
    if duplicates:
        return f"the merge leaves alembic revision ids in {versions_dir} claimed twice: {duplicates}"
    if cycles:
        return f"the merged alembic chain in {versions_dir} has a cycle {[list(c) for c in cycles]}: not pushable"
    return None


def alembic_refusal(repo: Path, tree: str, versions_dir: str) -> str | None:
    """Why the alembic chain of ``tree`` may not be pushed, or ``None``: every parent present, ONE head, no
    duplicate id and no cycle. A tree that cannot be read raises :class:`GitUnreadableError`; only a READ that
    lists no ``versions_dir`` means there is no chain yet."""
    reader = _graph_reader()
    try:
        checked: str = reader.checked_versions_dir(versions_dir)
        if not git(repo, "ls-tree", tree, "--", checked).strip():
            return None  # Read, and no alembic chain in this tree: nothing to keep at one head.
        sources = batch_sources(repo, version_files(repo, tree, checked))
        graph = reader.RevisionGraph(tuple(reader.parse_migration(path, text, allow_reflection=True)
                                           for path, text in sources))
    except reader.UnionUnreadableError as exc:
        raise GitUnreadableError(str(exc)) from exc
    return _chain_refusal(graph.dangling(), graph.heads(), graph.duplicates(), graph.cycles(), checked)
