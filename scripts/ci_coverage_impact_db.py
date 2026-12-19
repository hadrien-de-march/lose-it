"""Sound DB candidates use the existing canonical reverse-import closure.

Unit coverage stays fine. DB candidates deliberately over-approximate imports,
then the consumer's pytest DB marker chooses actual DB tests. Any closure anomaly
refuses delta. Changed tests and explicit/always-on coverage guards also reach DB.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import ci_coverage_impact_map as covmap
import main_ci_policy


def candidates(
    root: Path, policy: covmap.CoveragePolicy, changed: Sequence[str], selected: set[str], tracked: frozenset[str],
) -> list[str]:
    """Return the sound candidate union; absent declaration preserves the existing empty DB set."""
    config = policy.db_candidate_impact
    if config is None:
        return []
    changed = [path.removeprefix("./") for path in changed]
    try:
        import ci_test_impact as impact
        roots = impact.Roots(import_roots=config.import_roots, test_roots=config.test_roots,
                             flat_dirs=config.flat_dirs, hubs=policy.hub_paths, always_on_token=config.always_on_token)
        seeds = [path for path in changed
                 if covmap.is_source(policy, path) or main_ci_policy.selects(policy.test_paths, path)]
        closure = impact.select_impacted_tests(root, seeds, roots) if seeds else []
    except Exception as exc:
        # A missing tool or an AST/import anomaly must widen coverage, never omit DB tests.
        raise covmap.MapRefused(f"DB candidate import closure refused in '{root}': {exc}") from exc
    changed_tests = {path for path in changed if path in tracked and impact.is_test_file(path, roots)}
    return sorted(set(closure) | selected | changed_tests)
