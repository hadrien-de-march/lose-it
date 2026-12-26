"""``quality.unused_names`` of ``.hstack.yaml``: what ``unused_names.py`` does with a name a change leaves unused.

::

    quality:
      unused_names:
        mode: warn                               # fail (the push is refused), warn (printed, it goes on) or off
        exempt_paths: [coordination/, research/]  # folders and files whose names are not judged
        not_readers: []                          # folders and files that name code without using it, such as a test map

``hstack.unused_name_knobs`` applies the same rules when hstack loads the file; a test feeds both.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import KnobError, _safe_load, canonical_prefix  # noqa: E402 — bootstrap comes first

KEY = "quality.unused_names"
FAIL, WARN, OFF = "fail", "warn", "off"
MODES = (FAIL, WARN, OFF)
BLOCK_KEYS = ("mode", "exempt_paths", "not_readers")
DEFAULT_EXEMPT_PATHS = ("coordination/", "research/")


@dataclass(frozen=True)
class UnusedNamesPolicy:
    """The validated block."""

    mode: str = WARN
    exempt_paths: tuple[str, ...] = DEFAULT_EXEMPT_PATHS
    not_readers: tuple[str, ...] = ()


def _paths(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise KnobError(f"{where} must be a list; got {value!r}")
    for item in value:
        if not canonical_prefix(item):
            raise KnobError(f"{where} entry {item!r} must be a repo-relative `dir/` prefix or an exact file path")
    return tuple(str(item) for item in value)


def policy_from_config_text(config_text: str, source: str) -> UnusedNamesPolicy:
    """The policy ``config_text`` declares; no config, no ``quality`` block or no key means the defaults."""
    raw = _safe_load(config_text, source) if config_text.strip() else None
    quality = raw.get("quality") if isinstance(raw, dict) else None
    block = quality.get("unused_names") if isinstance(quality, dict) else None
    if block is None:
        return UnusedNamesPolicy()
    where = f"{source}: {KEY}"
    if not isinstance(block, dict) or any(key not in BLOCK_KEYS for key in block):
        raise KnobError(f"{where} must be a mapping with only the keys {', '.join(BLOCK_KEYS)}; got {block!r}")
    mode = block.get("mode", WARN)
    if mode is False:  # YAML reads a bare `off` as false
        mode = OFF
    if not isinstance(mode, str) or mode not in MODES:
        raise KnobError(f"{where}.mode must be one of {', '.join(MODES)}; got {mode!r}")
    exempt = block.get("exempt_paths", list(DEFAULT_EXEMPT_PATHS))
    return UnusedNamesPolicy(mode, _paths(exempt, f"{where}.exempt_paths"),
                             _paths(block.get("not_readers", []), f"{where}.not_readers"))
