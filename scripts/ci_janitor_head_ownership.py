#!/usr/bin/env python3
"""Could THIS head have caused the test that is failing on it?

THE INFERENCE THIS EXISTS TO STOP (agent-review HIGH on #8408). The stale-base
escalation's third leg asked "did the PR edit the failing test file?" and read
a No as "the PR did not cause this failure". Those are different propositions.
A stale PR that changes ``backend/app/foo.py`` deterministically breaks an
UNCHANGED ``backend/tests/test_foo.py``; the file-level check answers
``untouched``, and the janitor then posts UN-RERUNNABLE and prescribes merging
the base — advice that is actively wrong, because no base merge repairs a
regression the head itself introduced. A false prescription is expensive, not
merely noisy: the push it asks for VOIDS the PR's current review and CI
verdicts.

WHAT ANSWERS IT PROPERLY, and the repo already maintains it. The
coverage-impact map (``backend/tests/test_impact_coverage.json`` unioned with
``backend/tests/impact_coverage.d/`` fragments, read through the one storage
layer ``impact_map_store.load_effective``) records, per SOURCE file, the tests
that exercise it. Inverting it gives the subjects a failing test guards. If
this PR changes ANY of them, the head is a candidate cause and no base-merge
claim may be made.

CONSERVATIVE BY CONSTRUCTION. Three things all yield ``indeterminate``, and an
indeterminate leg produces NO escalation and NO prescription:

* the map cannot be loaded;
* the evidence names no test FILE at all (a lane name alone);
* a failing test file appears in NO map key — unmapped means unknown coverage,
  and unknown coverage cannot prove the head innocent.

Only "every failing test is mapped, and this PR touches neither those test
files nor any source file they cover" yields ``untouched``. That is a real
statement about causation rather than about editing.

Reads changed files (one repo-relative path per line) on stdin; the evidence
text is ``--evidence``. Prints one ``<verdict>|<detail>`` token and exits 0 —
a non-zero return would abort the janitor tick under ``set -e``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

#: One parent up from this file's OWN rendered location is the repo root.
#: This must be computed for the RENDERED path, not hstack's own dev-tree
#: path: ``hstack sync`` deploys this module to a consumer's
#: ``scripts/ci_janitor_head_ownership.py`` (one level under that consumer's
#: repo root), so ``parents[1]`` is correct there even though it resolves to
#: hstack's own ``templates/`` directory inside this repo's dev tree, where
#: the file happens to live one level deeper. Kept distinct from the sys.path
#: insert below (this file's own directory) because ``REPO_ROOT`` is also
#: this module's ``--repo-root`` CLI default, passed to
#: ``impact_map_store.load_effective`` for the actual (rendered) repo layout
#: (agent-review HIGH: a hardcoded ``parents[2]`` broke default CLI operation
#: for every consumer once rendered).
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

#: Map keys for files OUTSIDE the test-root prefix carry this marker; every
#: other key is test-root-relative. Mirrors
#: ``impact_map_root_script_edges.ROOT_SCRIPT_PREFIX``.
ROOT_KEY_PREFIX = "repo-root:"
#: The donor's own coverage-impact map nests everything under ``backend/``, so
#: that is the default here too — but a CONSUMER'S map is not obligated to
#: share that layout (agent-review MEDIUM: hardcoding it made ``--repo-root``
#: unable to change the mapping for a repo-root-shaped consumer, e.g. hstack
#: itself, which carries no ``backend/`` directory at all). Every function
#: below that used to read the module-level constant now takes
#: ``test_root_prefix`` explicitly, defaulting to this for backward
#: compatibility; ``main`` exposes it as ``--test-root-prefix``.
DEFAULT_TEST_ROOT_PREFIX = "backend/"

import pytest_node_id  # noqa: E402 — sys.path bootstrap above must precede it
from ci_janitor_lane_evidence import UNRESOLVED_IDS  # noqa: E402


def repo_path_for_key(key: str, test_root_prefix: str = DEFAULT_TEST_ROOT_PREFIX) -> str:
    """The repo-relative path of a coverage-map KEY."""
    if key.startswith(ROOT_KEY_PREFIX):
        return key[len(ROOT_KEY_PREFIX) :]
    return f"{test_root_prefix}{key}"


def repo_path_for_test(test: str, test_root_prefix: str = DEFAULT_TEST_ROOT_PREFIX) -> str:
    """The repo-relative path of a coverage-map VALUE (always test-root-relative)."""
    return test if test.startswith(test_root_prefix) else f"{test_root_prefix}{test}"


def named_test_files(
    evidence: str, test_root_prefix: str = DEFAULT_TEST_ROOT_PREFIX
) -> list[str] | None:
    """Test-root-relative test FILES named anywhere in the evidence.

    The node id's ``::test_name`` suffix is dropped: the map is keyed on files,
    and a PR that edits the module a test's SIBLING covers is just as much a
    candidate cause as one that edits the module the named test covers.

    Parsed with the SHARED reader (``scripts/pytest_node_id``) rather than a
    local regex, so this file cannot drift back into truncating a parametrised
    id the way its sibling oracle did (agent-review HIGH on #8408; the same
    class as issue #8529 finding 1).
    """
    parsed = pytest_node_id.parse(evidence or "", require_test_part=False)
    if isinstance(parsed, pytest_node_id.Unresolved):
        # ``None``, not ``[]``. An empty list reads as "nothing failed here" and
        # would let `decide` clear the head; the caller must be forced to tell
        # the two apart, which is why `Unresolved` offers no id set to fall
        # back on (agent-review HIGH, #8408 round 6).
        return None
    files = set()
    for path in parsed.files:
        prefix_len = len(test_root_prefix)
        files.add(path[prefix_len:] if path.startswith(test_root_prefix) else path)
    return sorted(files)


def subjects_of(coverage_map: dict[str, list[str]], test_file: str) -> list[str]:
    """Every map key whose test list contains ``test_file``."""
    return sorted(
        key
        for key, tests in coverage_map.items()
        if any(t == test_file or t.startswith(f"{test_file}::") for t in tests)
    )


def _unresolved_parse_reason(evidence: str) -> str | None:
    """WHY ``pytest_node_id.parse`` could not resolve ``evidence`` in full,
    or ``None`` when it could.

    ``named_test_files`` returns a bare ``None`` on an Unresolved parse (by
    design — the caller must be forced to distinguish "empty" from
    "unreadable", agent-review HIGH #8408 round 6), which also discards
    WHY it was unreadable. Re-running the same parse here to recover the
    reason is cheaper than threading a second return value through every
    caller of ``named_test_files`` (agent-review MEDIUM: a hardcoded generic
    message replaced the real cause — elision vs. a split parameter bracket
    are different, actionable diagnoses).
    """
    parsed = pytest_node_id.parse(evidence or "", require_test_part=False)
    if isinstance(parsed, pytest_node_id.Unresolved):
        return parsed.reason
    return None


def unenumerable_reason(evidence: str) -> str | None:
    """Why this evidence cannot be used to clear the head — or ``None``.

    ONE responsibility: is the failing-test set READABLE AT ALL? The ownership
    walk below is a different question and asks it only once this returns None.
    Split out for the 30-line cap, and the split is the honest one — three of
    the four review rounds on #8408 confused "the set is empty" with "the set
    could not be read", and they are answered here together, once.

    A judgement built on an incompletely enumerated failure set must be
    INDETERMINATE, whatever made it incomplete.
    """
    if UNRESOLVED_IDS in (evidence or ""):
        return (
            f"the failing-test list is {UNRESOLVED_IDS} (a node id could not be "
            f"read in full, or a failing status named no test at all), so this "
            f"PR cannot be ruled out as the cause"
        )
    tests = named_test_files(evidence)
    if tests is None:
        reason = _unresolved_parse_reason(evidence)
        return (
            f"the failing-test evidence could not be read in full ({reason}), "
            f"so this PR cannot be ruled out as the cause"
        )
    if not tests:
        return (
            f"the ci-lane-failure status names no test FILE ({evidence!r}) — "
            f"causation cannot be attributed"
        )
    return None


def decide(
    coverage_map: dict[str, list[str]],
    evidence: str,
    changed: set[str],
    test_root_prefix: str = DEFAULT_TEST_ROOT_PREFIX,
) -> str:
    """The ``<verdict>|<detail>`` token."""
    unreadable = unenumerable_reason(evidence)
    if unreadable is not None:
        return f"indeterminate|{unreadable}"
    tests = named_test_files(evidence, test_root_prefix)
    assert tests is not None  # unenumerable_reason returned None, so it read
    for test_file in tests:
        verdict = _verdict_for(coverage_map, test_file, changed, test_root_prefix)
        if verdict is not None:
            return verdict
    covered = ", ".join(tests)
    return (
        f"untouched|{covered} — this PR changes neither those test files nor "
        f"any source file the coverage map records them as covering"
    )


def _verdict_for(
    coverage_map: dict[str, list[str]],
    test_file: str,
    changed: set[str],
    test_root_prefix: str = DEFAULT_TEST_ROOT_PREFIX,
) -> str | None:
    """A blocking verdict for ONE failing test file, or None if it clears."""
    if repo_path_for_test(test_file, test_root_prefix) in changed:
        return f"touched|{test_file} is edited by this PR itself"
    subjects = subjects_of(coverage_map, test_file)
    if not subjects:
        return (
            f"indeterminate|{test_file} appears in NO coverage-map key, so the "
            f"source files it guards are unknown and this PR cannot be ruled out"
        )
    for key in subjects:
        source = repo_path_for_key(key, test_root_prefix)
        if source in changed:
            return (
                f"touched|this PR changes {source}, which the coverage map "
                f"records {test_file} as covering — the head is a candidate "
                f"cause and no base merge can repair that"
            )
    return None


def _emit(token: str) -> None:
    """Write ``token`` to stdout ALWAYS, and mirror it to stderr when it is
    ``indeterminate`` (agent-review MEDIUM): exit stays 0 either way — a
    non-zero return would abort the janitor tick under ``set -e``, the
    documented contract this whole module cluster shares — but a detected
    failure must not be invisible to process supervision and logs just
    because the tick correctly kept going.
    """
    print(token, end="")
    if token.startswith("indeterminate|"):
        print(token, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument(
        "--test-root-prefix",
        default=DEFAULT_TEST_ROOT_PREFIX,
        help=(
            "coverage-map path prefix, e.g. 'backend/' (the donor's own "
            "layout) or '' for a repo-root-shaped map with no such nesting "
            "(agent-review MEDIUM: was hardcoded, unconfigurable per consumer)"
        ),
    )
    args = parser.parse_args(argv)

    changed = {line.strip() for line in sys.stdin if line.strip()}
    if not changed:
        _emit(
            "indeterminate|the changed-file list is EMPTY — an empty diff "
            "cannot prove this PR did not cause the failure"
        )
        return 0
    try:
        from impact_map_store import load_effective

        coverage_map = load_effective(Path(args.repo_root))
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        _emit(f"indeterminate|the coverage-impact map could not be read: {exc}")
        return 0
    _emit(decide(coverage_map, args.evidence, changed, args.test_root_prefix))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
