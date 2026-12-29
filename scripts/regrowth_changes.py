"""What a change did to each hand-written file: its text before and after, read once for both regrowth checks.

Left out, because their size is decided elsewhere: files hstack renders here (``.hstack-rendered-hashes.json``), files
joined from the parts in ``shipped_sources/``, symbolic links, and the byte-identical copies of a file.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_git import (
    WORKING_TREE,
    GitError,
    _git,
    _untracked_files,
    read_revision_if_present,
    z_fields,
)
from function_size_cap_ledger import CONFIG_PATH, LEDGER_PATH, parse_ledger, pinned_version
from function_size_cap_render import rendered_by_a_setting
from function_size_cap_tree import read_blobs

#: Git modes of a side with no text of its own: absent, a symbolic link, a submodule.
NO_TEXT = ("000000", "120000", "160000")
ASSEMBLIES = "shipped_sources"


class Change(NamedTuple):
    """One file: its path, its path before a rename, and both texts (``""`` where it does not exist)."""

    path: str
    source: str
    before: str
    after: str
    copies: int = 0


class _Row(NamedTuple):
    """One line of ``git diff --raw``; ``None`` for a side with no text."""

    path: str
    source: str
    before: str | None
    after: str | None


def _rows(repo: Path, base: str, head: str) -> list[_Row]:
    args = ["diff", "--raw", "--no-abbrev", "-M", "-z", base, *([] if head == WORKING_TREE else [head])]
    fields = iter(z_fields(_git(repo, *args)))
    rows: list[_Row] = []
    for meta in fields:
        old_mode, new_mode, old, new, status = meta.removeprefix(":").split(" ")
        source = next(fields)
        path = next(fields) if status[0] in "RC" else source
        rows.append(_Row(path, source, None if old_mode in NO_TEXT else old, None if new_mode in NO_TEXT else new))
    if head == WORKING_TREE:
        rows += [_Row(path, path, None, "") for path in _untracked_files(repo) if not (repo / path).is_symlink()]
    return rows


def _setup_files(repo: Path, revision: str) -> dict[str, str]:
    """The text of the files that say what is generated in ``revision``: ledger, version pin, lists of parts."""
    wanted = (LEDGER_PATH, CONFIG_PATH)
    if revision == WORKING_TREE:
        paths = [repo / name for name in wanted] + list((repo / ASSEMBLIES).glob("*/assembly.json"))
        return {str(path.relative_to(repo)): path.read_text(encoding="utf-8") for path in paths if path.is_file()}
    listing = z_fields(_git(repo, "ls-tree", "-r", "-z", "--full-tree", revision, "--", *wanted, f"{ASSEMBLIES}/"))
    shas = {path: meta.split(" ")[2] for meta, _tab, path in (entry.partition("\t") for entry in listing)
            if path in wanted or path.endswith("/assembly.json")}
    blobs = read_blobs(repo, sorted(set(shas.values()))) if shas else {}
    return {path: blobs[sha].decode("utf-8") for path, sha in shas.items()}


def written_here(repo: Path, base: str, head: str) -> Callable[[str], bool]:
    """Whether a path is written in this repository. The head's own ledger counts only in a sync: a new version pin, or
    a changed setting whose render ``function_size_cap_render.py`` proves."""
    old, new = _setup_files(repo, base), _setup_files(repo, head)
    known = set(parse_ledger(old.get(LEDGER_PATH, "{}"), LEDGER_PATH))
    joined = {_plain_name(target) for target in _targets(new).values()}
    pinned, brought = False, set[str]()
    if old.get(CONFIG_PATH) != new.get(CONFIG_PATH):  # the pin by its value: other quotes are no other version
        pinned = pinned_version(repo, base) != pinned_version(repo, head)
    if pinned or (LEDGER_PATH in old and old.get(CONFIG_PATH) != new.get(CONFIG_PATH)):
        brought = set(parse_ledger(new.get(LEDGER_PATH, "{}"), LEDGER_PATH)) - known

    def ours(path: str) -> bool:
        if path in known or _plain_name(path) in joined:
            return False
        return path not in brought or not (pinned or rendered_by_a_setting(repo, base, head))

    return ours


def text_before_parts(repo: Path, base: str, head: str, changed: Iterable[str]) -> list[str]:
    """The base text of the lines this change moves into parts: moving adds no words of its own. Lines that were in
    parts before are left out (the base text of the changed parts already holds them), and lines that are in no part
    yet as well: a part that holds one of those has a second copy of it."""
    folders = {path.split("/")[1] for path in changed if path.startswith(f"{ASSEMBLIES}/") and path.count("/") > 1}
    if not folders:
        return []
    files = _setup_files(repo, head)
    old, new = _unsplit_from(_setup_files(repo, base)), _unsplit_from(files)
    return [_moved(read_revision_if_present(repo, base, target), old.get(target), new[target])
            for path, target in _targets(files).items() if path.split("/")[1] in folders and old.get(target) != ""]


def _unsplit_from(files: dict[str, str]) -> dict[str, str]:
    """For each file joined from parts, its first line that is in no part yet; empty once every line is in one."""
    return {target: str(json.loads(files[path]).get("unsplit_from", "")) for path, target in _targets(files).items()}


def _moved(text: str, start: str | None, end: str) -> str:
    """The lines from ``start`` (the first line for a file that had no parts) up to ``end``, the first line that is in
    no part yet (all of them once the split is whole); nothing when ``text`` has no such line there."""
    lines = text.split("\n")
    if start is not None:
        lines = lines[lines.index(start):] if start in lines else []
    if end:
        lines = lines[:lines.index(end)] if end in lines else []
    return "\n".join(lines)


def _plain_name(path: str) -> str:
    """The name of a file; a rendered copy of it carries the same one."""
    return PurePosixPath(path).name.removesuffix(".j2")


def _targets(files: dict[str, str]) -> dict[str, str]:
    """The file each list of parts makes, by the path of the list."""
    try:
        found = {path: json.loads(text)["target"] for path, text in files.items() if path.startswith(f"{ASSEMBLIES}/")}
    except (ValueError, KeyError, TypeError) as error:
        raise GitError(f"an assembly.json under {ASSEMBLIES}/ names no target: {error!r}") from error
    if wrong := [path for path, target in found.items() if not isinstance(target, str)]:
        raise GitError(f"the target is not a path in {', '.join(wrong)}")
    return found


def _after(repo: Path, head: str, row: _Row, blobs: dict[str, str]) -> str:
    if row.after is None:
        return ""
    if head != WORKING_TREE:
        return blobs[row.after]
    path = repo / row.path
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def read_changes(repo: Path, base: str, head: str, judged: Callable[[str], bool]) -> list[Change]:
    """Every changed file written here whose path ``judged`` accepts, byte-identical copies counted once."""
    ours = written_here(repo, base, head)
    rows = [row for row in _rows(repo, base, head) if judged(row.path) and ours(row.path)]
    sides = [row.before for row in rows] + ([] if head == WORKING_TREE else [row.after for row in rows])
    shas = sorted({sha for sha in sides if sha})
    blobs = {sha: blob.decode("utf-8", "replace") for sha, blob in read_blobs(repo, shas).items()} if shas else {}
    groups: dict[tuple[str, str], list[Change]] = {}
    for row in rows:
        before, after = blobs[row.before] if row.before else "", _after(repo, head, row, blobs)
        groups.setdefault((before, after), []).append(Change(row.path, row.source, before, after))
    return sorted(_shortest(group)._replace(copies=len(group) - 1) for group in groups.values())


def _shortest(group: list[Change]) -> Change:
    return min(group, key=lambda change: (len(change.path), change.path))
