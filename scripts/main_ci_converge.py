#!/usr/bin/env python3
"""Main CI batch ledger CONVERGER — the CLI.

``ensure`` starts ONE detached loop (``main_ci_converge_loop``) that re-runs
the batch flush until every ledger SHA has a COMPLETED verdict or a bounded
deadline expires LOUDLY. ``run`` is that loop in the foreground. ``status``
says what the ledger owes; ``report`` names every terminal outcome nobody has
answered and exits non-zero while one is; ``ack`` records that the outcomes of
ONE named review were acted on.

Exit codes:
  0  — nothing pending, a converger is already live, one was started, or (in
       ``run``) every ledger SHA reached a verdict. ``report``/``status``: no
       terminal outcome is sitting unanswered.
  20 — the converger could not be STARTED, or the gh identity could not be
       pinned. Nothing is driving the ledger.
  24 — ``run``: a COMPLETED run verified a merge RED. ``report``: an
       outstanding outcome PROVED a merge red — a merge gate should BLOCK.
  26 — ``run``: the deadline (or ``--max-rounds``) expired with SHAs owed.
       ``report``/``status``: an outcome nobody has answered — read, act, ``ack``.
  27 — ``run``: a refusal only an operator can clear (a ledger SHA off main, a
       broken git probe, an unresolvable SHA). Also: ``--repo-root`` is not a
       git checkout, or a converger path/number could not be resolved.

Ported from the donor's ``main_ci_converge.py`` by Prompt 15 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.
The donor's per-user state directory and env names became
``main_ci.slot_lock_dir`` + ``MAIN_CI_CONVERGE_*`` (``main_ci_converge_paths``),
and its own gh-account pin became ``codex_own_pr._gh_account.pin_gh_token``.

Guard test: tests/test_main_ci_converge.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_batch  # noqa: E402
import main_ci_converge_paths as paths  # noqa: E402
from main_ci_converge_commands import add_ack_arguments, cmd_ack, cmd_report, cmd_status  # noqa: E402
from main_ci_converge_loop import RC_NEEDS_OPERATOR, cmd_ensure, cmd_run  # noqa: E402

COMMANDS = (
    ("ensure", cmd_ensure, "start a detached converger unless one is already live"),
    ("run", cmd_run, "the convergence loop itself (foreground)"),
    ("status", cmd_status, "what the ledger owes and whether anything drives it"),
    ("report", cmd_report, "outstanding terminal outcomes; non-zero while any is unanswered"),
    ("ack", cmd_ack, "record that the outstanding outcomes have been ACTED on"),
)

#: The commands that TALK TO GITHUB, and therefore must not inherit the shared,
#: mutable ``gh`` active account. ``ack`` is a pure local write and ``status``
#: only peeks, so neither is made to depend on a credential it never uses.
NETWORK_COMMANDS = frozenset({"run", "ensure", "report"})

#: The pin refused; nothing is driving the ledger.
RC_GH_PIN = main_ci_batch.RC_UNACCOUNTED
#: ``--repo-root`` unusable, or a path/number unresolvable — an operator fix.
RC_CONFIG = RC_NEEDS_OPERATOR


class ConvergerRepoRootError(RuntimeError):
    """``--repo-root`` does not name a git checkout the loop can run from."""


def enter_repo_root(repo_root: Path) -> Path:
    """Pin the process CWD to ``repo_root`` before any ``gh`` call.

    ``gh`` resolves its base repository from the PROCESS CWD, not from
    ``--repo-root``. A detached converger started from an agent worktree that
    was later released kept running inside the removed directory, and every
    slot read failed with ``not a git repository`` while ``status`` still said
    ``converger live`` (measured on the donor).
    """
    resolved = repo_root.resolve()
    if not (resolved / ".git").exists():
        raise ConvergerRepoRootError(
            f"--repo-root {resolved} is not a git checkout (no .git): the converger's gh calls "
            "resolve their repository from the CWD, so it cannot run from here. Pass the shared "
            "checkout (bash scripts/main-ci-batch-converge.sh resolves it for you)."
        )
    os.chdir(resolved)
    return resolved


def pin_identity(command: str, repo_root: Path) -> str | None:
    """Freeze ``GH_TOKEN``; return the refusal text, or ``None`` when pinned."""
    from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token  # noqa: PLC0415

    try:
        pin_gh_token(f"{command} the Main CI batch ledger", repo_root=str(repo_root))
    except GhAccountPinError as exc:
        return str(exc)
    return None


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--config", type=Path, default=None, help=".hstack.yaml (default: repo-root's)")
    parser.add_argument("--ledger", type=Path, default=None, help="default: main_ci.slot_lock_dir")
    for dest, env, name in paths.PATH_KNOBS:
        parser.add_argument(f"--{dest}", type=Path, default=None, help=f"default: ${env}, else slot_lock_dir/{name}")
    parser.add_argument("--interval", type=float, default=None, help=f"default: ${paths.INTERVAL_ENV}, else 300")
    parser.add_argument(
        "--max-sec", type=float, default=None,
        help=f"default: ${paths.DEADLINE_ENV}, else main_ci.converge_timeout_minutes",
    )
    parser.add_argument("--max-rounds", type=int, default=0, help="stop after N rounds (0 = bounded by --max-sec)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Main CI batch ledger converger")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, command_handler, helptext in COMMANDS:
        parsed = sub.add_parser(name, help=helptext)
        _add_common(parsed)
        if name == "ack":
            add_ack_arguments(parsed)
        parsed.set_defaults(handler=command_handler)
    return parser


def _prepare(args: argparse.Namespace) -> int | None:
    """Resolve paths, enter the repo root, pin gh. A non-None return is an exit code."""
    try:
        # Anchor every relative path BEFORE the chdir moves the base.
        paths.resolve(args)
        args.repo_root = enter_repo_root(args.repo_root)
    except (paths.ConvergeConfigError, ConvergerRepoRootError) as exc:
        print(f"main_ci_converge: {exc}", file=sys.stderr)
        return RC_CONFIG
    if args.command in NETWORK_COMMANDS:
        refusal = pin_identity(args.command, args.repo_root)
        if refusal is not None:
            print(f"main_ci_converge: {refusal}", file=sys.stderr)
            return RC_GH_PIN
    return None


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    args.repo_root = Path(args.repo_root).absolute()
    refused = _prepare(args)
    if refused is not None:
        return refused
    handler: object = args.handler
    assert callable(handler)
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
