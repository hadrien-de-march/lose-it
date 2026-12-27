"""FULL-TREE enforcement of the fleet code-size caps (hstack#1489, operator 2026-10-03).

``check_function_size_cap.py --full-tree`` delegates here. Where the default
mode reports only what a diff INTRODUCES, this mode measures every in-scope
code file of one revision and reports every unit at or over its cap:

* every Python function (``scripts/function_size_cap.py``, the one ruler) and
  every shell function (``scripts/function_size_cap_shell.py``: bash's own
  parse, same counting rule) at or over ``quality.function_size_cap`` executable lines;
* every code file — any language — at or over 400 physical lines.

What is in scope, and every exemption with its reason, is
``scripts/function_size_cap_tree.py``. Test code is EXEMPT here (the standard
holds it "to the spirit, not the letter", and a hard gate cannot measure a
spirit); the diff-scoped mode still applies its doubled test cap.

Whether a measured violation FAILS is ``.hstack.yaml``
``quality.full_tree_size_gate`` (default ``false``), read at the base AND the
head: either one turning it on enforces, so a change can TIGHTEN its own gate
but never relax it. ``--enforce`` fails regardless of the knob (a local
worklist run). JavaScript/TypeScript functions are not measured — no stdlib
parser exists for them — so those files get the file cap only, and the run
says so.

A run keeps each file's measurement in a persistent cache keyed by the file's
blob, the measurer's source and the interpreter, never by its path
(``scripts/function_size_cap_cache.py``, knob ``$HSTACK_SIZE_GATE_CACHE_DIR``).
The report is byte-identical with or without it.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import MAX_FILE_PHYSICAL_LINES, Definition, measure_definitions, physical_lines  # noqa: E402
from function_size_cap_bash import identity, resolve_bash  # noqa: E402 — sys.path bootstrap must precede the import
from function_size_cap_cache import (  # noqa: E402
    PYTHON_MEASURER,
    SHELL_MEASURER,
    CacheKey,
    SizeGateCache,
    blob_id,
    open_cache,
    python_identity,
)
from function_size_cap_config import (  # noqa: E402
    CONFIG_PATH,
    SizeCapPolicy,
)
from function_size_cap_git import GitError  # noqa: E402
from function_size_cap_shell import ShellFunction, ShellMeasurement, measure_shell_texts  # noqa: E402
from function_size_cap_tree import PYTHON, SHELL, TreeFile, collect_tree_files  # noqa: E402

#: Symbol prefix of a FILE bash could not measure with confidence.
UNMEASURABLE = "unmeasurable: "


@dataclass(frozen=True)
class TreeViolation:
    """One over-cap unit: a function (``symbol`` = its qualname) or a whole file (``<file>``)."""

    path: str
    symbol: str
    kind: str
    lines: int
    cap: int

    def render(self) -> str:
        if self.symbol.startswith(UNMEASURABLE):
            return f"  {self.path}: {self.symbol} — counted as a violation, never as clean"
        unit = "executable" if self.kind == "function" else "physical"
        return (f"  {self.path}:{self.symbol} has {self.lines} {unit} lines (must be < {self.cap}); "
                f"{self.lines - self.cap + 1} too many")


#: Jinja tags of a ``.py.j2`` template, in both delimiter sets hstack renders
#: with: shell-style ``<< >>`` / ``<% %>`` / ``<# #>`` and standard ``{{ }}`` /
#: ``{% %}`` / ``{# #}``.
_PYTHON_TEMPLATE_TAG = re.compile(r"<<[^<>\n]*?>>|<%.*?%>|<#.*?#>|\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.DOTALL)


def blank_python_template(text: str) -> str:
    """``text`` with each Jinja tag replaced (an expression by a name, anything else by nothing), newlines kept."""

    def replace(match: re.Match[str]) -> str:
        tag = match.group(0)
        return ("J2" if tag.startswith(("<<", "{{")) else "") + "\n" * tag.count("\n")

    return _PYTHON_TEMPLATE_TAG.sub(replace, text)


_DefinitionCache = dict[str, dict[str, list[Definition]]]


def _bash_identity() -> str:
    return identity(resolve_bash())


def _measurer(kind: str) -> tuple[tuple[str, ...], Callable[[], str]]:
    """The modules and the interpreter a measurement of ``kind`` depends on."""
    if kind == PYTHON:
        return PYTHON_MEASURER, python_identity
    if kind == SHELL:
        return SHELL_MEASURER, _bash_identity
    raise ValueError(f"full-tree size gate: no function measurement for {kind!r} files")


def _cache_key(cache: SizeGateCache, tree_file: TreeFile) -> CacheKey | None:
    """Where ``tree_file``'s measurement is stored: no path, only how, by what and which bytes."""
    if not cache.enabled:
        return None
    measurer = cache.fingerprint(*_measurer(tree_file.kind))
    if measurer is None:
        return None
    mode = f"{tree_file.kind}-template" if tree_file.path.endswith(".j2") else tree_file.kind
    # ``text`` was decoded strictly from UTF-8, so encoding it again gives back the exact bytes.
    return CacheKey(mode, measurer, blob_id(tree_file.text.encode("utf-8")))


def _count_pair(entry: object, what: str) -> tuple[str, int]:
    """``[text, count]`` read back from a stored entry; ``ValueError`` for anything else."""
    if isinstance(entry, list) and len(entry) == 2:
        text, count = entry
        if isinstance(text, str) and isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return text, count
    raise ValueError(f"{what} {str(entry)[:80]!r} is not [text, count]")


def encode_definitions(groups: dict[str, list[Definition]]) -> list[object]:
    """``measure_definitions``'s result as stored: ``[qualname, [[decorators, count], ...]]`` in source order."""
    return [[qualname, [[item.signature, item.count] for item in items]] for qualname, items in groups.items()]


def decode_definitions(value: object) -> dict[str, list[Definition]]:
    """A stored Python measurement in ``measure_definitions``'s shape and order; ``ValueError`` on any other."""
    if not isinstance(value, list):
        raise ValueError("a Python entry is not a list")
    groups: dict[str, list[Definition]] = {}
    for group in value:
        if not isinstance(group, list) or len(group) != 2 or not isinstance(group[1], list) or not group[1]:
            raise ValueError(f"Python group {str(group)[:80]!r} is not [qualname, [definitions]]")
        qualname = group[0]
        if not isinstance(qualname, str) or qualname in groups:
            raise ValueError(f"Python group name {qualname!r} is not a new qualname")
        groups[qualname] = [Definition(*_count_pair(entry, "Python definition")) for entry in group[1]]
    return groups


def encode_shell(measurement: ShellMeasurement) -> list[object]:
    """A successful shell measurement as stored: ``[[name, count], ...]`` in source order."""
    return [[function.name, function.count] for function in measurement.functions]


def decode_shell(value: object) -> ShellMeasurement:
    """A stored shell measurement; ``ValueError`` on any other shape."""
    if not isinstance(value, list):
        raise ValueError("a shell entry is not a list")
    return ShellMeasurement([ShellFunction(*_count_pair(entry, "shell function")) for entry in value])


def _python_groups(
    tree_file: TreeFile, text: str, parsed: _DefinitionCache, cache: SizeGateCache
) -> dict[str, list[Definition]]:
    """``text``'s definitions: stored by an earlier run, measured earlier in this one, or measured now and stored.

    Copies shipped at several paths need one measurement, but every path keeps its own violations.
    A failed parse raises before anything is kept: its diagnostic must identify the current file.
    """
    key = _cache_key(cache, tree_file)
    stored = None if key is None else cache.fetch(key, decode_definitions)
    if stored is not None:
        return stored
    if text not in parsed:
        parsed[text] = measure_definitions(text, filename=tree_file.path)
    if key is not None:
        cache.store(key, encode_definitions(parsed[text]))
    return parsed[text]


def _python_functions(
    tree_file: TreeFile, cap: int, notes: list[str], parsed: _DefinitionCache, cache: SizeGateCache,
) -> list[TreeViolation]:
    """Over-cap Python functions; a ``.py.j2`` template is measured with its Jinja tags blanked.

    A template that still does not parse is UNMEASURABLE, a violation: never clean.
    """
    template = tree_file.path.endswith(".j2")
    text = blank_python_template(tree_file.text) if template else tree_file.text
    try:
        groups = _python_groups(tree_file, text, parsed, cache)
    except SyntaxError as error:
        if template:
            reason = f"template does not parse as Python with its Jinja tags blanked: {error}"
            return [TreeViolation(tree_file.path, UNMEASURABLE + reason, "file", physical_lines(tree_file.text), 0)]
        raise GitError(f"{tree_file.path} does not parse: {error}") from error
    return [
        TreeViolation(tree_file.path, qualname, "function", definition.count, cap)
        for qualname, definitions in sorted(groups.items())
        for definition in definitions
        if definition.count >= cap
    ]


def _shell_measurements(shell: list[TreeFile], cache: SizeGateCache) -> list[ShellMeasurement]:
    """One measurement per file, in order: stored ones from the cache, the rest from ONE bash batch.

    Only a successful measurement is stored: an unmeasurable verdict may come from the host, not the bytes.
    """
    keys = [_cache_key(cache, tree_file) for tree_file in shell]
    found: dict[int, ShellMeasurement] = {}
    for index, key in enumerate(keys):
        stored = None if key is None else cache.fetch(key, decode_shell)
        if stored is not None:
            found[index] = stored
    missing = [index for index in range(len(shell)) if index not in found]
    fresh = measure_shell_texts([(shell[index].text, shell[index].path.endswith(".j2")) for index in missing])
    for index, measurement in zip(missing, fresh, strict=True):
        found[index] = measurement
        key = keys[index]
        if key is not None and measurement.unmeasurable is None:
            cache.store(key, encode_shell(measurement))
    return [found[index] for index in range(len(shell))]


def _shell_functions(files: list[TreeFile], cap: int, cache: SizeGateCache) -> list[TreeViolation]:
    """Over-cap shell functions of every shell file, bash parsing the uncached ones in one batch.

    A file bash cannot measure is itself a violation (fail closed).
    """
    shell = [tree_file for tree_file in files if tree_file.kind == SHELL]
    measured = _shell_measurements(shell, cache)
    violations: list[TreeViolation] = []
    for tree_file, measurement in zip(shell, measured, strict=True):
        if measurement.unmeasurable is not None:
            lines = physical_lines(tree_file.text)
            violations.append(TreeViolation(tree_file.path, UNMEASURABLE + measurement.unmeasurable, "file", lines, 0))
            continue
        violations.extend(
            TreeViolation(tree_file.path, function.name, "function", function.count, cap)
            for function in measurement.functions
            if function.count >= cap
        )
    return violations


def measure_tree(
    files: list[TreeFile], function_cap: int, notes: list[str], cache: SizeGateCache | None = None
) -> list[TreeViolation]:
    """Every over-cap function and file in ``files`` — the complete list, never truncated.

    ``cache`` supplies and keeps per-file measurements across runs; without one every file is measured.
    """
    store = cache if cache is not None else SizeGateCache(None, "not requested")
    violations: list[TreeViolation] = []
    parsed: _DefinitionCache = {}
    for tree_file in files:
        lines = physical_lines(tree_file.text)
        if lines >= MAX_FILE_PHYSICAL_LINES:
            violations.append(TreeViolation(tree_file.path, "<file>", "file", lines, MAX_FILE_PHYSICAL_LINES))
        if tree_file.kind == PYTHON:
            violations.extend(_python_functions(tree_file, function_cap, notes, parsed, store))
    violations.extend(_shell_functions(files, function_cap, store))
    return violations


def measure_tree_cached(files: list[TreeFile], function_cap: int, notes: list[str]) -> list[TreeViolation]:
    """:func:`measure_tree` through the persistent cache ``$HSTACK_SIZE_GATE_CACHE_DIR`` names, said on stderr."""
    cache = open_cache()
    violations = measure_tree(files, function_cap, notes, cache)
    cache.prune()
    print(cache.report(), file=sys.stderr)
    return violations


def write_json(path: Path, violations: list[TreeViolation], skipped: dict[str, int]) -> None:
    """The machine-readable report a bulk-shorten wave plans from."""
    payload = {"violations": [asdict(violation) for violation in violations], "exempt_code_files": skipped}
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def backlog(violations: list[TreeViolation]) -> str:
    """The backlog in one line: functions and files over the caps, in total and per top-level directory."""
    areas: dict[str, list[int]] = {}
    for violation in violations:
        area = violation.path.split("/", 1)[0] if "/" in violation.path else "."
        areas.setdefault(area, [0, 0])[0 if violation.kind == "function" else 1] += 1
    functions = sum(counts[0] for counts in areas.values())
    unmeasurable = sum(1 for violation in violations if violation.symbol.startswith(UNMEASURABLE))
    split = ", ".join(f"{area}/ {counts[0]} fn + {counts[1]} file" for area, counts in sorted(areas.items()))
    return (
        f"BACKLOG: {functions} function(s) and {len(violations) - functions} file(s) over the caps "
        f"({unmeasurable} unmeasurable shell file(s) among the files) — {split or 'none'}"
    )


def _summary(files: list[TreeFile], violations: list[TreeViolation], skipped: dict[str, int]) -> str:
    by_kind: dict[str, int] = {}
    for tree_file in files:
        by_kind[tree_file.kind] = by_kind.get(tree_file.kind, 0) + 1
    measured = ", ".join(f"{count} {kind}" for kind, count in sorted(by_kind.items()))
    exempt = ", ".join(f"{count} {reason}" for reason, count in sorted(skipped.items())) or "none"
    return (
        f"full-tree size gate: {backlog(violations)}; measured {measured} file(s) (script = JS/TS, file cap "
        f"only); exempt code files: {exempt}"
    )


def run_full_tree(
    repo_root: Path,
    revision: str,
    *,
    function_cap: int,
    exempt_prefixes: tuple[str, ...],
    enforced: str | None,
    trusted_ledger: Mapping[str, str] | None = None,
) -> tuple[int, list[TreeViolation], dict[str, int]]:
    """Measure ``revision``; exit 1 on any violation when ``enforced`` names why the gate is on."""
    files, skipped = collect_tree_files(repo_root, revision, exempt_prefixes, trusted_ledger)
    notes: list[str] = []
    violations = measure_tree_cached(files, function_cap, notes)
    for note in notes:
        print(f"::warning::full-tree size gate: {note}")
    summary = _summary(files, violations, skipped)
    if not violations:
        print(f"{summary} — clean")
        return 0, violations, skipped
    if enforced is None:
        print(f"{summary} — ADVISORY: quality.full_tree_size_gate is off at base and head")
        return 0, violations, skipped
    print(f"::error::{summary} — enforced by {enforced}")
    for violation in violations:
        print(violation.render())
    # Repeated after the list: the end of a long log is what a reader sees first.
    print(f"::error::full-tree size gate {backlog(violations)} — enforced by {enforced}")
    return 1, violations, skipped


def enforcement(*, base_full_tree: bool, head_full_tree: bool, enforce: bool) -> str | None:
    """Why the full-tree gate FAILS on a violation, or ``None`` when it is off."""
    if enforce:
        return "--enforce"
    if base_full_tree:
        return f"{CONFIG_PATH} quality.full_tree_size_gate: true at the base"
    if head_full_tree:
        return f"{CONFIG_PATH} quality.full_tree_size_gate: true at the head"
    return None


def run_full_tree_mode(
    repo_root: Path,
    head: str,
    policy: SizeCapPolicy,
    *,
    head_full_tree: bool,
    enforce: bool,
    json_path: Path | None,
    trusted_ledger: Mapping[str, str] | None = None,
) -> int:
    """``check_function_size_cap.py --full-tree``: cap and exempt paths from the BASE policy."""
    enforced = enforcement(base_full_tree=policy.full_tree, head_full_tree=head_full_tree, enforce=enforce)
    if enforced is None and json_path is None:
        # Off is the consumer default: skip the measurement rather than spend a
        # full-tree pass on every quality run to print an advisory nobody gates on.
        print(f"full-tree size gate: OFF ({CONFIG_PATH} quality.full_tree_size_gate is not true at base or head)")
        return 0
    code, violations, skipped = run_full_tree(
        repo_root,
        head,
        function_cap=policy.function_cap,
        exempt_prefixes=policy.exempt_prefixes,
        enforced=enforced,
        trusted_ledger=trusted_ledger,
    )
    if json_path is not None:
        write_json(json_path, violations, skipped)
    return code
