"""``scripts/check-platform``: one read-only board for the platform's targets.

One module per section, each exposing ``collect(ctx) -> list[Row]`` and listed
in ``sections.py`` (the append-only registry). A section REUSES an existing
measurer and only grades what it returned; it measures nothing itself, runs no
workflow, opens no window and writes no issue. Every per-consumer value comes
from the rendered ``config.json`` beside this file and from
``scripts/deploy_evidence_config.json``. Reference: ``docs/check_platform.md``.
"""

import sys

#: The oldest Python the board runs on (``datetime.UTC`` is 3.11).
MIN_PYTHON = (3, 11)


def _refuse_an_old_interpreter() -> None:
    """Exit 2 naming the interpreter before any module imports ``datetime.UTC``, which an old Python lacks: a
    3.9 (launchd's default ``python3``) must get this diagnostic, never an ImportError traceback (hstack#6491).
    Runs at package import, the first thing ``python3 -m check_platform.cli`` executes."""
    if tuple(sys.version_info[:2]) >= MIN_PYTHON:
        return
    found = ".".join(str(part) for part in tuple(sys.version_info)[:3])
    need = ".".join(str(part) for part in MIN_PYTHON)
    print(f"check-platform: refused: the interpreter {sys.executable} is Python {found}; check-platform needs "
          f"Python {need} or newer: rerun it with a python3 >= that version first on PATH", file=sys.stderr)
    raise SystemExit(2)


_refuse_an_old_interpreter()
