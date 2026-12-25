#!/usr/bin/env python3
"""How many known review findings sit on a line ``check_added_lines.py`` refuses: the evidence for a rule's mode.

A rule earns ``fail`` in ``quality.added_line_rules`` by what it catches and by how rarely it is wrong. This reads a
JSON list of ``{"parent", "sha", "file", "line"}`` (one review finding each: the pull request, the head it was found
on, the place), runs the rules on what each head added since it left ``--main``, and prints how many findings a rule
would have named.

    python3 scripts/added_line_replay.py --findings findings.json [--main origin/main] [--json]

The policy is the one ``--main`` declares. Exit codes: 0 measured, 2 usage / git / config / input error.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from added_line_config import policy_from_config_text  # noqa: E402 — sys.path bootstrap must precede the import
from added_line_diff import Finding, judged_paths, merge_base  # noqa: E402 — same bootstrap
from check_added_lines import Span, UnreadableSource, scan  # noqa: E402 — same bootstrap
from function_size_cap_config import CONFIG_PATH, KnobError  # noqa: E402 — same bootstrap
from function_size_cap_git import GitError, read_revision_if_present  # noqa: E402 — same bootstrap


@dataclass(frozen=True)
class Known:
    """One review finding: the pull request, the head it was found on and the place."""

    parent: str
    sha: str
    file: str
    line: int


def read_known(path: Path) -> list[Known]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{path}: expected a JSON list of findings, got {type(raw).__name__}")
    known: list[Known] = []
    for index, item in enumerate(raw):
        missing = [key for key in ("parent", "sha", "file", "line") if not isinstance(item, dict) or key not in item]
        if missing:
            raise ValueError(f"{path}: entry {index} lacks {', '.join(missing)}")
        known.append(Known(str(item["parent"]), str(item["sha"]), str(item["file"]), int(item["line"])))
    return known


def replay(repo_root: Path, known: Sequence[Known], main_ref: str) -> dict[str, object]:
    """The catch rate, over all findings and over those in a file the rules read."""
    policy = policy_from_config_text(read_revision_if_present(repo_root, main_ref, CONFIG_PATH), main_ref)
    flagged: dict[str, list[Finding]] = {}
    for sha in dict.fromkeys(item.sha for item in known):
        flagged[sha] = scan(repo_root, Span(merge_base(repo_root, main_ref, sha), sha), policy, [])
    rows: list[dict[str, object]] = []
    for item in known:
        rows.append({
            "parent": item.parent, "sha": item.sha, "file": item.file, "line": item.line,
            "rules": sorted({f.rule for f in flagged[item.sha]
                             if f.path == item.file and f.line <= item.line <= f.end_line}),
            "in_scope": bool(judged_paths([item.file], policy.paths, policy.exempt_paths)),
        })
    return {"findings": len(rows), "hits": sum(bool(row["rules"]) for row in rows),
            "in_scope": sum(bool(row["in_scope"]) for row in rows), "flags": sum(map(len, flagged.values())),
            "heads": len(flagged), "rows": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure what the added-line rules catch of known review findings.")
    parser.add_argument("--findings", type=Path, required=True, help="JSON list of {parent, sha, file, line}")
    parser.add_argument("--main", default="origin/main", help="the branch the heads left (default origin/main)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    parser.add_argument("--json", action="store_true", help="print the result and one row per finding as JSON")
    args = parser.parse_args(argv)
    try:
        result = replay(args.repo_root.resolve(), read_known(args.findings), args.main)
    except (GitError, KnobError, UnreadableSource, OSError, ValueError) as error:
        print(f"added_line_replay: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        print(f"added_line_replay: {result['hits']} of {result['findings']} finding(s) sit on a refused line "
              f"({result['in_scope']} are in a file the rules read); {result['flags']} refusal(s) on "
              f"{result['heads']} head(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
