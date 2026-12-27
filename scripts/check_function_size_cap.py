#!/usr/bin/env python3
"""Diff-scoped enforcement of the fleet code-size caps.

Flags every Python function this change INTRODUCES or pushes OVER the cap, and
every non-test Python file this change ADDS at or over the file cap or PUSHES from
under it to at or over it (``quality.file_cap_crossing``, hstack#4304). The rule,
the metric and the exemptions are stated once in
``docs/engineering-standards.md`` ("Code size limits"); the metric itself is
imported from ``scripts/function_size_cap.py`` so this gate and any per-path
ratchet guard measure with one ruler.

WHY DIFF-SCOPED: 23.5% of the reference consumer's functions were already over the cap (2026-08-20), so a gate on
the whole tree would red every branch. Debt a change does not grow past the cap is never reported.

The diff mode also runs ``regrowth.py``: no file grows past 2,000 lines, a change does not pile up comments, and no
added line carries chat words, private paths or review narration (``source_hygiene.py``). It also holds the 400 lines
of a file in every language, the cap of shell functions, and the growth of what is already over its cap.

CONFIGURATION
=============
``.hstack.yaml`` ``quality.function_size_cap`` (default 30; ``false`` turns the
gate off) and ``quality.size_cap_exempt_paths`` (directory prefixes outside both
caps) — see ``scripts/function_size_cap_config.py``. They are read from the BASE
revision of the diff, never from the change itself, so a PR cannot relax its own
gate.

HSTACK-MANAGED FILES (hstack#2674)
==================================
A changed file that is a byte-exact hstack render, per the consumer's
``.hstack-rendered-hashes.json``, is skipped: canonical bytes are capped in
hstack, and a consumer cannot edit them. ``--require-managed-ledger`` (passed
by the rendered consumer CI step) makes an absent ledger a loud error. See
``scripts/function_size_cap_ledger.py``.

Usage
=====
    # Before opening a PR, from the repo root:
    python3 scripts/check_function_size_cap.py --base origin/main

    # In CI compare the base tip with the tested pull_request merge result:
    python3 scripts/check_function_size_cap.py --merge-commit HEAD

    # FULL TREE (hstack#1489): every over-cap unit in the head revision, not
    # only the diff's; fails when quality.full_tree_size_gate is true at the
    # base or the head, or with --enforce. See function_size_cap_full_tree.py.
    python3 scripts/check_function_size_cap.py --full-tree --merge-commit HEAD
    python3 scripts/check_function_size_cap.py --full-tree --enforce --json worklist.json

Exit codes: 0 clean (or disabled), 1 violations found, 2 usage / git / config error.
"""

from __future__ import annotations

import argparse
import functools
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import (  # noqa: E402 — sys.path bootstrap must precede the import
    MAX_FILE_PHYSICAL_LINES,
    Definition,
    file_cap_breach,
    function_cap_for,
    is_exempt_path,
    measure_definitions,
    paired_definitions,
    violates_function_cap,
)
from function_size_cap_bash import BashUnavailable  # noqa: E402 — same bootstrap
from function_size_cap_cli import build_parser  # noqa: E402 — same bootstrap
from function_size_cap_config import (  # noqa: E402 — same bootstrap
    CONFIG_PATH,
    KnobError,
    SizeCapPolicy,
    policy_from_config_text,
)
from function_size_cap_full_tree import run_full_tree_mode  # noqa: E402 — same bootstrap
from function_size_cap_git import (  # noqa: E402 — same bootstrap
    WORKING_TREE,
    GitError,
    _git,
    _untracked_files,
    changed_paths,
    paths_in_revision,
    read_revision,
    rename_sources,
    source_paths_in_revision,
    symlinks_in_revision,
)
from function_size_cap_ledger import read_ledger, verified_managed_paths  # noqa: E402 — same bootstrap
from function_size_cap_relocations import RelocationDebt, read_snapshots  # noqa: E402
from regrowth import run as run_regrowth  # noqa: E402
from size_deferral import HOW as HOW_TO_DEFER  # noqa: E402
from size_deferral import deferral, on_main  # noqa: E402
from size_refusal import advice, longest_parts, python_body  # noqa: E402


FILE_UNIT = "<file>"


@dataclass(frozen=True)
class Violation:
    path: str
    unit: str
    count: int
    cap: int
    reason: str
    move: str = ""  #: how many lines are too many, and what to move

    def render(self) -> str:
        return (
            f"  {self.path}:{self.unit} has {self.count} lines "
            f"(must be < {self.cap}) — {self.reason}{self.move}"
        )


def _is_symlink(repo_root: Path, head: str, path: str, head_links: frozenset[str]) -> bool:
    if head == WORKING_TREE:
        return (repo_root / path).is_symlink()
    return path in head_links


def changed_python_files(
    repo_root: Path, base: str, head: str, policy: SizeCapPolicy = SizeCapPolicy()
) -> list[str]:
    """Python files added, modified or renamed between ``base`` and ``head``.

    Renames report the NEW path; the old path is deliberately dropped, because a
    pure rename introduces no new unit. Exempt paths and symbolic links are
    left out (see ``function_size_cap_git.SYMLINK_MODE``). Paths are read
    NUL-delimited, so a non-ASCII name is measured, never quoted past the suffix test.
    """
    names = changed_paths(repo_root, base, head)
    if head == WORKING_TREE:
        # `git diff` never lists UNTRACKED files, and a brand-new module is the
        # single most likely place a new over-cap function lives. Without this
        # the local pre-PR run silently exempts exactly the files the author
        # just wrote — a gate that cannot see new files is decoration.
        names.extend(_untracked_files(repo_root))
    head_links = frozenset() if head == WORKING_TREE else symlinks_in_revision(repo_root, head)
    return sorted(
        {
            name
            for name in names
            if name.endswith(".py")
            and not is_exempt_path(name, policy.exempt_prefixes)
            and not _is_symlink(repo_root, head, name, head_links)
        }
    )


def _match_debt(over_head: list[Definition], over_base: list[Definition]) -> list[Definition]:
    """The over-cap head definitions of one name that no over-cap base definition excuses."""
    return [definition for definition, old in paired_definitions(over_head, over_base) if old is None]


def _unit(qualname: str, definition: Definition, group_size: int) -> str:
    """The reported unit: the qualname, plus its decorators when the name repeats."""
    if group_size == 1:
        return qualname
    return f"{qualname} [{definition.signature or 'undecorated'}]"


def _reason(head_group: list[Definition], base_group: list[Definition] | None, base_unreadable: str | None) -> str:
    """Why an unexcused over-cap head definition is this change's."""
    if base_group is None:
        if base_unreadable is not None:
            return f"cannot be attributed — {base_unreadable}, so every function here reads as new"
        return "introduced by this change"
    if len(head_group) > len(base_group):
        return "introduced by this change (a new definition of an existing name)"
    sizes = sorted(definition.count for definition in base_group)
    was = sizes[0] if len(sizes) == 1 else sizes
    return f"grew past the cap in this change (was {was})"


def _function_violations(
    path: str, base_path: str, base_text: str | None, head_text: str, cap: int, notes: list[str]
) -> list[Violation]:
    """Definitions this change introduced, or pushed from under the cap to over it.

    Compared per qualname GROUP (``_match_debt``), never per definition key.
    An unparseable base is recorded in ``notes`` whether or not anything is
    over the cap: the fallback is a path this run took, and a clean result
    must still say it took it.
    """
    head = measure_definitions(head_text, filename=path)
    base, base_unreadable = _base_definitions(base_path, base_text)
    if base_unreadable is not None:
        notes.append(f"{base_unreadable}; every function in {path} was attributed to this change")
    limit = function_cap_for(path, cap=cap)
    violations: list[Violation] = []
    for qualname, group in sorted(head.items()):
        over_head = [d for d in group if violates_function_cap(d.count, path=path, cap=cap)]
        # The BASE is scored with the BASE path's cap: a module moved tests/ -> src/
        # carries test-cap measurements into the production cap, and scoring the
        # base at the destination cap would wave the move through as old debt.
        over_base = [d for d in base.get(qualname, []) if violates_function_cap(d.count, path=base_path, cap=cap)]
        for definition in _match_debt(over_head, over_base):
            reason = _reason(group, base.get(qualname), base_unreadable)
            move = advice(definition.count - limit + 1, "a function of its own",
                          longest_parts(python_body(head_text, qualname)), numbered=False)
            unit = _unit(qualname, definition, len(group))
            violations.append(Violation(path, unit, definition.count, limit, reason, move))
    return violations


def _base_definitions(path: str, base_text: str | None) -> tuple[dict[str, list[Definition]], str | None]:
    """Definitions in the base revision, plus why they are missing if they are.

    An unparseable BASE is not an error — a file may have been unparseable and
    then fixed — and returning an empty map is the conservative direction,
    because every head function then reads as introduced. The second element
    carries the cause so the reason line can name it instead of falsely
    claiming the function was "introduced by this change".
    """
    if base_text is None:
        return {}, None
    try:
        return measure_definitions(base_text, filename=path), None
    except SyntaxError as error:
        return {}, f"the base revision of {path} does not parse ({error})"


def _file_violation(
    path: str, base_path: str, base_text: str | None, head_text: str, *, crossing: bool
) -> Violation | None:
    """The file cap: a non-test file this change ADDS, or (``crossing``) PUSHES from under the cap to at or over it."""
    breach = file_cap_breach(path, base_path, base_text, head_text, crossing=crossing)
    if breach is None:
        return None
    move = advice(breach[0] - MAX_FILE_PHYSICAL_LINES + 1, "another file", longest_parts(head_text))
    return Violation(path, FILE_UNIT, breach[0], MAX_FILE_PHYSICAL_LINES, breach[1], move)


def _head_text(repo_root: Path, head: str, path: str) -> str | None:
    """The head text of ``path``; ``None`` when it vanished from the working tree mid-run."""
    if head == WORKING_TREE and not (repo_root / path).is_file():
        return None
    return read_revision(repo_root, head, path)


def _note_deleted_base(base: str, path: str, text: str | None, notes: list[str]) -> None:
    _, unreadable = _base_definitions(path, text)
    if unreadable is not None:
        notes.append(f"{unreadable} (base={base}); deleted source grants no relocation credits")


def collect_violations(
    repo_root: Path,
    *,
    base: str,
    head: str,
    policy: SizeCapPolicy = SizeCapPolicy(),
    notes: list[str] | None = None, managed: frozenset[str] = frozenset(),
) -> list[Violation]:
    """Every cap violation this diff introduces — the complete list, never truncated.

    ``notes`` (when given) receives every fallback the run took, such as an
    unparseable base revision, so the caller can report it even when clean.
    ``managed`` names verified hstack-managed paths left out of both caps.
    """
    notes = [] if notes is None else notes
    violations: list[Violation] = []
    # A SYMLINK at the base has no source there: left out of the base set, a regular file replacing it reads as NEW.
    in_base = source_paths_in_revision(repo_root, base)
    renamed_from = rename_sources(repo_root, base, head)
    paths = [path for path in changed_python_files(repo_root, base, head, policy) if path not in managed]
    snapshots = read_snapshots(repo_root, base, head, paths, in_base, renamed_from, _head_text, policy.exempt_prefixes)
    moved = functools.cache(lambda: RelocationDebt(snapshots, policy.function_cap))  # costly: only when asked
    for path, base_path, base_text, head_text in snapshots:
        if head_text is None:
            _note_deleted_base(base, base_path, base_text, notes)
            continue
        file_violation = _file_violation(path, base_path, base_text, head_text, crossing=policy.file_cap_crossing)
        if file_violation is not None:
            violations.append(file_violation)
        try:
            found = _function_violations(path, base_path, base_text, head_text, policy.function_cap, notes)
            violations.extend(v for v in found if not v.reason.startswith("introduced by this change")
                              or not moved().excuses(path, v.unit))
        except SyntaxError as error:
            raise GitError(f"{path} does not parse at the head revision: {error}") from error
    return violations


def load_policy(repo_root: Path, base: str) -> SizeCapPolicy:
    """The ``quality:`` knobs as the BASE revision declares them."""
    if CONFIG_PATH not in paths_in_revision(repo_root, base):
        return SizeCapPolicy()
    text = read_revision(repo_root, base, CONFIG_PATH)
    return policy_from_config_text(text, f"{CONFIG_PATH} at {base[:12]}")


def resolve_range(repo_root: Path, args: argparse.Namespace) -> tuple[str, str]:
    """The (base, head) pair to compare, from whichever mode the caller chose."""
    if args.merge_commit:
        merge = args.merge_commit
        base = _git(repo_root, "rev-parse", f"{merge}^1").strip()
        _git(repo_root, "rev-parse", f"{merge}^2")  # Require a merge commit.
        # An older PR parent can lack main's refactors retained by the merge.
        head = _git(repo_root, "rev-parse", merge).strip()
        return base, head
    head = args.head or WORKING_TREE
    head_rev = "HEAD" if head == WORKING_TREE else head
    base = _git(repo_root, "merge-base", args.base, head_rev).strip()
    return base, head


def _report(violations: list[Violation], deferred: str | None) -> None:
    said = f"let through by '{deferred}'" if deferred else "introduced by this change"
    print(f"::{'warning' if deferred else 'error'}::{len(violations)} code-size cap violation(s) {said}")
    print("\n".join(violation.render() for violation in violations))
    if deferred:
        return
    print("How to split: one part with a job of its own (checking, building, choosing, reporting) becomes a function or "
          "a file with its own name; drop no behaviour. Limits: docs/engineering-standards.md, 'Code size limits'.")
    print(HOW_TO_DEFER)


def _head_policy(repo_root: Path, head: str) -> SizeCapPolicy:
    """The ``quality:`` knobs as the HEAD declares them — consulted only to TIGHTEN."""
    if head != WORKING_TREE:
        return load_policy(repo_root, head)
    config = repo_root / CONFIG_PATH
    if not config.is_file():
        return SizeCapPolicy()
    return policy_from_config_text(config.read_text(encoding="utf-8"), f"{CONFIG_PATH} in the working tree")


def _run_full_tree(repo_root: Path, args: argparse.Namespace, base: str, head: str, policy: SizeCapPolicy) -> int:
    """``--full-tree``: the BASE policy and the BASE sync ledger; the head's knob may tighten, never relax."""
    head_full_tree = _head_policy(repo_root, head).full_tree
    json_path = Path(args.json) if args.json else None
    return run_full_tree_mode(
        repo_root, head, policy, head_full_tree=head_full_tree, enforce=args.enforce, json_path=json_path,
        trusted_ledger=read_ledger(repo_root, base),
    )


def _run(repo_root: Path, args: argparse.Namespace) -> int:
    base, head = resolve_range(repo_root, args)
    policy = load_policy(repo_root, head if on_main() else base)  # main's own settings may end its red
    # Full-tree mode first: `quality.function_size_cap: false` turns off the DIFF
    # ratchet only, never `--enforce` or `quality.full_tree_size_gate: true`.
    if args.full_tree:
        return _run_full_tree(repo_root, args, base, head, policy)
    if not policy.enabled:
        regrown = run_regrowth(repo_root, base, head, policy.regrowth, policy.exempt_prefixes)
        print(f"function-size-cap: DISABLED by {CONFIG_PATH} quality.function_size_cap: false at {base[:12]}")
        return regrown
    notes: list[str] = []
    managed = verified_managed_paths(repo_root, base, head, required=args.require_managed_ledger, notes=notes)
    violations = collect_violations(repo_root, base=base, head=head, policy=policy, notes=notes, managed=managed)
    deferred = deferral(repo_root, base, head)
    refused = bool(violations) and deferred is None
    regrown = run_regrowth(repo_root, base, head, policy.regrowth, policy.exempt_prefixes, refused=refused,
                           named=frozenset(item.path for item in violations if item.unit == FILE_UNIT))
    for note in notes:
        print(f"::warning::function-size-cap: {note}")
    if violations:
        _report(violations, deferred)
    if refused:
        return 1
    head_label = "working tree" if head == WORKING_TREE else head[:12]
    verdict = ("nothing refused" if deferred else "clean", "REFUSED, see above",
               "NO ANSWER, see above: shell functions are not measured")[regrown]
    print(f"function-size-cap: {verdict} ({base[:12]} → {head_label}, cap {policy.function_cap})")
    return regrown


def _repo_root(args: argparse.Namespace) -> Path:
    """``--repo-root``, else the work tree holding this script AS INVOKED.

    Asked of git from the unresolved script directory, never derived as
    ``Path(__file__).resolve().parents[1]``: a repository whose ``scripts/``
    entries are symlinks into ``templates/scripts/`` would resolve to
    ``templates/`` and read every path against the wrong root.
    """
    if args.repo_root:
        return Path(args.repo_root).resolve()
    here = Path(__file__).absolute().parent
    return Path(_git(here, "rev-parse", "--show-toplevel").strip())


def main(argv: list[str] | None = None) -> int:
    args = build_parser(__doc__ or "").parse_args(argv)
    try:
        return _run(_repo_root(args), args)
    except (GitError, KnobError, BashUnavailable) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
