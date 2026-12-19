#!/usr/bin/env python3
"""Fold the coverage map's fragments and removal records into its base, then delete them.

WHY. Fragments (``ci_coverage_impact_fragments``) and removal records
(``ci_coverage_impact_removals``) only accumulate; this is the one routine that
moves what they say into the base and empties the directory, without changing
what any reader computes.

WHAT IT DOES, under the map's write lock (``fragments.write_lock``), in order:

1. list the tracked fragments and records from the git index (the reader's own
   rule); with none it returns at once and the base keeps its bytes;
2. capture each input's bytes, then read the EFFECTIVE map through
   ``ci_coverage_impact_map.load_map`` (any doubt, a refused removal included,
   refuses the fold with nothing written);
3. spell the effective map as a base, write it to a temporary sibling of the base
   and PROVE that the temporary base alone reads the same effective map;
4. re-read the base and every input: a byte that moved since step 2 refuses the fold;
5. ``os.replace`` the base; 6. ``git add`` the base; 7. ``git rm --cached`` the
   inputs (one index write); 8. delete exactly the captured inputs, nothing else.

WHAT A CRASH LEAVES. Before 5: the old base and every input, unchanged. After 5
or 6: the new base plus every input, which reads the same map, because adding
what the base already carries changes nothing and a removal of what the base
no longer has is a no-op. After 7: the inputs are untracked, so no reader reads
them; the new base alone is that map. A rerun completes or is a no-op.

THE CALLER (the harvest-on-merge row) runs ``python3 scripts/ci_coverage_impact_fold.py
--repo-root .`` and commits: the base and the deletions are already staged.

Guard test: tests/test_ci_coverage_impact_fold.py
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import ci_coverage_impact_fragments as fragments  # noqa: E402
import ci_coverage_impact_map as covmap  # noqa: E402
import main_ci_policy  # noqa: E402


class FoldRefused(covmap.MapRefused):
    """The fold cannot run, or stopped; the message names the file and what is left."""


@dataclass(frozen=True)
class FoldResult:
    """The repo-relative inputs this fold folded and deleted, in the order read."""

    folded: tuple[str, ...]


def effective_text(cmap: covmap.CoverageMap) -> str:
    """One canonical spelling of an effective map: equal text means equal rows, order included."""

    return json.dumps(
        {"always_on": list(cmap.always_on), "rows": {key: list(cmap.rows[key]) for key in sorted(cmap.rows)},
         "unharvested": sorted(cmap.unharvested)},
        indent=1,
    ) + "\n"


def _relative(path: str, root: str) -> str | None:
    if root == ".":
        return path
    return path[len(root) + 1:] if path.startswith(root + "/") else None


def spell_source(policy: covmap.CoveragePolicy, path: str) -> str:
    plain = _relative(path, policy.map_root)
    if plain is not None and ":" not in plain:
        return plain
    for name, root in policy.map_source_roots:
        rest = _relative(path, root)
        if rest is not None:
            return f"{name}:{rest}"
    raise FoldRefused(f"cannot spell source '{path}' under map_root '{policy.map_root}' or a map_source_roots entry")


def spell_test(policy: covmap.CoveragePolicy, path: str) -> str:
    rest = _relative(path, policy.map_root)
    if rest is None:
        raise FoldRefused(f"cannot spell test '{path}' under map_root '{policy.map_root}'")
    return rest


def base_text(policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap) -> str:
    """``cmap`` spelled as a base map in ``policy``'s path bases: sorted keys, each row in its own order."""

    data: dict[str, list[str]] = {covmap.ALWAYS_ON_KEY: [spell_test(policy, t) for t in cmap.always_on]}
    if cmap.unharvested:
        data[covmap.UNHARVESTED_KEY] = sorted(spell_source(policy, path) for path in cmap.unharvested)
    for key in sorted(cmap.rows):
        data[spell_source(policy, key)] = [spell_test(policy, test) for test in cmap.rows[key]]
    return json.dumps(data, indent=1) + "\n"


def _snapshot(repo_root: Path, inputs: Sequence[str]) -> dict[str, bytes]:
    try:
        return {rel: (repo_root / rel).read_bytes() for rel in inputs}
    except OSError as exc:
        raise FoldRefused(f"cannot read a fragment to fold: {exc}") from exc


def _proven_base(repo_root: Path, policy: covmap.CoveragePolicy, effective: covmap.CoverageMap) -> Path:
    """The new base in a temporary sibling, proven to read ``effective`` alone; refused (and removed) otherwise."""

    base = repo_root / policy.map
    handle, name = tempfile.mkstemp(dir=base.parent, prefix=f".{base.name}.", suffix=".fold")
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(base_text(policy, effective))
        # mkstemp returns an absolute path whatever ``repo_root`` is (`.` from the command line), so the probe's
        # repo-relative path is built from the map's own, never by relative_to against a possibly relative root.
        probe = dataclasses.replace(policy, map=(PurePosixPath(policy.map).parent / temp.name).as_posix())
        if effective_text(covmap._load_base(repo_root, probe)) != effective_text(effective):
            raise FoldRefused(f"the folded base of '{policy.map}' would not read the same effective map")
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


def _git(repo_root: Path, *args: str) -> None:
    try:
        done = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, check=False, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FoldRefused(f"`git {args[0]}` could not run after the base was replaced: {exc!r}") from exc
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", "replace").strip()
        raise FoldRefused(
            f"`git {args[0]}` exited {done.returncode} after the base was replaced ({stderr}); the checkout "
            "still reads the same effective map, rerun the fold"
        )


def _delete(repo_root: Path, inputs: Sequence[str]) -> None:
    """Delete exactly the captured inputs, already untracked: never a fresh listing of the directory."""

    for rel in inputs:
        (repo_root / rel).unlink(missing_ok=True)


@dataclass(frozen=True)
class FoldSteps:
    """The fold's side-effecting steps. The defaults are the real ones; a test passes a fake to stop at a step."""

    proven_base: Callable[[Path, covmap.CoveragePolicy, covmap.CoverageMap], Path] = _proven_base
    git: Callable[..., None] = _git
    delete: Callable[[Path, Sequence[str]], None] = _delete


def fold(repo_root: Path, policy: covmap.CoveragePolicy, steps: FoldSteps | None = None) -> FoldResult:
    """Fold every tracked fragment and removal record of ``policy.map`` into its base; see the module doc."""

    try:
        with fragments.write_lock(repo_root, policy.map):
            return _fold_locked(repo_root, policy, steps or FoldSteps())
    except fragments.FragmentRefused as exc:
        raise FoldRefused(str(exc)) from exc


def _fold_locked(repo_root: Path, policy: covmap.CoveragePolicy, steps: FoldSteps) -> FoldResult:
    tracked = covmap.tracked_files(repo_root)
    inputs = (*fragments.fragment_paths(policy.map, tracked), *fragments.removal_paths(policy.map, tracked))
    if not inputs:
        return FoldResult(())
    captured = _snapshot(repo_root, (policy.map, *inputs))
    temp = steps.proven_base(repo_root, policy, covmap.load_map(repo_root, policy, tracked))
    try:
        if _snapshot(repo_root, (policy.map, *inputs)) != captured:
            raise FoldRefused(f"'{policy.map}' or a fragment of it changed during the fold; nothing was replaced")
        os.replace(temp, repo_root / policy.map)
    finally:
        temp.unlink(missing_ok=True)
    steps.git(repo_root, "add", "--", policy.map)
    steps.git(repo_root, "rm", "--cached", "--quiet", "--", *inputs)
    steps.delete(repo_root, inputs)
    return FoldResult(inputs)


def main(argv: Sequence[str] | None = None) -> int:
    """Exit 0 when folded (or nothing to fold), 1 when refused, 2 on a policy error."""

    import argparse

    parser = argparse.ArgumentParser(description="Fold the Main CI coverage map fragments into its base.")
    parser.add_argument("--repo-root", default=".", help="the checkout root")
    parser.add_argument("--config", default=None, help="the .hstack.yaml (default: <repo-root>/.hstack.yaml)")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root)
    try:
        policy = covmap.load_coverage_policy(Path(args.config) if args.config else repo_root / ".hstack.yaml")
    except main_ci_policy.PolicyError as exc:
        print(f"ci_coverage_impact_fold: {exc}", file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR
    if policy is None:
        print("ci_coverage_impact_fold: `main_ci.coverage_impact` is not configured — nothing to fold")
        return 0
    try:
        result = fold(repo_root, policy)
    except covmap.MapRefused as exc:
        print(f"ci_coverage_impact_fold: REFUSED: {exc}", file=sys.stderr)
        return 1
    print(f"ci_coverage_impact_fold: folded {len(result.folded)} file(s) into '{policy.map}'")
    for rel in result.folded:
        print(f"  {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
