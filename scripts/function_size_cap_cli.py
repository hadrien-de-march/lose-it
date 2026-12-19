"""Argument parser of ``check_function_size_cap.py``, split out to keep that entry point under the
400-line file cap (#1489).
"""

from __future__ import annotations

import argparse


def build_parser(description: str) -> argparse.ArgumentParser:
    """The command line of ``check_function_size_cap.py``; ``description`` is its module docstring."""
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="origin/main", help="base ref (default: origin/main)")
    parser.add_argument("--head", default=None, help="head ref (default: the working tree)")
    parser.add_argument(
        "--require-managed-ledger",
        action="store_true",
        help="this repo is an hstack consumer: fail when .hstack-rendered-hashes.json is absent",
    )
    parser.add_argument(
        "--merge-commit",
        default=None,
        help="a pull_request merge commit; compares its first parent (base tip) to the merge result",
    )
    parser.add_argument("--repo-root", default=None, help="repo root (default: this script's repo)")
    parser.add_argument("--full-tree", action="store_true", help="measure EVERY unit in the head, not the diff")
    parser.add_argument("--enforce", action="store_true", help="with --full-tree: fail whatever the knob says")
    parser.add_argument("--json", default=None, help="with --full-tree: also write the violations here")
    return parser
