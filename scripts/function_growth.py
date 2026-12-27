"""No Python function already over its cap grows, unless ``quality.function_growth`` is ``false``.

``check_function_size_cap.py`` names a function a change brings or pushes over the cap; this one names the function that
was over it before and is longer now. ``function_growth_shell.py`` does both for shell. ``regrowth.py`` runs it.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import (  # noqa: E402
    Definition,
    function_cap_for,
    is_exempt_path,
    measure_definitions,
    paired_definitions,
    violates_function_cap,
)
from regrowth_changes import Change  # noqa: E402
from regrowth_config import RegrowthPolicy  # noqa: E402
from size_refusal import Unmeasured, advice, longest_parts, python_body  # noqa: E402

A_NEW_FUNCTION = "a function of its own"


def judged(path: str, policy: RegrowthPolicy) -> bool:
    """Research folders are those of ``quality.file_growth``."""
    return (policy.growing_function_cap is not None and path.endswith(".py")
            and not is_exempt_path(path, policy.file_growth.exempt_paths))


def _over(text: str, path: str, cap: int) -> dict[str, list[Definition]]:
    """The functions over the cap of ``path``, by name."""
    found = measure_definitions(text, filename=path)
    return {name: [one for one in group if violates_function_cap(one.count, path=path, cap=cap)]
            for name, group in found.items()}


def _grown(change: Change, cap: int) -> Iterator[str]:
    try:
        before = _over(change.before, change.source, cap)
    except SyntaxError:  # why: the cap itself then judges every function of the file as new, and says why
        return
    for name, group in sorted(_over(change.after, change.path, cap).items()):
        for definition, old in paired_definitions(group, before.get(name, [])):
            if old is not None and definition.count > old.count:
                parts = longest_parts(python_body(change.after, name))
                yield (f"{change.path}: {name}: {old.count} -> {definition.count} executable lines, already at or over "
                       f"{function_cap_for(change.path, cap=cap)}"
                       + advice(definition.count - old.count, A_NEW_FUNCTION, parts, numbered=False))


def refusals(changes: Iterable[Change], cap: int) -> list[str]:
    """One line per function that was over its cap and is longer now, and per file that cannot be read."""
    lines: list[str] = []
    for change in changes:
        try:
            lines += _grown(change, cap)
        except SyntaxError as error:
            lines.append(Unmeasured(f"{change.path} does not parse ({error}); its functions are not measured"))
    return lines
