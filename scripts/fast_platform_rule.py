"""Base-owned fast-platform policy shared by merge entry points.

No environment switch can authorize it. Callers supply the BASE config text,
not a worktree file. A missing file preserves the legacy gates; an omitted key enables the rule.
It also reads ``merge.gate`` (``gate_mode``): an omitted key is the review gate, under which a green
Agent Review on the exact head plus no conflict merges and no CI lane gates the merge (hstack#6696).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

#: The tool name of the private ref ``--refresh`` lands the base in (``git_fetch_locked.private_base_ref``):
#: refs/worktree/hstack-fast-platform/<base>, private to this worktree (git-worktree(1)), hstack#5742.
PRIVATE_REF_TOOL = "hstack-fast-platform"


#: ``merge.gate`` in the BASE ``.hstack.yaml`` (hstack#6696). ``review_and_no_conflict``, the default: a PR merges
#: on a green Agent Review of its exact head plus no merge conflict, and no CI lane gates the merge ("the rule is
#: simple -> green review+no conflicts -> Merge", "all the rest you fix it afterwards"; founders' decision,
#: 2026-12-18, DECIDED on hstack#6696 for every repository). ``checks`` keeps the gate as it was: the fast_platform
#: mandatory lanes (``quality``, ``managed-drift-guard``) and ``merge_gate.never_waived_checks`` still gate.
GATE_REVIEW = "review_and_no_conflict"
GATE_CHECKS = "checks"
GATE_MODES = (GATE_REVIEW, GATE_CHECKS)


def _mapping(text: str, source: str, key: str) -> dict[object, object]:
    """The base config as a mapping; fail closed on malformed YAML or types, never guess ``key`` from text."""
    try:
        import yaml
    except ImportError as exc:
        # An omitted key has a meaning (the rule ON, the review gate), so it is never guessed from substrings:
        # YAML can spell the key in forms a text search misses (hstack#4228 review).
        raise ValueError(f"{source}: install PyYAML to read {key}; "
                         "the base config cannot be parsed without it") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"{source}: invalid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: expected a YAML mapping")
    return raw


def enabled(text: str, source: str) -> bool:
    """Strict boolean from a base config; fail closed on malformed YAML or types."""
    if not text.strip():
        return False
    value = _mapping(text, source, "fast_platform").get("fast_platform", True)
    if not isinstance(value, bool):
        raise ValueError(f"{source}: fast_platform must be a boolean (true/false); got {value!r}")
    return value


def gate_mode(text: str, source: str) -> str:
    """``merge.gate`` of a base config: an omitted key is the review gate, a malformed value raises.

    A base with no ``.hstack.yaml`` at all keeps the legacy ``checks`` gate, as it keeps the fast_platform rule
    OFF: hstack does not configure such a base, so nothing there chose a gate.
    """
    if not text.strip():
        return GATE_CHECKS
    merge = _mapping(text, source, "merge.gate").get("merge", {})
    if not isinstance(merge, dict):
        raise ValueError(f"{source}: merge must be a mapping; got {merge!r}")
    value = merge.get("gate", GATE_REVIEW)
    if value not in GATE_MODES:
        raise ValueError(f"{source}: merge.gate must be one of {', '.join(GATE_MODES)}; got {value!r}")
    return str(value)


def base_text(base: str, ref: str | None = None) -> str:
    """Read origin/<base>, or the private ``ref`` a refresh wrote, never HEAD; no config is the legacy default."""
    ref = ref or f"origin/{base}"
    listing = subprocess.run(["git", "ls-tree", "--name-only", ref, ".hstack.yaml"],
                             check=True, capture_output=True, text=True)
    if not listing.stdout.strip():
        return ""
    text = subprocess.run(["git", "show", f"{ref}:.hstack.yaml"], check=True, capture_output=True, text=True).stdout
    return text


def base_enabled(base: str) -> bool:
    """Resolve the rule only from the base Git blob."""
    return enabled(base_text(base), f"origin/{base}:.hstack.yaml")


def retired() -> int:
    """Refuse every former window mutation before reading credentials or state."""
    print("Timed window is retired. Set fast_platform: true (or fast_platform: false) "
          "in the base .hstack.yaml through a PR; no variable, owner, drain or restore is needed.", file=sys.stderr)
    return 2


def status(*, base: str = "main", repo: str | None = None) -> int:
    """Report only the base rule; an explicitly named repository is read through its API."""
    try:
        if repo is None:
            value = base_enabled(base)
        else:
            result = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                                     f"repos/{repo}/contents/.hstack.yaml?ref={base}"],
                                    capture_output=True, text=True, check=False)
            if result.returncode and "HTTP 404" not in result.stderr:
                raise ValueError(result.stderr.strip())
            value = enabled(result.stdout if not result.returncode else "", f"{repo}@{base}:.hstack.yaml")
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"fast-platform: base rule unreadable: {exc}", file=sys.stderr)
        return 2
    print(f"fast platform rule {'ON' if value else 'OFF'} (base .hstack.yaml)")
    return 0


def mandatory_checks(never: list[str] | tuple[str, ...] = ()) -> tuple[str, ...]:
    """Every non-review check owed under the rule, even with no merge_gate block.

    The renderer (engine_context.fast_platform_ci_context) transfers the PR
    quality gate to ci_execution only for check_name/aggregate_check `quality`.
    Other names leave the inline job enabled, reporting `quality` under the rule.
    Agent Review remains subject to its separate exact-head verdict gate.
    """
    return tuple(dict.fromkeys(name.strip().lower() for name in ("quality", "managed-drift-guard", *never)))


def merge_knob_lines(text: str, source: str) -> list[str]:
    """Six-line shell protocol: the four ``merge_gate`` lines, the lanes-shed flag, then ``merge.gate``.

    Line two is the effective mandatory set. Under the review gate it is empty, and so is line four (the
    focus-shed lanes): no lane gates the merge, so line five reads ``true`` (every lane is shed) whatever
    ``fast_platform`` says. Every key is still validated, so a malformed base refuses under either gate.
    """
    from merge_gate_knobs import KnobError, resolve

    try:
        lines = list(resolve(text, source))
    except KnobError as exc:
        raise ValueError(str(exc)) from exc
    rule = enabled(text, source)
    gate = gate_mode(text, source)
    if gate == GATE_REVIEW:
        lines[1] = lines[3] = ""
        return [*lines, "true", gate]
    if rule:
        lines[1] = ",".join(mandatory_checks([name for name in lines[1].split(",") if name]))
    return [*lines, str(rule).lower(), gate]


def judged_policy(text: str, source: str, never: tuple[str, ...]) -> tuple[bool, tuple[str, ...]]:
    """(lanes shed, mandatory lanes) the merge gate applies, for a reader that classifies the rows itself."""
    rule = enabled(text, source)
    if gate_mode(text, source) == GATE_REVIEW:
        return True, ()
    return (True, mandatory_checks(never)) if rule else (False, never)


def missing_successes(rows: list[dict[str, str]], mandatory: list[str] | tuple[str, ...]) -> list[str]:
    """Mandatory lanes without a COMPLETED/SUCCESS row in the exact-head rollup."""
    import tests_green_predicate as predicate

    return [name for name in mandatory if not any(
        predicate.lane_matches(row["name"], name) and row["status"] == "COMPLETED"
        and row["conclusion"] == "SUCCESS" for row in rows
    )]


def retained_rows(rows: list[dict[str, str]], mandatory: list[str] | tuple[str, ...]) -> list[dict[str, str]]:
    """Keep review and the effective mandatory set supplied by the base reader."""
    import tests_green_predicate as predicate

    return [row for row in rows if predicate.is_review_exempt(row["name"], row.get("typename", ""))
            or any(predicate.lane_matches(row["name"], name) for name in mandatory)]


def refresh_private(base: str | None) -> str:
    """Fetch origin's ``<base>`` into this worktree's own ref and return it (hstack#5742).

    A read-only gate never writes the shared ``refs/remotes/origin/<base>``: a sibling worktree's fetch
    moving it between the read and the lock failed the gate with ``cannot lock ref``. ``refs/worktree/*``
    is private to each worktree and ``--refmap=`` stops git's opportunistic update of the shared ref, so
    this fetch writes nothing another worktree writes: it needs no host lock and has no race to retry."""
    if not base:
        raise ValueError("--refresh needs --base")
    from git_fetch_locked import fetch_private_base  # the one private-ref fetch of every read-only gate

    return fetch_private_base(".", base, PRIVATE_REF_TOOL)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--merge-knobs", action="store_true")
    parser.add_argument("--source", default="base .hstack.yaml")
    args = parser.parse_args(argv)
    try:
        ref = refresh_private(args.base) if args.refresh else None
        text = base_text(args.base, ref) if args.base else sys.stdin.read()
        value = enabled(text, args.source)
        if args.merge_knobs:
            print("\n".join(merge_knob_lines(text, args.source)))
            return 0
    except (ValueError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        # A git failure's own diagnostic (missing ref, corruption, permissions) is in its captured stderr.
        detail = (getattr(exc, "stderr", None) or "").strip()
        print(f"fast-platform: cannot read base rule: {exc}" + (f"; git said: {detail}" if detail else ""),
              file=sys.stderr)
        return 2
    print(str(value).lower())
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
