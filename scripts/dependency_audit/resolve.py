"""The exact versions of requirement lines that state none: what a fresh install would take today.

``uv pip compile`` resolves them in a temporary folder and installs nothing. ``--no-build`` keeps it from running the
build script of any package; a package that has no wheel is then named, and the rest is still resolved. The result can
be newer than what a running service has installed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .model import PYPI, Inventory, Package, canonical_name
from .python import PUBLIC_INDEXES, Wanted, requirement_name

_SECONDS = 300
_PINNED = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;]+)")
#: The uv settings that say where uv keeps its files and how it reaches the network. Every other one can change the
#: answer: another settings file, a constraint, an older date, a second index.
_KEPT_SETTINGS = frozenset({"UV_CACHE_DIR", "UV_NO_CACHE", "UV_PYTHON_INSTALL_DIR", "UV_HTTP_TIMEOUT", "UV_NATIVE_TLS",
                            "UV_SYSTEM_CERTS"})
_NO_UV = "needs `uv` to resolve its versions, and this machine has none (pip install uv)"

_NEEDS_WHEEL = re.compile(r"Wheels are required for `([^`]+)`")


@dataclass(frozen=True)
class Answer:
    """What one wanted set resolves to: ``(name, version)`` pairs, and what is missing from them, if anything."""

    pins: tuple[tuple[str, str], ...] = ()
    problem: str = ""


#: One wanted set to its answer; tests pass a stub.
Resolver = Callable[[Wanted], Answer]


def uv_command() -> list[str]:
    """How to run uv here: on PATH, or as a module of this Python; empty when it is neither."""
    path = shutil.which("uv")
    if path:
        return [path]
    return [sys.executable, "-m", "uv"] if importlib.util.find_spec("uv") else []


def uv_resolve(wanted: Wanted) -> Answer:
    """The versions uv picks for one set of requirement lines, for every platform the project runs on."""
    uv = uv_command()
    if not uv:
        return Answer(problem=_NO_UV)
    asked = {requirement_name(line) for line in wanted.lines}
    without: set[str] = set()
    while True:
        code, out, said = _compile(uv, wanted, without)
        if code == 0:
            pins = tuple((canonical_name(name), version) for name, version in _PINNED.findall(out))
            missing = f"{', '.join(sorted(without))}: no wheel, so neither it nor what it needs was resolved"
            return Answer(pins, missing if without else "")
        # Only a package that another one brings in can be set aside: without a named one, the set is another set.
        more = {canonical_name(name) for name in _NEEDS_WHEEL.findall(said)} - asked - without
        if not more:
            return Answer(problem=f"uv exit {code}: {said[-400:]}")
        without |= more


def _compile(uv: list[str], wanted: Wanted, without: set[str]) -> tuple[int, str, str]:
    """One ``uv pip compile``: its exit code, its pins and what it said."""
    with tempfile.TemporaryDirectory(prefix="dependency-audit-") as folder:
        source = Path(folder) / "wanted.in"
        source.write_text("\n".join(wanted.lines) + "\n", encoding="utf-8")
        # An override whose marker never holds takes the package out of the resolution.
        override = Path(folder) / "without.txt"
        override.write_text("".join(f'{name} ; python_version < "0"\n' for name in sorted(without)), encoding="utf-8")
        settings, own = _settings(folder, wanted.environments)
        command = [*uv, "pip", "compile", *settings, "--universal", "--python-version", wanted.python, "--no-build",
                   "--no-header", "--no-annotate", "--default-index", PUBLIC_INDEXES[0], "--override", str(override),
                   str(source)]
        env = {key: value for key, value in os.environ.items()
               if key in _KEPT_SETTINGS or not key.startswith(("UV_", "PIP_"))}
        env |= {"UV_PYTHON_DOWNLOADS": "never", "NO_COLOR": "1", **own}
        try:
            done = subprocess.run(command, cwd=folder, env=env, capture_output=True, text=True, timeout=_SECONDS,
                                  check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, "", f"uv did not finish: {type(exc).__name__}"
    return done.returncode, done.stdout, " ".join(done.stderr.replace(folder, "").split())


def _settings(folder: str, environments: list[str]) -> tuple[list[str], dict[str, str]]:
    """The options and variables that keep this machine's uv settings out, and the project's own systems in.

    uv reads ``environments`` from a project file only, which ``--no-config`` would hide too. An empty settings file in
    the folder then stands for the user's and the system's.
    """
    if not environments:
        return ["--no-config"], {}
    # A JSON list of strings is a TOML array.
    project = f"[tool.uv]\nenvironments = {json.dumps(environments)}\n"
    Path(folder, "pyproject.toml").write_text(project, encoding="utf-8")
    Path(folder, "uv").mkdir()
    Path(folder, "uv", "uv.toml").touch()
    return [], {"XDG_CONFIG_HOME": folder, "XDG_CONFIG_DIRS": folder}


def resolve(sets: list[Wanted], resolver: Resolver = uv_resolve) -> Inventory:
    """The packages of every set; one that does not resolve is named, never skipped."""
    found = Inventory()
    merged: dict[tuple[str, str, str], tuple[bool, bool]] = {}
    for wanted in sets:
        answer = resolver(wanted)
        problem = answer.problem or ("" if answer.pins else "the resolver named no package")
        if problem:
            where = f"[{wanted.label}] " if wanted.label else ""
            found.unresolved.append((wanted.manifest, f"{where}{problem}"))
        direct = {requirement_name(line) for line in wanted.lines}
        for name, version in answer.pins:
            key = (wanted.manifest, name, version)
            was_direct, was_runtime = merged.get(key, (False, False))
            merged[key] = (was_direct or name in direct, was_runtime or wanted.runtime)
    found.packages = [Package(PYPI, name, version, manifest, direct, runtime)
                      for (manifest, name, version), (direct, runtime) in sorted(merged.items())]
    return found
