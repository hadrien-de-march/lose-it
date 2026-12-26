"""The brief lint's warning for a ``Programme:`` line no plan file bears out (``brief_lint_notes.py`` calls it).

``brief_lint_shape.py`` checks a brief against a plan that declares ``plan_shape`` and is silent when it finds none.
This warning covers that silence: the programme is declared by no plan file, by several or by one that cannot be read;
the row it names is not planned, or is ``dropped``; and, for a plan outside the default folder, the shape itself.

The plan files are those of ``standing_programmes.plan_globs`` in the checkout, as ``check_standing_programmes.py``
finds them. A plan without ``plan_shape`` stays free of any shape warning: the declaration is the plan's own choice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType


def plan_header(path: Path, shape: ModuleType) -> dict[object, object]:
    """The front matter of ``path`` as a mapping; unreadable YAML raises ``PlanError`` naming the file."""
    import yaml  # only a brief with a Programme line reads a plan

    try:
        header = yaml.safe_load(shape.front_matter_text(path.read_text(encoding="utf-8"), path) or "")
    except (yaml.YAMLError, ValueError) as error:  # ValueError: a date-shaped value that is no date
        raise shape.PlanError(f"{path}: front matter is not valid YAML: {error}") from error
    return header if isinstance(header, dict) else {}


def find(programme: str, paths: Sequence[Path], shape: ModuleType) -> tuple[list[tuple[Path, object]], list[str]]:
    """The plans whose ``programme.id`` is ``programme`` with their ``programme`` block, and what could not be read."""
    found: list[tuple[Path, object]] = []
    unread: list[str] = []
    for path in paths:
        try:
            if shape.other_programme(path, programme):
                continue
            block = plan_header(path, shape).get("programme")
        except (shape.PlanError, OSError) as error:  # both name the file
            unread.append(str(error))
            continue
        if isinstance(block, dict) and block.get("id") == programme:
            found.append((path, block))
    return found, unread


def row_note(said: str, row: str, plan: tuple[Path, object], shape: ModuleType) -> str:
    """The named row against ``programme.prs``: not planned, or dropped."""
    path, block = plan
    states: dict[str, str] = shape.row_states(path, block)
    if row not in states:
        return (f"{said} names row {row!r}, which {path.name} does not plan; write `Programme: <id>/<row>` with one of "
                "its rows, or add the row to the plan")
    if states[row] == "dropped":
        return f"{said}: row {row!r} is dropped in {path.name}; brief a row the plan keeps"
    return ""


def note(lines: Mapping[str, str], root: Path, globs: Sequence[str], shape: ModuleType) -> str:
    """What the plan says against the brief's ``Programme:`` and ``Shape:`` lines; ``""`` when nothing, or when the
    lint already names it as a defect."""
    values = {key: lines[key] for key in ("Programme", "Shape") if key in lines}
    said = f"`Programme: {values['Programme']}`"
    match = shape.PROGRAMME.fullmatch(values["Programme"])
    if match is None or shape.shape_defects(values, root):
        return ""
    if elsewhere := shape.shape_defects(values, root, tuple(globs)):
        return "; ".join(elsewhere)
    paths = sorted({path for pattern in globs for path in root.glob(pattern)})
    found, unread = find(match["id"], paths, shape)
    where = ", ".join(globs)
    lost = f"these could not be read: {'; '.join(unread)}" if unread else ""
    if not found and lost:
        return f"{said}: no readable plan declares it, and {lost}"
    if not found:
        return (f"{said}: no plan file of this checkout ({where}) declares it; write the `programme.id` of a plan, or "
                "take the line out when the plan lives in another repository")
    if len(found) > 1:
        told = f"{said} is declared by {len(found)} plan files, expected 1: {', '.join(p.name for p, _ in found)}"
    else:
        told = row_note(said, match["row"], found[0], shape) if match["row"] else ""
    return "; ".join(filter(None, (told, f"{said}: another plan may declare it too, {lost}" if lost else "")))
