#!/usr/bin/env python3
"""Read the focus-waiver merge knobs for ``scripts/focus-aware-merge.sh``.

Three subcommands. None passes a payload through an argv or a shell word:
``resolve`` and ``lane-rows`` read theirs on STDIN, ``exempt-names`` from env:

``resolve --source <label>``
    Stdin is the PR BASE branch's ``.hstack.yaml`` text (the wrapper fetches it
    from the forge, never from the PR's own tree, so a PR cannot configure its
    own waiver). Prints two lines: the comma-separated
    ``focus_review.non_blocking_lanes`` (empty when unset), then the
    ``focus_review.stale_map_check`` spec as compact JSON (empty when unset).
    Exit 2 naming the value on anything malformed — the wrapper refuses the
    merge rather than guess which failed rows it may waive.

``exempt-names --seed <csv> --never <csv>``
    The head's OWN check-run and commit-status payloads (``gh api --paginate
    --slurp`` pages, or one flat page) arrive in the env vars
    ``FOCUS_CHECK_RUNS_JSON`` and ``FOCUS_STATUSES_JSON``; stdin is not read.
    Prints the comma-separated exempt list: the seed, then every row name the
    head carries that is not a never-exempt name or a PREFIX-extension of one.
    Exit 1 on an unparseable payload -- a RESOLUTION error, never an empty
    answer that would waive a set nobody read.

``ledger-path --source <label>``
    Stdin is the same BASE-branch ``.hstack.yaml`` text as ``resolve``. Prints
    ``focus_review.unproven_ledger_path`` with ``~`` expanded (the default
    ``~/.hstack/waiver-merge-unproven.jsonl`` when unset). Exit 2 naming the
    value when it is not an absolute or ``~/`` file path.

``route-knobs --source <label>``
    Stdin is the same BASE-branch ``.hstack.yaml`` text as ``resolve``. Prints
    one ``<name>=true|false`` line per opt-in route knob
    (``deferral_route_skips_pending_lanes``, ``dispatch_main_ci_after_merge``,
    ``stale_map_advisory``), each its canonical default when unset. Exit 2
    naming the value when one is not a boolean. The contracts are documented in
    ``hstack.focus_review_knobs``.

``lane-rows --names <csv>``
    Stdin is the head's commit-status payload the wrapper already fetched
    (``gh api --paginate --slurp``: a list of pages, or one flat list). Prints
    ``NONGREEN=<n>`` and then one ``<context> state=<s> description=<d>`` line
    per named context — the NEWEST row of each, which is what the gate judges.
    Exit 1 on an unparseable payload. This is EVIDENCE for the merge log, never
    the merge decision.

The validation here mirrors ``hstack.focus_review_knobs`` (load time).
``tests/test_focus_merge_knobs.py`` feeds both the same inputs and requires the
same verdicts — the two must never drift apart.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

import yaml

CHECK_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._/()-]*[A-Za-z0-9._/()-])?")
NEVER_NON_BLOCKING_RE = re.compile(r"agent.*review|managed-drift-guard", re.IGNORECASE)
STALE_MAP_CHECK_KEYS = ("command", "stale_marker", "input_prefixes", "timeout_seconds", "remedy")
DEFAULT_STALE_MAP_TIMEOUT_SECONDS = 180
DEFAULT_UNPROVEN_LEDGER_PATH = "~/.hstack/waiver-merge-unproven.jsonl"
# Opt-in route knobs; every default is canonical behaviour (see the load-time twin).
ROUTE_KNOB_DEFAULTS = {
    "deferral_route_skips_pending_lanes": False,
    "dispatch_main_ci_after_merge": True,
    "stale_map_advisory": False,
}


class KnobError(Exception):
    """A knob value the wrapper must refuse to act on."""


def focus_block(config_text: str, source: str) -> dict[object, object]:
    """Return the ``focus_review`` mapping of ``config_text`` (empty when unset)."""
    try:
        raw = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise KnobError(f"could not parse {source}: {exc}") from exc
    if not isinstance(raw, dict):
        raise KnobError(f"{source}: expected a YAML mapping")
    block = raw.get("focus_review")
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise KnobError(f"{source}: focus_review must be a mapping")
    return block


def non_blocking_lanes(block: dict[object, object], source: str) -> list[str]:
    """Return the validated ``focus_review.non_blocking_lanes`` list."""
    raw = block.get("non_blocking_lanes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise KnobError(f"{source}: focus_review.non_blocking_lanes must be a list of check names")
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not CHECK_NAME_RE.fullmatch(item):
            raise KnobError(f"{source}: focus_review.non_blocking_lanes has an invalid check name {item!r}")
        if NEVER_NON_BLOCKING_RE.search(item):
            raise KnobError(
                f"{source}: focus_review.non_blocking_lanes may not list {item!r} — the agent-review "
                "rows and managed-drift-guard can never be waived when FAILED"
            )
        names.append(item)
    if len(set(names)) != len(names):
        raise KnobError(f"{source}: focus_review.non_blocking_lanes lists a check name twice")
    return names


def stale_map_check(block: dict[object, object], source: str) -> dict[str, object] | None:
    """Return the validated ``focus_review.stale_map_check`` spec, or ``None``."""
    if "stale_map_check" not in block:
        return None
    raw = block["stale_map_check"]
    key = f"{source}: focus_review.stale_map_check"
    if not isinstance(raw, dict):
        raise KnobError(f"{key} must be a mapping with command and stale_marker")
    unknown = sorted(str(name) for name in raw if name not in STALE_MAP_CHECK_KEYS)
    if unknown:
        raise KnobError(f"{key} has unknown keys: {', '.join(unknown)}")
    marker = raw.get("stale_marker")
    if not isinstance(marker, str) or not marker.strip() or "\n" in marker:
        raise KnobError(f"{key}.stale_marker must be a non-empty single-line string")
    timeout = raw.get("timeout_seconds", DEFAULT_STALE_MAP_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise KnobError(f"{key}.timeout_seconds must be an integer >= 1")
    remedy = raw.get("remedy", "")
    if not isinstance(remedy, str):
        raise KnobError(f"{key}.remedy must be a string")
    return {
        "command": string_list(raw.get("command"), f"{key}.command", allow_empty=False),
        "stale_marker": marker.strip(),
        "input_prefixes": prefixes(raw.get("input_prefixes", []), f"{key}.input_prefixes"),
        "timeout_seconds": timeout,
        "remedy": remedy.strip(),
    }


def string_list(value: object, key: str, *, allow_empty: bool) -> list[str]:
    """Return ``value`` as a list of non-empty single-line strings."""
    if not isinstance(value, list) or (not value and not allow_empty):
        raise KnobError(f"{key} must be a {'' if allow_empty else 'non-empty '}list")
    for item in value:
        if not isinstance(item, str) or not item or "\n" in item or "\x00" in item:
            raise KnobError(f"{key} entries must be non-empty single-line strings; got {item!r}")
    return list(value)


def prefixes(value: object, key: str) -> list[str]:
    """Return ``value`` as a list of repo-relative path prefixes."""
    items = string_list(value, key, allow_empty=True)
    for item in items:
        if not canonical_prefix(item):
            raise KnobError(
                f"{key} entries must be canonical repo-relative path prefixes — no leading '/', no empty, "
                f"'.' or '..' component, no surrounding space (write `src/`, not `./src/` or `src//`); got {item!r}"
            )
    return items


def canonical_prefix(prefix: str) -> bool:
    """A prefix a forge path can actually start with (see the load-time twin).

    Stated POSITIVELY — every component non-empty and not `.`/`..`, one
    optional trailing `/` — because a non-canonical prefix never matches and
    would read every PR as out of scope, skipping the proof silently.
    """

    body = prefix[:-1] if prefix.endswith("/") else prefix
    parts = body.split("/")
    return prefix == prefix.strip() and all(part and part not in (".", "..") for part in parts)


def unproven_ledger_path(block: dict[object, object], source: str) -> str:
    """Return the validated ``focus_review.unproven_ledger_path``, ``~`` expanded."""
    raw = block.get("unproven_ledger_path", DEFAULT_UNPROVEN_LEDGER_PATH)
    if not isinstance(raw, str) or not valid_ledger_path(raw):
        raise KnobError(
            f"{source}: focus_review.unproven_ledger_path must be one absolute or ~/ file path "
            f"(single line, no surrounding space, no trailing '/'); got {raw!r}"
        )
    return os.path.expanduser(raw)


def valid_ledger_path(value: str) -> bool:
    """An absolute or home-relative FILE path (see the load-time twin)."""
    return (
        value == value.strip()
        and (value.startswith("/") or value.startswith("~/"))
        and not value.endswith("/")
        and "\n" not in value
        and "\x00" not in value
    )


def resolve(config_text: str, source: str) -> tuple[str, str]:
    """Return the two output lines of ``resolve``."""
    block = focus_block(config_text, source)
    lanes = ",".join(non_blocking_lanes(block, source))
    spec = stale_map_check(block, source)
    return lanes, "" if spec is None else json.dumps(spec, separators=(",", ":"), sort_keys=True)


def route_knobs(block: dict[object, object], source: str) -> list[str]:
    """Return one ``<name>=true|false`` line per route knob, defaults filled in."""
    lines: list[str] = []
    for name, default in ROUTE_KNOB_DEFAULTS.items():
        raw = block.get(name, default)
        if not isinstance(raw, bool):
            raise KnobError(f"{source}: focus_review.{name} must be a boolean (true/false); got {raw!r}")
        lines.append(f"{name}={'true' if raw else 'false'}")
    return lines


def status_rows(payload_text: str) -> list[dict[object, object]]:
    """Flatten a commit-status payload (one list, or ``--slurp`` pages) in order."""
    payload = json.loads(payload_text)
    if not isinstance(payload, list):
        raise ValueError("commit-status payload is not a list")
    if all(isinstance(page, list) for page in payload) and payload:
        payload = [row for page in payload for row in page]
    if not all(isinstance(row, dict) for row in payload):
        raise ValueError("commit-status payload has a non-object row")
    return payload


def lane_rows(payload_text: str, names_csv: str) -> list[str]:
    """Return the ``lane-rows`` output lines for the named contexts."""
    wanted = {name.strip().lower() for name in names_csv.split(",") if name.strip()}
    seen: set[str] = set()
    lines: list[str] = []
    nongreen = 0
    # The statuses endpoint is newest-first, so a context's FIRST row is current.
    for row in status_rows(payload_text):
        context = row.get("context")
        if not isinstance(context, str):
            # Never coerced: `str(None)` is the name "None", which could match.
            raise ValueError(f"a commit-status row has a non-string context: {row!r}")
        context = context.strip()
        if context.lower() not in wanted or context.lower() in seen:
            continue
        seen.add(context.lower())
        state = row.get("state") or "unknown"
        description = row.get("description") or "<no description>"
        if not isinstance(state, str) or not isinstance(description, str):
            raise ValueError(f"the {context} row has a non-string state or description")
        state, description = state.strip(), description.strip()
        nongreen += state != "success"
        lines.append(f"{context} state={state} description={description}")
    return [f"NONGREEN={nongreen}", *lines]


def _payload_pages(raw: str, label: str) -> list[object]:
    """``--paginate --slurp`` yields a LIST OF PAGES; unpaginated gh returns the page itself."""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"could not parse the {label} payload ({exc}); first 200 chars: {raw[:200]!r}") from exc
    return doc if isinstance(doc, list) else [doc]


def _check_run_names(page: object) -> list[object]:
    rows = page.get("check_runs") or [] if isinstance(page, dict) else page
    return [row.get("name") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _status_contexts(page: object) -> list[object]:
    rows = page if isinstance(page, list) else [page]
    return [row.get("context") for row in rows if isinstance(row, dict)]


def is_never_exempt(candidate: str, never: list[str]) -> bool:
    """PREFIX match, not equality -- OPERATOR RULING 2026-09-16.

    An exact match would be the SAME fragility the derivation exists to remove
    one level up: a resharded ``agent-review (2)`` -- the ``name (n)`` shape
    that made ``pytest-unit`` miss ``pytest-unit (1)`` -- would be derived INTO
    the exempt list and waive the very check the waiver defers to.
    """

    return any(candidate == name or candidate.startswith(name) for name in never)


def exempt_names(runs_raw: str, statuses_raw: str, seed_csv: str, never_csv: str) -> tuple[list[str], list[str]]:
    """Return ``(exempt list, warnings)`` for the head's own row vocabulary."""
    seed = [name for name in seed_csv.split(",") if name]
    never = [name for name in never_csv.split(",") if name]
    candidates = [n for page in _payload_pages(runs_raw, "check-runs") for n in _check_run_names(page)]
    candidates += [n for page in _payload_pages(statuses_raw, "commit-status") for n in _status_contexts(page)]
    out, warnings = list(seed), []
    for raw in candidates:
        # A non-string name is never coerced (`str(None)` is "None"); dropping
        # it keeps that row OFF the exempt list, which is the blocking side.
        name = raw.strip() if isinstance(raw, str) else ""
        if not name or name in out or is_never_exempt(name, never):
            continue
        if "," in name:
            # The knob is comma-separated, so this name cannot be expressed in
            # it; splitting it would yield two wrong names that match nothing.
            warnings.append(
                f"lane {name!r} contains a comma and cannot be exempted through a "
                "comma-separated knob; it will BLOCK the merge."
            )
            continue
        out.append(name)
    return out, warnings


def _run_exempt_names(args: argparse.Namespace) -> int:
    try:
        names, warnings = exempt_names(
            os.environ["FOCUS_CHECK_RUNS_JSON"], os.environ["FOCUS_STATUSES_JSON"], args.seed, args.never
        )
    except (KeyError, ValueError) as exc:
        print(f"focus_merge_knobs: exempt-names could not read the head's rows: {exc}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"focus-aware-merge: {warning}", file=sys.stderr)
    print(",".join(names))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("resolve").add_argument("--source", required=True)
    commands.add_parser("ledger-path").add_argument("--source", required=True)
    commands.add_parser("route-knobs").add_argument("--source", required=True)
    commands.add_parser("lane-rows").add_argument("--names", required=True)
    exempt = commands.add_parser("exempt-names")
    exempt.add_argument("--seed", required=True)
    exempt.add_argument("--never", required=True)
    return parser


def _run_ledger_or_route(command: str, text: str, source: str) -> int:
    try:
        block = focus_block(text, source)
        if command == "ledger-path":
            print(unproven_ledger_path(block, source))
        else:
            print("\n".join(route_knobs(block, source)))
    except KnobError as exc:
        print(f"focus_merge_knobs: {exc}", file=sys.stderr)
        return 2
    return 0


def _run_resolve(text: str, source: str) -> int:
    try:
        lanes, spec = resolve(text, source)
    except KnobError as exc:
        print(f"focus_merge_knobs: {exc}", file=sys.stderr)
        return 2
    print(lanes)
    print(spec)
    return 0


def _run_lane_rows(text: str, names: str) -> int:
    try:
        print("\n".join(lane_rows(text, names)))
    except ValueError as exc:
        print(f"focus_merge_knobs: unreadable commit-status payload: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "exempt-names":
        return _run_exempt_names(args)
    text = sys.stdin.read()
    if args.command in ("ledger-path", "route-knobs"):
        return _run_ledger_or_route(args.command, text, args.source)
    if args.command == "resolve":
        return _run_resolve(text, args.source)
    return _run_lane_rows(text, args.names)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
