#!/usr/bin/env python3
"""Comment and docstring lines in Python: refuse a change that piles them up, and prove that a cut changes no code.

    python3 scripts/prose_ratchet.py <before.py> <after.py>    # exit 0: both files run the same code

``regrowth.py`` runs the limit; its settings are ``quality.added_prose`` (``regrowth_config.py``). Test files are not
counted: a test may tell the incident it guards.
"""

from __future__ import annotations

import argparse
import ast
import io
import sys
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path  # noqa: E402
from regrowth_changes import Change  # noqa: E402
from regrowth_config import AddedProsePolicy  # noqa: E402

DOCUMENTED = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
UNREADABLE = (SyntaxError, ValueError, tokenize.TokenError)


class Size(NamedTuple):
    """Prose lines and code lines; blank lines count as neither."""

    prose: int = 0
    code: int = 0


class Lines(NamedTuple):
    """The same lines with their text, indentation left out: how often each occurs."""

    prose: Counter[str]
    code: Counter[str]


def docstring(node: ast.AST) -> ast.Expr | None:
    """The docstring statement of a module, class or function."""
    first = node.body[0] if isinstance(node, DOCUMENTED) and node.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return first
    return None


def code_shape(text: str) -> str:
    """The syntax tree without docstrings and positions: equal shapes run the same code."""
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, DOCUMENTED) and docstring(node) is not None:
            node.body = node.body[1:]
    return ast.dump(tree)


def read_lines(text: str) -> Lines:
    """The lines of one file: docstrings and whole-line comments are prose."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    docs = [doc for node in ast.walk(ast.parse(text)) if (doc := docstring(node)) is not None]
    prose = {line for doc in docs for line in range(doc.lineno, (doc.end_lineno or doc.lineno) + 1)}
    prose |= {token.start[0] for token in tokenize.generate_tokens(io.StringIO(text).readline)
              if token.type == tokenize.COMMENT and token.line.lstrip().startswith("#")}
    found = Lines(Counter(), Counter())
    for number, line in enumerate(text.split("\n"), 1):
        if number in prose or line.strip():
            found[0 if number in prose else 1][line.strip()] += 1
    return found


def measure(text: str) -> Size:
    """The size of one file."""
    return Size(*(kind.total() for kind in read_lines(text)))


def judged(path: str, policy: AddedProsePolicy) -> bool:
    """Whether the limit reads this path."""
    return (policy.enabled and path.endswith(".py") and not is_test_path(path)
            and not is_exempt_path(path, policy.exempt_paths))


def folder(path: str) -> str:
    """The folder a file is counted in, apart from its subfolders; ``.`` for the root."""
    return str(PurePosixPath(path).parent)


def _before(change: Change, after: Lines) -> Lines:
    """The lines before the change. In a file that did not parse nobody can tell comments from code, so only the lines
    still there after the repair count as known: the repair is judged by what it adds."""
    try:
        return read_lines(change.before)
    except UNREADABLE as error:
        print(f"::warning::regrowth: {change.source} did not parse before this change ({error}): only the lines its "
              "repair adds are counted")
        known = Counter(line.strip() for line in change.before.removeprefix("\ufeff").splitlines())
        prose = known & after.prose
        return Lines(prose, (known - prose) & after.code)


def _tagged(lines: Lines) -> Counter[tuple[int, str]]:
    """Prose and code in one count, each line with its kind, so that a comment never matches a line of code."""
    return Counter({(kind, line): times for kind, found in enumerate(lines) for line, times in found.items()})


def _drop_moved(folders: Iterable[Counter[tuple[int, str]]]) -> None:
    """Take a line that left one folder and came into another out of both; each entry is a folder's net count.

    The two folders that share the most lines, comments and code together, are served first: a chance duplicate
    elsewhere takes nothing from a move, whether that other folder lost the line or received it.
    """
    nets = list(folders)
    losses = [-net for net in nets]
    arrivals: dict[tuple[int, str], list[int]] = {}
    for index, net in enumerate(nets):
        for line in +net:
            arrivals.setdefault(line, []).append(index)
    pairs = [(-(lost & nets[target]).total(), source, target) for source, lost in enumerate(losses)
             for target in {index for line in lost for index in arrivals.get(line, ())}]
    for _, source, target in sorted(pairs):
        moved = losses[source] & nets[target]
        losses[source] -= moved
        nets[source].update(moved)
        nets[target].subtract(moved)


def growth(
    changes: Iterable[Change], pays: Callable[[Change], bool] = lambda _change: True
) -> tuple[dict[str, Size], list[str]]:
    """Net prose and code lines the change adds per folder, moved lines left out; and the files it leaves unreadable.

    ``pays`` says whether the lines a file loses make room for others. The lines it keeps are never new.
    """
    grown: dict[str, Counter[tuple[int, str]]] = {}
    unreadable: list[str] = []
    for change in changes:
        try:
            after = read_lines(change.after)
        except UNREADABLE as error:
            unreadable.append(f"{change.path}: Python cannot read it, so its comments are not counted: {error}")
            continue
        source, target = (grown.setdefault(folder(path), Counter()) for path in (change.source, change.path))
        old, new = _tagged(_before(change, after)), _tagged(after)
        kept = old & new  # first, so that no other folder takes the credit of a file that moved
        if pays(change):
            source.subtract(old - kept)
        target.update(new - kept)
    _drop_moved(grown.values())
    return {name: Size(*(sum(times for (kind, _), times in net.items() if kind == wanted) for wanted in (0, 1)))
            for name, net in grown.items()}, unreadable


def refusals(
    changes: Iterable[Change], policy: AddedProsePolicy, pays: Callable[[Change], bool] = lambda _change: True
) -> list[str]:
    """One line per file that cannot be read, then one per folder over its own allowance."""
    grown, refused = growth(changes, pays)
    for name, size in sorted(grown.items()):
        allowed = max(policy.free_lines, size.code // policy.code_per_prose)
        if size.prose > allowed:
            refused.append(f"{name}: {size.prose:+d} comment and docstring lines for {size.code:+d} code lines, "
                           f"{allowed} allowed; {size.prose - allowed} too many")
    return refused


def main(argv: list[str] | None = None) -> int:
    """Compare two files: 0 the same code, 1 the code changed, 2 unreadable."""
    parser = argparse.ArgumentParser(description="Prove that an edit of comments and docstrings changed no code.")
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args(argv)
    try:
        old, new = args.before.read_text(encoding="utf-8"), args.after.read_text(encoding="utf-8")
        same, was, now = code_shape(old) == code_shape(new), measure(old), measure(new)
    except (*UNREADABLE, OSError) as error:
        print(f"prose_ratchet: {args.before} or {args.after} is unreadable: {error}", file=sys.stderr)
        return 2
    print(f"{'SAME CODE' if same else 'CODE CHANGED'}: {args.after}: prose {was.prose} -> {now.prose}, code {now.code}")
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
