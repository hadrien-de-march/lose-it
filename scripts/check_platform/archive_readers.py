"""The board modes that only read the archive: ``--kpi``, ``--open [--owner NAME]`` and ``--evolution [--runs N]``.

Their options, what they refuse, and one way to answer: the text on stdout with exit 0, a named refusal on stderr with
exit 3, and exit 2 when the config or the archive cannot be read.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import deploy_evidence_config

from check_platform import archive, evolution, kpi, kpi_config, open_rows
from check_platform import config as board_config
from check_platform.config import BoardConfig
from check_platform.context import state_dir
from check_platform.kpi_config import KpiSettings
from check_platform.rows import EXIT_UNKNOWN

#: ``(archive folder, settings, board config, repository)`` to ``(exit code, text)``.
Answer = Callable[[Path, KpiSettings, BoardConfig, str], tuple[int, str]]


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--kpi", action="store_true", help="answer the KPI table from the archive alone (no GitHub "
                        "call); exit 3 when the archive is empty or stale")
    parser.add_argument("--open", action="store_true", dest="open_rows", help="the archive's open rows by owner, "
                        "oldest first, with their age (no GitHub call); exit 3 when the archive is empty or stale")
    parser.add_argument("--owner", help="with --open: this owner's rows only")
    parser.add_argument("--evolution", action="store_true", help="status counts and totals of the last archived "
                        "readings (no GitHub call); exit 3 when there is none")
    parser.add_argument("--runs", type=int, help=f"with --evolution: how many (default {evolution.DEFAULT_RUNS})")


def given(args: argparse.Namespace) -> list[str]:
    """The reading modes the caller asked for."""
    return [flag for flag, on in (("--kpi", args.kpi), ("--open", args.open_rows), ("--evolution", args.evolution))
            if on]


def refuse(parser: argparse.ArgumentParser, args: argparse.Namespace, own_root: Path) -> None:
    """Exit 2 on an option whose mode is missing, and on another checkout's root: these modes read no checkout, so
    only the package's own root, which the wrapper always passes, is accepted."""
    if args.owner is not None and not args.open_rows:
        parser.error("--owner goes with --open")
    if args.runs is not None and (not args.evolution or args.runs < 1):
        parser.error(f"--runs goes with --evolution and is at least 1, got {args.runs}")
    if given(args) and args.repo_root.resolve() != own_root:
        parser.error(f"{given(args)[0]} reads the archive of this checkout ({own_root}); it takes no other "
                     f"--repo-root, got {args.repo_root}")


def answered(mode: str, answer: Answer) -> int:
    """Print ``answer``'s text; an unreadable config or archive is exit 2, naming it."""
    try:
        evidence, board, settings = deploy_evidence_config.load(), board_config.load(), kpi_config.load()
        code, text = answer(archive.directory(state_dir(board, Path.home())), settings, board, evidence.repo)
    except (deploy_evidence_config.EvidenceConfigError, board_config.BoardConfigError, OSError, ValueError,
            KeyError, TypeError) as exc:
        print(f"check-platform {mode}: cannot answer, the config or the archive is unreadable: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    print(text, file=sys.stdout if code == kpi.EXIT_OK else sys.stderr)
    return code


def main(args: argparse.Namespace, now: datetime) -> int | None:
    """The exit code of the reading mode of ``args``, else ``None``."""
    if args.kpi:
        return answered("--kpi", lambda folder, settings, board, repo: kpi.answer(
            folder, now, settings, repo=repo, timezone=board.timezone))
    if args.open_rows:
        return answered("--open", lambda folder, settings, board, repo: open_rows.answer(
            folder, now, settings, board.open_row_owners, args.owner, repo=repo, timezone=board.timezone))
    if args.evolution:
        return answered("--evolution", lambda folder, settings, board, repo: evolution.answer(
            folder, now, settings, args.runs or evolution.DEFAULT_RUNS, repo=repo, timezone=board.timezone))
    return None
