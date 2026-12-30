"""``python3 scripts/followup_drain <verb>``: drain the open MEDIUM sections of the theme trackers.

    plan [--json]               the open sections without a builder, in ranked batches, and who builds the others; it
                                writes nothing
    tick [--no-post]            what the scheduled job runs: fill the queue of prompts, at no AI cost
    queue                       the queued batches, and who took each
    take BATCH --by WHO         take a batch before building it; refused when another builder has it
    give-back BATCH --by WHO    the batch waits again
    dispatch                    launch one headless builder, within its cap; off unless .hstack.yaml turns it on
    job VERB [--which JOB]      render, install, uninstall or report the macOS job that runs `tick` or `dispatch`;
                                `uninstall` and `status` also work while the drain is off

Exit codes: 0 ok, or the drain is off; 1 something was left out of the plan, a builder failed, or the job is not
installed; 2 the config, GitHub or the queue could not be read or written; 3 another builder has the batch.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from _deferral_theme_sections import repo_permission
from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token
from issue_flow import facts, gh_read, launchd_job
from issue_flow.config import IssueFlowConfigError, env_prefix_of, read, repo_of
from issue_flow.model import IssueReadError
from issue_flow.steps import Shell, StepError

from . import decide, dispatch, pushers, reading, render, store, tick
from .config import SECTION, DrainConfigError, Settings, parse
from .model import DrainError, Reading
from .trackers import Access

EXIT_OK, EXIT_FINDINGS, EXIT_UNREADABLE, EXIT_TAKEN = 0, 1, 2, 3
#: The scheduled jobs: ``followup-<which>`` in ``launchd_jobs.py``.
JOBS: Final = ("tick", "dispatch")
READS_GITHUB: Final = frozenset({"plan", "tick", "dispatch"})


def _plan(drain: tick.Drain, args: argparse.Namespace, now: datetime) -> int:
    """What a tick of this moment would find: batches that would leave, and holds that ended, keep no section out."""
    entries, raw = decide.load(drain.state / store.LEDGER), drain.measure(now)
    book = decide.reconcile(entries, raw, now, drain.settings)
    reserved = decide.reserve(decide.load(drain.state / store.RESERVED), book.gone, raw, now, drain.hold)
    queued = [*book.kept, *reserved]
    found = decide.with_takers(raw, entries, now, drain.settings)
    authors = tick.to_authors(drain, found, queued, now)
    found, said = authors.over(found), authors.words(drain.zone)
    batches, waits = tick.to_plan(found, queued, drain.settings)
    kept = {key: entry.batch_id for entry in queued for key in entry.keys}
    waiting = {section.key: kept[section.key] for section in found.free() if section.key in kept}
    if args.json:
        print(render.plan_json(found, batches, waiting, waits, drain.settings.launch_percent, now, said))
    else:
        print(render.summary(found, batches, len(waiting), waits))
        print("\n".join([*render.table(batches, drain.settings.launch_percent, now), "", *render.held_lines(found),
                         *(f"- {line}" for line in [*waits, *said])]))
    return _left_out(found)


def _left_out(found: Reading) -> int:
    for line in found.left_out():
        print(f"followup_drain: left out of the plan: {line}", file=sys.stderr)
    return EXIT_FINDINGS if found.left_out() else EXIT_OK


def _tick(drain: tick.Drain, _args: argparse.Namespace, now: datetime) -> int:
    """A failed pass is written down for the board, then raised; one that left something out exits 1, as ``plan``
    does."""
    try:
        with store.locked(drain.state):
            outcome, found = tick.run(drain, now)
    except Exception as exc:
        store.write_failure(drain.state, now, f"{type(exc).__name__}: {exc}")
        raise
    code = _left_out(found)
    print(f"followup_drain tick: {'OK' if code == EXIT_OK else 'PARTIAL'}: {outcome}")
    return code


def _queue(drain: tick.Drain, _args: argparse.Namespace, now: datetime) -> int:
    entries = [decide.released(entry, now, drain.hold) for entry in decide.load(drain.state / store.LEDGER)]
    print("| batch | theme | owner | parents | effort | queued | taken by |\n|---|---|---|---|---|---|---|")
    for q in entries:
        parents = ", ".join(f"#{key[1]}" for key in q.keys)
        print(f"| {q.batch_id} | {q.theme} | {q.owner} | {parents} | {q.effort} | "
              f"{render.local(q.queued_at, drain.zone)} | {q.taken_by or '-'} |")
    return EXIT_OK


def _take(drain: tick.Drain, args: argparse.Namespace, now: datetime) -> int:
    entry = store.take(drain.state, args.batch, args.by, now, drain.hold)
    print(f"batch {entry.batch_id} is yours ({args.by}); its prompt: {entry.prompt}")
    return EXIT_OK


def _give_back(drain: tick.Drain, args: argparse.Namespace, _now: datetime) -> int:
    print(f"batch {store.give_back(drain.state, args.batch, args.by).batch_id} waits again")
    return EXIT_OK


def _dispatch(drain: tick.Drain, _args: argparse.Namespace, now: datetime) -> int:
    code, outcome = dispatch.run(drain, now)
    print(f"followup_drain dispatch: {'OK' if code == EXIT_OK else 'NOT OK'}: {outcome}",
          file=sys.stdout if code == EXIT_OK else sys.stderr)
    return code


VERBS: Final[dict[str, Callable[[tick.Drain, argparse.Namespace, datetime], int]]] = {
    "plan": _plan, "tick": _tick, "queue": _queue, "take": _take, "give-back": _give_back, "dispatch": _dispatch}


def _job(args: argparse.Namespace, repo: str, shell: Shell) -> int:
    agent = launchd_job.Agent(repo, args.config.absolute(), Path.home(), shell, job=f"followup-{args.which}")
    if args.action == "status":
        return EXIT_OK if launchd_job.status(agent) else EXIT_FINDINGS
    if args.action == "render":
        print(launchd_job.plist_bytes(agent).decode("utf-8"), end="")
    else:
        (launchd_job.install if args.action == "install" else launchd_job.uninstall)(agent)
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="followup_drain", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path(".hstack.yaml"),
                        help="the repository's .hstack.yaml (default: the current directory's)")
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("plan").add_argument("--json", action="store_true")
    verbs.add_parser("tick").add_argument("--no-post", action="store_true", help="queue without the room post")
    verbs.add_parser("queue")
    verbs.add_parser("dispatch")
    for name in ("take", "give-back"):
        verb = verbs.add_parser(name)
        verb.add_argument("batch")
        verb.add_argument("--by", required=True, help="who builds it, for example the session's name")
    job = verbs.add_parser("job")
    job.add_argument("action", choices=("render", "install", "uninstall", "status"))
    job.add_argument("--which", choices=JOBS, default="tick")
    return parser


def github(repo: str) -> Access:
    pin_gh_token("read the repository's deferral trackers", owner=repo.partition("/")[0])
    return Access(repo, gh_read.GhGraphQL(), repo_permission(repo), facts._gh_text)  # one gh runner


def _measure(verb: str, access: Access | None, repo: str, settings: Settings, root: Path
             ) -> Callable[[datetime], Reading]:
    def measure(at: datetime) -> Reading:
        if verb not in READS_GITHUB:
            raise DrainError(f"`{verb}` does not read GitHub")
        source = access or github(repo)  # only now: an off dispatch needs no account, and a tick records a failure
        return reading.measure(source, settings, lambda trackers, parents: reading.builders(
            source, settings, root, at, trackers, parents))

    return measure


def main(argv: list[str] | None = None, *, access: Access | None = None, now: datetime | None = None,
         shell: Shell | None = None) -> int:
    """Run one verb. ``access``, ``now`` and ``shell`` replace GitHub, the clock and the command runner in a test."""
    args = _parser().parse_args(argv)
    try:
        config = read(args.config)
        settings, repo = parse(str(args.config), config), repo_of(str(args.config), config)
        if not settings.enabled and getattr(args, "action", "") not in ("uninstall", "status"):
            print(f"followup_drain: off: {args.config} says `{SECTION}.enabled: false`; nothing was read")
            return EXIT_OK
        root = args.config.absolute().parent
        if args.verb == "job":
            return _job(args, repo, shell or Shell(root, env_prefix_of(config)))

        measure = _measure(args.verb, access, repo, settings, root)
        pushed = pushers.Source(repo, root, str(args.config), config,
                                settings.room.member if settings.room else "")
        drain = tick.Drain(repo, root, store.state_dir(repo, Path.home()), settings, ZoneInfo("Europe/Paris"), measure,
                           lambda shas: pushers.find(pushed, shas),
                           post=not getattr(args, "no_post", False), clock=lambda: now or datetime.now(UTC))
        return VERBS[args.verb](drain, args, drain.clock())
    except store.TakenError as exc:
        print(f"followup_drain {args.verb}: TAKEN: {exc}", file=sys.stderr)
        return EXIT_TAKEN
    except (DrainConfigError, IssueFlowConfigError, DrainError, IssueReadError, GhAccountPinError, StepError,
            OSError) as exc:
        print(f"followup_drain {args.verb}: UNREADABLE: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
