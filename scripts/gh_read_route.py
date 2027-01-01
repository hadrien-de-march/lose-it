"""A project's own way to read GitHub, for the deferral tools: ``review.medium_trackers.gh_route`` of ``.hstack.yaml``.

The setting names a script of the project (``gh_route: my_route`` is ``scripts/my_route.py``) with one function::

    def enable(environ: MutableMapping[str, str]) -> str

A tool calls it once, before its first GitHub call, with its own environment. The script may put another ``gh`` first on
``PATH``, one that answers issue reads over REST for example, and returns one line for the log. Without the setting
nothing is loaded. A script that is missing or fails stops the tool: it would otherwise read GitHub another way than the
project declared. The setting and the script come from the checkout the tool stands in, like the tool itself.

Guard tests: tests/test_gh_read_route.py
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from _deferral_theme_map import KEY, ThemeMapError, read_policy  # noqa: E402 -- sys.path bootstrap


class GhRouteError(RuntimeError):
    """The declared script cannot be used; the message names it."""


def _config(scripts: Path) -> Path | None:
    """The checkout's ``.hstack.yaml``: beside ``scripts/``, or one folder up in hstack, whose own ``scripts/`` links to
    ``templates/scripts/``; None when there is none."""
    root, name = scripts.parent, Path(__file__).name
    link = root.parent / "scripts" / name
    if root.name == "templates" and link.is_symlink() and link.resolve() == (scripts / name).resolve():
        root = root.parent
    config = root / ".hstack.yaml"
    return config if config.is_file() else None


def declared(config: Path) -> str:
    """The script that *config* names; empty when it names none."""
    try:
        text = config.read_text(encoding="utf-8")
        return read_policy("this checkout", show_base=lambda _ref: text).gh_route
    except (OSError, UnicodeDecodeError, ThemeMapError) as exc:
        raise GhRouteError(f"cannot read {KEY}.gh_route in {config}: {exc}") from exc


def enable(tool: str, scripts: Path = SCRIPTS) -> None:
    """Hand this process's environment to the declared script and print its line for *tool* on stderr."""
    config = _config(scripts)
    name = declared(config) if config is not None else ""
    if config is None or not name:
        return
    path = config.parent / "scripts" / f"{name}.py"
    if not path.is_file():
        raise GhRouteError(f"{KEY}.gh_route names {name!r}, but there is no {path}")
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    try:
        module = importlib.import_module(name)
        if Path(str(module.__file__)).resolve() != path.resolve():
            raise ImportError(f"Python knows another module of that name: {module.__file__}")
        said = module.enable(os.environ)
    except (Exception, SystemExit) as exc:  # a script that ends the process must not choose the tool's exit code
        raise GhRouteError(f"{KEY}.gh_route: {path} failed: {type(exc).__name__}: {exc}") from exc
    print(f"{tool}: {said}", file=sys.stderr)
