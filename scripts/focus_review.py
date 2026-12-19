#!/usr/bin/env python3
"""Report the base fast-platform rule; the timed focus-review window is retired.

``status`` (or ``--status``) reads the base-owned ``fast_platform`` rule through
``fast_platform_rule.status``. Every other command refuses with exit 2: there is
no window to arm, own, renew or restore.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv: Sequence[str] | None = None) -> int:
    from fast_platform_rule import retired, status

    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in ("status", "--status", "--help", "-h"):
        return retired()
    if arguments[0] == "--status":
        arguments[0] = "status"
    parser = argparse.ArgumentParser(description="Read the base fast-platform rule; timed windows are retired.")
    parser.add_argument("command", choices=("status",))
    parser.add_argument("--repo")
    parser.add_argument("--base", default="main")
    args = parser.parse_args(arguments)
    return status(base=args.base, repo=args.repo)


if __name__ == "__main__":
    raise SystemExit(main())
