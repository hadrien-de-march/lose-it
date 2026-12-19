#!/usr/bin/env python3
"""``scripts/check_directives.py``: every operator directive names an enforcement that exists.

hstack#4276 (operator directive 2026-11-14): a directive whose enforcement is
only written, never checked, is not enforced. The 2026-11-14 subagent rule
shipped with a hook that a session's rewrite of a settings file dropped a
minute after it was registered, and nothing noticed.

Two registries, one check:

* ``scripts/directives.json`` is managed by hstack and synced; never edit it in
  a consumer.
* ``scripts/directives.local.json`` is optional and belongs to the repository:
  a consumer lists its own directives there without tripping managed drift.

Each entry carries ``id``, verbatim ``words``, an ISO ``date``, a ``scope`` and
``enforcement``, a list of at least one of: ``hook`` (a script basename that a
hook command of the RENDERED ``.claude/settings.json`` references), ``test`` (a
``path::name`` node, verified with ``ast``; no test runs), ``board_row`` (not
verifiable: the board builds its row ids at run time, so it is a WARN),
``refusal`` (a script that must exist, and the exit code it refuses with) and
``not_enforceable`` (with a non-empty ``why``). An enforcement marked
``"source_only": true`` exists only in the repository that ships the registry
(its tree holds the template); elsewhere it is reported as SKIP.

Stdlib only: it runs inside consumers. Exit 0 ok, 1 findings, 2 unreadable input.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_UNREADABLE = 2
MANAGED_REGISTRY = "scripts/directives.json"
LOCAL_REGISTRY = "scripts/directives.local.json"
SETTINGS = ".claude/settings.json"
SOURCE_MARKER = "templates/agent-safety/scripts/directives.json"
REQUIRED_KEYS = frozenset({"id", "words", "date", "scope", "enforcement"})
OPTIONAL_KEYS = frozenset({"ref"})
KIND_KEYS: dict[str, frozenset[str]] = {
    "hook": frozenset({"id"}),
    "test": frozenset({"node"}),
    "board_row": frozenset({"id"}),
    "refusal": frozenset({"script", "exit"}),
    "not_enforceable": frozenset({"why"}),
}
_TOKEN = re.compile(r"[A-Za-z0-9_.-]+")
_PARAMS = re.compile(r"\[.*\]$")

JsonDict = dict[str, object]


class Unreadable(Exception):
    """An input file is missing where required, unreadable, or not the expected JSON shape."""


@dataclass(frozen=True)
class Finding:
    """One line of the report: FAIL fails the check, WARN and SKIP are printed only."""

    level: str
    entry: str
    reason: str


@dataclass(frozen=True)
class Context:
    """What an enforcement is verified against."""

    repo_root: Path
    hook_commands: tuple[str, ...] | None
    source_tree: bool


def load_json(path: Path) -> object:
    """Parse ``path`` as JSON, or raise ``Unreadable`` naming it."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise Unreadable(f"{path}: cannot read: {exc}") from exc
    except ValueError as exc:
        raise Unreadable(f"{path}: not valid JSON: {exc}") from exc


def load_registry(path: Path, *, required: bool) -> list[object]:
    """The ``directives`` list of one registry; an absent optional registry is empty."""
    if not path.is_file():
        if required:
            raise Unreadable(f"{path}: registry not found (expected the managed registry {MANAGED_REGISTRY})")
        return []
    loaded = load_json(path)
    if not isinstance(loaded, dict) or loaded.get("version") != 1:
        raise Unreadable(f"{path}: expected an object with \"version\": 1")
    directives = loaded.get("directives")
    if not isinstance(directives, list):
        raise Unreadable(f"{path}: expected \"directives\" to be a list, got {type(directives).__name__}")
    return directives


def _group_commands(settings: Path, where: str, groups: object) -> list[str]:
    """Commands of one ``hooks.<event>`` list; any wrong shape raises ``Unreadable`` naming the JSON path."""
    if not isinstance(groups, list):
        raise Unreadable(f"{settings}: {where} must be a list, got {type(groups).__name__}")
    found: list[str] = []
    for i, group in enumerate(groups):
        if not isinstance(group, dict):
            raise Unreadable(f"{settings}: {where}[{i}] must be an object, got {type(group).__name__}")
        entries = group.get("hooks")
        if not isinstance(entries, list):
            raise Unreadable(f"{settings}: {where}[{i}].hooks must be a list, got {type(entries).__name__}")
        for j, hook in enumerate(entries):
            if not isinstance(hook, dict):
                raise Unreadable(f"{settings}: {where}[{i}].hooks[{j}] must be an object, got {type(hook).__name__}")
            command = hook.get("command")
            if isinstance(command, str):
                found.append(command)
    return found


def hook_commands(settings: Path) -> tuple[str, ...] | None:
    """Every hook command of a Claude settings file; ``None`` when the file is absent."""
    if not settings.is_file():
        return None
    loaded = load_json(settings)
    hooks = loaded.get("hooks", {}) if isinstance(loaded, dict) else None
    if not isinstance(hooks, dict):
        raise Unreadable(f"{settings}: expected an object whose \"hooks\" is an object")
    found: list[str] = []
    for event, groups in hooks.items():
        found.extend(_group_commands(settings, f"hooks.{event}", groups))
    return tuple(found)


def references_hook(commands: Sequence[str], hook_id: str) -> bool:
    """True when a command names ``hook_id`` as a script basename, with or without ``.py``/``.sh``."""
    for command in commands:
        for name in _TOKEN.findall(command):
            if name == hook_id or (name.endswith((".py", ".sh")) and name[:-3] == hook_id):
                return True
    return False


def node_problem(repo_root: Path, node: str) -> str | None:
    """Why ``path::name[::name]`` does not resolve in the repository, or ``None`` when it does."""
    rel, _, rest = node.partition("::")
    names = [_PARAMS.sub("", part) for part in rest.split("::")] if rest else []
    if not rel or not names or not all(names) or Path(rel).is_absolute() or ".." in Path(rel).parts:
        return f"test node {node!r} is not a relative path::name"
    path = repo_root / rel
    if not path.is_file():
        return f"test node {node!r}: file {rel} is missing"
    try:
        body = ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body
    except (OSError, SyntaxError, ValueError) as exc:
        return f"test node {node!r}: {rel} does not parse: {exc}"
    for name in names:
        match = next((n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                      and n.name == name), None)
        if match is None:
            return f"test node {node!r}: {name} is not defined in {rel}"
        body = match.body if isinstance(match, ast.ClassDef) else []
    return None


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def shape_problems(entry: JsonDict) -> list[str]:
    """Every way an entry departs from the schema, enforcement items excluded."""
    problems = [f"missing key {key!r}" for key in sorted(REQUIRED_KEYS - set(entry))]
    problems += [f"unknown key {key!r}" for key in sorted(set(entry) - REQUIRED_KEYS - OPTIONAL_KEYS)]
    words = entry.get("words")
    if "words" in entry and not (isinstance(words, list) and words and all(_non_empty_str(w) for w in words)):
        problems.append("words must be a non-empty list of verbatim quotes")
    if "date" in entry and not _iso_date(entry.get("date")):
        problems.append(f"date {entry.get('date')!r} is not an ISO date (YYYY-MM-DD)")
    for key in ("id", "scope"):
        if key in entry and not _non_empty_str(entry.get(key)):
            problems.append(f"{key} must be a non-empty string")
    if "enforcement" in entry and not (isinstance(entry["enforcement"], list) and entry["enforcement"]):
        problems.append("no enforcement: name at least one (not_enforceable with a why counts)")
    return problems


def _iso_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return len(value) == 10


def item_problem(item: object) -> str | None:
    """Why an enforcement item is malformed, or ``None``."""
    if not isinstance(item, dict):
        return f"enforcement item {item!r} is not an object"
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in KIND_KEYS:
        return f"enforcement kind {kind!r} is not one of {sorted(KIND_KEYS)}"
    wanted = KIND_KEYS[kind]
    extra = set(item) - wanted - {"kind", "source_only"}
    if extra or not wanted <= set(item):
        return f"{kind} enforcement needs exactly {sorted(wanted)} (plus optional source_only), got {sorted(item)}"
    if "source_only" in item and not isinstance(item["source_only"], bool):
        return f"{kind} enforcement: source_only must be true or false"
    if kind == "refusal":
        code = item.get("exit")
        if not isinstance(code, int) or isinstance(code, bool) or not 0 < code < 256:
            return f"refusal exit {code!r} is not an exit code from 1 to 255"
    bad = [key for key in sorted(wanted - {"exit"}) if not _non_empty_str(item.get(key))]
    return f"{kind} enforcement: {', '.join(bad)} must be a non-empty string" if bad else None


def verify_item(item: JsonDict, ctx: Context) -> tuple[str, str] | None:
    """(level, reason) when a well-formed enforcement does not hold here; ``None`` when it does."""
    kind = str(item["kind"])
    if item.get("source_only") is True and not ctx.source_tree:
        return "SKIP", f"{kind} enforcement exists only in the repository that ships the registry"
    if kind == "hook":
        hook_id = str(item["id"])
        if ctx.hook_commands is None:
            return "FAIL", f"hook {hook_id}: {SETTINGS} is absent, so no hook is registered"
        if not references_hook(ctx.hook_commands, hook_id):
            return "FAIL", f"hook {hook_id}: no hook command in {SETTINGS} references it"
    elif kind == "test":
        problem = node_problem(ctx.repo_root, str(item["node"]))
        return ("FAIL", problem) if problem else None
    elif kind == "refusal" and not (ctx.repo_root / str(item["script"])).is_file():
        return "FAIL", f"refusal script {item['script']} is missing"
    elif kind == "board_row":
        return "WARN", (f"board row {item['id']}: unverifiable, the check-platform board builds its row ids "
                        "at run time and carries no machine-readable row list")
    return None


def check_entry(entry: object, origin: str, ctx: Context) -> list[Finding]:
    """Every finding for one registry entry."""
    if not isinstance(entry, dict):
        return [Finding("FAIL", f"{origin}:?", f"entry {entry!r} is not an object")]
    label = f"{origin}:{entry.get('id', '?')}"
    found = [Finding("FAIL", label, problem) for problem in shape_problems(entry)]
    items = entry.get("enforcement")
    verified = 0
    for item in items if isinstance(items, list) else []:
        problem = item_problem(item)
        if problem is not None:
            found.append(Finding("FAIL", label, problem))
            continue
        verdict = verify_item(item, ctx) if isinstance(item, dict) else None
        if verdict is None:
            verified += 1
        else:
            found.append(Finding(verdict[0], label, verdict[1]))
    if isinstance(items, list) and items and not verified and not any(f.level == "FAIL" for f in found):
        found.append(Finding("WARN", label, "no enforcement of this entry is verifiable in this repository"))
    return found


def check_registries(registries: Sequence[tuple[str, list[object]]], ctx: Context) -> list[Finding]:
    """Findings for every entry of every registry, plus ids declared twice."""
    found: list[Finding] = []
    seen: dict[str, str] = {}
    for origin, entries in registries:
        for entry in entries:
            found += check_entry(entry, origin, ctx)
            ident = entry.get("id") if isinstance(entry, dict) else None
            if isinstance(ident, str) and ident in seen:
                found.append(Finding("FAIL", f"{origin}:{ident}", f"id already declared in {seen[ident]}"))
            elif isinstance(ident, str):
                seen[ident] = origin
    return found


def run(repo_root: Path) -> tuple[int, list[str]]:
    """Check both registries of ``repo_root``; (exit code, report lines)."""
    try:
        registries = [
            (MANAGED_REGISTRY, load_registry(repo_root / MANAGED_REGISTRY, required=True)),
            (LOCAL_REGISTRY, load_registry(repo_root / LOCAL_REGISTRY, required=False)),
        ]
        ctx = Context(repo_root, hook_commands(repo_root / SETTINGS), (repo_root / SOURCE_MARKER).is_file())
    except Unreadable as exc:
        return EXIT_UNREADABLE, [f"check_directives: UNREADABLE {exc}"]
    findings = check_registries(registries, ctx)
    lines = [f"check_directives: {f.level} {f.entry}: {f.reason}" for f in findings]
    counts = {level: sum(f.level == level for f in findings) for level in ("FAIL", "WARN", "SKIP")}
    total = sum(len(entries) for _, entries in registries)
    local = "present" if (repo_root / LOCAL_REGISTRY).is_file() else "absent"
    lines.append(f"check_directives: {total} directive(s), {LOCAL_REGISTRY} {local}; "
                 f"{counts['FAIL']} FAIL, {counts['WARN']} WARN, {counts['SKIP']} SKIP")
    return (EXIT_FINDINGS if counts["FAIL"] else EXIT_OK), lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="repository to check (default: cwd)")
    args = parser.parse_args(argv)
    code, lines = run(Path(args.repo_root).resolve())
    for line in lines:
        print(line, file=sys.stdout if code == EXIT_OK else sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
