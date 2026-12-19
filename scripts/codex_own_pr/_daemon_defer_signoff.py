# Source part of ``_daemon_orchestrate_defer``: the Markdown grammar borrowed from operator_signoff.py, loaded
# from the synced sibling.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_orchestrate_defer import logger

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# The private name the synced sibling is registered under (round-63 review of
# hstack#1566): the plain name belongs to whatever the consumer imported.
_SIGNOFF_MODULE_NAME = "codex_own_pr._operator_signoff_grammar"
# What a module must carry to BE the sign-off scanner for this package.
_SIGNOFF_REQUIRED_ATTRIBUTES = ("_CODE_SPAN_PATTERN", "_PARAGRAPH_INTERRUPT_BODY")


def _import_operator_signoff() -> ModuleType:
    """``operator_signoff`` -- the Markdown grammar this module shares with the sign-off scanner.

    Loaded from the SYNCED SIBLING first: ``hstack sync`` lays the script out
    beside this package (``scripts/operator_signoff.py`` next to
    ``scripts/codex_own_pr/``), and that path is the one this package is
    versioned with. An ambient ``import operator_signoff`` was tried first
    until round 62: the daemon runs with the CONSUMING repository as its
    working directory, so an unrelated top-level ``operator_signoff.py`` there
    shadows the synced script and the tracker grammar would be built from a
    stranger's file (round-62 review of hstack#1566). The ambient import is
    now only the fallback for a layout that has no sibling, and a module that
    answers neither is refused NAMING the path and the sync group.

    The sibling is registered under a PRIVATE module name, never the plain
    ``operator_signoff``: a consumer that imported an unrelated module of that
    name first would otherwise be handed to us by the ``sys.modules`` cache --
    the very shadowing this loader exists to prevent -- and registering ours
    under the shared name would clobber theirs (round-63 review of
    hstack#1566). Only that private entry is reused across imports.
    """
    cached = sys.modules.get(_SIGNOFF_MODULE_NAME)
    if cached is not None:
        return cached
    sibling = Path(__file__).resolve().parent.parent / "operator_signoff.py"
    if sibling.is_file():
        return _load_module_from_path(_SIGNOFF_MODULE_NAME, sibling)
    return _ambient_operator_signoff(sibling)


def _ambient_operator_signoff(sibling: Path) -> ModuleType:
    """The importable ``operator_signoff`` -- the fallback when the synced ``sibling`` is missing."""
    try:
        import operator_signoff
    except ModuleNotFoundError as exc:
        raise ImportError(
            f"operator_signoff.py is not at its synced location {sibling} and is not importable; "
            "the codex_own_pr package shares its Markdown grammar with that script -- sync the "
            "scripts group (hstack sync) so both are present"
        ) from exc
    # The synced sibling is missing, so this is an INCOMPLETE layout: say so,
    # and prove the module that answered carries the grammar this package
    # borrows before building the identity regexes from it (round-68 review of
    # hstack#1566 -- a silent fallback could build them from unrelated code).
    logger.warning(
        "orchestrate-defer: %s is missing (incomplete sync of the scripts group); falling back to the "
        "importable operator_signoff at %s",
        sibling, getattr(operator_signoff, "__file__", "<unknown location>"),
    )
    missing = [
        name for name in _SIGNOFF_REQUIRED_ATTRIBUTES if not isinstance(getattr(operator_signoff, name, None), str)
    ]
    if missing:
        raise ImportError(
            f"the operator_signoff module at {getattr(operator_signoff, '__file__', '<unknown location>')} "
            f"does not carry {', '.join(missing)}, so it is not the sign-off scanner this package shares its "
            f"Markdown grammar with; the synced sibling {sibling} is missing -- sync the scripts group"
        )
    return operator_signoff


def _load_module_from_path(name: str, path: Path) -> ModuleType:
    """Execute ``path`` as module ``name``, registered before execution."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} could not be loaded as a module")
    module = importlib.util.module_from_spec(spec)
    # Registered BEFORE execution: dataclasses and typing resolve a module's
    # annotations through ``sys.modules[__name__]`` while its body runs. A
    # failure therefore has to REMOVE it again: a half-executed module left
    # cached is what a retrying caller would be handed, and its grammar
    # attributes are bound early enough to look complete (round-70 review of
    # hstack#1566).
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


_signoff = _import_operator_signoff()
# The two grammar strings this module borrows, typed at the boundary: the
# module is loaded dynamically, so its attributes are ``Any`` to a type
# checker and a pattern compiled from them would make every ``.sub`` return
# ``Any`` (round-60 review of hstack#1566, strict mypy ``no-any-return``).
_SIGNOFF_CODE_SPAN_PATTERN: str = str(_signoff._CODE_SPAN_PATTERN)
_SIGNOFF_PARAGRAPH_INTERRUPT_BODY: str = str(_signoff._PARAGRAPH_INTERRUPT_BODY)
