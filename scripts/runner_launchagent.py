#!/usr/bin/env python3
"""Configure and inspect GitHub Actions runner LaunchAgents.

The mutating ``apply`` command is an implementation detail of
``runner-maintain.sh``.  That wrapper proves the runner is drained before it
changes or reloads a service.  ``health`` is deliberately read-only: it
reports plist, launchd, Listener, and Worker state but never starts, stops, or
signals a process.
"""

from __future__ import annotations

import argparse  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import plistlib  # noqa: F401
import re  # noqa: F401
import stat  # noqa: F401
import subprocess  # noqa: F401
import sys
import tempfile  # noqa: F401
from pathlib import Path
from types import ModuleType
from typing import NamedTuple, cast  # noqa: F401
from xml.parsers.expat import ExpatError  # noqa: F401


class _HostGlobals:
    """This script's globals, read at call time: what the moved code saw as its own globals before the split.

    A name missing here falls back to builtins, exactly as a module-global lookup does. Built from
    ``globals()`` rather than ``sys.modules[__name__]`` so a script loaded without a ``sys.modules`` entry
    (``spec.loader.exec_module`` alone) still works."""

    __slots__ = ("_namespace",)

    def __init__(self, namespace: dict[str, object]) -> None:
        self._namespace = namespace

    def __getattr__(self, name: str) -> object:
        try:
            return self._namespace[name]
        except KeyError:
            import builtins

            try:
                return getattr(builtins, name)
            except AttributeError:
                raise AttributeError(f"{self._namespace.get('__name__')!r} has no attribute {name!r}") from None


def _load_split_part(stem: str, earlier: dict[str, object]) -> ModuleType:
    """Load ONE private copy of the sibling part ``stem`` for THIS ``runner_launchagent`` instance (#1489 size cap).

    Tests load this script by path, several times and under different names, and patch names on the copy
    they loaded. A cached bare-name import would bind every instance to the first one, so each instance
    loads its own parts, tells them which instance they belong to (``_HOST``), and hands them the names
    of the parts loaded before them."""
    import importlib.util as _importlib_util

    host = _HostGlobals(globals())
    spec = _importlib_util.spec_from_file_location(f"{__name__}.{stem}", Path(__file__).with_name(f"{stem}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"runner_launchagent: cannot load sibling part {stem}.py next to {__file__}")
    part = _importlib_util.module_from_spec(spec)
    part.__dict__.update(earlier)
    part.__dict__["_HOST"] = host
    # Registered first, like any import: dataclasses look the defining module up while it executes.
    sys.modules[spec.name] = part
    spec.loader.exec_module(part)
    return part


def _moved_names(part: ModuleType) -> dict[str, object]:
    """The names ``part`` defines for this script (its ``__all_moved__``), by name."""
    return {name: getattr(part, name) for name in part.__all_moved__}


_SPLIT_EARLIER: dict[str, object] = {}
_runner_launchagent_part01_part = _load_split_part("runner_launchagent_part01", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part01_part))
RunnerLaunchAgentError = _runner_launchagent_part01_part.RunnerLaunchAgentError
_runner_launchagent_part02_part = _load_split_part("runner_launchagent_part02", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part02_part))
_runner_launchagent_part03_part = _load_split_part("runner_launchagent_part03", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part03_part))
_runner_launchagent_part04_part = _load_split_part("runner_launchagent_part04", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part04_part))
_runner_launchagent_part05_part = _load_split_part("runner_launchagent_part05", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part05_part))
_runner_launchagent_part06_part = _load_split_part("runner_launchagent_part06", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part06_part))
_runner_launchagent_part07_part = _load_split_part("runner_launchagent_part07", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part07_part))
_runner_launchagent_part08_part = _load_split_part("runner_launchagent_part08", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part08_part))
_parser = _runner_launchagent_part08_part._parser
_runner_launchagent_part09_part = _load_split_part("runner_launchagent_part09", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part09_part))
_run_apply = _runner_launchagent_part09_part._run_apply
_run_health = _runner_launchagent_part09_part._run_health
_run_verify = _runner_launchagent_part09_part._run_verify
_run_verify_identity = _runner_launchagent_part09_part._run_verify_identity
_runner_launchagent_part10_part = _load_split_part("runner_launchagent_part10", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_runner_launchagent_part10_part))
_PASSES = {
    "verify-identities": _runner_launchagent_part10_part._run_verify_identities,
    "verify-loaded": _runner_launchagent_part10_part._run_verify_loaded,
    "verify-snapshot": _runner_launchagent_part10_part._run_verify_snapshot,
}
# Every moved name is bound back here, so callers and tests keep using this module's attributes.
globals().update({name: value for name, value in _SPLIT_EARLIER.items() if name not in globals()})


# ---------------------------------------------------------------------------
# Which plists an ownership scan considers (hstack#1537, option 3)
#
# The scan below used to demand a PROOF of foreignness from every plist under
# ``~/Library/LaunchAgents``. No such proof exists for an ordinary third-party
# agent (see the next section), so Homebrew PostgreSQL, Dropbox, Ollama and
# friends all came back ownership-UNKNOWN and runner self-heal refused on any
# real developer host unless the operator hand-listed each one.
#
# The operator decided (2026-09-26) to SCOPE the scan instead. A plist is in
# scope when its Label starts with ``actions.runner.`` or when ANY string
# anywhere in the parsed plist -- keys, values, nested ``EnvironmentVariables``,
# log paths, ``<data>`` blobs -- mentions a runner root or ``runsvc.sh``.
# Everything else is out of scope by construction and reported as such (exit 6),
# never as proven foreign.
#
# "A runner root" is this runner's root plus every SIBLING directory that
# carries a runner marker. ``runner-maintain.sh`` builds each root as
# ``$RUNNERS_ROOT/<name>``, so the siblings of the candidate root ARE the
# configured runner roots: the two ways of knowing them coincide, and the
# sibling reading needs no new argument. The parent itself is deliberately not
# a needle -- it is often ``$HOME``, whose name appears in half the plists on
# the machine. A root is matched by its directory NAME, case-insensitively,
# because a name is present in every spelling of the path (``~/x``,
# ``$HOME/x``, ``/Users/me/x``, a symlinked parent) and APFS is case-insensitive
# by default. A short or generic name only widens the scope, which errs toward
# the old strict behaviour, never away from it.
#
# THE RESIDUAL BLIND SPOT, stated so nobody has to rediscover it: an agent that
# launches a runner through a wrapper whose plist never names the root, a
# sibling root, or ``runsvc.sh`` -- e.g. ``/usr/local/bin/start-ci`` that cds
# into the runner root on its own, or a symlink to the root under an unrelated
# name. Such an agent is out of scope, so this scan will not see it. Nor will
# the loaded-job inventory: ``assert_no_other_loaded_runner_owner`` in
# ``runner-maintain.sh`` already scopes LOADED jobs by this same rule (a job
# naming neither the managed root nor ``runsvc.sh`` is "unrelated", its exit
# 5), which is the precedent this scan now follows. What still sees such a
# runner is the PROCESS side, which does not care who launched it: the
# Listener/Worker probes over the runner root that gate every stop, and
# ``health``'s duplicate-Listener check. The operator skip list is unaffected
# by scoping and keeps working for in-scope plists; it is no longer needed for
# ordinary agents.
#
# An UNPARSEABLE plist still fails closed (exit 2). Scope is a property of the
# plist's content, so unreadable content leaves the scope unknown, and "this
# reader cannot parse it" does not mean "launchd cannot load it". Because
# ``plistlib`` rejects bytes launchd loads (OpenStep text; XML with ``--`` in a
# comment, measured on a loaded agent on the operator's host), the scan first
# re-parses such a plist through ``plutil`` -- CoreFoundation, launchd's own
# parser family -- and fails closed only when that ALSO cannot read it.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Deciding whether an ownership scan may SKIP an IN-SCOPE LaunchAgent
#
# The scope rule above removes ordinary third-party agents before anything
# below runs. What remains mentions a runner, and for those the question is
# still "may maintenance skip this one". The tempting way to answer it is to
# read the plist and its executable and check that THIS runner root is not
# mentioned. That question is not decidable: a
# program can concatenate its own path fragments while it runs, so a scan that
# finds no spelling has learned nothing about what the program will execute.
#
# The replacement asks launchd and the kernel instead -- but only in the
# direction that HOLDS. Two directions are not symmetric (hstack#1542):
#
#   * "this job REACHES the runner root" is a POSITIVE fact. One observed path
#     inside the root really was inside it, and no later fork, exec or chdir
#     can unmake that. It is safe to act on.
#   * "this job is OUTSIDE the runner root" is an ABSENCE over a sampled
#     window. Every process is free to chdir or exec into the root the
#     instant after its own probe returns, and a child spawned after the
#     process list was taken is never probed at all. Two equal samples do not
#     prove a stable interval between them, and no sampling schedule fixes
#     that -- more samples buy a shorter window, never a proof.
#
# So observation may REFUSE (the job reaches this runner, ownership stays
# UNKNOWN) and it may fail to decide, but it never establishes foreignness.
# There is no timing-independent positive signal for foreignness available
# from launchd, so ``verify-identity`` does not pretend to have one: the only
# routes to the skippable rc=3 are the unchanged STATIC proof (a different
# canonical ``WorkingDirectory`` plus a direct invocation of that directory's
# ``runsvc.sh`` -- a property of the job's registration, not of a sampled
# instant) and an explicit operator DECLARATION.
#
# A declaration is an OBSERVATION-FAILURE FALLBACK, never an override.
# Observation runs FIRST and unconditionally; a declaration is consulted only
# where observation could not decide; and when observation CONTRADICTS a
# declaration the verifier refuses with its own exit code rather than letting
# either side win silently. A declaration identifies a PLIST PATH, never a
# Label -- see ``_SkipDeclaration``. Whenever a declaration is what spared an
# agent, the diagnostic says so and names the file and the declaring line,
# because a skip nobody can see in the output is a silent policy.
# ---------------------------------------------------------------------------

# A NOTE ON WHAT IS NOT HERE: the flattened command line.
#
# Rounds 3-10 of hstack#1542 read ``ps -o command=`` as a last-resort source,
# for the one case kernel descriptors were thought to miss -- an interpreter
# running a script inside the runner root. Five successive rules were needed to
# make containment against a flattened argv safe (both-sided boundaries, an
# undecidable class, a leading/trailing asymmetry, spelling equivalence), and
# the derivation that ended it is worth keeping:
#
#   argv can produce MATCH or UNDECIDABLE, never ABSENT -- ``find()`` returning
#   -1 means either "not present" or "present in a spelling I did not search
#   for", and those cannot be told apart without knowing where the path starts
#   and ends, which a flattened argv cannot say.
#
# Applied, that rule left MATCH unreachable: a boundary-clean occurrence needs
# the root at position 0, and a real command line begins with the interpreter.
# The source could only ever answer "I do not know", and its "I do not know"
# blocked the operator's own declaration.
#
# It was removed rather than hardened further. The case it existed for is
# already served by observation: ``lsof`` over ALL descriptors sees a bash
# script on fd 255. The residue -- an interpreter that CLOSES its script and was
# invoked by absolute path -- falls to absence, where an operator declaration
# spares it, which is the skip list doing its job. Since hstack#1537 that job
# covers only IN-SCOPE plists; an ordinary agent never reaches this code.


# Every declaration line carries the launchd Label of the plist it names. The
# path is the IDENTITY; the label is the operator's ASSERTION about that path,
# checked against the file and refused loudly on disagreement, so a plist
# replaced under a declared path cannot inherit the declaration silently.


# What one edge of an occurrence tells us, derived from what the byte there can


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "apply":
            return _run_apply(args)
        if args.command == "verify":
            return _run_verify(args)
        if args.command == "verify-identity":
            return _run_verify_identity(args)
        if args.command in _PASSES:
            return int(_PASSES[args.command](args))
        return _run_health(args)
    except RunnerLaunchAgentError as exc:
        print(f"runner-launchagent: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
