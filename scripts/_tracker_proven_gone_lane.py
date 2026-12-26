"""Was the whole LANE of a deferred finding removed from main? One more proof for ``tracker_proven_gone.py``.

A lane is a direct sub-folder of a folder in ``review.tracker_proven_gone.lane_roots`` (``.hstack.yaml``, none by
default). A setting, a line of prose or a very short function gives the sweep nothing to look for under another name;
a lane removed whole answers that doubt when main holds no file in its folder, no commit since the Source SHA renamed
one out of it, no file added since ever looked like the finding's own, and no text file but Markdown (a page may tell
its history) names it. Every other check of ``_tracker_proven_gone_evidence`` still holds. A lane that is only declared
retired proves nothing: while its files are on main, so is the finding."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Sequence

from _deferral_ledger_lines import squash
from _deferral_original_dismissal import review_text
from _tracker_proven_gone_evidence import Corpus, Lane
from _tracker_proven_gone_git import GitRepo, run_git

#: The ``review.*`` block of ``.hstack.yaml`` and its key.
BLOCK, KEY = "tracker_proven_gone", "lane_roots"


def lane_roots(config_text: str | None, where: str) -> tuple[str, ...]:
    """The setting in *config_text*, none by default; ``ValueError`` for anything but a list of folders inside."""
    block = review_text(config_text, BLOCK, where).get(BLOCK, {}) if config_text is not None else {}
    value = block.get(KEY, []) if isinstance(block, dict) else None
    if not isinstance(value, list) or not all(isinstance(root, str) and _inside(root) for root in value):
        raise ValueError(f"{where}: review.{BLOCK}.{KEY} must be a list of folders inside the repository, such as "
                         f"[experiments]; got {value if isinstance(block, dict) else block!r}")
    return tuple(root.rstrip("/") for root in value)


def _inside(root: str) -> bool:
    return all(part not in ("", ".", "..") for part in root.removesuffix("/").split("/"))


def lane_of(path: str, roots: Sequence[str]) -> str | None:
    """The lane folder *path* sits in, under the longest root that holds it; ``None`` for a file of no lane."""
    for root in sorted(roots, key=len, reverse=True):
        lane, slash, _rest = path.removeprefix(f"{root}/").partition("/")
        if path.startswith(f"{root}/") and slash and lane:
            return f"{root}/{lane}"
    return None


def first_file(git: GitRepo, folder: str) -> str | None:
    """The first file main holds under *folder*, whatever its kind, or ``None``."""
    listed = run_git(git.root, "ls-tree", "-r", "-z", "--name-only", git.ref, "--", f"{folder}/").stdout
    return listed.decode("utf-8", "replace").split("\0")[0] or None


def moved_out(git: GitRepo, folder: str, since: str) -> tuple[str, str] | None:
    """A file that a commit of main after *since* renamed from *folder* to a place outside it, or ``None``; a merge is
    read against its first parent, so what its branch moved counts."""
    inside = f"{folder}/"
    shas = run_git(git.root, "log", "--first-parent", "-m", "--no-renames", "--diff-filter=D", "--format=%H",
                   f"{since}..{git.ref}", "--", inside).stdout.decode().split()
    moves = (pair for sha in dict.fromkeys(shas) for pair in git.renames.between(f"{sha}^", sha))
    return next(((old, new) for old, new in moves if old.startswith(inside) and not new.startswith(inside)), None)


def copied_out(git: GitRepo, path: str, folder: str, since: str) -> str | None:
    """Why *path* may live on in a file added outside its lane *folder* after *since*, or ``None``: a copy in one
    commit and the deletion of its original in a later one are a rename in neither."""
    try:
        copy = git.copies.look_alike(path, since, folder)
    except OverflowError as error:
        return f"a copy of its file cannot be ruled out: {error}"
    return None if copy is None else f"`{copy}` looked like a copy of its file at a commit since"


def _imported(path: str, tree: ast.AST) -> Iterator[list[str]]:
    """The dotted name of each module or name that the Python file *path* imports, a relative one from the root."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name.split(".") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            home = path.split("/")[:-node.level] if node.level else []
            source = [*home, *(node.module.split(".") if node.module else [])]
            yield from ([*source, alias.name] for alias in node.names)


def _imports(path: str, text: str, folder: str) -> bool:
    """Whether the Python file *path* imports from *folder*, also from a root of modules below the repository's. One
    that does not parse counts as soon as it holds the lane's name."""
    lane = folder.split("/")
    if not path.endswith((".py", ".pyi")) or re.search(rf"\b{re.escape(lane[-1])}\b", text) is None:
        return False
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return True
    return any(name[:size] == lane[-size:] for name in _imported(path, tree) for size in range(1, len(lane) + 1))


def _named_in(corpus: Corpus, folder: str) -> str | None:
    """The first file on main, Markdown left out, that names *folder* as a path or a Python module, or imports it."""
    names = (squash(folder), squash(folder.replace("/", ".")))
    return next((path for path in sorted(corpus.files) if not path.lower().endswith(".md")
                 and (any(corpus.holder(name, path) for name in names)
                      or _imports(path, corpus.files[path], folder))), None)


def removed_lane(git: GitRepo, corpus: Corpus, path: str, source_sha: str) -> Lane | None:
    """The lane *path* sits in, with the reason when it is not proven removed; ``None`` when it sits in none."""
    folder = lane_of(path, corpus.lane_roots)
    if folder is None:
        return None
    left = first_file(git, folder)
    if left is not None:
        return Lane(folder, f"its lane `{folder}` still holds `{left}` on main")
    moved = moved_out(git, folder, source_sha)
    if moved is not None:
        return Lane(folder, f"its lane `{folder}` was removed, but `{moved[0]}` moved to `{moved[1]}`")
    copied = copied_out(git, path, folder, source_sha)
    if copied is not None:
        return Lane(folder, f"its lane `{folder}` was removed, but {copied}")
    user = _named_in(corpus, folder)
    return Lane(folder, f"its lane `{folder}` was removed, but `{user}` still names it" if user is not None else "")
