"""The verbs of ``python3 scripts/push_spool``: submit, status, wait, tick, job, and work (a tick starts it).

    submit --worktree <abs> --branch <b> --session <id> (--pr N | --title <t> --body-file <f> [--base <b>])
           [--body-file <f>] [--review-json <abs>] [--priority <decision comment URL>] [--notify <room member>]
           [--check]
    status [--session <id>]
    wait <request-id> [--timeout-seconds 140]

Exit codes: 0 done (``wait``: pushed); 1 ``job status``: not loaded, or not this checkout's; 2 refused or unreadable;
3 ``wait``: refused, failed or replaced; 4 ``wait``: not ended in time.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from . import launchd_job, notices, worker
from . import submit as submitting
from . import tick as ticking
from .config import Repo, Settings, find, load
from .processes import run_command
from .pushing import Tools
from .store import Request, Spool, SpoolError

EXIT_REFUSED: Final = 2
#: ``wait`` fits one bounded foreground call of an agent; it asks again when it needs longer.
WAIT_SECONDS: Final = 140.0


@dataclass(frozen=True)
class Service:
    """This run's settings, repository, spool and clock."""

    config: Path
    settings: Settings
    repo: Repo
    spool: Spool

    @property
    def scripts(self) -> Path:
        return self.config.parent / "scripts"


def _now() -> datetime:
    return datetime.now(UTC)


def _add_order(order: argparse.ArgumentParser) -> None:
    """The options of ``submit``."""
    order.add_argument("--worktree", type=Path, required=True)
    order.add_argument("--branch", required=True)
    order.add_argument("--session", required=True, help="who submits: the outcome log and the notice follow it")
    order.add_argument("--head", metavar="COMMIT",
                       help="the commit you tested; refused while the worktree is on another")
    order.add_argument("--pr", type=int, help="the open pull request; without it, one is opened when none is open")
    order.add_argument("--title", help="a new pull request's title")
    order.add_argument("--body-file", type=Path, help="the pull request's body, copied now")
    order.add_argument("--base", help="a new pull request's base branch (default main)")
    order.add_argument("--review-json", type=Path, help="absolute path that gets {repo, pr, head} once pushed")
    order.add_argument("--priority", metavar="URL", help="the comment recording the decision this push carries out: "
                                                         "it starts before the others")
    order.add_argument("--notify", metavar="MEMBER", help="the room member told when it does not land")
    order.add_argument("--check", action="store_true", help="only say whether it would be taken; queue nothing")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="push_spool", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, help="the .hstack.yaml to read (default: this checkout's)")
    verbs = parser.add_subparsers(dest="verb", required=True)
    order = verbs.add_parser("submit", help="queue the commit a worktree is on, then end your turn")
    _add_order(order)
    shown = verbs.add_parser("status", help="one line per request, in the order they start")
    shown.add_argument("--session")
    waited = verbs.add_parser("wait", help="wait for one request to end")
    waited.add_argument("request_id")
    waited.add_argument("--timeout-seconds", type=float, default=WAIT_SECONDS)
    verbs.add_parser("tick", help="start the workers that are due (the service's command)")
    verbs.add_parser("work", help="push one request (a tick's command)").add_argument("request", type=Path)
    job = verbs.add_parser("job", help="the macOS service that ticks every minute")
    job.add_argument("action", choices=("render", "install", "uninstall", "status"))
    return parser


def _submit(service: Service, args: argparse.Namespace) -> int:
    if not service.settings.enabled:
        raise SpoolError(f"{service.config}: push_spool.enabled is false; push with scripts/pr-push.sh")
    now = _now()
    submitting.check_service(service.spool, now)
    ruling = None if args.priority is None else submitting.check_ruling(args.priority, service.repo)
    room = notices.board_room()
    if args.notify is not None:
        if room is None:
            raise SpoolError("--notify: this repository declares no room, so nobody would be told")
        notices.check_member(args.notify, service.settings.notify, room.sender)
    order = submitting.Order(args.worktree, args.branch, args.session, args.pr, args.title, args.body_file,
                             args.review_json, args.base, ruling, args.notify, args.head)
    if args.check:
        submitting.check(order, service.repo, run_command)
        print(f"{order.branch} would be taken; nothing is queued")
        return 0
    request = submitting.submit(service.spool, order, service.repo, run_command, now)
    print(f"submitted {request.id}: {request.branch} at {request.expected_head}")
    print(f"result: {service.spool.result_path(request.id)}")
    print(f"follow: python3 scripts/push_spool wait {request.id}")
    if room is None:
        print("no room is declared, so nobody is told when it does not land: read the result")
    return 0


def _with_notices(service: Service, step: Callable[[], int]) -> int:
    """Run a tick or a worker, then post what is due even when it raised; the worse of the two exits."""
    code = EXIT_REFUSED
    try:
        code = step()
    except (SpoolError, OSError) as exc:
        print(f"push_spool: {exc}", file=sys.stderr)
    room = notices.board_room()
    if room is None:
        return code
    settings = service.settings
    failed = notices.notify_pass(service.spool, settings.notify, room, _now(), settings.timezone)
    return max(code, EXIT_REFUSED if failed else 0)


def _tick(service: Service, _args: argparse.Namespace) -> int:
    if not service.settings.enabled:
        print(f"push-spool tick: off ({service.config}: push_spool.enabled is false)")
        return 0
    command = [sys.executable, str(service.scripts / "push_spool"), "--config", str(service.config), "work"]
    start = ticking.starter(service.spool, command)
    return _with_notices(service, lambda: ticking.tick(service.spool, service.settings.max_workers, start, _now()))


def _work(service: Service, args: argparse.Namespace) -> int:
    from codex_own_pr._gh_account import pin_gh_token  # scripts/, for a real push only

    owner = service.repo.github.partition("/")[0]
    tools = Tools(service.repo.github, service.repo.slug, service.scripts, run_command, _now)

    def prepare(request: Request) -> None:
        pin_gh_token("push the spool's commits", repo_root=str(service.config.parent), owner=owner)
        worker.take_identity(request, os.environ)

    return _with_notices(service, lambda: worker.work(service.spool, args.request, tools, service.settings.timezone,
                                                      prepare))


def _status(service: Service, args: argparse.Namespace) -> int:
    return ticking.status(service.spool, args.session)


def _wait(service: Service, args: argparse.Namespace) -> int:
    return ticking.wait(service.spool, args.request_id, args.timeout_seconds, service.settings.timezone)


def _job(service: Service, args: argparse.Namespace) -> int:
    job = launchd_job.Job(service.repo, service.config, Path.home())
    if args.action == "render":
        sys.stdout.write(launchd_job.plist_bytes(job).decode())
    elif args.action == "status":
        return 0 if launchd_job.status(job) else 1
    elif args.action == "uninstall":
        launchd_job.uninstall(job)
    else:
        launchd_job.install(job)
    return 0


VERBS: Final[dict[str, Callable[[Service, argparse.Namespace], int]]] = {
    "submit": _submit, "status": _status, "wait": _wait, "tick": _tick, "work": _work, "job": _job}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = (args.config or find(Path(__file__).absolute().parent)).absolute()
        settings, repo = load(config)
        return VERBS[args.verb](Service(config, settings, repo, Spool(repo.folder(Path.home()))), args)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"push_spool {args.verb}: REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
