"""``python3 scripts/issue_flow <verb>``: where the issues come from, how they flow, what is over its bound.

    sources                      the declared sources as a table; no GitHub call
    flow [--days N] [--json]     opened against closed per day and per source, with how they closed
    board [--json]               open per source against its cap, duplicated keys, issues no source claims, and the
                                 tasks and findings past the remaining-scope age that do not state what is left
    plan [--json]                the open issues whose declared closing fact cleared, with the evidence
    close --plan FILE [--apply]  read a saved `plan --json` and verify each issue it closes again; `--apply` then posts
                                 the evidence and closes, at most `close_cap` issues
    open-pr [--apply]            the cleared issues whose source closes through a reviewed ledger pull request, and no
                                 open one carries: `--apply` opens ONE pull request for them
    hourly                       what the hourly job runs: plan, close --apply, open-pr --apply; it does nothing
                                 unless `.hstack.yaml` says `issue_flow.hourly_apply: true`
    job VERB [--minute N]        render, install, uninstall or report the macOS job that runs `hourly`

Only ``--apply``, ``hourly`` and ``job install|uninstall`` write. Exit codes: 0 ok, or nothing is configured; 1
``board`` found something, ``plan`` has a row it could not read, an issue no longer verifies, or the job is not
installed; 2 UNREADABLE: the config, the plan or a GitHub read failed (no number is printed), or a write failed; 3
another run is writing, so this one did nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token

from . import (
    closer,
    facts,
    flow,
    gh_read,
    gh_write,
    launchd_job,
    ledger_pr,
    open_pr,
    render,
    render_plan,
    scope,
    theme_seals,
)
from .config import SECTION, IssueFlowConfigError, Settings, env_prefix_of, parse, read, repo_of
from .model import IssueReadError
from .steps import Shell, StaleEvidenceError, StepError, single_instance, state_dir
from .verdict import Outcome

EXIT_OK, EXIT_FINDINGS, EXIT_UNREADABLE, EXIT_BUSY = 0, 1, 2, 3


@dataclass(frozen=True)
class Context:
    settings: Settings
    repo: str
    graphql: gh_read.GraphQL
    #: When the run started; ``clock`` is this very moment, for a second read.
    now: datetime
    clock: Callable[[], datetime]
    close: Callable[[str, int, str], None]
    shell: Shell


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
    readings = scope.measure(ctx.repo, pairs, ctx.graphql, ctx.now)
    sealed = theme_seals.sealed_trackers(ctx.repo, open_now, settings.sources, ctx.graphql)
    rows = flow.board_rows(open_now, settings.sources, ctx.now, sealed)
    strays = flow.unregistered(open_now, settings.sources)
    if args.json:
        print(json.dumps(render.board_json(rows, strays, readings, ctx.repo, ctx.now), indent=2))
    else:
        print(f"Open issues of {ctx.repo} at {render.local(ctx.now, settings.timezone)}:\n")
        print(render.board_table(rows, strays), render.scope_table(readings, settings.remaining_scope_days), sep="\n\n")
    failed = strays or any(row.failures for row in rows) or any(reading.problem for reading in readings)
    return EXIT_FINDINGS if failed else EXIT_OK


def _say(ctx: Context, args: argparse.Namespace, number: int, why: str) -> None:
    print(f"issue_flow {args.verb}: {ctx.repo}#{number}: {why}", file=sys.stderr)


def _planned(ctx: Context, args: argparse.Namespace) -> tuple[list[closer.PlanRow], int]:
    """The plan read now, and how many open issues it did not evaluate; a row it could not read is said on stderr."""
    open_now = gh_read.open_issues(ctx.repo, ctx.graphql)
    pairs = closer.candidates(open_now, ctx.settings.sources)
    rows = closer.plan(pairs, facts.live_facts(ctx.repo, pairs, ctx.graphql, ctx.now), ctx.repo)
    for row in _unread(rows):  # also here: a plan saved to a file would keep the cause to itself
        _say(ctx, args, row.number, f"UNREADABLE: {row.verdict.reason}")
    return rows, len(open_now) - len(pairs)


def _unread(rows: list[closer.PlanRow]) -> list[closer.PlanRow]:
    return [row for row in rows if row.verdict.outcome is Outcome.UNREADABLE]


def _plan(ctx: Context, args: argparse.Namespace) -> int:
    rows, skipped = _planned(ctx, args)
    if args.json:
        print(json.dumps(render_plan.plan_json(rows, ctx.repo, ctx.now), indent=2))
    else:
        print(f"Closer plan for {ctx.repo} at {render.local(ctx.now, ctx.settings.timezone)}:\n")
        print(render_plan.plan_tables(rows, skipped, ctx.settings.close_cap, ctx.settings.timezone))
    return EXIT_FINDINGS if _unread(rows) else EXIT_OK


def _verified(ctx: Context, planned: closer.Planned) -> closer.PlanRow | str:
    """The issue and its fact read again now; a read that fails leaves the issue open, naming why."""
    try:
        issue = gh_read.one_issue(ctx.repo, planned.number, ctx.graphql)
        pairs = closer.candidates([issue], ctx.settings.sources)
        now_facts = facts.live_facts(ctx.repo, pairs, ctx.graphql, ctx.clock())
        return closer.verify(planned, issue, ctx.settings.sources, now_facts, ctx.repo)
    except IssueReadError as exc:
        return f"UNREADABLE: {exc}"


def _close(ctx: Context, args: argparse.Namespace) -> int:
    saved, cap = closer.read_plan(args.plan, ctx.repo), ctx.settings.close_cap
    by_id = {source.id: source for source in ctx.settings.sources}
    planned = [row for row in saved if row.source not in by_id or not by_id[row.source].by_ledger]
    if len(planned) < len(saved):
        left = ", ".join(f"#{row.number}" for row in saved if row not in planned)
        print(f"Left to `open-pr`, because their source closes through a reviewed ledger pull request: {left}")
    print(render_plan.close_head(planned, cap, args.apply), flush=True)
    done = refused = 0
    for index, row in enumerate(planned):
        if done == cap:
            print(f"Cap of {cap} reached; left for another run: {', '.join(f'#{r.number}' for r in planned[index:])}")
            break
        answer = _verified(ctx, row)
        if isinstance(answer, str):
            refused += 1
            print(f"\n#{row.number} stays open: {answer}", flush=True)
            _say(ctx, args, row.number, f"left open: {answer}")
            continue
        comment = render_plan.closing_comment(answer, by_id[answer.source], ctx.clock(), ctx.settings.timezone)
        if args.apply:
            ctx.close(ctx.repo, row.number, comment)
        done += 1
        print(f"\n#{row.number} {'closed' if args.apply else 'would close'} with this comment:\n\n{comment}", flush=True)
    return EXIT_FINDINGS if refused else EXIT_OK


def _open_ledger(ctx: Context, rows: list[closer.PlanRow], apply: bool) -> int:
    settings = ctx.settings
    desk = open_pr.Desk(ctx.repo, {source.id: source for source in settings.sources}, settings.timezone, ctx.graphql,
                        ctx.clock, lambda planned: _verified(ctx, planned), ctx.shell)
    ledger = open_pr.select(desk, rows)
    for number, why in ledger.skipped:
        print(f"#{number} is left out: {why}")
    if not ledger.rows:
        print("No ledger pull request to open: no other cleared issue has a source that closes through one.")
    elif apply:
        print(open_pr.open_ledger(desk, ledger))
    else:
        print(f"Dry run, nothing is written (add `--apply`). It would open `{ledger.title}`, adding "
              f"{ledger.fragment}:\n\n{ledger_pr.body_text(ledger, desk.sources, desk.zone)}")
    return EXIT_FINDINGS if _unread(rows) else EXIT_OK


def _open_pr(ctx: Context, args: argparse.Namespace) -> int:
    return _open_ledger(ctx, _planned(ctx, args)[0], args.apply)


def _hourly(ctx: Context, args: argparse.Namespace) -> int:
    """One run of the job. It ends on ``issue_flow hourly: OK`` or ``FINDINGS``, or on the error ``main`` prints."""
    print(f"issue_flow hourly: started at {render.local(ctx.now, ctx.settings.timezone)}", flush=True)
    rows, _skipped = _planned(ctx, args)
    saved = state_dir(ctx.repo) / "plan.json"
    saved.write_text(json.dumps(render_plan.plan_json(rows, ctx.repo, ctx.now), indent=2), encoding="utf-8")
    closed = _close(ctx, argparse.Namespace(verb=args.verb, plan=saved, apply=True))
    code = max(closed, _open_ledger(ctx, rows, apply=True))
    print(f"issue_flow hourly: {'OK' if code == EXIT_OK else 'FINDINGS'} at "
          f"{render.local(ctx.clock(), ctx.settings.timezone)}", flush=True)
    return code


def _job(ctx: Context, args: argparse.Namespace) -> int:
    config = args.config.absolute()
    agent = launchd_job.Agent(ctx.repo, config, Path.home(), ctx.shell, args.minute)
    if args.action == "status":
        return EXIT_OK if launchd_job.status(agent) else EXIT_FINDINGS
    if args.action == "render":
        print(launchd_job.plist_bytes(agent).decode("utf-8"), end="")
    elif args.action == "uninstall":
        launchd_job.uninstall(agent)
    else:
        launchd_job.install(agent)
        if not ctx.settings.hourly_apply:
            print(f"WARNING: {config} does not say `{SECTION}.hourly_apply: true`, so every run does nothing",
                  file=sys.stderr)
    return EXIT_OK


VERBS: dict[str, Callable[[Context, argparse.Namespace], int]] = {
    "sources": _sources, "flow": _flow, "board": _board, "plan": _plan, "close": _close, "open-pr": _open_pr,
    "hourly": _hourly, "job": _job}


def _run(ctx: Context, args: argparse.Namespace) -> int:
    """Run the verb, a writing one under this host's lock: two runs at once could answer one issue twice."""
    changes_job = args.verb == "job" and args.action in ("install", "uninstall")
    if args.verb != "hourly" and not changes_job and not getattr(args, "apply", False):
        return VERBS[args.verb](ctx, args)
    lock = state_dir(ctx.repo) / "run.lock"
    with single_instance(lock) as held:
        if held:
            return VERBS[args.verb](ctx, args)
    print(f"issue_flow {args.verb}: BUSY: another run holds {lock}; nothing was read or written", file=sys.stderr)
    return EXIT_BUSY


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _minute(text: str) -> int:
    if not text.isdecimal() or int(text) > 59:
        raise argparse.ArgumentTypeError(f"{text!r} is not a minute from 0 to 59")
    return int(text)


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
    for verb in (flow_verb, verbs.add_parser("board"), verbs.add_parser("plan")):
        verb.add_argument("--json", action="store_true", help="print JSON with UTC times instead of tables")
    close = verbs.add_parser("close")
    close.add_argument("--plan", type=Path, required=True, help="the file a `plan --json` was saved to")
    close.add_argument("--apply", action="store_true", help="post the evidence and close (default: a dry run)")
    verbs.add_parser("open-pr").add_argument("--apply", action="store_true",
                                             help="push the branch and open the pull request (default: a dry run)")
    verbs.add_parser("hourly")
    job = verbs.add_parser("job")
    job.add_argument("action", choices=("render", "install", "uninstall", "status"))
    job.add_argument("--minute", type=_minute, default=launchd_job.DEFAULT_MINUTE,
                     help=f"minute of the hour it runs at (default {launchd_job.DEFAULT_MINUTE})")
    return parser


def _settings(args: argparse.Namespace, config: Mapping[object, object]) -> Settings | None:
    """What the repository declares; ``None``, said on stdout, when it did not turn this verb on."""
    settings = parse(str(args.config), config)
    if settings is None:
        print(f"issue_flow: not configured: {args.config} has no `{SECTION}` block; nothing was read")
    elif args.verb == "hourly" and not settings.hourly_apply:
        print(f"issue_flow: not configured: {args.config} does not say `{SECTION}.hourly_apply: true`; nothing was read")
        return None
    return settings


def main(argv: list[str] | None = None, *, graphql: gh_read.GraphQL | None = None, now: datetime | None = None,
         close: Callable[[str, int, str], None] = gh_write.close_issue, shell: Shell | None = None) -> int:
    """Run one verb. ``graphql``, ``now``, ``close`` and ``shell`` replace the real reader (and its account pin),
    clock, issue writer and command runner, for a test."""
    args = _parser().parse_args(argv)
    reader = gh_read.GhGraphQL()
    try:
        config = read(args.config)
        settings = _settings(args, config)
        if settings is None:
            return EXIT_OK
        repo = repo_of(str(args.config), config)
        if graphql is None and args.verb not in ("sources", "job"):
            pin_gh_token("read and close the repository's issues", owner=repo.partition("/")[0])
        shell = shell or Shell(args.config.absolute().parent, env_prefix_of(config))
        code = _run(Context(settings, repo, graphql or reader, now or _utcnow(), lambda: now or _utcnow(), close, shell),
                    args)
    except StaleEvidenceError as exc:
        print(f"issue_flow {args.verb}: REFUSED: {exc}", file=sys.stderr)
        return EXIT_FINDINGS
    except (gh_write.IssueWriteError, StepError, OSError) as exc:
        print(f"issue_flow {args.verb}: WRITE FAILED: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    except (IssueFlowConfigError, IssueReadError, GhAccountPinError, closer.PlanError) as exc:
        print(f"issue_flow {args.verb}: UNREADABLE: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    if reader.calls:
        print(f"issue_flow {args.verb}: {reader.calls} GraphQL call(s), {reader.points} point(s)", file=sys.stderr)
    return code
