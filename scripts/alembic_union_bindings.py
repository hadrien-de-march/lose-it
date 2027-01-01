"""Refuse a migration whose ``revision`` / ``down_revision`` the static reader cannot pin.

Part of the alembic UNION guard (``alembic_union_check.py`` carries the story).
``alembic_union_graph`` reads the two declarations with ``ast.literal_eval`` and
never executes a migration. That is only sound when the plain module-level
assignment IS the value alembic sees at import time. Any other way of writing
the module namespace can change it at runtime, and a reader that ignored it
would certify an id alembic never loads -- a duplicate passing as clean.

So this module does not enumerate the positions a rebinding can hide in. It
closes the rule instead: every expression that runs in MODULE scope is scanned
(function and class BODIES, which run in their own scope, are the only thing
pruned -- their decorators, defaults, annotations and bases still run in module
scope), and any binding of either name there other than the plain top-level
assignment refuses.

Reflection is closed by SPELLING, not by call shape: a reflective primitive is
refused wherever its identifier appears in the file -- as a bare name, as the
attribute of anything (``builtins.exec``, ``b.exec`` after ``import builtins as
b``), or as an imported name (``from builtins import exec as run``). A dunder
READ by name or attribute (``__dict__``, ``__builtins__``, ``__getattribute__``)
refuses too, except the inert ``__name__``/``__file__``/``__doc__``/``__all__``;
defining a dunder (``__slots__ = ...``, ``def __init__``) is ordinary code.

WHAT THIS CANNOT SEE, stated rather than implied. ``getattr`` with a COMPUTED
string stays allowed: the reference consumer's real migrations read constants
with ``getattr(module, name)`` (measured: refusing it refuses shipped migrations,
which would block every merge in that repository). So does code that runs at
import time INSIDE another module, or through a deserialiser. The guard reads
honestly written migrations to catch COLLISIONS between PRs; it is not a sandbox
for deliberately obfuscated code, which the diff's reviewer and the real
``alembic upgrade`` of the merged tree remain responsible for.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from typing import Final

#: Identifiers of reflective primitives -- namespace writers, code executors and
#: computed attribute lookups. Refused under ANY spelling (name, attribute, import).
REFLECTIVE_IDENTIFIERS: Final[frozenset[str]] = frozenset(
    {
        "globals", "locals", "vars", "exec", "eval", "compile", "setattr", "delattr",
        "attrgetter", "methodcaller", "import_module", "builtins",
    }
)
#: Dunders with no write or lookup power; every other dunder identifier refuses
#: (``__dict__``, ``__builtins__``, ``__getattribute__``, ``__setattr__``, ``__import__``...).
#: Reflective names that are ALSO ordinary method names (``re.compile``) are
#: refused only as a bare name or an import, never as an attribute: reaching the
#: builtin through an attribute needs ``builtins``/``__builtins__``, which refuse.
BARE_ONLY_IDENTIFIERS: Final[frozenset[str]] = frozenset({"compile"})
INERT_DUNDERS: Final[frozenset[str]] = frozenset({"__name__", "__file__", "__doc__", "__all__"})

#: The methods of a ``dict`` that change it, and the functions of ``operator`` that do.
WRITING_METHODS: Final[frozenset[str]] = frozenset(
    {"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__", "__ior__"}
)
WRITING_FUNCTIONS: Final[frozenset[str]] = frozenset({"setitem", "delitem", "ior"})

#: The node fields holding a scope's OWN statements -- the only part of a
#: function, class or lambda that does not execute in the enclosing scope.
_BODY_FIELDS: Final[frozenset[str]] = frozenset({"body"})
_SCOPE_NODES: Final = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

#: Every AST node that binds a bare identifier held in a STRING field, and that
#: field. ``ast.Name`` (Store/Del) and ``ast.alias`` are handled separately;
#: ``Global``/``Nonlocal`` are reflective. Type parameters bind in their own
#: annotation scope, which ``_prunes`` skips; they stay listed so the table is
#: total. ``tests/test_alembic_union_verdict.py`` derives this set from the
#: running interpreter's ``ast`` module, so a node type a new Python adds fails
#: the suite instead of passing unseen.
#:
#: Built by NAME from whatever the RUNNING interpreter's ``ast`` provides: the
#: guard runs on a consumer's system ``python3`` (the merge hook) and on a runner
#: interpreter, so a node class a given version lacks (``Match*`` before 3.10,
#: ``TypeVar``/``ParamSpec``/``TypeVarTuple`` before 3.12) cannot appear in any
#: tree that interpreter parses, and is simply absent from the table.
_BINDER_FIELD_BY_NAME: Final[dict[str, str]] = {
    "FunctionDef": "name",
    "AsyncFunctionDef": "name",
    "ClassDef": "name",
    "ExceptHandler": "name",
    "MatchAs": "name",
    "MatchStar": "name",
    "MatchMapping": "rest",
    "TypeVar": "name",
    "ParamSpec": "name",
    "TypeVarTuple": "name",
}
NAME_BINDING_FIELDS: Final[dict[type, str]] = {
    getattr(ast, cls_name): field for cls_name, field in _BINDER_FIELD_BY_NAME.items() if hasattr(ast, cls_name)
}


def _prunes(node: ast.AST, field: str) -> bool:
    """``node.field`` binds in a NESTED scope, never the module's.

    Three such fields exist: the body of a function, class or lambda; a
    comprehension's iteration ``target`` (comprehension-local since Python 3);
    and ``type_params`` (PEP 695 parameters bind in their own annotation scope).
    Everything else inside a comprehension -- its iterables, conditions and any
    walrus, which binds the ENCLOSING scope -- stays scanned.
    """
    if field == "type_params":
        return True
    if isinstance(node, _SCOPE_NODES):
        return field in _BODY_FIELDS
    return isinstance(node, ast.comprehension) and field == "target"


def module_scope_nodes(tree: ast.Module) -> list[ast.AST]:
    """Every node evaluated in the module namespace (nested scopes pruned)."""
    found: list[ast.AST] = []
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        found.append(node)
        for field, value in ast.iter_fields(node):
            if _prunes(node, field):
                continue
            children = value if isinstance(value, list) else [value]
            stack.extend(child for child in children if isinstance(child, ast.AST))
    return found


def binds(node: ast.AST, name: str) -> bool:
    """``node`` binds (or unbinds) ``name`` in the scope it runs in, by any spelling."""
    if isinstance(node, ast.Name):
        return node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, ast.alias):
        return node.name == "*" or (node.asname or node.name.split(".")[0]) == name
    field = NAME_BINDING_FIELDS.get(type(node))
    return field is not None and getattr(node, field, None) == name


def _plain_targets(tree: ast.Module) -> set[int]:
    """Identities of the ``Name`` targets of plain top-level (annotated) assignments."""
    plain: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets: list[ast.expr] = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        plain.update(id(target) for target in targets if isinstance(target, ast.Name))
    return plain


def _identifiers(node: ast.AST) -> tuple[str, ...]:
    """Every identifier ``node`` spells: a name, an attribute, or an imported name's parts."""
    if isinstance(node, ast.Name):
        return (node.id,) if isinstance(node.ctx, ast.Load) or not _is_dunder(node.id) else ()
    if isinstance(node, ast.Attribute):
        if node.attr in BARE_ONLY_IDENTIFIERS:
            return ()
        return (node.attr,) if isinstance(node.ctx, ast.Load) or not _is_dunder(node.attr) else ()
    if isinstance(node, ast.alias):
        return (*node.name.split("."), *((node.asname,) if node.asname else ()))
    return ()


def _is_dunder(identifier: str) -> bool:
    return identifier.startswith("__") and identifier.endswith("__")


def is_reflective_identifier(identifier: str) -> bool:
    """A reflective primitive, or a dunder with lookup/write power."""
    return identifier in REFLECTIVE_IDENTIFIERS or (_is_dunder(identifier) and identifier not in INERT_DUNDERS)


def _is_namespace(node: ast.AST, aliases: frozenset[str] = frozenset()) -> bool:
    """``globals()``, ``vars()`` or ``locals()`` (at module scope, the module's own names), or a name given one."""
    if isinstance(node, ast.Name):
        return node.id in aliases
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"globals", "vars", "locals"})


def _namespace_aliases(tree: ast.Module) -> frozenset[str]:
    """The names that are given the namespace, directly or from another such name."""
    given = [(target.id, node.value) for node in module_scope_nodes(tree)
             if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None
             for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
             if isinstance(target, ast.Name)]
    aliases: frozenset[str] = frozenset()
    while more := {target for target, value in given if _is_namespace(value, aliases)} - aliases:
        aliases |= more
    return aliases


def _last_name(node: ast.AST) -> str:
    """``update`` of ``dict.update`` and of a bare ``update``; "" for anything else."""
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _dict_spellings(tree: ast.Module) -> frozenset[str]:
    """How this file may name the type ``dict``: ``dict``, ``builtins.dict``, and what its imports of either call them.
    An attribute ``dict`` of anything else is an ordinary object."""
    spelled = {"dict", "builtins.dict"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            spelled |= {f"{item.asname}.dict" for item in node.names if item.name == "builtins" and item.asname}
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            spelled |= {item.asname for item in node.names if item.name == "dict" and item.asname}
    return frozenset(spelled)


def _call_writes(node: ast.Call, name: str, aliases: frozenset[str], dicts: frozenset[str]) -> bool:
    """A writing method of the namespace (``globals().update(...)``), one that is given it (``dict.update(globals(),
    ...)``, ``operator.setitem(globals(), ...)``), or ``setattr`` / ``delattr`` of ``name`` on any object."""
    func = node.func
    if isinstance(func, ast.Attribute) and _is_namespace(func.value, aliases):
        return func.attr in WRITING_METHODS
    called = _last_name(func)
    if node.args and _is_namespace(node.args[0], aliases):
        # ``rows.update(globals())`` copies the names: only ``dict``'s own method writes to its first argument.
        unbound = isinstance(func, ast.Attribute) and ast.unparse(func.value) in dicts
        return called in WRITING_FUNCTIONS or (unbound and called in WRITING_METHODS)
    return (called in {"setattr", "delattr"} and len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == name)


def _writes_namespace(node: ast.AST, name: str, aliases: frozenset[str], dicts: frozenset[str]) -> bool:
    """``globals()[name] = ...`` (or ``del``, or a key that is not a literal), ``names |= ...`` of an alias, the key
    ``name`` of any object's ``__dict__``, or a call that writes (:func:`_call_writes`)."""
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
        key = node.slice.value if isinstance(node.slice, ast.Constant) else None
        if _is_namespace(node.value, aliases):
            return not isinstance(node.slice, ast.Constant) or key == name
        return isinstance(node.value, ast.Attribute) and node.value.attr == "__dict__" and key == name
    if isinstance(node, ast.AugAssign):
        return _is_namespace(node.target, aliases)
    return isinstance(node, ast.Call) and _call_writes(node, name, aliases, dicts)


def _writes_elsewhere(node: ast.AST, name: str) -> bool:
    """``node`` names ``name`` as an attribute it stores or deletes, or as a ``global`` / ``nonlocal``."""
    if isinstance(node, ast.Attribute) and node.attr == name and isinstance(node.ctx, (ast.Store, ast.Del)):
        return True
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return name in node.names
    return False


def _is_reflective(node: ast.AST, name: str) -> bool:
    """A write path into the module namespace that does not bind ``name`` syntactically."""
    return _writes_elsewhere(node, name) or any(is_reflective_identifier(item) for item in _identifiers(node))


def dynamic_binding_lines(tree: ast.Module, name: str, *, allow_reflection: bool = False) -> list[int]:
    """Lines where ``name`` may be (re)bound other than by its plain top-level assignment.

    ``allow_reflection`` keeps every binding that is spelled out and drops the refusal of a reflective primitive that
    is merely present: a migration that READS ``globals()`` is ordinary code, and a check that every migration of a
    repository must pass cannot refuse the ones it already applied. The merge guard never sets it."""
    elsewhere = _writes_elsewhere if allow_reflection else _is_reflective
    plain, aliases, dicts = _plain_targets(tree), _namespace_aliases(tree), _dict_spellings(tree)
    hits: list[tuple[ast.AST, Callable[[ast.AST, str], bool]]] = [
        *((node, lambda item, key: _writes_namespace(item, key, aliases, dicts)) for node in ast.walk(tree)),
        *((node, binds) for node in module_scope_nodes(tree) if id(node) not in plain),
        *((node, elsewhere) for node in ast.walk(tree)),
    ]
    return sorted({getattr(node, "lineno", 0) for node, test in hits if test(node, name)})
