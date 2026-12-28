#!/usr/bin/env python3
"""Main CI skip-vs-delta-vs-full MODE selector (push-light design).

Ported from the donor consumer of porting-program Prompt 12, where Main CI runs the FULL suite on a
nightly schedule, NO pytest lanes on a push to main (``skip`` — a push's coverage
gates are its own PR CI plus the nightly), and a coverage-selected DELTA on
operator dispatch. ONE workflow, THREE modes; this module makes the decision.

The whole design is OPT-IN through ``.hstack.yaml``::

    main_ci:
      mode_select: true

With the knob absent or ``false`` (the default) every event selects ``full``,
which is what every Main CI did before this selector existed — a consumer that
sets nothing sees no change.

It is a thin, TESTABLE decision layer over two sibling pieces:

* ``main-ci-docs-only-gate.sh`` diffs the CUMULATIVE ``<last-tested-stamp>..HEAD``
  range and prints ``reason=<token>``. Its reason is the SINGLE SOURCE OF TRUTH
  for whether that range is PROVABLE; this module never re-runs its probes.
* ``ci_coverage_impact.py`` is the DELTA selector (porting-program Prompt 7).
  It answers full unless ``main_ci.coverage_impact`` names a fresh coverage map;
  a missing or raising selector still fails the delta path OPEN to full.

MODE DECISION (``mode_select: true``)::

    push                                    -> skip  (no pytest lanes; PR CI + the
                                                      nightly full are the gates)
    schedule                                -> full  (nightly full suite)
    workflow_dispatch & inputs.full == true -> full  (operator forced full)
    docs-gate range NOT provable            -> full  (no/late/malformed stamp, diff failure)
    coverage selector -> full / missing / raises -> full
    otherwise (dispatch full=false, provable range) -> delta

A push NEVER runs the pytest lanes and never fail-opens to full: every push's
code already passed its own PR CI, and the nightly full run re-tests the whole
cumulative range within 24h, so nothing is silently untested — only LATER-tested.

Output contract (mirrors the docs-only gate): three ``key=value`` lines —
``mode``, ``targeted_unit_tests``, ``db_candidate_tests`` — on STDOUT for the
caller to append verbatim to ``$GITHUB_OUTPUT``; every human line, including WHY
the mode was chosen, on STDERR. A policy that cannot be read exits
``main_ci_policy.EXIT_POLICY_ERROR`` naming the file and key, and so does a
docs reason that names a changed file arriving with an EMPTY changed-file list:
that is a caller that lost its diff, not a range with nothing in it.

Guard test: tests/test_main_ci/test_main_ci_mode_select.py
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_policy  # noqa: E402

#: ``(mode, unit_tests, db_candidate_tests, log_lines)``.
Decision = tuple[str, list[str], list[str], list[str]]

# Docs-gate reasons that mean the <stamp>..HEAD range is PROVABLE. This is an
# ALLOW-list: any other reason — including one the gate grows later — is an
# un-provable range and fails open to full.
_PROVABLE_DOCS_ONLY = "docs-only"
_PROVABLE_NON_INERT_PREFIX = "non-inert:"

#: Inputs that contradict each other (see :func:`input_contradiction`).
EXIT_INPUT_REFUSED = 2


def _range_provable(reason: str) -> bool:
    return reason == _PROVABLE_DOCS_ONLY or reason.startswith(_PROVABLE_NON_INERT_PREFIX)


def input_contradiction(docs_reason: str, changed_files: Sequence[str]) -> str | None:
    """Why the two inputs cannot both be true, or ``None``.

    ``non-inert:<path>`` proves the range changed a file; an empty list claims
    it changed nothing. Believing the list would select an empty delta — no
    tests at all — for a range known to hold code.
    """

    if docs_reason.startswith(_PROVABLE_NON_INERT_PREFIX) and not changed_files:
        return (
            f"docs-gate reason={docs_reason} names a changed file, but the changed-file list on stdin "
            "is empty — the caller lost its diff"
        )
    return None


def _full(line: str) -> Decision:
    return "full", [], [], [line]


def _push_skip(docs_reason: str) -> Decision:
    scope = (
        "the range since the last full run is documentation only"
        if docs_reason == _PROVABLE_DOCS_ONLY
        else f"docs-gate reason={docs_reason}"
    )
    return "skip", [], [], [
        f"mode=skip: push to main ({scope}) — no pytest lanes on a push; its own PR CI and "
        "the nightly full run are the coverage gates (dispatch for an immediate re-verification)"
    ]


def _event_forced(event_name: str, dispatch_full: bool, docs_reason: str, mode_select: bool) -> Decision | None:
    """The modes an event decides before any range is looked at."""

    if not mode_select:
        return _full(
            "mode=full: main_ci.mode_select is off in .hstack.yaml — every Main CI run is the full "
            "suite (set main_ci.mode_select: true to enable skip/delta)"
        )
    if event_name == "schedule":
        return _full("mode=full: scheduled nightly full-suite run")
    if dispatch_full:
        return _full("mode=full: workflow_dispatch requested full mode (inputs.full=true)")
    if event_name == "push":
        return _push_skip(docs_reason)
    return None


def _delegate_delta(changed_files: Sequence[str], repo_root: Path, config_path: Path | None) -> Decision:
    """Hand a provable, non-empty range to the coverage selector; any anomaly is full."""

    try:
        import ci_coverage_impact
    except Exception as exc:  # a missing/renamed selector must never shrink coverage
        return _full(f"mode=full: cannot import scripts/ci_coverage_impact.py ({exc!r}) — fail-open to full")
    try:
        mode, unit, db_candidate, sel_log = ci_coverage_impact.select(repo_root, list(changed_files), config_path)
    except Exception as exc:  # any selector bug fails toward MORE coverage
        return _full(f"mode=full: coverage selector raised ({exc!r}) — fail-open to full")
    return mode, list(unit), list(db_candidate), [f"[coverage-select] {line}" for line in sel_log]


def decide_mode(
    event_name: str,
    dispatch_full: bool,
    docs_reason: str,
    changed_files: Sequence[str],
    repo_root: Path,
    *,
    mode_select: bool,
    config_path: Path | None = None,
) -> Decision:
    """Return ``(mode, unit_tests, db_candidate_tests, log_lines)``; never raises.

    ``mode`` is ``skip``, ``delta`` or ``full``; both test lists are non-empty
    only in delta mode, in whatever path form the coverage selector returns.
    ``config_path`` is handed to the selector so both read the SAME policy file
    (``None`` lets it default to ``<repo_root>/.hstack.yaml``).
    """

    forced = _event_forced(event_name, dispatch_full, docs_reason, mode_select)
    if forced is not None:
        return forced
    if not _range_provable(docs_reason):
        return _full(f"mode=full: docs-gate range not provable (reason={docs_reason}) — fail-open to full")
    contradiction = input_contradiction(docs_reason, changed_files)
    if contradiction is not None:
        return _full(f"mode=full: contradictory input ({contradiction}) — fail-open to full")
    if not changed_files:
        # stamp tree == HEAD tree (e.g. a re-run of the stamped SHA): that tree
        # already passed a full run, so nothing is impacted.
        return "delta", [], [], ["mode=delta: empty <stamp>..HEAD range — no impacted tests"]
    return _delegate_delta(changed_files, repo_root, config_path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Main CI skip/delta/full mode selector. Emits mode= and the two test sets on stdout."
    )
    parser.add_argument("--event-name", required=True, help="github.event_name (push | schedule | workflow_dispatch)")
    parser.add_argument("--dispatch-full", default="false", help="workflow_dispatch inputs.full ('true' forces full)")
    parser.add_argument("--docs-reason", required=True, help="the reason token main-ci-docs-only-gate.sh emitted")
    parser.add_argument("--repo-root", default=".", help="the checkout root")
    parser.add_argument("--config", default=None, help="the .hstack.yaml to read (default: <repo-root>/.hstack.yaml)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    repo_root = Path(args.repo_root)
    config_path = Path(args.config) if args.config else repo_root / ".hstack.yaml"
    try:
        policy = main_ci_policy.load_policy(config_path)
    except main_ci_policy.PolicyError as exc:
        print(f"main_ci_mode_select: {exc}", file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR
    changed = [line for line in sys.stdin.read().splitlines() if line.strip()]
    contradiction = input_contradiction(args.docs_reason, changed)
    if contradiction is not None:
        print(f"main_ci_mode_select: refused: {contradiction}", file=sys.stderr)
        return EXIT_INPUT_REFUSED
    mode, unit, db_candidate, log = decide_mode(
        args.event_name,
        args.dispatch_full.strip().lower() == "true",
        args.docs_reason,
        changed,
        repo_root,
        mode_select=policy.mode_select,
        config_path=config_path,
    )
    for line in log:
        print(line, file=sys.stderr)
    sys.stdout.write(f"mode={mode}\n")
    sys.stdout.write(f"targeted_unit_tests={' '.join(unit)}\n")
    sys.stdout.write(f"db_candidate_tests={' '.join(db_candidate)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
