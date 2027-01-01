"""The files the Main CI policy lives in, as ``main_ci_policy`` uses them.

Two questions: which paths of the checkout decide what the policy is (every link followed to it counts), and where an
interpreter without PyYAML reads it. ``hstack sync`` renders the few settings the gates need into
``main_ci_gate_policy.json`` beside this file, in the shape of ``.hstack.yaml``, so the same checks read both.

Guard tests: tests/test_main_ci/test_main_ci_policy.py and tests/test_main_ci/test_main_ci_gate_settings.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

#: Rendered from ``.hstack.yaml`` by ``hstack sync``.
COPY_NAME = "main_ci_gate_policy.json"
#: What `hstack sync` always writes under ``main_ci``. An absent one would read as its default, which can skip a test.
SETTINGS = ("docs_inert_paths", "docs_read_file", "gated_legs", "mode_select")


def rendered_copy(config_path: Path, scripts: Path) -> dict[object, object]:
    """The gates' settings of ``config_path`` from the copy in ``scripts``; a ValueError or OSError says why not."""

    copy, own = scripts / COPY_NAME, scripts.parent / ".hstack.yaml"
    if not config_path.samefile(own):
        raise ValueError(f"{copy} holds the settings of {own}, not of this file")
    try:
        loaded: object = json.loads(copy.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{copy}: {exc}") from exc
    block = loaded.get("main_ci") if isinstance(loaded, dict) else None
    if not isinstance(loaded, dict) or not isinstance(block, dict):
        raise ValueError(f"{copy} is not the object that `hstack sync` renders")
    if missing := [name for name in SETTINGS if name not in block]:
        raise ValueError(f"{copy} lacks `main_ci` {', '.join(missing)}, which `hstack sync` always renders")
    print(f"main_ci_policy: {sys.executable} has no PyYAML: the settings are read from {copy}", file=sys.stderr)
    return loaded


#: The kernel's own bound on symlink hops before ELOOP (SYMLOOP_MAX on Linux).
_SYMLINK_HOP_LIMIT = 40


def resolution_chain(path: Path) -> list[Path]:
    """Every path the kernel visits to open ``path``: each symlink it follows, then the file.

    Walked one component at a time, exactly as path resolution does, so a
    symlink in ANY position — the leaf, a directory, a link inside another
    link's target — is recorded before it is followed. There is no position left
    for a retargeted link to hide in.
    """

    visited: list[Path] = []
    absolute = path.absolute()
    current = Path(absolute.anchor)
    pending = list(absolute.parts[1:])
    hops = 0
    while pending and hops <= _SYMLINK_HOP_LIMIT:
        part = pending.pop(0)
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        if not candidate.is_symlink():
            current = candidate
            continue
        hops += 1
        visited.append(candidate)
        target = Path(os.readlink(candidate))
        current = Path(target.anchor) if target.is_absolute() else current
        pending = list(target.parts[1:] if target.is_absolute() else target.parts) + pending
    visited.append(current)
    return visited


def config_relpaths(config_path: Path, repo_root: Path) -> frozenset[str]:
    """Every checkout path that decides which bytes the policy is.

    Each symlink followed to reach it, and the file itself. A path outside the
    checkout is in no diff and is left out.
    """

    root = repo_root.resolve()
    found: set[str] = set()
    for visited in resolution_chain(config_path):
        try:
            found.add(visited.relative_to(root).as_posix())
        except ValueError:
            continue
    return frozenset(found)
