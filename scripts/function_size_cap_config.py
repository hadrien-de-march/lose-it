"""Read the ``quality:`` knobs of ``.hstack.yaml`` for the size-cap gate and the private-patch ratchet.

The knobs, all optional:

* ``quality.function_size_cap`` — the executable-line cap per function, a
  positive integer (default ``30``, the fleet standard). Test functions get
  twice it. ``false`` switches the whole diff-scoped gate off (function AND
  file caps) for a repository that has not adopted it yet; nothing else does.
* ``quality.size_cap_exempt_paths`` — repo-relative directory prefixes ending in
  ``/``, or exact file paths, that neither cap reaches (a consumer's schema migrations, a
  vendored checkout). Empty by default.
* ``quality.full_tree_size_gate`` — ``true`` makes ``check_function_size_cap.py
  --full-tree`` FAIL on every over-cap unit anywhere in the tree, not only on
  the ones a diff introduces. Default ``false``: a consumer opts in once its
  tree conforms (hstack#1489).
* ``quality.file_cap_crossing`` — ``true`` (default) makes the diff-scoped gate also flag an existing
  non-test file a change pushes from under 400 physical lines in the base to 400 or more in the head
  (hstack#4304, lose-it #12360); a file already at or over the cap in the base is unchanged by it.
  ``false`` restores the added-files-only file cap.
* ``quality.doc_citations`` — what ``check_doc_citations.py`` enforces: ``added`` (default) fails a
  repo-relative ``docs/<name>.md`` citation a change ADDS (or leaves dangling by deleting or renaming the doc)
  on a governance surface, ``full`` fails every dangling citation on one, ``off`` (or ``false``) disables it
  (hstack#4331, lose-it #7114).
* ``quality.doc_citation_surfaces`` — the files whose citations are checked: repo-relative paths ending in
  ``.md``, where ``*`` matches within one path segment. Default: the root agent files and the top level of
  ``docs/`` and ``scripts/``.
* ``quality.followup_closes_tracker`` — ``false`` turns off ``check_followup_closes_tracker.py``, which fails a
  deferral follow-up PR (``Fix #<N>: …`` or ``Follow-up <severity> from #<parent>``) whose body neither closes
  its tracker nor declares a partial. Default ``true`` (hstack#4371).
* ``quality.private_patch_ratchet`` — ``false`` turns off
  ``check_private_patch_ratchet.py``, which refuses a change that adds a test
  patch of a private attribute. Default ``true`` (hstack#3440).
* ``quality.private_patch_exempt_paths`` — directory prefixes ending in ``/``,
  or exact file paths, that the ratchet does not read. Empty by default.
* ``quality.static_gates`` — a consumer's own static gates, each ``{name, script, args}`` with ``script`` a
  ``scripts/*.py`` or ``scripts/*.sh`` path. ``run_static_gates.py`` runs the BASE copy of each one, and reads
  this list from the base too. Empty by default (hstack#4626).
* ``quality.hot_test_modules_ledger`` — the repo-relative ``.json`` ledger of the test modules that may not GAIN a
  test (``check_hot_test_modules.py``); ``run_static_gates.py`` runs that check when the base sets it. Unset by
  default: nothing is checked (hstack#4669).
* ``quality.function_growth`` — ``false`` lets a function already over its cap grow (``function_growth.py``,
  ``function_growth_shell.py``). Default ``true`` where ``quality.function_size_cap`` is a number.
* ``quality.file_growth``, ``quality.added_prose`` and ``quality.source_hygiene`` — the checks ``regrowth.py`` runs
  (``regrowth_config.py``).

``quality.record_coupled_tests`` is only accepted here as a key: ``record_coupled_config.py`` validates it, and
``record_coupled_tests.py`` reads it from the base AND the head of the change. ``quality.added_line_rules`` likewise:
``added_line_config.py`` validates it for ``check_added_lines.py``; ``quality.unused_names``: ``unused_names_config.py``.

Both gates read this block from the BASE revision of the diff they judge,
never from the change itself, so a PR cannot relax its own gate. Each gate
validates the knobs listed above, so a malformed one fails both alike. The
validation here mirrors ``hstack.quality_knobs`` (load time);
``tests/test_quality_knobs.py`` feeds both the same inputs and requires the
same verdicts, so the two cannot drift apart.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import MAX_FUNCTION_EXECUTABLE_LINES  # noqa: E402 — sys.path bootstrap must precede the import
from regrowth_config import RegrowthPolicy, parse_regrowth  # noqa: E402 — same bootstrap

#: Where the knobs live, at the repository root.
CONFIG_PATH = ".hstack.yaml"

QUALITY_KEYS = (
    "function_size_cap",
    "size_cap_exempt_paths",
    "full_tree_size_gate",
    "file_cap_crossing",
    "size_merge_gate",
    "block_size_cap",
    "doc_citations",
    "doc_citation_surfaces",
    "followup_closes_tracker",
    "private_patch_ratchet",
    "private_patch_exempt_paths",
    "static_gates",
    "hot_test_modules_ledger",
    "record_coupled_tests",
    "file_growth",
    "function_growth",
    "added_prose",
    "added_line_rules",
    "source_hygiene",
    "unused_names",
)


DOC_CITATION_MODES = ("off", "added", "full")
DEFAULT_DOC_CITATION_SURFACES = (
    "CLAUDE.md", "AGENTS.md", "README.md", "CODEX.md", "GROK.md", "docs/*.md", "scripts/*.md",
)


class KnobError(Exception):
    """A ``quality:`` value the gate must refuse to act on, naming where it came from."""


@dataclass(frozen=True)
class SizeCapPolicy:
    """The validated knobs; the defaults are the fleet standard."""

    enabled: bool = True
    function_cap: int = MAX_FUNCTION_EXECUTABLE_LINES
    exempt_prefixes: tuple[str, ...] = ()
    full_tree: bool = False
    file_cap_crossing: bool = True
    regrowth: RegrowthPolicy = RegrowthPolicy()


@dataclass(frozen=True)
class PatchRatchetPolicy:
    """The private-patch ratchet's knobs; on, with no exempt path, by default."""

    enabled: bool = True
    exempt_prefixes: tuple[str, ...] = ()


def _safe_load(config_text: str, source: str) -> object:
    """Parse ``config_text`` with PyYAML, which this reader REQUIRES for any non-empty config.

    There is no text-probe fallback: YAML spells one key many ways (quoted,
    flow-mapped, an indented root), so no pattern can prove a config lacks a
    ``quality`` block, and a miss would silently enforce the default cap in
    place of the base's declared one. The canonical CI step makes PyYAML
    importable before it runs this gate; a run without it is refused here,
    naming the config.
    """
    try:
        import yaml
    except ImportError as exc:
        raise KnobError(
            f"{source} cannot be read: PyYAML is not importable by {sys.executable}; install PyYAML "
            "(the size-cap policy lives in that file and is never guessed)"
        ) from exc
    try:
        return yaml.load(config_text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))  # ten times faster
    except yaml.YAMLError as exc:
        raise KnobError(f"could not parse {source}: {exc}") from exc


def _cap(value: object, source: str) -> tuple[bool, int]:
    """``(enabled, cap)`` from ``quality.function_size_cap``."""
    if value is False:
        return False, MAX_FUNCTION_EXECUTABLE_LINES
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise KnobError(
            f"{source}: `quality.function_size_cap` must be a positive integer or false; got {value!r}"
        )
    return True, value


def _prefixes(value: object, source: str, key: str = "size_cap_exempt_paths") -> tuple[str, ...]:
    """``quality.<key>`` (an exempt-path list) as a tuple of canonical directory prefixes."""
    if not isinstance(value, list):
        raise KnobError(f"{source}: `quality.{key}` must be a list; got {type(value).__name__}")
    for item in value:
        if not canonical_prefix(item):
            raise KnobError(
                f"{source}: `quality.{key}` entry {item!r} must be a repo-relative "
                "directory prefix ending in '/' or an exact file path, with no leading '/', no '.' or '..' segment"
            )
    return tuple(str(item) for item in value)


def _flag(value: object, source: str, key: str = "full_tree_size_gate") -> bool:
    """``quality.<key>``, which must be a real boolean."""
    if not isinstance(value, bool):
        raise KnobError(f"{source}: `quality.{key}` must be true or false; got {value!r}")
    return value


def _patch_policy(raw: dict[object, object], source: str) -> PatchRatchetPolicy:
    enabled = _flag(raw.get("private_patch_ratchet", True), source, key="private_patch_ratchet")
    prefixes = _prefixes(raw.get("private_patch_exempt_paths", []), source, key="private_patch_exempt_paths")
    return PatchRatchetPolicy(enabled, prefixes)


@dataclass(frozen=True)
class DocCitationPolicy:
    """``check_doc_citations.py``'s knobs: the mode and the surfaces whose citations it reads."""

    mode: str = "added"
    surfaces: tuple[str, ...] = DEFAULT_DOC_CITATION_SURFACES


def _doc_mode(value: object, source: str) -> str:
    """``quality.doc_citations``. YAML reads a bare ``off`` as the boolean false, so that spelling means off."""
    if value is False:
        return "off"
    if not isinstance(value, str) or value not in DOC_CITATION_MODES:
        modes = ", ".join(DOC_CITATION_MODES)
        raise KnobError(f"{source}: `quality.doc_citations` must be one of {modes}; got {value!r}")
    return value


def _doc_surfaces(value: object, source: str) -> tuple[str, ...]:
    """``quality.doc_citation_surfaces``: a non-empty list of repo-relative ``.md`` paths or ``*`` patterns."""
    if not isinstance(value, list) or not value:
        raise KnobError(
            f"{source}: `quality.doc_citation_surfaces` must be a non-empty list (set `doc_citations: off` to "
            f"disable the check); got {value!r}"
        )
    for item in value:
        if not canonical_prefix(item) or str(item).endswith("/") or not str(item).endswith(".md"):
            raise KnobError(
                f"{source}: `quality.doc_citation_surfaces` entry {item!r} must be a repo-relative path ending in "
                "'.md' (a '*' matches within one path segment), with no leading '/', no '.' or '..' segment"
            )
    return tuple(str(item) for item in value)


def _doc_policy(raw: dict[object, object], source: str) -> DocCitationPolicy:
    surfaces = raw.get("doc_citation_surfaces", list(DEFAULT_DOC_CITATION_SURFACES))
    return DocCitationPolicy(_doc_mode(raw.get("doc_citations", "added"), source), _doc_surfaces(surfaces, source))


def _followup_flag(raw: dict[object, object], source: str) -> bool:
    return _flag(raw.get("followup_closes_tracker", True), source, key="followup_closes_tracker")


def canonical_prefix(value: object) -> bool:
    """A repo-relative ``dir/`` prefix or exact file path: not absolute, no ``.``/``..``/empty segment, no stray
    whitespace. An entry ending in ``/`` exempts everything under that directory; any other entry exempts
    exactly that one file (operator decision on #2348: single-file-pinned and trusted-copied files)."""
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    if value != value.strip() or "\n" in value or "\x00" in value:
        return False
    body = value[:-1] if value.endswith("/") else value
    return all(part not in ("", ".", "..") for part in body.split("/"))


def parse_block(raw: object, source: str) -> SizeCapPolicy:
    """Validate the ``quality`` mapping itself; ``None`` means absent."""
    if raw is None:
        return SizeCapPolicy()
    if not isinstance(raw, dict):
        raise KnobError(f"{source}: `quality` must be a mapping; got {type(raw).__name__}")
    unknown = sorted(str(key) for key in raw if key not in QUALITY_KEYS)
    if unknown:
        allowed = ", ".join(QUALITY_KEYS)
        raise KnobError(f"{source}: `quality` has unknown keys: {', '.join(unknown)}. Allowed: {allowed}")
    enabled, cap = _cap(raw.get("function_size_cap", MAX_FUNCTION_EXECUTABLE_LINES), source)
    prefixes = _prefixes(raw.get("size_cap_exempt_paths", []), source)
    full_tree = _flag(raw.get("full_tree_size_gate", False), source)
    crossing = _flag(raw.get("file_cap_crossing", True), source, key="file_cap_crossing")
    _flag(raw.get("size_merge_gate", True), source, key="size_merge_gate")  # read by size_merge_gate.py at a merge
    _patch_policy(raw, source)  # validated here too, so a malformed ratchet knob fails the size-cap gate alike
    _doc_policy(raw, source)  # likewise the citation knobs
    _followup_flag(raw, source)  # and the follow-up tracker knob
    _static_gates(raw.get("static_gates", []), source)  # and the static gate list
    _hot_ledger(raw, source)  # and the hot-test-modules ledger path
    return SizeCapPolicy(enabled, cap, prefixes, full_tree, crossing, _regrowth(raw, source))


def _regrowth(raw: dict[object, object], source: str) -> RegrowthPolicy:
    try:
        return parse_regrowth(raw, canonical_prefix)
    except ValueError as error:
        raise KnobError(f"{source}: {error}") from error


def _quality_block(config_text: str, source: str) -> object:
    """The raw ``quality`` value a ``.hstack.yaml`` text declares; ``None`` when there is none."""
    if not config_text.strip():
        return None
    loaded = _safe_load(config_text, source)
    if loaded is None:
        return None
    if not isinstance(loaded, dict):
        raise KnobError(f"{source}: top level must be a mapping; got {type(loaded).__name__}")
    if "quality" in loaded and loaded["quality"] is None:
        raise KnobError(f"{source}: `quality:` is present but empty; remove it or set a knob under it")
    return loaded.get("quality")


def policy_from_config_text(config_text: str, source: str) -> SizeCapPolicy:
    """The size-cap policy a ``.hstack.yaml`` text declares; empty text means the defaults."""
    return parse_block(_quality_block(config_text, source), source)


def patch_policy_from_config_text(config_text: str, source: str) -> PatchRatchetPolicy:
    """The private-patch ratchet policy a ``.hstack.yaml`` text declares, the whole block validated first."""
    raw = _quality_block(config_text, source)
    parse_block(raw, source)
    return _patch_policy(raw, source) if isinstance(raw, dict) else PatchRatchetPolicy()


def doc_policy_from_config_text(config_text: str, source: str) -> DocCitationPolicy:
    """The doc-citation policy a ``.hstack.yaml`` text declares, the whole block validated first."""
    raw = _quality_block(config_text, source)
    parse_block(raw, source)
    return _doc_policy(raw, source) if isinstance(raw, dict) else DocCitationPolicy()


def followup_enabled_from_config_text(config_text: str, source: str) -> bool:
    """Is ``quality.followup_closes_tracker`` on (default true)? The whole block is validated first."""
    raw = _quality_block(config_text, source)
    parse_block(raw, source)
    return _followup_flag(raw, source) if isinstance(raw, dict) else True


@dataclass(frozen=True)
class StaticGate:
    """One ``quality.static_gates`` entry: the gate's name, its ``scripts/`` path and its arguments."""

    name: str
    script: str
    args: tuple[str, ...] = ()


STATIC_GATE_KEYS = ("name", "script", "args")
STATIC_GATE_SUFFIXES = (".py", ".sh")
STATIC_GATE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _static_gate(item: object, source: str) -> StaticGate:
    """Validate one ``quality.static_gates`` entry."""
    where = f"{source}: `quality.static_gates` entry {item!r}"
    if not isinstance(item, dict) or any(key not in STATIC_GATE_KEYS for key in item):
        raise KnobError(f"{where} must be a mapping with only the keys {', '.join(STATIC_GATE_KEYS)}")
    name, script, args = item.get("name"), item.get("script"), item.get("args", [])
    if not isinstance(name, str) or not STATIC_GATE_NAME_RE.fullmatch(name):
        raise KnobError(f"{where}: `name` must match {STATIC_GATE_NAME_RE.pattern}")
    if not static_gate_script_ok(script):
        raise KnobError(f"{where}: `script` must be a repo-relative path under scripts/ ending in .py or .sh")
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise KnobError(f"{where}: `args` must be a list of strings")
    return StaticGate(name, str(script), tuple(args))


def static_gate_script_ok(value: object) -> bool:
    """A ``scripts/<...>.py`` or ``.sh`` file in the canonical path shape: the launcher extracts only ``scripts/``."""
    return canonical_prefix(value) and str(value).startswith("scripts/") and str(value).endswith(STATIC_GATE_SUFFIXES)


def _static_gates(value: object, source: str) -> tuple[StaticGate, ...]:
    """``quality.static_gates``: a list of entries with distinct names."""
    if not isinstance(value, list):
        raise KnobError(f"{source}: `quality.static_gates` must be a list; got {type(value).__name__}")
    gates = tuple(_static_gate(item, source) for item in value)
    names = [gate.name for gate in gates]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise KnobError(f"{source}: `quality.static_gates` names repeat: {', '.join(repeated)}")
    return gates


def static_gates_from_config_text(config_text: str, source: str) -> tuple[StaticGate, ...]:
    """The static gates a ``.hstack.yaml`` text declares (none by default), the whole block validated first."""
    raw = _quality_block(config_text, source)
    parse_block(raw, source)
    return _static_gates(raw.get("static_gates", []), source) if isinstance(raw, dict) else ()


#: The knob naming the hot-test-modules ledger (hstack#4669); unset means the check is off.
HOT_LEDGER_KEY = "hot_test_modules_ledger"


def hot_ledger_path_ok(value: object) -> bool:
    """A repo-relative ``.json`` FILE path in the canonical shape (no ``..``, not absolute, not a directory)."""
    return canonical_prefix(value) and not str(value).endswith("/") and str(value).endswith(".json")


def _hot_ledger(raw: dict[object, object], source: str) -> str | None:
    """``quality.hot_test_modules_ledger``: ``None`` when the key is absent, else a validated path."""
    if HOT_LEDGER_KEY not in raw:
        return None
    value = raw[HOT_LEDGER_KEY]
    if not hot_ledger_path_ok(value):
        raise KnobError(
            f"{source}: `quality.{HOT_LEDGER_KEY}` must be a repo-relative path to a .json file; got {value!r}. "
            "Remove the key to turn the check off."
        )
    return str(value)


def hot_ledger_from_config_text(config_text: str, source: str) -> str | None:
    """The hot-test-modules ledger a ``.hstack.yaml`` text names (``None``: off), the whole block validated first."""
    raw = _quality_block(config_text, source)
    parse_block(raw, source)
    return _hot_ledger(raw, source) if isinstance(raw, dict) else None
