"""Read ``quality.added_line_rules`` of ``.hstack.yaml``: what ``check_added_lines.py`` judges, and how hard.

The block (every key optional; these are the defaults):

    quality:
      added_line_rules:
        silent_failure: warn       # fail | warn | off: a failure nothing reports (added_line_silent_failure.py)
        partial_write: warn        # fail | warn | off: a non-atomic write of shared state (added_line_partial_write.py)
        stale_input: warn          # fail | warn | off: a snapshot read with no age check (added_line_stale_input.py)
        load_time_clock: warn      # fail | warn | off: a test file that reads the clock while it loads
                                   # (added_line_load_time_clock.py)
        paths: [scripts/, backend/scripts/]   # the files read: `dir/` prefixes or exact paths
        exempt_paths: []           # same shape: read by no rule
        shared_roots: [.hstack]    # folder names (`~/.hstack`) whose files several processes read and write

``load_time_clock`` reads the changed test files wherever they are, the other rules those under ``paths``.

``paths`` is ordered: when two changed files hold the same text (a generated copy), only the one under the earlier
entry is judged. The gate reads the block from the BASE revision, so a change cannot relax its own gate.

``hstack.added_line_knobs`` validates the same block when hstack loads the config; ``tests/test_added_line_knobs.py``
feeds both parsers the same inputs and requires the same verdicts.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import KnobError, _safe_load, canonical_prefix

KEY = "quality.added_line_rules"
SILENT_FAILURE, PARTIAL_WRITE, STALE_INPUT = "silent_failure", "partial_write", "stale_input"
LOAD_TIME_CLOCK = "load_time_clock"
RULES = (SILENT_FAILURE, PARTIAL_WRITE, STALE_INPUT, LOAD_TIME_CLOCK)
FAIL, WARN, OFF = "fail", "warn", "off"
MODES = (FAIL, WARN, OFF)
BLOCK_KEYS = (*RULES, "paths", "exempt_paths", "shared_roots")
DEFAULT_MODES = dict.fromkeys(RULES, WARN)
DEFAULT_PATHS = ("scripts/", "backend/scripts/")
DEFAULT_SHARED_ROOTS = (".hstack",)
#: One folder name, never a path: it is looked for as a segment of the written path.
SHARED_ROOT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@dataclass(frozen=True)
class AddedLinePolicy:
    """The validated block."""

    modes: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_MODES))
    paths: tuple[str, ...] = DEFAULT_PATHS
    exempt_paths: tuple[str, ...] = ()
    shared_roots: tuple[str, ...] = DEFAULT_SHARED_ROOTS

    def active(self) -> tuple[str, ...]:
        return tuple(rule for rule in RULES if self.modes[rule] != OFF)


def _mode(value: object, where: str) -> str:
    if value is False:  # YAML reads a bare `off` as false
        return OFF
    if not isinstance(value, str) or value not in MODES:
        raise KnobError(f"{where} must be one of {', '.join(MODES)}; got {value!r}")
    return value


def _paths(value: object, where: str, *, empty_ok: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not (value or empty_ok):
        raise KnobError(f"{where} must be a {'' if empty_ok else 'non-empty '}list; got {value!r}")
    for item in value:
        if not canonical_prefix(item):
            raise KnobError(f"{where} entry {item!r} must be a repo-relative `dir/` prefix or an exact file path")
    return tuple(str(item) for item in value)


def _roots(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise KnobError(f"{where} must be a list; got {value!r}")
    for item in value:
        if not isinstance(item, str) or not SHARED_ROOT_RE.fullmatch(item) or item in (".", ".."):
            raise KnobError(f"{where} entry {item!r} must be one folder name, such as `.hstack`")
    return tuple(str(item) for item in value)


def policy_from_config_text(config_text: str, source: str) -> AddedLinePolicy:
    """The policy ``config_text`` declares; no config, no ``quality`` block or no key means the defaults."""
    raw = _safe_load(config_text, source) if config_text.strip() else None
    quality = raw.get("quality") if isinstance(raw, dict) else None
    block = quality.get("added_line_rules") if isinstance(quality, dict) else None
    if block is None:
        return AddedLinePolicy()
    where = f"{source}: {KEY}"
    if not isinstance(block, dict) or any(key not in BLOCK_KEYS for key in block):
        raise KnobError(f"{where} must be a mapping with only the keys {', '.join(BLOCK_KEYS)}; got {block!r}")
    return AddedLinePolicy(
        {rule: _mode(block.get(rule, DEFAULT_MODES[rule]), f"{where}.{rule}") for rule in RULES},
        _paths(block.get("paths", list(DEFAULT_PATHS)), f"{where}.paths", empty_ok=False),
        _paths(block.get("exempt_paths", []), f"{where}.exempt_paths", empty_ok=True),
        _roots(block.get("shared_roots", list(DEFAULT_SHARED_ROOTS)), f"{where}.shared_roots"),
    )
