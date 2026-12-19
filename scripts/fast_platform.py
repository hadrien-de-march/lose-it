#!/usr/bin/env python3
"""Fast-platform rule status and refusal of every retired timed-window command.

``--status`` reports the base-owned ``fast_platform`` rule; any other argument
exits 2 (``fast_platform_rule.retired``) because no window exists to arm."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def main(argv: Sequence[str] | None = None) -> int:
    from fast_platform_rule import retired, status

    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments != ["--status"]:
        return retired()
    return status()


if __name__ == "__main__":
    raise SystemExit(main())
