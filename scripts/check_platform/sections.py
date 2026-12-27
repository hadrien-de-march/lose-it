"""The sections every board has, each filled by the modules that name it.

A row module says where it prints in two constants of its own: ``SECTION``, the section, and ``PLACE``, its place
there. A smaller place prints first, and two modules with the same place print in the order of their names. The board
finds the modules by their ``PLACE = <number>`` line, so a new one edits no file that others edit. Leave gaps between
the places.

A module without the line is not on the board by itself: another one calls it, or it is a part of one.
``tests/test_check_platform/test_check_platform_board_modules.py`` refuses a module that has ``collect`` and neither
the line nor a caller.

A new section is one name in :data:`ORDER`. ``cli.py``, ``render.py``, ``rows.py`` and ``context.py`` read
:data:`SECTIONS` and never name a section. A section only ONE repository needs is not added here: that repository
declares it in ``check_platform.sections`` of its ``.hstack.yaml`` (``declared_sections.py``).

Frozen: the names below and the row ids each section emits. A report compares runs by row id, so a renamed id reads as
one row gone and another one new.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

from check_platform.context import Context
from check_platform.rows import Row

Collector = Callable[[Context], list[Row]]
#: The sections in the order the board prints them. ``api_budget`` is collected after every other one, a declared one
#: included, whatever its place here; so is the second row of ``archive`` (``cli.collect_sections``).
ORDER = (
    "cost",
    "ci",
    "deploy",
    "shards",
    "main",
    "host",
    "programmes",
    "backlog",
    "consumers",
    "daemons",
    "reviews",
    "reviewer_auth",
    "archive",
    "merge_flow",
    "claude_reviews",
    "fleet_claude_gate",
    "issues",
    "looked_after",
    "github",
    "api_budget",
    "retro",
)
_PLACE = re.compile(r"^PLACE(?:: Final)? = \d+$", re.M)


def row_modules(package: Path, order: tuple[str, ...] = ORDER) -> dict[str, list[ModuleType]]:
    """The modules of each section as they print. A file of ``package`` without a ``PLACE`` line is not imported."""
    named = sorted(path.stem for path in package.glob("*.py") if _PLACE.search(path.read_text(encoding="utf-8")))
    found = [importlib.import_module(f"{package.name}.{name}") for name in named]
    lost = [f"{module.__name__} has SECTION {module.SECTION!r}" for module in found if module.SECTION not in order]
    if lost:
        raise ValueError(f"{', '.join(lost)}: no such section in ORDER of {package.name}/sections.py")
    filled = {name: sorted((module for module in found if module.SECTION == name), key=lambda module: module.PLACE)
              for name in order}
    if empty := [name for name, modules in filled.items() if not modules]:
        raise ValueError(f"no module of {package} names {', '.join(empty)} as its SECTION and has a PLACE")
    return filled


def _joined(modules: list[ModuleType]) -> Collector:
    """The rows of ``modules``, one after the other; ``collect`` is looked up when the section runs."""
    if len(modules) == 1:
        only: Collector = modules[0].collect
        return only
    return lambda ctx: [row for module in modules for row in module.collect(ctx)]


SECTIONS: dict[str, Collector] = {
    name: _joined(modules) for name, modules in row_modules(Path(__file__).resolve().parent).items()}
