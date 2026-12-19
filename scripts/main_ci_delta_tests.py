#!/usr/bin/env python3
"""Execute a declared test command with the Main CI JSON-selected paths.

Use inside host admission, for example:
  python3 scripts/ci-host-semaphore.py run -- python3 scripts/main_ci_delta_tests.py -- python3 -m pytest
The command receives '--' followed by the exact selected paths, never shell text.
An empty proven selection succeeds without starting pytest (which would run ALL
tests when given no paths). Command failures, including exit 5, remain failures.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import PurePosixPath


def selected_tests(unit: str, db: str) -> list[str]:
    """Validate and combine both JSON arrays, preserving exact file paths."""
    paths: set[str] = set()
    for name, raw in (("MAIN_CI_UNIT_TESTS_JSON", unit), ("MAIN_CI_DB_TESTS_JSON", db)):
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError(f"{name} must be a JSON array")
        for item in items:
            if not isinstance(item, str) or not item or "\0" in item:
                raise ValueError(f"{name} contains an invalid path {item!r}")
            path = PurePosixPath(item)
            if path.is_absolute() or ".." in path.parts or item.startswith("-"):
                raise ValueError(f"{name} path must stay in the checkout: {item!r}")
            paths.add(item)
    return sorted(paths)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", choices=("unit", "db", "all"), default="all")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("a test command after -- is required")
    try:
        unit = os.environ["MAIN_CI_UNIT_TESTS_JSON"] if args.selection != "db" else "[]"
        db = os.environ["MAIN_CI_DB_TESTS_JSON"] if args.selection != "unit" else "[]"
        tests = selected_tests(unit, db)
    except (KeyError, ValueError) as exc:
        print(f"main_ci_delta_tests: selection refused: {exc}", file=sys.stderr)
        return 2
    if not tests:
        print("main_ci_delta_tests: proven empty selection; no test command started")
        return 0
    print(f"main_ci_delta_tests: executing {len(tests)} selected path(s)", flush=True)
    try:
        return subprocess.run([*command, "--", *tests], check=False).returncode
    except OSError as exc:
        print(f"main_ci_delta_tests: cannot execute {command[0]!r}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
