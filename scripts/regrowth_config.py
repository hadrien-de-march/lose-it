"""The settings of the checks that stop size, comments and residue from growing back.

All live under ``quality:`` in ``.hstack.yaml``; ``false`` turns one off, and a key left out keeps its default::

    quality:
      file_growth:                 # big_file_growth.py
        limit: 2000                # no file passes it, and a file already over it never grows
        test_limit: 800            # the same for a file of test code
        code_limit: 400            # other code must stay under it, and never grows once at or over it; false: no such rule
        exempt_paths: [research/]  # research folders; replaces the default list
        suffixes: [.py, .sh]       # the languages judged; replaces the default list
      added_prose:                 # prose_ratchet.py
        free_lines: 40             # comment and docstring lines any change may add
        code_per_prose: 3          # beyond that, one more per so many lines of code
        exempt_paths: [research/]
      source_hygiene:              # source_hygiene.py
        kinds: [profanity]         # the kinds refused; replaces the default list
        exempt_paths: [research/]  # beside the records it never reads

``hstack.quality_regrowth`` applies the same rules when hstack loads the file; a test keeps the two equal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from function_size_cap import MAX_FUNCTION_EXECUTABLE_LINES

DEFAULT_LIMIT = 2000
#: A test file may be twice as long as other code.
DEFAULT_TEST_LIMIT = 800
#: Other code must stay under this many lines, as the 400-line cap of ``function_size_cap.py`` says for Python.
DEFAULT_CODE_LIMIT = 400
DEFAULT_FREE_LINES = 40
DEFAULT_CODE_PER_PROSE = 3
DEFAULT_RESEARCH_PATHS = ("coordination/", "research/")
DEFAULT_SUFFIXES = (
    ".py", ".sh", ".bash", ".zsh", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css", ".scss", ".swift", ".kt",
    ".sql", ".toml", ".yml", ".yaml", ".md",
)
GROWTH_KEYS = ("limit", "test_limit", "code_limit", "exempt_paths", "suffixes")
PROSE_KEYS = ("free_lines", "code_per_prose", "exempt_paths")
HYGIENE_KEYS = ("kinds", "exempt_paths")
HYGIENE_KINDS = ("profanity", "chat quote", "session link", "private path", "assistant as reason", "manual as reason",
                 "review narration")
#: The kinds that were measured on repositories that never set anything; the others are asked for by name.
DEFAULT_HYGIENE_KINDS = ("profanity", "chat quote", "session link", "private path", "manual as reason",
                         "review narration")


@dataclass(frozen=True)
class FileGrowthPolicy:
    """``quality.file_growth``."""

    enabled: bool = True
    limit: int = DEFAULT_LIMIT
    test_limit: int = DEFAULT_TEST_LIMIT
    #: A file of code outside the tests with this many lines or more never grows; ``None``: only the limits above hold.
    code_limit: int | None = DEFAULT_CODE_LIMIT
    exempt_paths: tuple[str, ...] = DEFAULT_RESEARCH_PATHS
    suffixes: tuple[str, ...] = DEFAULT_SUFFIXES


@dataclass(frozen=True)
class AddedProsePolicy:
    """``quality.added_prose``."""

    enabled: bool = True
    free_lines: int = DEFAULT_FREE_LINES
    code_per_prose: int = DEFAULT_CODE_PER_PROSE
    exempt_paths: tuple[str, ...] = DEFAULT_RESEARCH_PATHS


@dataclass(frozen=True)
class SourceHygienePolicy:
    """``quality.source_hygiene``."""

    enabled: bool = True
    kinds: tuple[str, ...] = DEFAULT_HYGIENE_KINDS
    exempt_paths: tuple[str, ...] = DEFAULT_RESEARCH_PATHS


@dataclass(frozen=True)
class RegrowthPolicy:
    """The settings of the checks that ``regrowth.py`` runs."""

    file_growth: FileGrowthPolicy = FileGrowthPolicy()
    added_prose: AddedProsePolicy = AddedProsePolicy()
    source_hygiene: SourceHygienePolicy = SourceHygienePolicy()
    #: ``quality.block_size_cap``: the limits of a class, a literal table and a script function (``block_size.py``).
    block_size_cap: bool = True
    #: ``quality.function_size_cap`` for shell functions (``function_growth_shell.py``); ``None`` where it is ``false``.
    function_cap: int | None = MAX_FUNCTION_EXECUTABLE_LINES
    #: The same cap where ``quality.function_growth`` is on: a function already over it never grows.
    growing_function_cap: int | None = MAX_FUNCTION_EXECUTABLE_LINES


def _settings(raw: dict[object, object], key: str, allowed: tuple[str, ...]) -> dict[object, object] | None:
    """The mapping under ``quality.<key>``; ``None`` when it is ``false``."""
    value = raw.get(key, {})
    if value is False:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"`quality.{key}` must be a mapping or false; got {value!r}")
    unknown = sorted(str(name) for name in value if name not in allowed)
    if unknown:
        raise ValueError(f"`quality.{key}` has unknown keys: {', '.join(unknown)}. Allowed: {', '.join(allowed)}")
    return value


def _count(block: dict[object, object], key: str, name: str, default: int) -> int:
    value = block.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"`quality.{key}.{name}` must be a positive integer; got {value!r}")
    return value


def _strings(value: object, key: str, valid: Callable[[object], bool], shape: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"`quality.{key}` must be a list; got {value!r}")
    for item in value:
        if not valid(item):
            raise ValueError(f"`quality.{key}` entry {item!r} must be {shape}")
    return tuple(str(item) for item in value)


def _suffix(value: object) -> bool:
    return isinstance(value, str) and value.startswith(".") and value[1:].isalnum()


def _paths(block: dict[object, object], key: str, valid_path: Callable[[object], bool]) -> tuple[str, ...]:
    shape = "a repo-relative directory prefix ending in '/' or an exact file path"
    return _strings(block.get("exempt_paths", list(DEFAULT_RESEARCH_PATHS)), f"{key}.exempt_paths", valid_path, shape)


def _code_limit(block: dict[object, object]) -> int | None:
    if block.get("code_limit") is False:
        return None
    return _count(block, "file_growth", "code_limit", DEFAULT_CODE_LIMIT)


def _function_caps(raw: dict[object, object]) -> tuple[int | None, int | None]:
    """The cap of functions, and the same where ``quality.function_growth`` is on (it is, unless the cap is off)."""
    size = raw.get("function_size_cap", MAX_FUNCTION_EXECUTABLE_LINES)
    cap = size if isinstance(size, int) and not isinstance(size, bool) else None
    growth = raw.get("function_growth", cap is not None)
    if not isinstance(growth, bool):
        raise ValueError(f"`quality.function_growth` must be true or false; got {growth!r}")
    if growth and cap is None:
        raise ValueError(f"`quality.function_growth: true` needs `quality.function_size_cap`, a number; got {size!r}")
    return cap, cap if growth else None


def parse_regrowth(raw: dict[object, object], valid_path: Callable[[object], bool]) -> RegrowthPolicy:
    """The three policies from the ``quality`` mapping; a ``ValueError`` names the key and what it must be."""
    growth, prose = FileGrowthPolicy(enabled=False), AddedProsePolicy(enabled=False)
    hygiene = SourceHygienePolicy(enabled=False)
    if (block := _settings(raw, "file_growth", GROWTH_KEYS)) is not None:
        growth = FileGrowthPolicy(
            limit=_count(block, "file_growth", "limit", DEFAULT_LIMIT),
            test_limit=_count(block, "file_growth", "test_limit", DEFAULT_TEST_LIMIT),
            code_limit=_code_limit(block),
            exempt_paths=_paths(block, "file_growth", valid_path),
            suffixes=_strings(block.get("suffixes", list(DEFAULT_SUFFIXES)), "file_growth.suffixes", _suffix,
                              "a file suffix like '.py'"),
        )
    if (block := _settings(raw, "added_prose", PROSE_KEYS)) is not None:
        prose = AddedProsePolicy(
            free_lines=_count(block, "added_prose", "free_lines", DEFAULT_FREE_LINES),
            code_per_prose=_count(block, "added_prose", "code_per_prose", DEFAULT_CODE_PER_PROSE),
            exempt_paths=_paths(block, "added_prose", valid_path),
        )
    if (block := _settings(raw, "source_hygiene", HYGIENE_KEYS)) is not None:
        kinds = _strings(block.get("kinds", list(DEFAULT_HYGIENE_KINDS)), "source_hygiene.kinds",
                         lambda kind: kind in HYGIENE_KINDS, f"one of: {', '.join(HYGIENE_KINDS)}")
        hygiene = SourceHygienePolicy(kinds=kinds, exempt_paths=_paths(block, "source_hygiene", valid_path))
    blocks = raw.get("block_size_cap", True)
    if not isinstance(blocks, bool):
        raise ValueError(f"`quality.block_size_cap` must be true or false; got {blocks!r}")
    return RegrowthPolicy(growth, prose, hygiene, blocks, *_function_caps(raw))
