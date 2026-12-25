#!/usr/bin/env python3
"""Count the conversational and private residue of a whole tree: the measure before and after a cleanup.

    python3 scripts/check_source_hygiene.py [--rev <revision>]          # a table of numbers, no text
    python3 scripts/check_source_hygiene.py --list [<category> ...]     # each place, with the words found
    python3 scripts/check_source_hygiene.py --unread                    # each file of a type the check cannot read

It only counts, and always exits 0 once it has read the tree (2 when it could not). What refuses is
``source_hygiene.py``, which judges the lines a change adds and runs inside ``check_function_size_cap.py``.

The files are the ones that check judges: ``quality.source_hygiene.exempt_paths``, records, migrations, files hstack
renders and generated files are left out, and identical copies count once. Every kind is counted, those that
``quality.source_hygiene.kinds`` does not refuse too.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import CONFIG_PATH, KnobError, SizeCapPolicy, policy_from_config_text  # noqa: E402
from function_size_cap_git import GitError, _git, read_revision_if_present  # noqa: E402
from function_size_cap_tree import generated_marker, read_blobs, tree_entries  # noqa: E402
from regrowth import not_ours  # noqa: E402
from regrowth_changes import written_here  # noqa: E402
from source_hygiene import Reading, is_test, judged, left_out, read  # noqa: E402
from source_hygiene_patterns import CATEGORIES  # noqa: E402
from source_hygiene_text import DOC_SUFFIXES, has_language, suffix  # noqa: E402

SCOPES = ("code", "docs", "tests")
TYPES_SHOWN = 12


def scope(path: str) -> str:
    """The column a file is counted in."""
    return "tests" if is_test(path) else "docs" if suffix(path) in DOC_SUFFIXES else "code"


def counting(policy: SizeCapPolicy) -> SizeCapPolicy:
    """The same settings with the check on: a repository that turned the refusal off can still count."""
    hygiene = replace(policy.regrowth.source_hygiene, enabled=True)
    return replace(policy, regrowth=replace(policy.regrowth, source_hygiene=hygiene))


def survey(repo: Path, revision: str, policy: SizeCapPolicy) -> tuple[list[tuple[str, Reading]], list[str]]:
    """Every judged file of the revision with its residue, identical files once under their shortest path; then the
    files nobody left out and whose language the check cannot read.
    """
    ours, hygiene = written_here(repo, revision, revision), policy.regrowth.source_hygiene
    paths: dict[str, str] = {}
    unread: list[str] = []
    for _mode, sha, path in tree_entries(repo, revision):
        if left_out(path, hygiene) or not_ours(path, policy.exempt_prefixes) or not ours(path):
            continue
        if judged(path, hygiene):
            paths[sha] = min(paths.get(sha, path), path, key=lambda name: (len(name), name))
        else:
            unread.append(path)
    blobs = read_blobs(repo, sorted(paths)) if paths else {}
    found: list[tuple[str, Reading]] = []
    for sha, path in sorted(paths.items(), key=lambda item: item[1]):
        text = blobs[sha].decode("utf-8", "replace")
        if not has_language(path, text):
            unread.append(path)
        elif not generated_marker(text):
            found.append((path, read(path, text)))
    return found, sorted(unread)


def unread_line(unread: list[str]) -> str:
    """How many files of each type are not read, the most frequent first."""
    types = Counter(suffix(path) or "no suffix" for path in unread)
    shown = ", ".join(f"{kind} {count}" for kind, count in types.most_common(TYPES_SHOWN))
    more = f", {len(types) - TYPES_SHOWN} more types" if len(types) > TYPES_SHOWN else ""
    return f"not read, of a type the check does not know: {len(unread)} files" + (f" ({shown}{more})" if unread else "")


def table(counts: Counter[tuple[str, str]], excused: int) -> str:
    """The counts, one row per category and one column per scope."""
    rows = [("category", *SCOPES, "all")]
    for name in (*CATEGORIES, "all"):
        cells = [sum(count for (kind, where), count in counts.items() if where == column and name in (kind, "all"))
                 for column in SCOPES]
        rows.append((name, *map(str, cells), str(sum(cells))))
    body = "\n".join(f"{row[0]:<20}" + "".join(f"{cell:>8}" for cell in row[1:]) for row in rows)
    return f"{body}\nexcused by hygiene-allow: {excused}"


def build_parser() -> argparse.ArgumentParser:
    """The command line."""
    parser = argparse.ArgumentParser(description="Count conversational and private residue in the whole tree.")
    parser.add_argument("--rev", default="HEAD", help="the revision to read (default HEAD)")
    parser.add_argument("--list", nargs="*", metavar="CATEGORY", choices=tuple(CATEGORIES), default=None,
                        help="print each place too, of these categories or of all")
    parser.add_argument("--unread", action="store_true", help="print each file of a type the check cannot read")
    parser.add_argument("--repo-root", default=".", help="the repository (default: the current folder)")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Print the table, after the places when asked."""
    args = build_parser().parse_args(argv)
    counts: Counter[tuple[str, str]] = Counter()
    excused = 0
    try:
        repo = Path(_git(Path(args.repo_root), "rev-parse", "--show-toplevel").strip())
        config = read_revision_if_present(repo, args.rev, CONFIG_PATH)
        policy = counting(policy_from_config_text(config, f"{CONFIG_PATH} at {args.rev}"))
        found, unread = survey(repo, args.rev, policy)
        for path, reading in found:
            if reading.unparsed:
                print(f"{path}: Python cannot read it, read line by line: {reading.unparsed}", file=sys.stderr)
            for hit in reading.hits:
                excused += hit.excused
                counts[hit.category, scope(path)] += not hit.excused
                if args.list is not None and hit.category in (args.list or CATEGORIES) and not hit.excused:
                    print(f"{path}:{hit.lines[0]}\t{hit.category}\t{hit.around}")
    except (GitError, KnobError) as error:
        print(f"check_source_hygiene: {error}", file=sys.stderr)
        return 2
    if args.unread:
        print("\n".join(unread))
    print(table(counts, excused))
    print(unread_line(unread))
    return 0


if __name__ == "__main__":
    sys.exit(main())
