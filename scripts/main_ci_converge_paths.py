#!/usr/bin/env python3
"""Where the batch converger keeps its files, and how long it may run.

Split out of ``main_ci_converge.py`` (the CLI) because this is the one place
the donor hardcoded its operator's environment — a ``~/.loseit`` directory and a
``QTP_*`` env name per file. Canonical has no per-user home directory to
assume, so every file defaults to the ONE host directory every Main CI
dispatcher already agrees on, ``main_ci.slot_lock_dir`` (the slot lock and the
batch ledger live there too), with an explicit ``MAIN_CI_CONVERGE_*`` override
per file, and the deadline defaults to ``main_ci.converge_timeout_minutes``.

Precedence for each value: the CLI flag, then its env var, then the
``.hstack.yaml`` default. A value nothing resolves fails loudly naming the key
to set — never a guessed per-user path, which would serialise nothing.

Guard test: tests/test_main_ci_converge_paths.py
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_policy  # noqa: E402
from main_ci_ledger import default_ledger_path  # noqa: E402
from main_ci_lock import SlotLockConfigError, slot_lock_dir  # noqa: E402

#: Per-file overrides: (argparse dest, env var, file name under slot_lock_dir).
PATH_KNOBS: tuple[tuple[str, str, str], ...] = (
    ("lock", "MAIN_CI_CONVERGE_LOCK", "main-ci-converge.lock"),
    ("log", "MAIN_CI_CONVERGE_LOG", "main-ci-converge.log"),
    ("state", "MAIN_CI_CONVERGE_STATE", "main-ci-converge-state.json"),
    ("outcomes", "MAIN_CI_CONVERGE_OUTCOMES", "main-ci-converge-outcomes.jsonl"),
)
INTERVAL_ENV = "MAIN_CI_CONVERGE_INTERVAL_SEC"
DEADLINE_ENV = "MAIN_CI_CONVERGE_MAX_SEC"
#: Between flush rounds: one ``gh run list`` plus a few ``git`` probes, so the
#: loop is not a poller of consequence, and a verdict is noticed within minutes.
DEFAULT_INTERVAL_SEC = 300.0
#: Equal to ``hstack.ci_program_policies.MainCIPolicy.converge_timeout_minutes``.
DEFAULT_CONVERGE_TIMEOUT_MINUTES = 90


class ConvergeConfigError(RuntimeError):
    """A converger path or number could not be resolved; the message names it."""


def env_number(name: str) -> float | None:
    """``$name`` as a float, ``None`` when unset. A mistyped knob is LOUD."""
    raw = os.environ.get(name, "")
    if raw == "":
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ConvergeConfigError(f"{name}={raw!r} is not a number: {exc}") from exc


def config_path_for(args: argparse.Namespace) -> tuple[Path, bool]:
    """``--config``, else ``$MAIN_CI_HSTACK_CONFIG``, else ``<repo-root>/.hstack.yaml``;
    and whether that choice was EXPLICIT (a flag or the env var)."""
    if args.config is not None:
        return Path(args.config).absolute(), True
    raw = os.environ.get(main_ci_policy.CONFIG_ENV, "")
    if raw:
        return Path(raw).expanduser().absolute(), True
    return args.repo_root / ".hstack.yaml", False


def pin_config(config_path: Path, *, explicit: bool) -> None:
    """Make EVERY policy reader in this process read ``config_path``.

    ``main_ci_policy.default_config_path()`` reads ``MAIN_CI_HSTACK_CONFIG``
    alone, and the supersession probe reaches it through ``verdict_run_of`` ->
    ``to_run`` -> ``default_target()``: without this, a ``--config`` naming
    the consumer's test-job prefixes was ignored there, a run whose test lanes
    were all SKIPPED read as a verdict, and it retired a genuine red (review
    HIGH on #2305). Same rule as ``main_ci_batch_cli._pin_config_env``; an
    EXPLICIT path that does not exist is refused rather than half-honoured.
    """
    if explicit and not config_path.is_file():
        raise ConvergeConfigError(f"the selected .hstack.yaml {config_path} does not exist.")
    if explicit or config_path.is_file():
        os.environ[main_ci_policy.CONFIG_ENV] = str(config_path)


def _checked(name: str, value: float, *, minimum: float, inclusive: bool) -> float:
    """``value``, or a :class:`ConvergeConfigError` naming the knob: a NaN
    deadline never expires and a negative interval crashes the sleep before
    any outcome is recorded (review MEDIUM on #2305)."""
    if not math.isfinite(value) or value < minimum or (value == minimum and not inclusive):
        bound = ">=" if inclusive else ">"
        raise ConvergeConfigError(f"{name}={value!r} must be a finite number of seconds {bound} {minimum:g}.")
    return value


def converge_timeout_minutes(config_path: Path) -> int:
    """``main_ci.converge_timeout_minutes``, validated as hstack's own loader does.

    Read here rather than through ``main_ci_policy.MainCIPolicy`` because that
    module sits at the 400-line cap; it reuses that module's reader so the
    file is parsed and its errors are worded the same way.
    """
    if not config_path.is_file():
        return DEFAULT_CONVERGE_TIMEOUT_MINUTES
    try:
        raw = main_ci_policy._read_mapping(config_path)
        block = main_ci_policy._main_ci_block(config_path, raw)
    except main_ci_policy.PolicyError as exc:
        raise ConvergeConfigError(str(exc)) from exc
    value = block.get("converge_timeout_minutes", DEFAULT_CONVERGE_TIMEOUT_MINUTES)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ConvergeConfigError(
            f"{config_path}: `main_ci.converge_timeout_minutes` must be an integer >= 1; got {value!r}."
        )
    return value


def _default_file(config_path: Path, env: str, name: str) -> Path:
    raw = os.environ.get(env, "")
    if raw:
        return Path(raw).expanduser().absolute()
    try:
        return slot_lock_dir(config_path) / name
    except SlotLockConfigError as exc:
        raise ConvergeConfigError(f"{exc} (or set {env} to an absolute path for this file)") from exc


def _default_ledger(config_path: Path) -> Path:
    try:
        return default_ledger_path(config_path)
    except (SlotLockConfigError, ValueError) as exc:
        raise ConvergeConfigError(str(exc)) from exc


def resolve(args: argparse.Namespace) -> None:
    """Fill every path and number ``args`` left unset, in place, validate the
    numbers, and pin the selected ``.hstack.yaml`` for the whole process."""
    config_path, explicit = config_path_for(args)
    pin_config(config_path, explicit=explicit)
    for dest, env, name in PATH_KNOBS:
        value = getattr(args, dest)
        setattr(args, dest, Path(value).absolute() if value is not None else _default_file(config_path, env, name))
    args.ledger = Path(args.ledger).absolute() if args.ledger is not None else _default_ledger(config_path)
    if args.interval is None:
        override = env_number(INTERVAL_ENV)
        args.interval = DEFAULT_INTERVAL_SEC if override is None else override
    if args.max_sec is None:
        override = env_number(DEADLINE_ENV)
        args.max_sec = override if override is not None else 60.0 * converge_timeout_minutes(config_path)
    args.interval = _checked("interval (--interval / " + INTERVAL_ENV + ")", args.interval, minimum=0, inclusive=True)
    args.max_sec = _checked("deadline (--max-sec / " + DEADLINE_ENV + ")", args.max_sec, minimum=0, inclusive=False)
    if args.max_rounds < 0:
        raise ConvergeConfigError(f"--max-rounds {args.max_rounds} must be >= 0 (0 = bounded by the deadline).")
    args.config = config_path
