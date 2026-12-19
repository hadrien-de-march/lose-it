"""Is a PR head RED to the merge gate? The tests-green reading of ``own_pr_review_state.py``.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it, and owns the sibling-script PATHS
and the patchable probes, which it hands in as a :class:`CiProbes`.
"""

from __future__ import annotations

import importlib.util
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

from _own_pr_review_state_parse import JsonObject
from _own_pr_review_state_policy import git_cwd


class MergeGateKnobsUnreadable(Exception):
    """The base-owned merge_gate knobs could not be resolved; names the cause."""


class CiProbes(NamedTuple):
    """What the tests-green reading resolves through ``own_pr_review_state.py``.

    That module owns these (tests patch them there), and builds one of these
    per classification from its own globals, so a patched name is honoured by
    the code here. The paths are the shared modules beside THAT script.
    """

    #: The shared tests-green predicate the merge gate and the pre-push probe
    #: both load (hstack#1651).
    predicate_path: Path
    #: The base-owned ``merge_gate:`` row knobs reader (hstack#2126): which rows
    #: are ADVISORY per merge (never refused, in any state) and which are NEVER
    #: WAIVED (offered to no waiver). The
    #: gate reads them from ``origin/<base>:.hstack.yaml`` through
    #: ``merge_gate_knobs.py`` beside it and applies them with
    #: ``tests_green_predicate.split_advisory`` /
    #: ``classify_rows(never_waived=...)``; the classifier loads the SAME reader
    #: and the SAME predicate from its own directory, so there is no second
    #: list. Before this, a red ADVISORY row (hstack's ``pytest (full suite)``)
    #: read as a red head and routed a push or rerun the gate never needed.
    merge_gate_knobs_path: Path
    base_merge_gate_config: Callable[[str], str]


def _load_sibling(path: Path, name: str) -> Any:
    """Load a canonical sibling script by path, as the merge gate does; raise naming it if absent."""
    if not path.is_file():
        raise FileNotFoundError(
            f"shared module {path} is missing -- re-run hstack sync "
            "(it ships in the scripts group beside this file)"
        )
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot build an import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_merge_gate_config(base_ref: str) -> str:
    """``origin/<base>:.hstack.yaml`` exactly as the gate's ``resolve_merge_gate_knobs`` reads it.

    An absent base ref or an absent file is "no config" (``""``, the defaults),
    as in the gate. Any other git failure raises
    :class:`MergeGateKnobsUnreadable` naming the command, never a silent default.
    """
    ref = f"origin/{base_ref}"

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", *args], capture_output=True, text=True, check=False, timeout=30, cwd=git_cwd()
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MergeGateKnobsUnreadable(f"git {' '.join(args)} could not run: {exc}") from exc

    verify = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if verify.returncode == 1:
        return ""
    if verify.returncode != 0:
        raise MergeGateKnobsUnreadable(
            f"git rev-parse {ref} exited {verify.returncode}: {verify.stderr.strip()}"
        )
    listing = _git("ls-tree", "--name-only", ref, ".hstack.yaml")
    if listing.returncode != 0:
        raise MergeGateKnobsUnreadable(
            f"git ls-tree {ref} .hstack.yaml exited {listing.returncode}: {listing.stderr.strip()}"
        )
    if listing.stdout.strip() != ".hstack.yaml":
        return ""
    shown = _git("show", f"{ref}:.hstack.yaml")
    if shown.returncode != 0:
        raise MergeGateKnobsUnreadable(
            f"git show {ref}:.hstack.yaml exited {shown.returncode}: {shown.stderr.strip()}"
        )
    return shown.stdout


def merge_gate_lanes(
    tgp: Any, base_ref: str, probes: CiProbes, config_text: str | None = None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(never-waived lanes, advisory patterns) of the base, parsed by the gate's own reader."""
    source = f"origin/{base_ref}:.hstack.yaml"
    try:
        knobs = _load_sibling(probes.merge_gate_knobs_path, "merge_gate_knobs")
    except (OSError, ImportError) as exc:
        raise MergeGateKnobsUnreadable(f"merge_gate_knobs could not be loaded: {exc}") from exc
    try:
        # By position: the reader's tuple grows as merge_gate gains knobs.
        resolved = knobs.resolve(
            probes.base_merge_gate_config(base_ref) if config_text is None else config_text, source
        )
        never_csv, advisory_csv = resolved[1], resolved[2]
    except knobs.KnobError as exc:
        raise MergeGateKnobsUnreadable(f"{source} merge_gate is malformed: {exc}") from exc
    return tgp.parse_lane_list(never_csv), tgp.parse_lane_list(advisory_csv)


def _failing_rows(
    tgp: Any, rows: list[dict[str, str]], waive: tuple[Any, Any], never_waived: tuple[str, ...]
) -> tuple[list[str], bool]:
    """(COMPLETED rows the gate refuses, whether any row still blocks at all)."""
    blocking = tgp.classify_rows(rows, waive_failed=waive, never_waived=never_waived)[0]
    failing = [f"{n or '<unnamed>'}={c}" for n, s, c in blocking if s == "COMPLETED" and c]
    return failing, bool(blocking)


def tests_green_red(pr_data: JsonObject, probes: CiProbes) -> tuple[str, list[str], str, list[str]]:
    """Is the head's rollup RED to the merge gate? -> (reading, evidence, focus note, advisory rows).

    ``reading`` is ``red`` (some non-review row is COMPLETED with a conclusion
    the gate never accepts -- the rows are the evidence), ``not_red``,
    ``pending`` (rows still running or not materialised), ``absent`` (the
    caller supplied no ``statusCheckRollup``) or ``unknown`` (the predicate or
    the base merge_gate knobs could not be read; the evidence names why). A
    consumer exemption never waives a failing row, so it needs no knob here.
    Timed-window waive-FAILED lists no longer exist, so no row is waived here.

    The base ``merge_gate`` knobs apply first, as in the gate: an ADVISORY row
    leaves the judged set in every state (it is returned, when not green, as
    ``name=status/conclusion`` for the record and never drives a push), and a
    NEVER-WAIVED row is offered to no waiver, so a red ``quality`` stays red.
    """
    raw = pr_data.get("statusCheckRollup")
    if raw is None:
        return "absent", [], "", []
    try:
        tgp = _load_sibling(probes.predicate_path, "tests_green_predicate")
    except (OSError, ImportError) as exc:
        return "unknown", [str(exc)], "", []
    rows = tgp.rollup_rows(raw if isinstance(raw, list) else [])
    base_ref = str(pr_data.get("baseRefName") or "main")
    try:
        gating, never_waived, advisory_report = _judged_rows(tgp, rows, base_ref, probes)
    except MergeGateKnobsUnreadable as exc:
        # The gate REFUSES the merge on unreadable knobs, so neither "red"
        # nor "not red" is the gate's answer: say so, route nothing.
        return "unknown", [f"base merge_gate knobs unreadable: {exc}"], "", []
    failing, blocks, focus_note = _failures_after_focus_waiver(tgp, gating, never_waived, base_ref, probes)
    if failing:
        return "red", failing, focus_note, advisory_report
    # "Materialised" is read over the UNFILTERED rows, like the gate's presence
    # half: a head whose only rows are advisory has reported, it is not pending.
    non_review = [r for r in rows if not tgp.is_review_exempt(r["name"], r["typename"])]
    return ("pending" if not non_review or blocks else "not_red"), [], focus_note, advisory_report


def _judged_rows(
    tgp: ModuleType, rows: list[dict[str, str]], base_ref: str, probes: CiProbes
) -> tuple[list[dict[str, str]], tuple[str, ...], list[str]]:
    """(rows the gate judges, never-waived lanes, non-green ADVISORY rows for the record).

    No rows means no knobs are read at all, as in the gate.
    """
    if not rows:
        return rows, (), []
    config_text = probes.base_merge_gate_config(base_ref)
    never_waived, advisory = merge_gate_lanes(tgp, base_ref, probes, config_text)
    from fast_platform_rule import judged_policy, missing_successes, retained_rows

    try:
        # Under the base merge.gate review gate (hstack#6696) no lane is mandatory: only the review rows gate.
        rule, never_waived = judged_policy(config_text, f"origin/{base_ref}:.hstack.yaml", never_waived)
        gating, advisory_rows = tgp.split_advisory(rows, advisory, never_waived)
        if rule:
            gating = retained_rows(gating, never_waived)
            gating += [{"name": name, "typename": "CheckRun", "status": "PENDING", "conclusion": ""}
                       for name in missing_successes(gating, never_waived)]
    except ValueError as exc:
        raise MergeGateKnobsUnreadable(str(exc)) from exc
    return gating, never_waived, [f"{n or '<unnamed>'}={s}/{c or '-'}" for n, s, c in advisory_rows]


def _failures_after_focus_waiver(
    tgp: ModuleType, gating: list[dict[str, str]], never_waived: tuple[str, ...], base_ref: str, probes: CiProbes
) -> tuple[list[str], bool, str]:
    """Classify already rule-filtered rows; timed-window waivers no longer exist."""
    failing, blocks = _failing_rows(tgp, gating, ((), ()), never_waived)
    return failing, blocks, "base fast_platform rule applied; timed windows ignored"
