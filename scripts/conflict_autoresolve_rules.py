"""The merge rules of ``conflict_autoresolve``'s registry: one per kind of append-only file.

Ported from lose-it ``scripts/conflict_autoresolve_rules.py`` (origin/main d793aac), unchanged in
logic; the rule names are the ones `.hstack.yaml` ``conflict_autoresolve.registry`` declares
(``conflict_autoresolve_registry``).

* :class:`PyTupleRule` (``py-tuple``): a module-level tuple of constructor calls, one block per call, keyed by one
  field (for example ``DECLARATIONS = (Declaration(revision="0527", ...), ...)``).
  Validator: STATIC, the merged module is never run on the resolver host (a PR author writes part of it): it
  compiles, its tuple holds exactly the union's entries with no key twice, and every name an entry reads is
  bound in the merged module (a member main removed refuses). The module's own runtime checks run in the PR's
  CI on the pushed merge commit, never here.
* :class:`AsBuiltSectionsRule` (``markdown-as-built-sections``): a plan doc's level-2 sections, keyed by
  heading. The PR may only ADD ``## PR <N> ... as built ...`` sections (ordered by N); any other section merges
  only when one side alone changed it. A section's text stops at its last non-blank line: the separator before
  the next heading belongs to no section, and the merged doc puts exactly one blank line between sections.

Every rule merges through :func:`resolve_blocks`, which re-splits its own output and checks the union
(nothing dropped, nothing doubled, every block verbatim from a side) before any validator runs.
"""

from __future__ import annotations

import ast
import builtins
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Protocol

from conflict_autoresolve_blocks import (
    Block,
    MergeRefusedError,
    Ordering,
    OrderKey,
    Split,
    check_union,
    merge_text,
    natural_key,
    union_blocks,
)


class Rule(Protocol):
    @property
    def name(self) -> str: ...

    def describe(self) -> str: ...

    def resolve(self, path: str, base: str | None, ours: str, theirs: str) -> str: ...


class BlockRule(Protocol):
    def split(self, path: str, text: str) -> Split: ...

    def render(self, split: Split) -> str: ...

    def ordering(self) -> Ordering: ...

    def validate(self, path: str, text: str, merged: Split) -> None: ...


def resolve_blocks(rule: BlockRule, path: str, base: str, ours: str, theirs: str) -> str:
    b, o, t = rule.split(path, base), rule.split(path, ours), rule.split(path, theirs)
    head = merge_text(path, "head", b.head, o.head, t.head)
    tail = merge_text(path, "tail", b.tail, o.tail, t.tail)
    text = rule.render(Split(head, union_blocks(path, b, o, t, rule.ordering()), tail))
    merged = rule.split(path, text)
    check_union(path, merged, b, o, t)
    rule.validate(path, text, merged)
    return text


def _call_key(path: str, call: ast.Call, ctor: str, field: str) -> str:
    named = [kw.value for kw in call.keywords if kw.arg == field]
    node = named[0] if named else (call.args[0] if call.args else None)
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        raise MergeRefusedError(f"{path}: a {ctor}(...) block has no literal {field}; it cannot be keyed")
    return node.value


def _tuple_node(path: str, tree: ast.Module, name: str) -> ast.Tuple:
    found: list[ast.Tuple] = []
    for stmt in tree.body:
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        elif isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        value = stmt.value if isinstance(stmt, ast.Assign | ast.AnnAssign) else None
        named = any(isinstance(target, ast.Name) and target.id == name for target in targets)
        if named and isinstance(value, ast.Tuple):
            found.append(value)
    if len(found) != 1:
        raise MergeRefusedError(f"{path}: expected one module-level tuple `{name} = (...)`, found {len(found)}")
    return found[0]


def _byte_offsets(raw: bytes) -> list[int]:
    offsets, total = [], 0
    for line in raw.splitlines(keepends=True):
        offsets.append(total)
        total += len(line)
    return [*offsets, total]


def _past_line_end(raw: bytes, at: int) -> int:
    """``at`` moved past the rest of its line when that rest is blank, so a block owns its newline."""
    newline = raw.find(b"\n", at)
    stop = len(raw) if newline < 0 else newline + 1
    return stop if not raw[at:stop].strip() else at


def _past_comma(path: str, raw: bytes, at: int) -> int:
    rest = raw[at:]
    stripped = rest.lstrip()
    if not stripped.startswith(b","):
        return at  # The last entry may carry no trailing comma.
    return _past_line_end(raw, at + (len(rest) - len(stripped)) + 1)


@dataclass(frozen=True)
class PyTupleRule:
    name: str
    tuple_name: str
    ctor: str
    key_field: str

    def describe(self) -> str:
        return (f"union of the {self.ctor}(...) entries of {self.tuple_name}, keyed by {self.key_field}, PR entries "
                f"inserted in {self.key_field} order; validator (static, nothing runs): the module compiles, "
                f"{self.tuple_name} holds every entry once and every name an entry reads is bound")

    def resolve(self, path: str, base: str | None, ours: str, theirs: str) -> str:
        if base is None:
            raise MergeRefusedError(f"{path}: both sides CREATED the file; a registry file is never created twice")
        return resolve_blocks(self, path, base, ours, theirs)

    def ordering(self) -> Ordering:
        return Ordering(order_key=natural_key, may_add=lambda _key: True, what=f"{self.ctor} entry")

    def split(self, path: str, text: str) -> Split:
        """Cut at the tuple's own AST positions, so any layout (``),    Ctor(`` on one line) splits right."""
        raw = text.encode("utf-8")
        try:
            node = _tuple_node(path, ast.parse(raw), self.tuple_name)
        except SyntaxError as exc:
            raise MergeRefusedError(f"{path}: is not valid Python ({exc.msg}, line {exc.lineno})") from exc
        lines = _byte_offsets(raw)
        cursor = _past_line_end(raw, lines[node.lineno - 1] + node.col_offset + 1)
        head, blocks = raw[:cursor].decode("utf-8"), []
        for element in node.elts:
            if not (isinstance(element, ast.Call) and isinstance(element.func, ast.Name)
                    and element.func.id == self.ctor) or element.end_lineno is None:
                raise MergeRefusedError(f"{path}: {self.tuple_name} holds something other than a {self.ctor}(...) call")
            end = _past_comma(path, raw, lines[element.end_lineno - 1] + (element.end_col_offset or 0))
            key = _call_key(path, element, self.ctor, self.key_field)
            blocks.append(Block(key, raw[cursor:end].decode("utf-8")))
            cursor = end
        return Split(head, tuple(blocks), raw[cursor:].decode("utf-8"))

    def render(self, split: Split) -> str:
        return split.head + "".join(block.text for block in split.blocks) + split.tail

    def validate(self, path: str, text: str, merged: Split) -> None:
        """Static checks only: the merged text is PR-authored in part and is NEVER executed on this host."""
        try:
            tree = ast.parse(text)
            compile(tree, path, "exec")  # Compiles, never runs: a repeated keyword or a bad target refuses here.
        except SyntaxError as exc:
            raise MergeRefusedError(
                f"{path}: the merged module does not compile ({exc.msg}, line {exc.lineno})") from exc
        node = _tuple_node(path, tree, self.tuple_name)
        keys = [_call_key(path, call, self.ctor, self.key_field) for call in node.elts if isinstance(call, ast.Call)]
        if len(node.elts) != len(merged.blocks) or len(keys) != len(node.elts):
            raise MergeRefusedError(f"{path}: {self.tuple_name} holds {len(node.elts)} entries, the union has "
                                    f"{len(merged.blocks)}")
        doubled = sorted({key for key in keys if keys.count(key) > 1})
        if doubled:
            raise MergeRefusedError(f"{path}: {self.tuple_name} declares {self.key_field} {doubled} more than once")
        unbound = unbound_reads(tree, node)
        if unbound:
            raise MergeRefusedError(f"{path}: {self.tuple_name}'s entries read names the merged module does not "
                                    f"define: {unbound}")


_BUILTINS: Final = frozenset(dir(builtins)) | {"__file__"}


def _bound_in(statements: list[ast.stmt]) -> set[str]:
    """Names a run of statements binds at ITS level (def and class bodies are their own scopes, not walked)."""
    bound: set[str] = set()
    for stmt in statements:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(stmt.name)
            continue
        if isinstance(stmt, ast.Import | ast.ImportFrom):
            bound.update((alias.asname or alias.name).split(".")[0] for alias in stmt.names)
            continue
        for child in ast.walk(stmt):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                bound.add(child.id)
        for nested in ("body", "orelse", "finalbody", "handlers"):
            inner = getattr(stmt, nested, None)
            if isinstance(inner, list):
                bound |= _bound_in([item for item in inner if isinstance(item, ast.stmt)])
    return bound


_COMPREHENSIONS: Final = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _scoped_locals(read: ast.Name, parents: Mapping[ast.AST, ast.AST]) -> set[str]:
    """Names a lambda or comprehension enclosing ``read`` binds FOR it (a comprehension's scope ends at its node).

    A generator's own ``iter`` sees only the generators before it; the first ``iter`` runs in the enclosing scope.
    """
    names: set[str] = set()
    current: ast.AST = read
    while current in parents:
        parent = parents[current]
        if isinstance(parent, ast.Lambda) and current is parent.body:
            names.update(arg.arg for arg in ast.walk(parent.args) if isinstance(arg, ast.arg))
        if isinstance(parent, _COMPREHENSIONS):
            for generator in parent.generators:
                if current is generator and any(read is sub for sub in ast.walk(generator.iter)):
                    break
                names.update(target.id for target in ast.walk(generator.target) if isinstance(target, ast.Name))
                if current is generator:
                    break
        current = parent
    return names


def unbound_reads(tree: ast.Module, node: ast.Tuple) -> list[str]:
    """Each ``Name`` (and ``Class.member`` of a module-level class) the tuple reads that nothing binds.

    Only statements BEFORE the tuple's own assignment count: the tuple is built eagerly at import, so a
    name the module binds after it raises NameError.
    """
    position = next((index for index, stmt in enumerate(tree.body)
                     if isinstance(stmt, ast.Assign | ast.AnnAssign) and stmt.value is node), len(tree.body))
    preceding = tree.body[:position]
    module = _bound_in(preceding) | _BUILTINS
    classes = {stmt.name: _bound_in(stmt.body) for stmt in preceding if isinstance(stmt, ast.ClassDef)}
    parents = {child: parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)}
    missing: set[str] = set()
    for child in ast.walk(node):
        if (isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
                and child.id not in module | _scoped_locals(child, parents)):
            missing.add(child.id)
        if (isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name) and child.value.id in classes
                and child.attr not in classes[child.value.id]):
            missing.add(f"{child.value.id}.{child.attr}")
    return sorted(missing)


_AS_BUILT: Final = re.compile(r"^## PR (\d+[a-z]?)\b.*\bas built\b", re.IGNORECASE)
_FENCE: Final = re.compile(r"^(```|~~~)")


def as_built_key(heading: str) -> OrderKey | None:
    match = _AS_BUILT.match(heading)
    return natural_key(match.group(1)) if match else None


@dataclass(frozen=True)
class AsBuiltSectionsRule:
    name: str = "markdown-as-built-sections"

    def describe(self) -> str:
        return ("union of the level-2 sections keyed by heading; the PR may only ADD `## PR <N> ... as built` "
                "sections, placed in PR-number order; any other section merges only when one side alone changed it")

    def resolve(self, path: str, base: str | None, ours: str, theirs: str) -> str:
        if base is None:
            raise MergeRefusedError(f"{path}: both sides CREATED the plan doc; that is not an appended section")
        return resolve_blocks(self, path, base, ours, theirs)

    def ordering(self) -> Ordering:
        return Ordering(order_key=as_built_key, may_add=lambda key: as_built_key(key) is not None,
                        what="`## PR <N> ... as built` section")

    def split(self, path: str, text: str) -> Split:
        head: list[str] = []
        sections: list[list[str]] = []
        fenced = False
        for line in text.splitlines(keepends=True):
            if _FENCE.match(line):
                fenced = not fenced
            if line.startswith("## ") and not fenced:
                sections.append([line])
            elif sections:
                sections[-1].append(line)
            else:
                head.append(line)
        trailing: list[str] = []
        for lines in sections:  # A blank separator belongs to no section: appending one must not "edit" its neighbour.
            trailing = []
            while len(lines) > 1 and not lines[-1].strip():
                trailing.insert(0, lines.pop())
        blocks = tuple(Block(lines[0].rstrip("\n").strip(), "".join(lines)) for lines in sections)
        return Split("".join(head), blocks, "".join(trailing))

    def render(self, split: Split) -> str:
        """One blank line between sections; the blank lines that ended the last section are the tail."""
        parts = [block.text if block.text.endswith("\n") else block.text + "\n" for block in split.blocks]
        return split.head + "\n".join(parts) + split.tail

    def validate(self, path: str, text: str, merged: Split) -> None:
        if not text.endswith("\n"):
            raise MergeRefusedError(f"{path}: the merged plan doc lost its final newline")
