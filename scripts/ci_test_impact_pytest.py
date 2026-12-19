#!/usr/bin/env python3
"""What pytest does BEYOND Python's import statements, for the reverse-import closure.

``ci_test_impact.py`` follows static imports. Pytest adds two ways a test reaches
code that a plain import graph cannot see, and both live here so the closure
module stays about imports:

* **Module names pytest invents** (:func:`pytest_module_name`). In pytest's
  default ``prepend`` import mode a test-tree file is imported under the name
  rooted at its first ancestor directory WITHOUT an ``__init__.py`` -- that
  directory is put on ``sys.path``. So ``tests/helper.py`` (no
  ``tests/__init__.py``) is importable as plain ``helper`` by its sibling tests;
  a closure that knew only package names would never connect them (review HIGH
  on #2261, round 5).
* **Modules pytest loads BY NAME** (:func:`declared_plugins`): ``pytest_plugins``
  declarations in any source and ``-p`` options in pytest config. Their
  fixtures reach tests that never import them.

Everything here that cannot be resolved statically is refused
(:class:`FullShardsFallbackError`), never guessed: the closure then answers
the full suite.

Guard test: tests/test_ci_test_impact.py
"""

from __future__ import annotations

import ast
import configparser
import json
import re
import shlex
import sys
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import python_import_graph as graph  # noqa: E402

FULL_SHARDS_TOKEN = "FULL_SHARDS"
#: EVERY filename pytest reads configuration from (pytest 9 added the TOML
#: pair). A missing one bypassed both config guards (#2261 round 9).
PYTEST_CONFIG_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
#: Pytest settings that change WHICH files are tests (``python_files``) or HOW
#: they are imported (``pythonpath``, ``--import-mode``). The closure models the
#: defaults -- ``test_*.py``/``*_test.py`` files, prepend-mode names -- so any of
#: these makes a static selection unsound (review HIGH on #2261, round 7).
#:
#: Matched as a bare SUBSTRING anywhere in the config file, deliberately not as
#: a key: a key-spelling regex was widened twice (INI ``key =``, then a quoted
#: TOML ``"key" =``) and each widening left the next spelling out (round 8). A
#: substring has no spelling to miss -- quoted keys, ``-o python_files=...`` in
#: addopts, any section -- and a mere mention (a comment) only OVER-selects.
_COLLECTION_OVERRIDE = re.compile(r"python_files|pythonpath|import[-_]mode")


#: Files pytest reads WHOLE; any other config file shares its text with other tools.
_PYTEST_ONLY_INI_FILES = frozenset({"pytest.ini", ".pytest.ini"})
#: Packaging metadata that can declare the project's own entry points, and pytest's group.
_PACKAGING_FILES = frozenset({"pyproject.toml", "setup.cfg", "setup.py", "entry_points.txt"})
_ENTRY_POINT_GROUP = "pytest11"
#: The INI sections pytest reads in ``tox.ini``/``setup.cfg``.
_INI_PYTEST_SECTIONS = ("pytest", "tool:pytest")


_PLUGINS = "pytest_plugins"


class FullShardsFallbackError(RuntimeError):
    """Selection cannot be proven sound; the message names the exact cause."""


def pytest_module_name(path: str, package_inits: Collection[str]) -> str | None:
    """The name pytest's ``prepend`` mode imports ``path`` under, or ``None`` when it has none.

    Walk up while the parent directory is a package (has a tracked
    ``__init__.py``); the first directory that is NOT one is the ``sys.path``
    entry, and the name is the dotted path below it.
    """

    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return None
    _base, parts = _prepend_walk(pure, package_inits)
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def prepend_base(path: str, package_inits: Collection[str]) -> str | None:
    """The directory prepend mode puts on ``sys.path`` to import ``path`` (``None`` for a non-``.py``)."""

    pure = PurePosixPath(path)
    return str(_prepend_walk(pure, package_inits)[0]) if pure.suffix == ".py" else None


def sys_path_dirs(anchors: Iterable[str], package_inits: Collection[str]) -> frozenset[str]:
    """The directories prepend mode puts on ``sys.path``: the base of every anchor (tests, positional files).

    A helper beside an ANCESTOR conftest is importable by its bare name there
    (``from helper import X`` in ``tests/conftest.py`` above root ``tests/unit``),
    so the alias is not limited to the test roots (#2261 round 16).
    """

    bases = (prepend_base(path, package_inits) for path in anchors)
    return frozenset(base for base in bases if base is not None)


def sys_path_names(path: str, sys_path: Collection[str]) -> list[str]:
    """Every dotted name ``path`` is importable under from a ``sys_path`` directory above it.

    Relative to EACH such directory, with or without ``__init__.py`` files on
    the way: Python imports a namespace package too, so ``flat/ns/helper.py``
    is ``ns.helper`` once ``flat`` is on ``sys.path`` (#2261 round 17). An
    extra name only adds edges, never hides one.
    """

    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return []
    stem_parts = [] if pure.name == "__init__.py" else [pure.stem]
    names = []
    for parent in pure.parents:
        if str(parent) in sys_path:
            parts = list(pure.parent.relative_to(parent).parts) + stem_parts
            if parts and all(part.isidentifier() for part in parts):
                names.append(".".join(parts))
    return names


def _prepend_walk(pure: PurePosixPath, package_inits: Collection[str]) -> tuple[PurePosixPath, list[str]]:
    """Walk up while the parent is a package; return the first non-package directory and the parts below it."""

    parts = [] if pure.name == "__init__.py" else [pure.stem]
    parent = pure.parent
    while str(parent) != "." and f"{parent.as_posix()}/__init__.py" in package_inits:
        parts.insert(0, parent.name)
        parent = parent.parent
    return parent, parts


def config_files(repo_root: Path) -> list[str]:
    """Every TRACKED pytest config file, at ANY depth, repo-relative.

    Not only the repo root: pytest takes its rootdir and inifile from the
    ancestors of the paths it is given, so a ``tests/pytest.ini`` governs a run
    started there (#2261 round 9). A config nobody uses only over-selects.
    """

    names = frozenset(PYTEST_CONFIG_FILES)
    return sorted(path for path in graph.tracked_files(str(repo_root)) if Path(path).name in names)


def refuse_collection_overrides(repo_root: Path) -> None:
    """FULL_SHARDS when pytest config changes test discovery or import naming away from the defaults."""

    for config in config_files(repo_root):
        raw = (repo_root / config).read_text(encoding="utf-8", errors="replace")
        # The raw text AND the decoded pytest configuration: a TOML escape
        # (``"python\u005ffiles"``) spells a key the raw text never shows (#2261 round 11).
        match = _COLLECTION_OVERRIDE.search(raw) or _COLLECTION_OVERRIDE.search(pytest_section_text(repo_root, config))
        if match:
            raise FullShardsFallbackError(
                f"{config}: mentions `{match.group(0)}`, which can change which files pytest collects or how it "
                "imports them; the closure models only the defaults"
            )


def declared_plugins(sources: Mapping[str, str], repo_root: Path, candidates: Iterable[str]) -> set[str]:
    """Module names pytest may load BY NAME: ``pytest_plugins`` declarations, plus every
    ``candidates`` name MENTIONED (:func:`config_mentions`) by pytest's own part of a config
    file or by packaging metadata declaring a ``pytest11`` entry point (:func:`entry_point_texts`)."""

    names: set[str] = set()
    for path, text in sources.items():
        names |= plugins_in_source(path, text)
    texts = [pytest_section_text(repo_root, config) for config in config_files(repo_root)]
    texts += entry_point_texts(repo_root)
    return names | {name for name in candidates if any(config_mentions(text, name) for text in texts)}


def entry_point_texts(repo_root: Path) -> list[str]:
    """The text of every tracked packaging file that declares a ``pytest11`` entry point.

    pytest auto-loads every ``pytest11`` entry point of the installed project
    (#2261 round 13), declared in any of these formats and layouts. Located by
    the GROUP NAME, never by a format-specific parser: a file that mentions
    ``pytest11`` raw or TOML-decoded (an escape cannot hide it) contributes its
    WHOLE text, so every local module it names counts as a plugin. That
    over-selects only in a project that ships a pytest plugin; a name assembled
    at run time in ``setup.py`` is dynamic code, like a dynamic import.
    """

    texts = []
    for path in sorted(p for p in graph.tracked_files(str(repo_root)) if Path(p).name in _PACKAGING_FILES):
        raw = (repo_root / path).read_text(encoding="utf-8", errors="replace")
        text = raw + "\n" + _toml_pytest_table(path, raw, whole=True) if path.endswith(".toml") else raw
        if _ENTRY_POINT_GROUP in text:
            texts.append(text)
    return texts


def pytest_section_text(repo_root: Path, config: str) -> str:
    """The part of ``config`` PYTEST reads, as text to search for plugin mentions.

    Located STRUCTURALLY, never by a section regex: a pytest-only INI file whole,
    ``pytest.toml``/``.pytest.toml`` whole but DECODED, ``pyproject.toml``'s
    ``[tool.pytest]`` table (``ini_options`` included), the ``[pytest]``/
    ``[tool:pytest]`` sections of ``tox.ini``/``setup.cfg``. Every TOML file is
    decoded, so an escaped key or value reads as what pytest sees (round 11). Scoped
    because a shared file names modules for OTHER tools (an entry point like
    ``pkg.cli:main``), and those are not plugins. An unreadable file is refused.
    Every ``addopts`` is ALSO appended shell-decoded, as pytest reads it
    (``-p pkg."plugin"`` loads ``pkg.plugin``, #2261 round 18).
    """

    text = (repo_root / config).read_text(encoding="utf-8", errors="replace")
    name = PurePosixPath(config).name
    if name in _PYTEST_ONLY_INI_FILES:
        return text + "\n" + _ini_pytest_sections(config, text)
    if name.endswith(".toml"):
        return _toml_pytest_table(config, text, whole=name != "pyproject.toml")
    return _ini_pytest_sections(config, text)


def _toml_pytest_table(config: str, text: str, *, whole: bool) -> str:
    try:
        import tomllib
    except ModuleNotFoundError as exc:
        raise FullShardsFallbackError(
            f"{config}: reading its pytest configuration needs tomllib (Python 3.11+), not {sys.version.split()[0]}"
        ) from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise FullShardsFallbackError(f"{config}: not valid TOML ({exc}); its pytest options cannot be read") from exc
    tool = data.get("tool")
    table = data if whole else tool.get("pytest", {}) if isinstance(tool, dict) else {}
    decoded = [_shell_decoded(config, value) for value in _addopts_values(table)]
    return "\n".join([json.dumps(table, default=str, ensure_ascii=False), *decoded])


def _addopts_values(node: object) -> Iterator[object]:
    """Every ``addopts`` value anywhere in a decoded TOML table (``ini_options`` or pytest 9 native)."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from [value] if key == "addopts" else _addopts_values(value)


def _shell_decoded(config: str, value: object) -> str:
    """``addopts`` as pytest splits it: a string through ``shlex.split``, a list as its items."""
    if isinstance(value, list):
        return " ".join(str(item) for item in value)
    try:
        return " ".join(shlex.split(str(value)))
    except ValueError as exc:
        raise FullShardsFallbackError(f"{config}: addopts cannot be shell-decoded ({exc})") from exc


def _ini_pytest_sections(config: str, text: str) -> str:
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read_string(text, source=config)
    except configparser.Error as exc:
        raise FullShardsFallbackError(
            f"{config}: not a readable INI file ({exc}); its pytest options cannot be read"
        ) from exc
    sections = [section for section in _INI_PYTEST_SECTIONS if parser.has_section(section)]
    items = [(key, value) for section in sections for key, value in parser.items(section)]
    decoded = [_shell_decoded(config, value) for key, value in items if key == "addopts"]
    return "\n".join([f"{key} = {value}" for key, value in items] + decoded)


def config_mentions(text: str, name: str) -> bool:
    """Whether ``name`` occurs in config ``text`` ending at a name boundary.

    Deliberately NOT a ``-p`` parser: a raw-text ``-p`` regex was widened for
    ``-px`` and the TOML ``"-p", "x"`` array (round 4) and still missed a comment
    inside that array (#2261 round 10). A mention has no layout to miss -- any
    option syntax, any quoting, comments, glued ``-pNAME`` (the left side is
    unbounded) -- and a name mentioned for another reason only OVER-selects.
    A following ``.`` is a boundary, so a plugin's package ancestors count too.
    """

    start = text.find(name)
    while start >= 0:
        end = start + len(name)
        if end == len(text) or not (text[end].isalnum() or text[end] == "_"):
            return True
        start = text.find(name, start + 1)
    return False


def plugins_in_source(path: str, source: str, *, plugin: bool = False) -> set[str]:
    """Every name a ``pytest_plugins`` assignment in ``source`` declares, read from the AST.

    A string, or a list/tuple of strings, through ``=``, an annotated ``=`` or
    ``+=``, in ANY layout (a regex once missed a multiline list, #2261 round 4).
    A single string is split on commas exactly as pytest splits it
    (``"a.b,c"`` is two plugins, #2261 round 5). A value that is not literal (a
    variable, a call, a comprehension) cannot be resolved statically and is
    REFUSED, never ignored. So is EVERY other reference to the identifier
    (:func:`_refuse_unaccounted_references`).
    """

    tree = ast.parse(source, filename=path)
    names: set[str] = set()
    accounted: set[int] = set()
    for node in graph.statements(tree.body):
        targets = _declaration_targets(node)
        if not targets:
            continue
        accounted.update(id(target) for target in targets)
        value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) else None
        items = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        for item in items:
            if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
                raise FullShardsFallbackError(
                    f"{path}: `pytest_plugins` at line {node.lineno} is not a literal string list; its plugins "
                    "cannot be resolved statically"
                )
            names.update(part.strip() for part in item.value.split(",") if part.strip())
    constants = plugin or _pytest_imports_itself(path)
    _refuse_unaccounted_references(path, tree, accounted, constants=constants)
    return names


def refuse_dynamic_declarations_in_plugins(
    sources: Mapping[str, str], names_of: Mapping[str, list[str]], plugins: set[str]
) -> None:
    """Re-read every LOADED plugin module with the string-constant check on.

    pytest reads ``pytest_plugins`` from EVERY module it registers, not only
    conftests and tests (#2261 round 15), so a loaded plugin's
    ``globals()["pytest_plugins"]`` is a declaration, never data. A literal
    declaration there is already read from every source; this adds only the
    refusal, so it needs no fixpoint.
    """

    for path, text in sources.items():
        if plugins.intersection(names_of.get(path, [])):
            plugins_in_source(path, text, plugin=True)


def _declaration_targets(node: ast.AST) -> list[ast.Name]:
    """The ``pytest_plugins`` Name targets of a SUPPORTED declaration (``=``, annotated ``=``, ``+=``)."""

    if isinstance(node, ast.Assign):
        return [t for t in node.targets if isinstance(t, ast.Name) and t.id == _PLUGINS]
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
        target = node.target
        return [target] if isinstance(target, ast.Name) and target.id == _PLUGINS else []
    return []


def _pytest_imports_itself(path: str) -> bool:
    name = PurePosixPath(path).name
    return name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py")


def _refuse_unaccounted_references(path: str, tree: ast.AST, accounted: set[int], *, constants: bool) -> None:
    """FULL_SHARDS on ANY reference to ``pytest_plugins`` that is not a supported declaration's target.

    Closed over AST SHAPES rather than enumerating binding forms (#2261 round
    12 found a destructuring ``pytest_plugins, = (...)`` after rounds 4-5 grew
    the assignment forms): every node with a field equal to the identifier --
    a Name in any context, an attribute, an import alias, ``global``, a
    keyword, a def/class/match/except name, an exact string constant as in
    ``globals()["pytest_plugins"]`` -- is either accounted for or refused. A
    name assembled at run time is dynamic code, the same boundary as a dynamic
    import, which no static closure models. A string constant counts only in a
    file pytest imports itself (conftest, a default-named test): elsewhere it is
    data -- this very module holds one -- and pytest never reads the attribute --
    unless the file is a LOADED plugin (:func:`refuse_dynamic_declarations_in_plugins`).
    """

    for node in ast.walk(tree):
        if id(node) in accounted:
            continue
        for _field, value in ast.iter_fields(node):
            if isinstance(node, ast.Constant) and not constants:
                continue
            if value == _PLUGINS or (isinstance(value, list) and _PLUGINS in value):
                raise FullShardsFallbackError(
                    f"{path}: `pytest_plugins` at line {getattr(node, 'lineno', '?')} is bound or read in a form "
                    "other than a literal declaration; its plugins cannot be resolved statically"
                )
