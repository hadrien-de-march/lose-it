#!/usr/bin/env python3
"""A repo-relative documentation citation on a governance surface must resolve to a tracked file (hstack#4331).

Port of lose-it's "Dangling documentation references" rule (#7114, operator ruling 2026-11-14 "loseit is
the reference"). ``CLAUDE.md``, ``AGENTS.md``, ``README.md``, the top level of ``docs/`` and ``scripts/*.md``
cite ``docs/<name>.md`` as the authority for a rule; a renamed or never-written doc leaves the pointer dead and
the next agent invents the rule. There is NO allowlist: a dangling citation is fixed (write the doc, or repoint
the citation), never registered. What counts as a citation is in ``scripts/doc_citations.py``.

MODES (``.hstack.yaml`` ``quality.doc_citations``, read from the BASE revision so a change cannot relax its own gate)
* ``added`` (default): diff-scoped, like the size-cap ratchet. A citation the change ADDS fails, and so does one
  it leaves dangling by deleting or renaming the doc it names. A consumer's existing debt never blocks its next
  ``hstack sync``.
* ``full``: every dangling citation in the head fails (lose-it's value).
* ``off``: the check does nothing.

``quality.doc_citation_surfaces`` names the files read. Files that are byte-exact hstack renders per
``.hstack-rendered-hashes.json`` are skipped in both modes: a consumer cannot edit them, so a dangling citation
in one is fixed upstream (the same rule as ``--require-managed-ledger`` of the size gate).

Usage
    python3 scripts/check_doc_citations.py --base origin/main     # HEAD against main
    python3 scripts/check_doc_citations.py --merge-commit HEAD    # CI: the PR merge commit

Exit codes: 0 clean (or off), 1 dangling citations, 2 usage / git / config / unreadable-file error.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from doc_citations import Citation, added_dangling, citations, dangling, is_surface, surface_pattern  # noqa: E402
from function_size_cap_config import (  # noqa: E402
    CONFIG_PATH,
    DocCitationPolicy,
    KnobError,
    doc_policy_from_config_text,
)
from function_size_cap_git import (  # noqa: E402
    GitError,
    paths_in_revision,
    read_revision_if_present,
    rename_sources,
)
from function_size_cap_ledger import verified_managed_paths  # noqa: E402 — same bootstrap
from function_size_cap_tree import read_blobs, tree_entries  # noqa: E402 — same bootstrap

GUIDANCE = (
    "Write the document at the cited path, or repoint the citation at the document that carries the statement. "
    "There is deliberately no allowlist (docs/engineering-standards.md, \"Dangling documentation references\")."
)


class UnreadableSurface(Exception):
    """A governance file that is not valid UTF-8: its citations cannot be read, so it cannot be called clean."""


def _surface_texts(repo_root: Path, revision: str, policy: DocCitationPolicy) -> dict[str, str]:
    """Path -> text of every governance file at ``revision``, from ONE tree listing and ONE ``cat-file --batch``.

    ``tree_entries`` leaves out symbolic links (their blob is a target path, not prose).
    """
    patterns = [surface_pattern(entry) for entry in policy.surfaces]
    entries = [entry for entry in tree_entries(repo_root, revision) if is_surface(entry[2], patterns)]
    blobs = read_blobs(repo_root, [object_id for _, object_id, _ in entries])
    texts: dict[str, str] = {}
    for _, object_id, path in entries:
        try:
            texts[path] = blobs[object_id].decode("utf-8")
        except UnicodeDecodeError as error:
            raise UnreadableSurface(f"{path} at {revision} is not valid UTF-8 ({error}); repair the file") from error
    return texts


def _base_credit(
    repo_root: Path, base: str, policy: DocCitationPolicy, head_paths: list[str], renamed: dict[str, str]
) -> dict[str, list[Citation]]:
    """The base's dangling citations of each head surface file, keyed by the head path (a rename maps back)."""
    tracked = paths_in_revision(repo_root, base)
    texts = _surface_texts(repo_root, base, policy)
    return {
        path: dangling(citations(texts[renamed.get(path, path)]), tracked)
        for path in head_paths
        if renamed.get(path, path) in texts
    }


def collect(repo_root: Path, base: str, head: str, policy: DocCitationPolicy, notes: list[str]) -> list[str]:
    """One ``path:line: ...`` line per citation the mode refuses."""
    tracked = paths_in_revision(repo_root, head)
    texts = _surface_texts(repo_root, head, policy)
    managed = verified_managed_paths(repo_root, base, head, required=False, notes=notes, paths=list(texts))
    found = {path: dangling(citations(text), tracked) for path, text in sorted(texts.items()) if path not in managed}
    if policy.mode == "added":
        credit = _base_credit(repo_root, base, policy, list(found), rename_sources(repo_root, base, head))
        found = {path: added_dangling(cites, credit.get(path, [])) for path, cites in found.items()}
    return [
        f"{path}:{cite.line}: cites {cite.target}, which is not a tracked file"
        for path, cites in found.items()
        for cite in cites
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A documentation citation on a governance surface must resolve.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="compare --head (default HEAD) against this revision")
    where.add_argument("--merge-commit", help="compare this merge commit with its first parent (CI)")
    parser.add_argument("--head", default="HEAD", help="the revision judged with --base (default HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    return parser


def _report(violations: list[str], notes: list[str], policy: DocCitationPolicy, base: str) -> int:
    for note in notes:
        print(f"check_doc_citations: note: {note}", file=sys.stderr)
    if not violations:
        print(f"check_doc_citations: no dangling documentation citation ({policy.mode}, against {base}).")
        return 0
    count = Counter(line.split(":", 1)[0] for line in violations)
    print(f"check_doc_citations: {len(violations)} dangling citation(s) in {len(count)} file(s) (hstack#4331):")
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
        policy = doc_policy_from_config_text(config, f"{CONFIG_PATH} at {base}")
        if policy.mode == "off":
            print(f"check_doc_citations: off (quality.doc_citations: off at {base}).")
            return 0
        notes: list[str] = []
        return _report(collect(repo_root, base, head, policy, notes), notes, policy, base)
    except (GitError, KnobError, UnreadableSurface) as error:
        print(f"check_doc_citations: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
