"""Find the patches of PRIVATE attributes in one Python source (hstack#3440).

A private attribute is a ``_name`` that is not a dunder. The forms recognised:

* ``monkeypatch.setattr(obj, "_x", ...)`` and builtin ``setattr(obj, "_x", ...)``
  (any receiver of ``.setattr``, so ``mp.setattr`` too);
* the string form ``monkeypatch.setattr("pkg.mod._x", ...)``;
* ``mock.patch("pkg.mod._x")``, ``patch(...)``, ``mocker.patch(...)``, as a call
  or a decorator;
* ``mock.patch.object(obj, "_x")`` and ``mocker.patch.object(...)``;
* any of these whose TARGET is reached through a private attribute
  (``monkeypatch.setattr(daemon._state, "x", ...)``), unless the chain starts
  at ``self`` or ``cls``, which are the test's own objects.

Patches at the edges stay free because they name public attributes:
``setenv``/``delenv``, ``time.time``, ``subprocess.run``, ``shutil.which``,
``os.environ`` and a fake executable on ``PATH``. A string target counts only
when it is a dotted Python path, so an HTTP client's ``client.patch("/_x")``
never reads as one.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

#: ``pkg.mod._x``: a dotted Python path, never a URL or a file path.
_DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_OWN_ROOTS = frozenset({"self", "cls"})


@dataclass(frozen=True)
class PrivatePatch:
    """One call that patches a private attribute."""

    line: int
    form: str  # the callee as written: ``monkeypatch.setattr``, ``mock.patch.object``...
    target: str  # what it patches: ``daemon._run_codex``, ``pkg.mod._client``
    text: str  # the stripped source line, so a patch that only moved matches its base occurrence


def is_private(name: str) -> bool:
    """``_x`` and ``__x`` are private; ``__x__`` is a special method, not an internal."""
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _private_chain(node: ast.expr) -> bool:
    """Whether ``node`` reaches its object through a private attribute, from a root that is not the test's own.

    The walk goes through indexing and calls too (``daemon._clients[0]``, ``daemon._client()``); only attribute
    names count as private, never an index value such as ``clients["_x"]``."""
    private = False
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        if isinstance(node, ast.Attribute):
            private = private or is_private(node.attr)
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        else:
            node = node.func
    return private and not (isinstance(node, ast.Name) and node.id in _OWN_ROOTS)


def _string(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _argument(call: ast.Call, index: int, keyword: str) -> ast.expr | None:
    """The argument at ``index``, or passed as ``keyword=`` (``monkeypatch.setattr(obj, name="_x")``)."""
    if len(call.args) > index:
        return call.args[index]
    return next((item.value for item in call.keywords if item.arg == keyword), None)


def _object_and_name(call: ast.Call, name_keyword: str) -> str | None:
    """``obj, "name"`` arguments: the target, when either the name or the object's chain is private."""
    owner, name = _argument(call, 0, "target"), _string(_argument(call, 1, name_keyword))
    if owner is None or name is None:
        return None
    if is_private(name) or _private_chain(owner):
        return f"{ast.unparse(owner)}.{name}"
    return None


def _dotted(call: ast.Call) -> str | None:
    """A ``"pkg.mod._x"`` target: the target, when its last segment or any segment before it is private."""
    path = _string(_argument(call, 0, "target"))
    if path is None or not _DOTTED.fullmatch(path):
        return None
    return path if any(is_private(part) for part in path.split(".")[1:]) else None


def _classify(call: ast.Call) -> tuple[str, str] | None:
    """``(form, target)`` when ``call`` patches a private attribute. ``monkeypatch.setattr`` names its arguments
    ``target, name, value``; ``patch`` takes ``target`` and ``patch.object`` takes ``target, attribute``."""
    form = ast.unparse(call.func)
    if form.endswith(".setattr") and _string(_argument(call, 0, "target")) is not None:
        # ``monkeypatch.setattr("pkg.mod.name", value)``: the string IS the target; the value is never a name.
        target = _dotted(call)
    elif form == "setattr" or form.endswith(".setattr"):
        target = _object_and_name(call, "name")
    elif form == "patch.object" or form.endswith(".patch.object"):
        target = _object_and_name(call, "attribute")
    elif form == "patch" or form.endswith(".patch"):
        target = _dotted(call)
    else:
        return None
    return (form, target) if target else None


def private_patches(source: str, filename: str) -> list[PrivatePatch]:
    """Every private patch in ``source``, in line order. A source that does not parse raises ``SyntaxError``."""
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines()
    found: list[PrivatePatch] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (hit := _classify(node)):
            form, target = hit
            found.append(PrivatePatch(node.lineno, form, target, lines[node.lineno - 1].strip()))
    return sorted(found, key=lambda patch: (patch.line, patch.target))
