#!/usr/bin/env python3
"""Read the ``merge_gate:`` knobs for ``scripts/guarded-gh-pr-merge.sh``.

``resolve --source <label>``
    Stdin is the PR BASE branch's ``.hstack.yaml`` text (the gate reads it from
    ``origin/<base>``, never from the PR's own tree, so a PR cannot relax its
    own gate). Empty stdin means the base carries no config: the defaults.
    Prints four lines:

    1. ``merge_gate.pre_merge_checks_dir`` (default ``scripts/pre-merge-checks.d``);
    2. ``merge_gate.never_waived_checks`` comma-separated (empty when unset);
    3. ``merge_gate.advisory_check_patterns`` comma-separated (empty when unset);
    4. ``merge_gate.focus_shed_checks`` comma-separated (empty when unset):
       required on every route except a head the base fast_platform rule covers.

    Exit 2 naming the value on anything malformed -- the gate refuses the merge
    rather than guess which rows it may stop judging.

``strip-never-waived --never <csv> --names <csv>``
    Prints ``--names`` without every entry a ``--never`` name covers (its exact
    name or ``<name> (<shard>)`` spelling), comma-separated, and names each
    dropped entry on stderr. ``scripts/focus-aware-merge.sh`` runs its waiver
    lists through this so the wrapper never CLAIMS to waive a check the gate
    will refuse to waive.

The validation here mirrors ``hstack.merge_gate_knobs`` (load time).
``tests/test_merge_gate_knobs.py`` feeds both the same inputs and requires the
same verdicts, so the two cannot drift apart. The row matcher itself is
``lane_matches`` in ``tests_green_predicate.py`` beside this file, which is the
one the gate applies.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

CHECK_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._/()-]*[A-Za-z0-9._/()-])?")
# ``run_after_merge_checks`` (hstack#3856) is rendered into the merged-close canceller; the merge gate never reads
# it, but ``resolve`` validates it (``run_after_merge``) so both parsers refuse the same blocks.
MERGE_GATE_KEYS = (
    "pre_merge_checks_dir",
    "never_waived_checks",
    "advisory_check_patterns",
    "focus_shed_checks",
    "run_after_merge_checks",
)
DEFAULT_PRE_MERGE_CHECKS_DIR = "scripts/pre-merge-checks.d"
NEVER_ADVISORY_RE = re.compile(r"agent.*review|managed-drift-guard", re.IGNORECASE)
NEVER_WAIVED_FORBIDDEN_RE = re.compile(r"agent.*review", re.IGNORECASE)


class KnobError(Exception):
    """A knob value the gate must refuse to act on."""


def _predicate() -> ModuleType:
    """``tests_green_predicate.py`` beside this file, loaded by path."""

    path = Path(__file__).resolve().with_name("tests_green_predicate.py")
    spec = importlib.util.spec_from_file_location("tests_green_predicate", path)
    if spec is None or spec.loader is None:
        raise KnobError(f"cannot load the shared tests-green predicate at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def merge_gate_block(config_text: str, source: str) -> dict[object, object]:
    """Return the ``merge_gate`` mapping of ``config_text`` (empty when unset)."""

    if not config_text.strip():
        return {}
    raw = _safe_load(config_text, source)
    if not isinstance(raw, dict):
        raise KnobError(f"{source}: expected a YAML mapping")
    if "merge_gate" not in raw:
        return {}
    block = raw["merge_gate"]
    if not isinstance(block, dict):
        raise KnobError(f"{source}: merge_gate must be a mapping when the key is present")
    unknown = sorted(str(name) for name in block if name not in MERGE_GATE_KEYS)
    if unknown:
        raise KnobError(f"{source}: merge_gate has unknown keys: {', '.join(unknown)}")
    return block


def _safe_load(config_text: str, source: str) -> object:
    """PyYAML, imported here so a runner WITHOUT it still merges a base that sets no knob.

    Every other base-owned read (review.medium_blocks_merge) fails CLOSED to its
    strict default on such a runner, so this reader must not refuse EVERY merge
    there. A config that never spells ``merge_gate`` cannot carry the block, so
    the defaults are exact; one that does is refused, because its block cannot
    be read without PyYAML and guessing would change which rows gate the merge.
    """

    try:
        import yaml
    except ImportError as exc:
        if "merge_gate" not in config_text:
            return {}
        raise KnobError(f"{source} sets merge_gate but PyYAML is unavailable to read it; install PyYAML") from exc
    try:
        return yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise KnobError(f"could not parse {source}: {exc}") from exc


def names(block: dict[object, object], name: str, source: str, forbidden: re.Pattern[str]) -> list[str]:
    """Return one validated check-name list of the block."""

    key = f"{source}: merge_gate.{name}"
    raw = block.get(name)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise KnobError(f"{key} must be a list of check names")
    for item in raw:
        if not isinstance(item, str) or not CHECK_NAME_RE.fullmatch(item):
            raise KnobError(f"{key} has an invalid check name {item!r}")
        if forbidden.search(item):
            raise KnobError(
                f"{key} may not list {item!r} -- the agent-review rows are judged by the review "
                "gate, and managed-drift-guard can never be advisory"
            )
    if len({item.lower() for item in raw}) != len(raw):
        raise KnobError(f"{key} lists a check name twice")
    return [str(item) for item in raw]


def reject_overlap(
    never: list[str],
    advisory: list[str],
    source: str,
    labels: tuple[str, str] = ("never_waived_checks", "advisory_check_patterns"),
) -> None:
    """A check has exactly one row policy, under either spelling."""

    if not never or not advisory:
        return
    lane_matches = _predicate().lane_matches
    for lane in never:
        for pattern in advisory:
            if lane_matches(lane, pattern) or lane_matches(pattern, lane):
                raise KnobError(
                    f"{source}: merge_gate.{labels[0]} entry {lane!r} is also matched by "
                    f"merge_gate.{labels[1]} entry {pattern!r}"
                )


def checks_dir(block: dict[object, object], source: str) -> str:
    """Return the validated ``merge_gate.pre_merge_checks_dir``."""

    raw = block.get("pre_merge_checks_dir", DEFAULT_PRE_MERGE_CHECKS_DIR)
    if not isinstance(raw, str) or not canonical_relative_dir(raw):
        raise KnobError(
            f"{source}: merge_gate.pre_merge_checks_dir must be a canonical repo-relative "
            f"directory (no leading '/', no empty, '.' or '..' component, no surrounding space); got {raw!r}"
        )
    return raw.rstrip("/")


def canonical_relative_dir(value: str) -> bool:
    """Every component non-empty and not `.`/`..`; one optional trailing `/`."""

    body = value[:-1] if value.endswith("/") else value
    parts = body.split("/")
    return (
        value == value.strip()
        and "\n" not in value
        and "\x00" not in value
        and all(part and part not in (".", "..") for part in parts)
    )


def resolve(config_text: str, source: str) -> tuple[str, str, str, str]:
    """Return the four output lines of ``resolve``."""

    block = merge_gate_block(config_text, source)
    never = names(block, "never_waived_checks", source, NEVER_WAIVED_FORBIDDEN_RE)
    advisory = names(block, "advisory_check_patterns", source, NEVER_ADVISORY_RE)
    # A focus-shed lane stops running under the fast_platform rule, so it can never be
    # the reviewer or the drift guard, which must run on every head.
    shed = names(block, "focus_shed_checks", source, NEVER_ADVISORY_RE)
    reject_overlap(never, advisory, source)
    reject_overlap(shed, never, source, ("focus_shed_checks", "never_waived_checks"))
    reject_overlap(shed, advisory, source, ("focus_shed_checks", "advisory_check_patterns"))
    run_after_merge(block, advisory, source)
    return checks_dir(block, source), ",".join(never), ",".join(advisory), ",".join(shed)


def run_after_merge(block: dict[object, object], advisory: list[str], source: str) -> list[str]:
    """Validate ``merge_gate.run_after_merge_checks`` (hstack#3856) exactly as hstack.merge_gate_knobs does.

    The merge gate never reads it; it is checked here only so both parsers refuse the same blocks.
    """

    lanes = names(block, "run_after_merge_checks", source, NEVER_ADVISORY_RE)
    declared = {pattern.lower() for pattern in advisory}
    for lane in lanes:
        if lane.lower() not in declared:
            raise KnobError(
                f"{source}: merge_gate.run_after_merge_checks entry {lane!r} is not a "
                f"merge_gate.advisory_check_patterns entry; only an advisory lane can still run after its PR merges"
            )
    return lanes


def strip_never_waived(names_csv: str, never_csv: str) -> tuple[list[str], list[str]]:
    """(kept names, dropped names) of ``names_csv`` against the never-waived list."""

    lane_matches = _predicate().lane_matches
    never = [name.strip() for name in never_csv.split(",") if name.strip()]
    kept: list[str] = []
    dropped: list[str] = []
    for name in (entry.strip() for entry in names_csv.split(",")):
        if not name:
            continue
        (dropped if any(lane_matches(name, lane) for lane in never) else kept).append(name)
    return kept, dropped


def _run_strip(args: argparse.Namespace) -> int:
    kept, dropped = strip_never_waived(args.names, args.never)
    if dropped:
        print(
            "merge_gate_knobs: merge_gate.never_waived_checks keeps these OUT of the waiver: " + ",".join(dropped),
            file=sys.stderr,
        )
    print(",".join(kept))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    resolve_parser = commands.add_parser("resolve")
    resolve_parser.add_argument("--source", required=True)
    resolve_parser.add_argument("--include-rule", action="store_true")
    strip = commands.add_parser("strip-never-waived")
    strip.add_argument("--never", required=True)
    strip.add_argument("--names", required=True)
    args = parser.parse_args(argv)
    if args.command == "strip-never-waived":
        return _run_strip(args)
    try:
        text = sys.stdin.read()
        lines = list(resolve(text, args.source))
        if args.include_rule:
            from fast_platform_rule import merge_knob_lines

            lines = merge_knob_lines(text, args.source)
    except (KnobError, ValueError) as exc:
        print(f"merge_gate_knobs: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
