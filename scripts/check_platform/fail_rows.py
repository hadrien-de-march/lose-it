"""The rows a repository grades more strictly than the board (``check_platform.fail_rows``): WARN reads FAIL there.

``hstack sync`` validated the list when it wrote ``config.json`` (``hstack.check_platform_fail_rows``), so a malformed
one is a hand-edited or damaged render, refused at startup.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from check_platform.open_rows_config import ROW_RE
from check_platform.rows import Row, Status

NOTE = "WARN by the board's own rule, FAIL by `check_platform.fail_rows`"


def read_fail_rows(payload: dict[str, object], path: Path, error: type[Exception]) -> tuple[str, ...]:
    """The entries of ``fail_rows``; absent is none; a defect raises ``error``."""
    raw = payload.get("fail_rows", [])
    if (not isinstance(raw, list) or not all(isinstance(name, str) and ROW_RE.fullmatch(name) for name in raw)
            or len(set(raw)) != len(raw)):
        raise error(f"{path}: 'fail_rows' must be a list of distinct board row ids, or how they start, got {raw!r}. "
                    "Re-run `hstack sync`.")
    return tuple(raw)


def raised(names: tuple[str, ...], sections: Mapping[str, Sequence[Row]]) -> dict[str, list[Row]]:
    """``sections`` with FAIL for each WARN row whose id starts with one of ``names``; the row says which rule did."""
    def graded(row: Row) -> Row:
        if row.status is not Status.WARN or not row.id.startswith(names):
            return row
        return replace(row, status=Status.FAIL, evidence=(*row.evidence, NOTE))

    return {name: [graded(row) for row in rows] for name, rows in sections.items()}
