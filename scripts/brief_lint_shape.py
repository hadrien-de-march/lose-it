"""The ``Shape:`` line of a ruled-plan builder brief (loseit-reference-2026-12, row a2; reference-consumer retro finding F49).

On 2026-11-19, 3.66 % of a consumer programme's AI went to rows built for a shape the operator had withdrawn within 20 hours.
So a plan file (``docs/plans/*.md``) MAY declare its shape in a front-matter key beside the ``programme`` header:

```yaml
plan_shape:
  current: q5-gated-gap                    # the shape the operator's latest ruling keeps
  ruling: "DECIDED #18222 c7001621506"     # where that shape was ruled
  rows: {q5-gated-gap: [P1, B1], lever2-switchover: [O3-driver]}   # every programme.prs row, under one shape
```

A brief carrying ``Programme: <id>[/<row>]`` whose plan declares ``plan_shape`` must carry ``Shape: <shape id>``; it is
refused when that is not the plan's ``current`` shape, or the named row belongs to another shape or is ``dropped``. The
shape is read ONLY from the declared fields, never from the plan's prose.

Opt-in by the plan: a plan with no ``plan_shape`` (every plan written before this row) is never a defect, and a brief
that names no programme reads no plan. A shape id YAML turns into a boolean (``off``, ``no``, ``on``) is refused with
the instruction to quote it, never read as a string. PyYAML is imported only for a plan that declares ``plan_shape``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

PLAN_GLOB = "docs/plans/*.md"
SHAPE_KEY = "plan_shape"
DECLARES = re.compile(rf"""^(?:{SHAPE_KEY}|"{SHAPE_KEY}"|'{SHAPE_KEY}')[ \t]*:""", re.MULTILINE)
PROGRAMME_HEAD = re.compile(r"""(?m)^(?:programme|"programme"|'programme')[ \t]*:(?P<rest>[^\n]*)$""")
FLOW_OWNER = re.compile(r"""\s*\{\s*id:\s+["']?([a-z0-9-]+)["']?\s*\}\s*(?:#.*)?""")
OWNER_ID = re.compile(r"""id:[ \t]+["']?([a-z0-9-]+)["']?[ \t]*(?:#.*)?""")
OPENS = re.compile(r"""[\[{|>"'&*!]""")
SHAPE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ROW_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
PROGRAMME = re.compile(rf"(?P<id>{SHAPE_ID.pattern})(?:/(?P<row>{ROW_ID.pattern}))?")


class PlanError(Exception):
    """A plan file is unreadable or declares its shape outside the format; the message names it."""


@dataclass(frozen=True)
class PlanShape:
    """One plan's declared shape: the current shape, and each planned row's shape and state."""

    path: Path
    current: str
    row_shape: dict[str, str]
    row_state: dict[str, str]


def front_matter_text(text: str, path: Path) -> str | None:
    """The text between the opening and closing ``---`` lines (None when the file opens no front matter)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[1:index])
    raise PlanError(f"{path}: the front matter opened on line 1 never closes with a '---' line")


def load_header(path: Path) -> dict[object, object] | None:
    """The front matter of ``path`` as a mapping when it declares ``plan_shape``, else None (no YAML is imported)."""
    head = front_matter_text(path.read_text(encoding="utf-8"), path)
    if head is None or DECLARES.search(head) is None:
        return None
    try:
        import yaml  # lazily: only a plan that declares plan_shape needs it
    except ImportError as error:
        raise PlanError(f"{path} declares `{SHAPE_KEY}:` but PyYAML is not importable here: {error}") from error
    try:
        header = yaml.safe_load(head)
    except yaml.YAMLError as error:
        raise PlanError(f"{path}: front matter is not valid YAML: {error}") from error
    return header if isinstance(header, dict) and SHAPE_KEY in header else None


def owner_id(head: str) -> str | None:
    """The ``programme.id`` read from text YAML may not parse, else None (doubt: the plan is then parsed in full). Read
    only from a single ``programme`` key that is an inline ``{id: ...}`` holding nothing else, or a block mapping whose
    direct ``id:`` row comes before any flow mapping, quote or block scalar that could hold a row looking like one."""
    starts = list(PROGRAMME_HEAD.finditer(head))
    if len(starts) != 1:
        return None
    if inline := FLOW_OWNER.fullmatch(starts[0]["rest"]):
        return inline.group(1)
    if re.fullmatch(r"\s*(?:#.*)?", starts[0]["rest"]) is None:
        return None
    indent = 0
    for row in head[starts[0].end():].split("\n")[1:]:
        if not row.strip() or row.lstrip().startswith("#"):
            continue
        width = len(row) - len(row.lstrip())
        indent = indent or width
        found = OWNER_ID.fullmatch(row[indent:]) if width == indent else None
        if found and width:
            return found.group(1)
        if not width or OPENS.search(row):
            return None
    return None


def other_programme(path: Path, programme: str) -> bool:
    """True when the plan declares no programme, or unambiguously another one: it cannot match, so is not parsed."""
    head = front_matter_text(path.read_text(encoding="utf-8"), path)
    if head is None or PROGRAMME_HEAD.search(head) is None:
        return True
    owner = owner_id(head)
    return owner is not None and owner != programme


def find_plan(root: Path, programme: str,
              globs: tuple[str, ...] = (PLAN_GLOB,)) -> tuple[Path, dict[object, object]] | None:
    """The shape-declaring plan whose ``programme.id`` is ``programme``; None when no such plan declares a shape."""
    found: list[tuple[Path, dict[object, object]]] = []
    for path in sorted({path for pattern in globs for path in root.glob(pattern)}):
        if other_programme(path, programme):
            continue
        header = load_header(path)
        block = header.get("programme") if header is not None else None
        if header is not None and isinstance(block, dict) and block.get("id") == programme:
            found.append((path, header))
    if len(found) > 1:
        raise PlanError(
            f"programme {programme!r} is declared by {len(found)} plans with a {SHAPE_KEY}: "
            f"{', '.join(p.name for p, _ in found)}; expected 1"
        )
    return found[0] if found else None


def shape_id(path: Path, what: str, value: object) -> str:
    """``value`` as a shape id; a YAML boolean or other non-string raises with the instruction to quote it."""
    if isinstance(value, bool):
        raise PlanError(f'{path}: {what} {value!r} was read by YAML as a boolean: quote the id ("off", "no", "on")')
    if not isinstance(value, str) or not SHAPE_ID.fullmatch(value):
        raise PlanError(f"{path}: {what} must be a shape id ({SHAPE_ID.pattern}), got {value!r}")
    return value


def row_states(path: Path, block: object) -> dict[str, str]:
    """``programme.prs`` as row id -> state."""
    rows = block.get("prs") if isinstance(block, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and "id" in row for row in rows):
        raise PlanError(f"{path}: programme.prs is not a list of rows with an id")
    return {str(row["id"]): str(row.get("state")) for row in rows}


def file_rows(path: Path, rows: object) -> dict[str, str]:
    """Each row id of ``plan_shape.rows`` mapped to the shape it is filed under; a row filed twice raises."""
    if not isinstance(rows, dict) or not rows:
        raise PlanError(f"{path}: {SHAPE_KEY}.rows must map each shape id to its list of row ids")
    shapes: dict[str, str] = {}
    for key, ids in rows.items():
        shape = shape_id(path, f"{SHAPE_KEY}.rows key", key)
        if not isinstance(ids, list):
            raise PlanError(f"{path}: {SHAPE_KEY}.rows[{shape!r}] must be a list of row ids, got {ids!r}")
        for row in map(str, ids):
            if row in shapes:
                raise PlanError(f"{path}: row {row!r} is listed under shapes {shapes[row]!r} and {shape!r}")
            shapes[row] = shape
    return shapes


def parse_shape(path: Path, header: dict[object, object]) -> PlanShape:
    """The declared ``plan_shape`` of one plan; malformed raises naming the file and the field."""
    block = header.get(SHAPE_KEY)
    if not isinstance(block, dict):
        raise PlanError(f"{path}: `{SHAPE_KEY}:` must be a mapping with current, ruling and rows")
    current = shape_id(path, f"{SHAPE_KEY}.current", block.get("current"))
    ruling = block.get("ruling")
    if not isinstance(ruling, str) or not ruling.strip():
        raise PlanError(f"{path}: {SHAPE_KEY}.ruling must name where the current shape was ruled, got {ruling!r}")
    states = row_states(path, header.get("programme"))
    shapes = file_rows(path, block.get("rows"))
    unknown, unlisted = sorted(set(shapes) - set(states)), sorted(set(states) - set(shapes))
    if unknown or unlisted:
        raise PlanError(
            f"{path}: {SHAPE_KEY}.rows must list every programme.prs row once: "
            f"not planned {unknown}, missing {unlisted}"
        )
    if current not in shapes.values():
        raise PlanError(f"{path}: {SHAPE_KEY}.current {current!r} has no row in {SHAPE_KEY}.rows")
    return PlanShape(path, current, shapes, states)


def row_defects(plan: PlanShape, row: str, said: str) -> list[str]:
    """The named row's defects: not planned, built for a dropped shape, or dropped itself."""
    if row not in plan.row_shape:
        return [f"{said} names row {row!r}, which {plan.path.name} does not plan (F49)"]
    if plan.row_shape[row] != plan.current:
        return [
            f"{said}: row {row!r} belongs to shape {plan.row_shape[row]!r}, which {plan.path.name} dropped; "
            f"its current shape is {plan.current!r} (F49)"
        ]
    if plan.row_state[row] == "dropped":
        return [f"{said}: row {row!r} is dropped in {plan.path.name} (F49)"]
    return []


def shape_defects(values: dict[str, str], root: Path, globs: tuple[str, ...] = (PLAN_GLOB,)) -> list[str]:
    """The defects of a brief's ``Programme:`` and ``Shape:`` lines against the plan they name (F49). The lint reads
    ``PLAN_GLOB``; ``brief_lint_plan.py`` passes the plan folders of the settings, and only warns about those."""
    programme, shape = values.get("Programme"), values.get("Shape")
    if programme is None:
        return [] if shape is None else [f"`Shape: {shape}` names no `Programme: <id>/<row>` line (F49)"]
    said = f"`Programme: {programme}`"
    match = PROGRAMME.fullmatch(programme)
    if match is None:
        return [f"{said} is not `<programme id>` or `<programme id>/<row id>` (F49)"]
    try:
        found = find_plan(root, match.group("id"), globs)
        plan = parse_shape(*found) if found is not None else None
    except (PlanError, OSError) as error:
        return [f"{said}: its plan's shape cannot be read: {error} (F49)"]
    if plan is None:
        return []  # the plan declares no plan_shape: nothing to check
    if shape is None:
        return [f"{said} needs a `Shape: <shape id>` line; {plan.path.name}'s current shape is {plan.current!r} (F49)"]
    wrong = [] if shape == plan.current else [
        f"`Shape: {shape}` is not the current shape of {plan.path.name}, which is {plan.current!r}: "
        "the plan dropped the brief's shape (F49)"
    ]
    row = match.group("row")
    return wrong + (row_defects(plan, row, said) if row is not None else [])
