#!/usr/bin/env python3
"""Set-based unmapped-test guard; explicit digest pins make baseline edits reviewable.

A changed test selects itself today, but later source changes cannot select it
without a coverage edge. A frozen baseline permits legacy debt, never new debt
hidden by a shrinking count. The default baseline is empty. Invented coverage
rows do not count as harvested edges. All paths follow the consumer's policy.
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_coverage_impact_map as covmap  # noqa: E402
import ci_coverage_impact_roots as roots  # noqa: E402
import main_ci_policy  # noqa: E402


def unmapped_tests(
    policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap, tracked: frozenset[str],
) -> frozenset[str]:
    """Tracked test modules with no harvested or always-on selection edge."""
    reachable = set(cmap.always_on)
    for source, tests in cmap.rows.items():
        if source not in cmap.unharvested:
            reachable.update(tests)
    tests = {path for path in tracked if main_ci_policy.selects(policy.test_paths, path)}
    return frozenset(tests - reachable)


def baseline_digest(paths: frozenset[str]) -> str:
    """Pin the sorted SET, preserving QTP's swap-sensitive contract."""
    return hashlib.sha256("\n".join(sorted(paths)).encode()).hexdigest()


def read_baseline(path: Path, expected_digest: str) -> frozenset[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise covmap.MapRefused(f"unmapped baseline '{path}' is unreadable: {exc}") from exc
    paths = [line.partition("#")[0].strip() for line in lines]
    entries = [entry for entry in paths if entry]
    if len(entries) != len(set(entries)):
        raise covmap.MapRefused(f"unmapped baseline '{path}' repeats a test path")
    frozen = frozenset(entries)
    observed = baseline_digest(frozen)
    if observed != expected_digest:
        raise covmap.MapRefused(
            f"unmapped baseline '{path}' changed: digest {observed}, expected {expected_digest}; "
            "baseline edits require an explicit reviewed pin update"
        )
    return frozen


def refuse_new_unmapped(unmapped: frozenset[str], baseline: frozenset[str]) -> None:
    added = sorted(unmapped - baseline)
    if added:
        raise covmap.MapRefused(
            f"{len(added)} NEW unmapped test file(s): {', '.join(added)}; "
            "harvest their source edges and commit the map with the new tests"
        )


def configured_baseline(repo_root: Path, policy: covmap.CoveragePolicy) -> frozenset[str]:
    if policy.unmapped_baseline is None:
        return frozenset()
    assert policy.unmapped_baseline_sha256 is not None
    raw = read_baseline(repo_root / policy.unmapped_baseline, policy.unmapped_baseline_sha256)
    return _normalize_baseline(raw, policy.map_root)


def _normalize_baseline(raw: frozenset[str], root: str) -> frozenset[str]:
    try:
        normalized = frozenset(roots.repo_path(root, path) for path in raw)
    except ValueError as exc:
        raise covmap.MapRefused(f"unmapped baseline: {exc}") from exc
    if len(raw) != len(normalized):
        raise covmap.MapRefused("unmapped baseline repeats normalized test paths")
    return normalized


def check_map(
    policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap, tracked: frozenset[str], baseline: frozenset[str],
) -> frozenset[str]:
    ghosts = baseline - {p for p in tracked if main_ci_policy.selects(policy.test_paths, p)}
    if ghosts:
        raise covmap.MapRefused(f"baseline names non-tracked tests: {', '.join(sorted(ghosts))}")
    unmapped = unmapped_tests(policy, cmap, tracked)
    refuse_new_unmapped(unmapped, baseline)
    return unmapped


def check(repo_root: Path, config: Path, baseline: frozenset[str] | None = None) -> frozenset[str]:
    policy = covmap.load_coverage_policy(config)
    if policy is None:
        raise covmap.MapRefused(f"{config}: main_ci.coverage_impact is required for the unmapped-test ratchet")
    cmap, tracked = covmap.read_fresh_map(repo_root, policy)
    frozen = (configured_baseline(repo_root, policy) if baseline is None
              else _normalize_baseline(baseline, policy.map_root))
    return check_map(policy, cmap, tracked, frozen)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--config", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--baseline-sha256")
    args = parser.parse_args(argv)
    if bool(args.baseline) != bool(args.baseline_sha256):
        parser.error("--baseline and --baseline-sha256 must be supplied together")
    try:
        baseline = read_baseline(args.baseline, args.baseline_sha256) if args.baseline else None
        remaining = check(args.repo_root, args.config or args.repo_root / ".hstack.yaml", baseline)
    except (covmap.MapRefused, main_ci_policy.PolicyError) as exc:
        print(f"ci_coverage_impact_ratchet: REFUSED: {exc}", file=sys.stderr)
        return 1
    print(f"ci_coverage_impact_ratchet: {len(remaining)} unmapped baseline test(s); no new entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
