"""``gh`` reads of a repository under ANOTHER owner, as that owner's mapped account (hstack#4383).

The board's own reader runs as one login (``github_login``). A repository of another organization, such as a pool
member or a consumer under ``Datasight-Platform``, is private to that organization's account, so the board's login
gets a 404 for it and the row reads UNKNOWN. :func:`owner_runner` maps the owner to its account through the daemons'
``_daemon_gh_user_map.json`` (``codex_own_pr._gh_account``); :func:`owner_json` reads through it, cached and counted
like every other board read. A repository of the board's own owner, or an owner the map does not name, keeps the
board's reader.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from deploy_evidence_deadline import run

from check_platform.api_budget import admit
from check_platform.context import ALLOW_ESCAPES_FLAG, TTL_SETTLED_SECONDS, Context, GhRunner, json_key
from check_platform.gh_floor_stop import BOARD_BUCKET, stop_of
from check_platform.gh_throttle import budget_of, retry_throttled
from check_platform.rows import MeasureError, raise_for_gh_failure


@dataclass(frozen=True)
class AccountRunner:
    """A ``gh`` runner that names the GitHub login it runs as: the quota is the login's, whichever owner it reads."""

    account: str
    send: GhRunner

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return self.send(argv)


def bucket_of(ctx: Context, path: str, runner: GhRunner) -> str:
    """The quota bucket ``runner`` spends: its login's, the board's own when that is the board's login. A runner that
    names no login is taken to spend one bucket per repository owner."""
    if not isinstance(runner, AccountRunner):
        return f"owner:{path.split('/')[1].casefold()}"
    login = runner.account.casefold()
    return BOARD_BUCKET if login == ctx.evidence.github_login.casefold() else f"login:{login}"


def account_token(account: str) -> str:
    """That account's token on this machine, whichever account (or ``GH_TOKEN``) is active; without one it raises."""
    env = {key: value for key, value in os.environ.items() if key not in ("GH_TOKEN", "GITHUB_TOKEN")}
    proc = run(["gh", "auth", "token", "--user", account], env=env)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise MeasureError(f"gh auth token --user {account}", (proc.stderr or "no token").strip()[-300:])
    return proc.stdout.strip()


def owner_runner(own_owner: str, repo: str) -> GhRunner | None:
    """A ``gh`` runner for ``repo`` under ANOTHER owner, as that owner's mapped account; ``None``: the board's own
    reader answers. A private repository of another organization is never read, and never 404s, as the board's
    own account."""
    owner = repo.split("/", 1)[0]
    if owner == own_owner:
        return None
    try:
        from codex_own_pr._gh_account import expected_account  # optional scripts group
    except ModuleNotFoundError as exc:
        if exc.name not in ("codex_own_pr", "codex_own_pr._gh_account"):
            raise
        return None
    account = expected_account(owner=owner)
    if not account:
        return None

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return run(["gh", *argv], env={**os.environ, "GH_TOKEN": account_token(account)})

    return AccountRunner(account, runner)


def _owned_text(ctx: Context, path: str, options: Sequence[str], runner: GhRunner) -> str:
    """One live read as the path's owner, admitted and counted when sent; not sent once the quota floor refused an
    earlier read of the same login in this run."""
    argv, stop, bucket = ["api", path, *options], stop_of(ctx.gh), bucket_of(ctx, path, runner)
    proc = stop.answer(bucket, argv)
    if proc is None:
        admit(ctx.gh, argv)
        ctx.gh.calls += 1
        proc = stop.note(bucket, retry_throttled(budget_of(ctx.gh), lambda: runner(argv), f"gh api {path}"))
    if proc.returncode != 0:
        raise_for_gh_failure(f"gh api {path}", (proc.stderr or proc.stdout).strip()[-300:])
    return proc.stdout


def _owned_read(ctx: Context, path: str, jq: str, runner: GhRunner) -> object:
    return json.loads(_owned_text(ctx, path, ["--jq", jq], runner))


def owner_lines(ctx: Context, path: str, needle: str, *, runner: GhRunner | None) -> list[str]:
    """The lines of a text answer (a job log) that contain ``needle``, through ``runner`` or the board's reader for
    ``None``. ``gh`` sends the log of a job that printed in colour only with :data:`ALLOW_ESCAPES_FLAG`; the owner's
    lines keep the escape sequences they carry."""
    if runner is None:
        return ctx.gh.lines(path, needle)
    owned = runner
    found = ctx.gh.remember(
        f"lines:{path}|{needle}|as-owner", TTL_SETTLED_SECONDS,
        lambda: [line for line in _owned_text(ctx, path, [ALLOW_ESCAPES_FLAG], owned).splitlines() if needle in line])
    return [str(line) for line in found] if isinstance(found, list) else []


def owner_json(ctx: Context, path: str, *, jq: str, ttl: float, runner: GhRunner | None,
               before_live: Callable[[], None] | None = None) -> object:
    """``gh api <path> --jq <jq>`` through ``runner`` (an :func:`owner_runner`), or the board's reader for ``None``.

    The owner's answer is cached under its own key (``|as-owner``), so it never mixes with an answer the board's
    login gave for the same path, and counts one call when it runs. ``before_live`` runs on a cache MISS only, just
    before the call is counted: a caller's call budget refuses there, so a fresh cached answer is still served once
    the budget is spent (hstack#5711).
    """
    if runner is None:
        return ctx.gh.json(path, jq=jq, ttl=ttl, before_live=before_live)
    owned = runner

    def produce() -> object:
        if before_live is not None:
            before_live()
        return _owned_read(ctx, path, jq, owned)

    return ctx.gh.remember(owner_json_key(path, jq, owned=True), ttl, produce)


def owner_json_key(path: str, jq: str, *, owned: bool) -> str:
    """The cache key :func:`owner_json` reads ``path`` under: the owner's answer has its own."""
    return json_key(path, jq) + ("|as-owner" if owned else "")


def owner_json_uncached(ctx: Context, path: str, *, jq: str, runner: GhRunner | None,
                        before_live: Callable[[], None] | None = None) -> object:
    """:func:`owner_json` that never reads or writes the cache: a verification read that must see GitHub NOW. It is a
    live call, so ``before_live`` (the caller's budget check) always runs and the call is counted."""
    if before_live is not None:
        before_live()
    if runner is None:
        return ctx.gh.json_uncached(path, jq=jq)
    ctx.gh.may_read_uncached("REST")
    return _owned_read(ctx, path, jq, runner)


def owner_asker(ctx: Context, jq: str) -> Callable[[str], object]:
    """An uncached read of ``repos/<owner>/<name>/...`` paths, each as its owner's account. Where this machine has no
    login of that account, the board's own login asks for that owner's paths, and stderr says so once. The login is
    looked up before the owner's first read, so a missing one costs no counted call."""
    own, runners = ctx.repo.split("/", 1)[0].casefold(), dict[str, GhRunner | None]()

    def reader_of(owner: str, name: str) -> GhRunner | None:
        runner = owner_runner(own, f"{owner}/{name}")
        if isinstance(runner, AccountRunner):
            try:
                account_token(runner.account)
            except MeasureError as exc:
                print(f"check-platform: {owner} is read with the board's own login: {exc}", file=sys.stderr)
                return None
        return runner

    def ask(path: str) -> object:
        owner, name = path.casefold().split("/")[1:3]
        if owner not in runners:
            runners[owner] = reader_of(owner, name)
        return owner_json_uncached(ctx, path, jq=jq, runner=runners[owner])

    return ask
