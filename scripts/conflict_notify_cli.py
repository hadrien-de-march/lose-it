"""The command line of ``conflict_notify.py``: the settings, the room, and the real git, gh and owner helpers.

Everything here is read from the repository's own declarations (programme qtp-reference-2026-12, row b4a): the
``conflict_notify`` section and ``repo`` facts of the checkout's `.hstack.yaml` (``conflict_notify_config``), and the
room through the first ``check_platform.room_listeners`` entry of the rendered board config, posted through the
programme-stall ping's own poster (``check_platform.programme_ping.room_poster``), never a second room client. No
user, repository, room or host name is baked in.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

import conflict_notify as notify
import conflict_notify_config as ncfg
import conflict_notify_git as cgit
import conflict_notify_owner as cown
from conflict_notify_gh import gh_caller

OWNER_TIMEOUT_SECONDS: Final = 120
NO_MEMBER: Final = "unassigned"
BoardModules = tuple[ModuleType, ModuleType]
# `hstack room post` relaying the hub's own answer (agent_room/client.py); a hub it cannot reach has no HTTP status.
HUB_ANSWER: Final = re.compile(r"(?:^|: )hstack room: POST \S+: HTTP (\d{3}): (.+)", re.MULTILINE)
# The poster's words when the command timed out or never started: they quote its arguments, the notice's text included.
NEVER_ANSWERED: Final = re.compile(r"hstack room post --to \S+ could not run: ")
PASSING_STATUSES: Final = frozenset({408, 425, 429})  # a timeout or a rate limit: the same post may pass later
SETTINGS_TO_CORRECT: Final = (
    "The sender is `member` of the first check_platform.room_listeners entry; the recipient comes from "
    "conflict_notify (worktree_roots, worktree_prefixes, fallback_member; by default the sender), or from "
    "push_spool.notify for the session that pushed the head. Correct the one the hub names in .hstack.yaml and render "
    "the board config again; the notice stays pending until then")


def _board_modules() -> BoardModules | None:
    """The board's config reader and the programme-stall ping, beside this script when the repository renders the
    board (a dynamic import: the ``check_platform`` package is not part of the scripts group); else None."""
    try:
        return import_module("check_platform.config"), import_module("check_platform.programme_ping")
    except ImportError as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == "check_platform":
            return None  # the package is absent: a repository that renders no board
        raise ncfg.NotifyConfigError(
            f"cannot import check_platform.config or check_platform.programme_ping: {exc}") from exc


def room_error(sender: str, cause: str) -> notify.RoomError:
    """A lasting refusal by the hub (HTTP 4xx) as ``RoomRefused``, naming the settings; any other failure as it is."""
    answer = None if NEVER_ANSWERED.match(cause) else HUB_ANSWER.search(cause)
    if answer is None or not answer[1].startswith("4") or int(answer[1]) in PASSING_STATUSES:
        return notify.RoomError(cause)
    return notify.RoomRefused(f"the hub answered HTTP {answer[1]} to @{sender}: {answer[2].strip()}. "
                              f"{SETTINGS_TO_CORRECT}")


def board_room(load_modules: Callable[[], BoardModules | None] = _board_modules) -> tuple[notify.Room | None, str]:
    """(the room poster, its member) of the first ``check_platform.room_listeners`` entry, or (None, why it is off)."""
    modules = load_modules()
    if modules is None:
        return None, "no check_platform package beside this script: room posts are off"
    board_config, ping = modules
    config_error: type[Exception] = board_config.BoardConfigError
    try:
        listeners: Sequence[object] = board_config.load().room_listeners
    except config_error as exc:
        raise ncfg.NotifyConfigError(f"the board config that names the room is unusable: {exc}") from exc
    if not listeners:
        return None, "check_platform.room_listeners declares no room: room posts are off"
    post: notify.Room = ping.room_poster(listeners[0])
    ping_error: type[Exception] = ping.PingError
    sender = str(getattr(listeners[0], "member"))

    def room(member: str, text: str) -> None:
        try:
            post(member, text)
        except ping_error as exc:
            raise room_error(sender, str(exc)) from exc
    return room, sender


def run_owner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, timeout=OWNER_TIMEOUT_SECONDS,
                          check=False)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(notify.__doc__ or "").split("\n", 1)[0])
    p.add_argument("--checkout", type=Path, default=Path.cwd(), help="clone that runs git merge-tree (default: cwd)")
    p.add_argument("--source-repo", type=Path, help="the shared checkout whose writer leases and worktrees name the "
                   "owner (default: $<repo.env_var_prefix>_REPO)")
    p.add_argument("--config", type=Path, help="the .hstack.yaml to read (default: <checkout>/.hstack.yaml)")
    p.add_argument("--state", type=Path, help="the notice index (default: ~/.hstack/conflict-notify/<owner>__<name>"
                   "/notices.json)")
    p.add_argument("--gh-bin", default="gh", help="the gh CLI (the janitor passes its quota-ledger wrapper)")
    p.add_argument("--dry-run", action="store_true", help="read and print what would be posted; write nothing")
    return p


def _source(args: argparse.Namespace, settings: ncfg.Settings) -> Path:
    variable = f"{settings.env_var_prefix}_REPO"
    source = args.source_repo or (Path(os.environ[variable]) if os.environ.get(variable) else None)
    if source is None:
        raise ncfg.NotifyConfigError(f"--source-repo (or ${variable}) is required to read writer leases")
    return Path(source).resolve()


def _config_path(args: argparse.Namespace) -> Path:
    return Path(args.config or args.checkout / ".hstack.yaml")


def head_pusher(where: Path, config: Mapping[object, object], sender: str) -> cown.PushedBy:
    """Who pushed a commit, as the follow-up drain reads it from this host's push records (``followup_drain.pushers``: a
    session, never a branch's name). What stands in the way is said on stderr; the notice then goes to the fallback."""
    def pushed_by(repo: str, head: str) -> str:
        try:
            from followup_drain import pushers
        except ImportError as exc:
            print(f"conflict-notify: who pushed {head[:12]} is not asked: {exc}", file=sys.stderr)
            return ""
        found = pushers.find(pushers.Source(repo, where.parent, str(where), config, sender), frozenset({head}))
        for note in found.notes:
            print(f"conflict-notify: who pushed {head[:12]}: {note}", file=sys.stderr)
        return found.members.get(head, "")
    return pushed_by


def build(args: argparse.Namespace, settings: ncfg.Settings, config: Mapping[object, object]) -> notify.Deps:
    checkout, source = args.checkout.resolve(), _source(args, settings)
    room, sender = board_room()
    if room is None:
        print(f"conflict-notify: {sender}", file=sys.stderr)
    members = cown.Members(settings.fallback_member or (sender if room else NO_MEMBER), settings.prefixes,
                           settings.roots)
    pushed_by = head_pusher(_config_path(args).absolute(), config, sender if room else "")
    return notify.Deps(
        repo=settings.github, login=settings.janitor_login, gh=gh_caller(args.gh_bin), room=room, tz=settings.timezone,
        conflict=lambda pr, base, head, known: cgit.conflict(checkout, pr, base, head, known),
        owner=lambda pr: cown.resolve(run_owner, source, pr.number, pr.head, members, pushed_by),
        prepare=lambda prs: cgit.fetch(checkout, [p.number for p in prs], {p.base for p in prs}))


def _state(args: argparse.Namespace, settings: ncfg.Settings) -> Path:
    slug = settings.github.replace("/", "__")
    return args.state or Path.home() / ".hstack" / "conflict-notify" / slug / "notices.json"


def _git_out(cwd: Path, *argv: str) -> str:
    done = subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, timeout=OWNER_TIMEOUT_SECONDS,
                          check=False)
    if done.returncode:
        raise ncfg.NotifyConfigError(f"git {' '.join(argv[:2])} in {cwd} exited {done.returncode}: "
                                     f"{done.stderr.strip()}")
    return done.stdout.strip()


def _preview(args: argparse.Namespace, settings: ncfg.Settings, deps: notify.Deps) -> int:
    """A dry run reads fresh refs in a throwaway bare repository, so the janitor's checkout is never written.

    The scratch repository borrows the checkout's objects (alternates) and fetches from the checkout's own origin.
    """
    checkout = args.checkout.resolve()
    origin = _git_out(checkout, "remote", "get-url", "origin")
    if not Path(origin).is_absolute() and ":" not in origin.partition("/")[0] and not origin.startswith("~"):
        origin = str((checkout / origin).resolve())  # a relative local origin means relative to the checkout
    objects = Path(_git_out(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    with tempfile.TemporaryDirectory(prefix="conflict-notify-dry-") as directory:
        scratch = Path(directory)
        _git_out(scratch, "init", "--bare", "--quiet", ".")
        _git_out(scratch, "remote", "add", "origin", origin)
        (scratch / "objects" / "info" / "alternates").write_text(f"{objects}\n", encoding="utf-8")
        scratch_deps = replace(
            deps, conflict=lambda pr, base, head, known: cgit.conflict(scratch, pr, base, head, known),
            prepare=lambda prs: cgit.fetch(scratch, [p.number for p in prs], {p.base for p in prs}))
        minutes = timedelta(minutes=settings.min_age_minutes)
        return notify.execute(scratch_deps, _state(args, settings), minutes, dry_run=True)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = ncfg.read(_config_path(args))
        settings = ncfg.parse(_config_path(args), config)
        if not settings.enabled:
            print("conflict-notify: off (conflict_notify.enabled: false)")
            return 0
        deps = build(args, settings, config)
        if args.dry_run:
            return _preview(args, settings, deps)
    except (ncfg.NotifyConfigError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"conflict-notify: ERROR {type(exc).__name__}: {exc}; nothing written", file=sys.stderr)
        return notify.EXIT_CONFIG
    minutes = timedelta(minutes=settings.min_age_minutes)
    return notify.execute(deps, _state(args, settings), minutes)


if __name__ == "__main__":
    sys.exit(main())
