#!/usr/bin/env python3
"""Run a consumer's own static gates (``quality.static_gates``) from the BASE copy (hstack#4626).

WHY: a gate whose script and whose listing both come from the PR under review can be weakened or skipped by that
PR (an ``exit 0`` in the script, or the entry dropped from ``.hstack.yaml``). The canonical ``quality`` job's
launcher step extracts the BASE parent of the merge commit (``git archive HEAD^1 scripts .hstack.yaml``) into a
scratch directory and runs THIS file from there. So the runner, the list and every gate script are the base's,
and the gate judges the PR's checked-out merge commit, which is its working directory.

Each gate is static: it runs with no token in its environment (every ``*_TOKEN`` variable and the Actions runtime
URLs are removed) and a timeout of ``GATE_TIMEOUT_SECONDS``. It sees ``HSTACK_STATIC_GATE_NAME``,
``HSTACK_STATIC_GATE_WORKSPACE`` (the merge commit checkout), ``HSTACK_STATIC_GATE_BASE_TREE`` (the extracted
base) and ``HSTACK_STATIC_GATE_BASE_REF``. ``.py`` gates run under this interpreter and ``.sh`` gates under
``bash``.

One gate is built in: when the base sets ``quality.hot_test_modules_ledger``, ``check_hot_test_modules.py`` runs
after the declared ones as the gate ``hot-test-modules``, judging the PR's ledger against the base's (hstack#4669).

Exit: 0 when every gate passes (or none is declared), 1 when any gate fails, times out or is missing from the
base (each one named, all of them run), 2 when the base configuration cannot be read.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import (  # noqa: E402 — sys.path bootstrap must precede the import
    CONFIG_PATH,
    KnobError,
    StaticGate,
    hot_ledger_from_config_text,
    static_gates_from_config_text,
)

#: Wall-clock seconds one gate may take. A static gate reads files; minutes mean it is doing something else.
GATE_TIMEOUT_SECONDS = 300

#: Environment variables a gate never receives, beyond every name ending in ``_TOKEN``.
SCRUBBED_ENV = ("ACTIONS_RUNTIME_URL", "ACTIONS_RESULTS_URL", "ACTIONS_CACHE_URL", "ACTIONS_ID_TOKEN_REQUEST_URL")

INTERPRETERS = {".py": sys.executable, ".sh": "bash"}

#: The built-in gate ``quality.hot_test_modules_ledger`` turns on, and the canonical script it runs.
HOT_GATE_NAME = "hot-test-modules"
HOT_GATE_SCRIPT = "scripts/check_hot_test_modules.py"


def configured_gates(config_text: str, source: str, base_ref: str) -> tuple[StaticGate, ...]:
    """The declared ``quality.static_gates`` plus the built-in gates the knobs turn on, names kept distinct."""
    gates = static_gates_from_config_text(config_text, source)
    ledger = hot_ledger_from_config_text(config_text, source)
    if ledger is None:
        return gates
    if any(gate.name == HOT_GATE_NAME for gate in gates):
        raise KnobError(f"{source}: `quality.static_gates` uses the name {HOT_GATE_NAME}, which the built-in gate of "
                        "`quality.hot_test_modules_ledger` owns; rename the declared gate")
    return (*gates, StaticGate(HOT_GATE_NAME, HOT_GATE_SCRIPT, ("--ledger", ledger, "--base-ref", base_ref)))


def gate_env(
    base: Mapping[str, str], gate: StaticGate, workspace: Path, base_tree: Path, base_ref: str
) -> dict[str, str]:
    """The environment one gate runs with: ``base`` without any token, plus the four ``HSTACK_STATIC_GATE_*``."""
    env = {key: value for key, value in base.items() if not key.endswith("_TOKEN") and key not in SCRUBBED_ENV}
    env.update(
        HSTACK_STATIC_GATE_NAME=gate.name,
        HSTACK_STATIC_GATE_WORKSPACE=str(workspace),
        HSTACK_STATIC_GATE_BASE_TREE=str(base_tree),
        HSTACK_STATIC_GATE_BASE_REF=base_ref,
    )
    return env


def gate_argv(gate: StaticGate, base_tree: Path) -> list[str]:
    """The command of one gate: the BASE copy of its script under the interpreter its suffix names."""
    script = base_tree / gate.script
    return [INTERPRETERS[script.suffix], str(script), *gate.args]


def run_gate(
    gate: StaticGate, workspace: Path, base_tree: Path, base_ref: str, timeout: int = GATE_TIMEOUT_SECONDS
) -> str | None:
    """Run one gate; ``None`` when it passed, else why it failed."""
    script = base_tree / gate.script
    if not script.is_file():
        return f"{gate.script} is not in the base {base_ref}; a declared gate is never skipped"
    env = gate_env(os.environ, gate, workspace, base_tree, base_ref)
    try:
        # Its own session, so a timeout stops the gate's whole process group, not only its first process.
        proc = subprocess.Popen(gate_argv(gate, base_tree), cwd=workspace, env=env, start_new_session=True)
    except (OSError, ValueError) as exc:
        # A launch error (its interpreter missing from PATH, say, or an argument with an embedded NUL, which
        # Popen refuses with ValueError) fails THIS gate only: the loop goes on to the next gate and the
        # per-gate summary still prints (hstack#4870, hstack#5141).
        return f"{gate.script} (base {base_ref}) could not be started: {exc}"
    with proc:
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            return f"{gate.script} (base {base_ref}) ran past {timeout}s and was stopped"
    if returncode != 0:
        return f"{gate.script} (base {base_ref}) exited {returncode}; its output is above"
    return None


def run_all(gates: tuple[StaticGate, ...], workspace: Path, base_tree: Path, base_ref: str) -> list[str]:
    """Run every gate in order, never stopping at the first failure; the names of the failed ones."""
    failed: list[str] = []
    for gate in gates:
        print(f"static-gates: running {gate.name} ({gate.script}, base {base_ref})", flush=True)
        why = run_gate(gate, workspace, base_tree, base_ref)
        if why is None:
            print(f"static-gates: {gate.name} passed", flush=True)
            continue
        print(f"::error title=static-gate {gate.name}::{why}", flush=True)
        failed.append(gate.name)
    return failed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument("--base-tree", type=Path, required=True, help="the extracted base (scripts/, .hstack.yaml)")
    parser.add_argument("--workspace", type=Path, required=True, help="the checked-out merge commit to judge")
    parser.add_argument("--base-ref", required=True, help="the base commit, named in every message")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    config = args.base_tree / CONFIG_PATH
    try:
        gates = configured_gates(config.read_text(encoding="utf-8"), f"{CONFIG_PATH} at {args.base_ref}", args.base_ref)
    except (OSError, KnobError) as exc:
        print(f"::error title=static-gates::cannot read the static gates of base {args.base_ref}: {exc}", flush=True)
        return 2
    if not gates:
        print(f"static-gates: base {args.base_ref} declares no quality.static_gates; nothing to run")
        return 0
    failed = run_all(gates, args.workspace.resolve(), args.base_tree.resolve(), args.base_ref)
    if failed:
        print(f"static-gates: {len(failed)} of {len(gates)} gate(s) failed: {', '.join(failed)}", flush=True)
        return 1
    print(f"static-gates: all {len(gates)} gate(s) passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
