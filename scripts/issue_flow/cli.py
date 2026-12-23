"""``python3 scripts/issue_flow <verb>``: where the issues come from, how they flow, what is over its bound.

    sources                      the declared sources as a table; no GitHub call
    flow [--days N] [--json]     opened against closed per day and per source, with how they closed
    board [--json]               open per source against its cap, duplicated keys, issues no source claims, and the
                                 tasks and findings past the remaining-scope age that do not state what is left

Read only. Exit codes: 0 ok, or the repository declares no ``issue_flow`` block; 1 ``board`` found something;
2 UNREADABLE: the config or a GitHub read failed, and no number is printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token

from . import flow, gh_read, render, scope
from .config import SECTION, IssueFlowConfigError, Settings, parse, read, repo_of
from .model import IssueReadError

EXIT_OK, EXIT_FINDINGS, EXIT_UNREADABLE = 0, 1, 2


@dataclass(frozen=True)
class Context:
    settings: Settings
    repo: str
    graphql: gh_read.GraphQL
    now: datetime


def _sources(ctx: Context, _args: argparse.Namespace) -> int:
    print(render.sources_table(ctx.settings.sources))
    return EXIT_OK


def _flow(ctx: Context, args: argparse.Namespace) -> int:
    zone, sources = ctx.settings.timezone, ctx.settings.sources
    since = flow.window_start(ctx.now, args.days or ctx.settings.window_days, zone)
    touched = gh_read.issues_touched_since(ctx.repo, since, ctx.graphql)
    measured = flow.measure(touched, gh_read.open_issues(ctx.repo, ctx.graphql), sources, since, ctx.now)
    if args.json:
        print(json.dumps(render.flow_json(measured, ctx.repo, since, ctx.now), indent=2))
    else:
        print(f"Issues of {ctx.repo} from {render.local(since, zone)} to {render.local(ctx.now, zone)}:\n")
        print(render.flow_tables(measured))
    return EXIT_OK


def _board(ctx: Context, args: argparse.Namespace) -> int:
    settings = ctx.settings
    open_now = gh_read.open_issues(ctx.repo, ctx.graphql)
    pairs = scope.bound(open_now, settings.sources, ctx.now, settings.remaining_scope_days)
    talked = gh_read.with_comments(ctx.repo, [issue for issue, _source in pairs], ctx.graphql)
    readings = scope.readings(
        [(issue, source) for issue, (_unread, source) in zip(talked, pairs, strict=True)], ctx.now,
        lambda issue: gh_read.with_whole_thread(ctx.repo, issue, ctx.graphql))
    rows, strays = flow.board_rows(open_now, settings.sources, ctx.now), flow.unregistered(open_now, settings.sources)
    if args.json:
        print(json.dumps(render.board_json(rows, strays, readings, ctx.repo, ctx.now), indent=2))
    else:
        print(f"Open issues of {ctx.repo} at {render.local(ctx.now, settings.timezone)}:\n")
        print(render.board_table(rows, strays), render.scope_table(readings, settings.remaining_scope_days), sep="\n\n")
    failed = strays or any(row.failures for row in rows) or any(reading.problem for reading in readings)
    return EXIT_FINDINGS if failed else EXIT_OK


VERBS: dict[str, Callable[[Context, argparse.Namespace], int]] = {"sources": _sources, "flow": _flow, "board": _board}


def _days(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of days >= 1")
    return int(text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="issue_flow", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path(".hstack.yaml"),
                        help="the .hstack.yaml that declares the sources (default: the current directory's)")
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("sources")
    flow_verb = verbs.add_parser("flow")
    flow_verb.add_argument("--days", type=_days, help="calendar days, today included (default: window_days)")
    for verb in (flow_verb, verbs.add_parser("board")):
        verb.add_argument("--json", action="store_true", help="print JSON with UTC times instead of tables")
    return parser


def main(argv: list[str] | None = None, *, graphql: gh_read.GraphQL | None = None, now: datetime | None = None) -> int:
    """Run one verb. ``graphql`` and ``now`` replace the real reader (and its account pin) and clock, for a test."""
    args = _parser().parse_args(argv)
    reader = gh_read.GhGraphQL()
    try:
        config = read(args.config)
        settings = parse(str(args.config), config)
        if settings is None:
            print(f"issue_flow: not configured: {args.config} has no `{SECTION}` block; nothing was read")
            return EXIT_OK
        repo = repo_of(str(args.config), config)
        if graphql is None and args.verb != "sources":
            pin_gh_token("read the repository's issues", owner=repo.partition("/")[0])
        code = VERBS[args.verb](Context(settings, repo, graphql or reader, now or datetime.now(timezone.utc)), args)
    except (IssueFlowConfigError, IssueReadError, GhAccountPinError) as exc:
        print(f"issue_flow {args.verb}: UNREADABLE: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    if reader.calls:
        print(f"issue_flow {args.verb}: {reader.calls} GraphQL call(s), {reader.points} point(s)", file=sys.stderr)
    return code
