#!/usr/bin/env python3
"""Diff-scoped ratchet: a change may not ADD a test patch of a private attribute (hstack#3440).

Operator ruling 2026-10-24, fleet-wide. Measured on hstack that day: 817 of
3,660 ``monkeypatch.setattr`` calls patched a private ``_name``, an internal of
the code under test, and four files held 46% of them. A patch of an internal
pins the test to the implementation, so a refactor breaks tests that never
exercised its behaviour. New code takes its dependencies as parameters
instead, and its tests pass fakes in (``docs/engineering-standards.md``,
"Test seams").

WHAT IS COUNTED
===============
``scripts/private_patch_scan.py`` names the forms. Only test files are read
(``tests/``, ``test_*.py``, ``*_test.py``, ``conftest.py``): production code
calls ``setattr`` for its own reasons.

WHY A RATCHET
=============
The existing patches stay; they shrink through sweeps. The check compares the
head with the base: a patch is NEW when no base patch accounts for it. Base
patches are pooled across every changed and deleted test file, so a patch that
moves between files (splitting an oversized test module) is not new. A head
patch matches a base patch of the same target on the same source line first.
Any base patch of that target left over then excuses an edited one.

CONFIGURATION
=============
``.hstack.yaml`` ``quality.private_patch_ratchet`` (default ``true``; ``false``
turns it off) and ``quality.private_patch_exempt_paths`` (directory prefixes
ending in ``/`` or exact files). Both are read from the BASE revision, never from
the change, so a PR cannot relax its own gate. See
``scripts/function_size_cap_config.py``.

Usage
=====
    python3 scripts/check_private_patch_ratchet.py --base origin/main     # HEAD against main
    python3 scripts/check_private_patch_ratchet.py --merge-commit HEAD    # CI: the PR merge commit

Exit codes: 0 clean (or disabled), 1 new private patches, 2 usage / git / config / parse error.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path  # noqa: E402 — sys.path bootstrap must precede the import
from function_size_cap_config import (  # noqa: E402 — same bootstrap
    CONFIG_PATH,
    KnobError,
    PatchRatchetPolicy,
    patch_policy_from_config_text,
)
from function_size_cap_git import (  # noqa: E402 — same bootstrap
    GitError,
    _git,
    changed_paths,
    read_revision_if_present,
    read_revisions,
    rename_sources,
    source_paths_in_revision,
    symlinks_in_revision,
    z_fields,
)
from private_patch_scan import PrivatePatch, private_patches  # noqa: E402 — same bootstrap

GUIDANCE = (
    "Pass the dependency in as a parameter and give the test a fake instead "
    '(docs/engineering-standards.md, "Test seams"). A path that must keep patching internals is exempted '
    "in the base .hstack.yaml under quality.private_patch_exempt_paths."
)


#: A head patch and the test file it sits in.
Located = tuple[str, PrivatePatch]


class ParseFailure(Exception):
    """A head test file that does not parse: the ratchet cannot prove it adds nothing."""


def _in_scope(path: str, policy: PatchRatchetPolicy) -> bool:
    return path.endswith(".py") and is_test_path(path) and not is_exempt_path(path, policy.exempt_prefixes)


def _deleted_paths(repo_root: Path, base: str, head: str) -> list[str]:
    return z_fields(_git(repo_root, "diff", "-z", "--name-only", "--diff-filter=D", "-M", base, head))


def _patches_in(text: str, revision: str, path: str) -> list[PrivatePatch]:
    try:
        return private_patches(text, filename=path)
    except SyntaxError as error:
        raise ParseFailure(f"{path} at {revision} does not parse ({error.msg}, line {error.lineno})") from error


def _base_patches(repo_root: Path, base: str, sources: list[str], notes: list[str]) -> list[PrivatePatch]:
    """Every private patch the base holds in ``sources``. An unparseable base file grants no credit, and says so."""
    found: list[PrivatePatch] = []
    texts = read_revisions(repo_root, base, sources)
    for path in sources:
        try:
            found.extend(_patches_in(texts[path], base, path))
        except ParseFailure as failure:
            notes.append(f"{failure}; its patches excuse nothing")
    return found


def added_patches(head: list[Located], base: list[PrivatePatch]) -> list[Located]:
    """The head patches no base patch accounts for. One base patch excuses one head patch: a patch of the same
    target on the same source line first (it only moved), then any patch of that target left over (it was edited)."""
    exact = Counter((patch.target, patch.text) for patch in base)
    spare = Counter(patch.target for patch in base)
    unmatched: list[Located] = []
    for path, patch in head:
        if exact[(patch.target, patch.text)] > 0:
            exact[(patch.target, patch.text)] -= 1
            spare[patch.target] -= 1
        else:
            unmatched.append((path, patch))
    added: list[Located] = []
    for path, patch in unmatched:
        if spare[patch.target] > 0:
            spare[patch.target] -= 1
        else:
            added.append((path, patch))
    return added


def collect(repo_root: Path, base: str, head: str, policy: PatchRatchetPolicy) -> tuple[list[str], list[str]]:
    """``(violations, notes)``: one ``path:line`` line per new private patch, plus what could not be credited."""
    in_base = source_paths_in_revision(repo_root, base)
    head_links = symlinks_in_revision(repo_root, head)
    renamed_from = rename_sources(repo_root, base, head)
    changed = [p for p in changed_paths(repo_root, base, head) if _in_scope(p, policy) and p not in head_links]
    sources = [renamed_from.get(path, path) for path in changed] + _deleted_paths(repo_root, base, head)
    # Only base TEST files in scope credit head patches: a production setattr or an exempt file excuses nothing.
    credited = [p for p in dict.fromkeys(sources) if p in in_base and _in_scope(p, policy)]
    notes: list[str] = []
    base_found = _base_patches(repo_root, base, credited, notes)
    texts = read_revisions(repo_root, head, changed)
    head_found = [(path, patch) for path in changed for patch in _patches_in(texts[path], head, path)]
    added = added_patches(head_found, base_found)
    return [f"{path}:{patch.line}: {patch.form} patches {patch.target}" for path, patch in added], notes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A change may not add a test patch of a private attribute.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="compare --head (default HEAD) against this revision")
    where.add_argument("--merge-commit", help="compare this merge commit with its first parent (CI)")
    parser.add_argument("--head", default="HEAD", help="the revision judged with --base (default HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    return parser


def _report(violations: list[str], notes: list[str], base: str) -> int:
    for note in notes:
        print(f"check_private_patch_ratchet: note: {note}", file=sys.stderr)
    if not violations:
        print(f"check_private_patch_ratchet: no new patch of a private attribute against {base}.")
        return 0
    print(f"check_private_patch_ratchet: {len(violations)} new patch(es) of a private attribute (hstack#3440):")
    for line in violations:
        print(f"  {line}")
    print(GUIDANCE)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    base, head = (f"{args.merge_commit}^1", args.merge_commit) if args.merge_commit else (args.base, args.head)
    repo_root = args.repo_root.resolve()
    try:
        config = read_revision_if_present(repo_root, base, CONFIG_PATH)
        policy = patch_policy_from_config_text(config, f"{CONFIG_PATH} at {base}")
        if not policy.enabled:
            print(f"check_private_patch_ratchet: off (quality.private_patch_ratchet: false at {base}).")
            return 0
        violations, notes = collect(repo_root, base, head, policy)
    except (GitError, KnobError, ParseFailure) as error:
        print(f"check_private_patch_ratchet: {error}", file=sys.stderr)
        return 2
    return _report(violations, notes, base)


if __name__ == "__main__":
    sys.exit(main())
