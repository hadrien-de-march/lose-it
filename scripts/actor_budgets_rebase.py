#!/usr/bin/env python3
"""Budgets of the remote CI hosts: capacity shares now, the 7-day peak x 1.5 on a ruled date (actor-budgets 8c, 8d).

    python3 scripts/actor_budgets_rebase.py capacity [--config PATH] [--day YYYY-MM-DD] [--write]
    python3 scripts/actor_budgets_rebase.py peak --on YYYY-MM-DD [--config PATH] [--apply --gh-user LOGIN]

OPERATOR 2026-12-10 16:43 Paris, "Capacity now, peak on 12-17" (DECIDED on hstack#5607, comment 7591556439).

``capacity`` prints (``--write``: writes into the marked block of ``--config``) each host's runner actors at an equal
share of the box's RAM, CPUs and disk (``actor_budgets_capacity``), read from the newest line of the host's history.

``peak --on D`` is the dated re-base and is safe to run every day. Before D (Europe/Paris) it writes nothing and exits
0; once ``<history_dir>/rebase-D.done.json`` exists it writes nothing either. From D it computes, per host and runner
actor, the largest reading of the last 7 days times 1.5, rounded up to a tenth (the 2026-12-01 starting-value ruling),
and refuses (exit 3) when the history spans under ``--min-days`` (default 6). It prints the block and, with ``--apply``,
opens a pull request for it from a fresh clone of the checkout's origin (never an edit of ``main``, never of the
checkout) with a changelog fragment and the line ``Programme: actor-budgets-2026-12/8d``, then writes the done file.
Without ``--apply`` it only prints. Reads: the config and the per-host histories. Writes: the config (``capacity
--write``) or a pull request (``--apply``); nothing on the remote hosts.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import actor_budgets_capacity as cap  # noqa: E402
import actor_budgets_history as history  # noqa: E402
import actor_budgets_remote as remote_cli  # noqa: E402
import actor_budgets_report as report  # noqa: E402
from actor_budgets_remote_config import RemoteConfig, RemoteHost  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
FACTOR = 1.5
WINDOW_DAYS = 7
MIN_DAYS = 6.0
EXIT_REFUSED = 3


class Run(Protocol):
    """Runs one command and returns its stdout; ``env`` carries secrets so they never sit in an argv."""

    def __call__(self, argv: Sequence[str], cwd: Path | None, *, env: Mapping[str, str] | None = None) -> str: ...


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def host_lines(remote: RemoteConfig, host: str, since: datetime.datetime | None = None) -> list[history.Line]:
    path = remote.history(host)
    lines, unreadable = history.read(path, since)
    if unreadable:
        raise cap.CapacityError(f"{host}: {unreadable} unreadable record(s) in {path}; refusing a partial peak")
    return lines


def newest_by_host(remote: RemoteConfig) -> dict[str, history.Line]:
    found: dict[str, history.Line] = {}
    for host in remote.hosts:
        if host.facts:  # a research box is no CI runner host: its facts-backed history gets no runner budget
            continue
        lines = host_lines(remote, host.name)
        if lines:
            found[host.name] = lines[-1]
    return found


def span_days(lines: Sequence[history.Line]) -> float:
    times = [history.parse_time(line.get("taken_at")) for line in lines]
    seen = [when for when in times if when is not None]
    return (max(seen) - min(seen)).total_seconds() / 86400 if len(seen) > 1 else 0.0


def peak_entry(lines: Sequence[history.Line], repo: str, basis: str) -> dict[str, object] | None:
    """The repo's runner actor at peak x 1.5 per capacity resource; None when it has no reading at all."""
    series = report.collect(lines).get(("repo", repo, "none", ""))
    values = series.values if series is not None else {}
    limits = {name: cap.ceil_tenth(max(values[name]) * FACTOR) for name in cap.CAPACITY_RESOURCES if values.get(name)}
    return cap.entry(limits, basis) if limits else None


def peak_budgets(remote: RemoteConfig, now: datetime.datetime, min_days: float) -> cap.Budgets:
    """Every host's runner actors at the 7-day peak x 1.5; a history shorter than ``min_days`` is refused."""
    found: cap.Budgets = {}
    for host in remote.hosts:
        if host.facts:  # no runner budget from its history, and none of its configured caps erased either
            refuse_dropped_caps(remote, host, {})
            continue
        lines = host_lines(remote, host.name, now - datetime.timedelta(days=WINDOW_DAYS))
        expected = {repo for repo, runtime in host.budgets if runtime == "none"}
        repos = set(cap.runner_repos(lines[-1])) if lines else set()
        if not repos and not expected:
            continue
        if not lines:
            raise cap.CapacityError(f"{host.name}: no peak readings for {', '.join(sorted(expected))} in "
                                    f"{remote.history(host.name)}; refusing to drop their budgets")
        if span_days(lines) < min_days:
            raise cap.CapacityError(f"{host.name}: its history spans {span_days(lines):.1f} days, under the {min_days} "
                                    f"days a {WINDOW_DAYS}-day peak needs ({remote.history(host.name)})")
        basis = (f"7-day peak x {FACTOR}, rounded up to a tenth: {len(lines)} measures over "
                 f"{span_days(lines):.1f} days ending {now.astimezone(PARIS).date()} (scripts/actor_budgets_rebase.py)")
        entries = {repo: peak_entry(lines, repo, basis) for repo in sorted(repos | expected)}
        usable = {repo: held for repo, held in entries.items() if held is not None}
        if expected - usable.keys():
            raise cap.CapacityError(f"{host.name}: no peak readings for {', '.join(sorted(expected - usable.keys()))} "
                                    f"in {remote.history(host.name)}; refusing to drop their budgets")
        refuse_dropped_caps(remote, host, usable)
        found[host.name] = usable
    return found


def refuse_dropped_caps(remote: RemoteConfig, host: RemoteHost,
                        generated: Mapping[str, Mapping[str, object]]) -> None:
    """Refuse when any limit configured on a runner budget has no replacement in ``generated``.

    Another resource's readings are no evidence for the missing one, and a block without a cap would delete it
    (a limit the generator never measures, such as ``disk_net_gib_per_hour``, is refused too, never synthesised)."""
    for (repo, runtime), held in sorted(host.budgets.items()):
        if runtime != "none":
            continue
        have = generated.get(repo, {})
        missing = sorted(held.limits.keys() - have.keys())
        if missing:
            raise cap.CapacityError(f"{host.name}/{repo}: no replacement cap for {', '.join(missing)} from "
                                    f"{remote.history(host.name)}; refusing to drop those caps")


def due(on: str, now: datetime.datetime) -> bool:
    return now.astimezone(PARIS).date() >= datetime.date.fromisoformat(on)


def shell(argv: Sequence[str], cwd: Path | None, *, env: Mapping[str, str] | None = None) -> str:
    done = subprocess.run(list(argv), cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if done.returncode:
        said = (done.stderr or done.stdout).strip()
        raise cap.CapacityError(f"`{' '.join(argv[:3])}` exited {done.returncode}: {said}")
    return done.stdout


def _body(on: str) -> str:
    return (f"The dated re-base of the CI hosts' runner budgets, ruled \"Capacity now, peak on 12-17\" "
            f"({cap.RULING}): each runner actor's RAM, CPUs and disk is now its 7-day measured peak x 1.5, rounded up "
            f"to a tenth, written by `scripts/actor_budgets_rebase.py peak --on {on}` between the generated markers of "
            "`.hstack.yaml`. Nothing else of the file changes.\n\nProgramme: actor-budgets-2026-12/8d\n")


def _stage(clone: Path, config: Path, block: str, on: str) -> None:
    """Write the block and the changelog fragment into the clone."""
    target = clone / config.name
    target.write_text(cap.replace_block(target.read_text(encoding="utf-8"), block), encoding="utf-8")
    fragment = clone / "changelog.d" / f"actor-budgets-rebase-{on}.changed.md"
    fragment.write_text(f"- The CI hosts' runner budgets re-based to their 7-day measured peak x 1.5 on {on} "
                        "(programme actor-budgets-2026-12, row 8d; DECIDED on hstack#5607).\n", encoding="utf-8")


def _existing_pr(run: Run, clone: Path, branch: str, env: Mapping[str, str]) -> str:
    """The URL of the open or merged PR of ``branch``, else ''."""
    for state in ("open", "merged"):
        listed = run(["gh", "pr", "list", "--head", branch, "--base", "main", "--state", state, "--json", "url",
                      "--limit", "1"], clone, env=env)
        found = json.loads(listed or "[]")
        if found:
            return str(found[0]["url"])
    return ""


def open_pr(config: Path, block: str, on: str, gh_user: str, run: Run = shell) -> str:
    """Commit the block into a fresh clone of the config checkout's origin, push a branch and open the PR.

    A branch an earlier run already pushed is reused: its PR is returned, or opened, without a second push."""
    origin = run(["git", "-C", str(config.parent), "remote", "get-url", "origin"], None).strip()
    env = {**os.environ, "GH_TOKEN": run(["gh", "auth", "token", "--user", gh_user], None).strip()}
    branch = f"actor-budgets-8d-rebase-{on}"
    title = f"CI host budgets re-based to the 7-day measured peak x 1.5 ({on})"
    with tempfile.TemporaryDirectory(prefix="actor-budgets-rebase-") as tmp:
        clone = Path(tmp) / "clone"
        run(["git", "clone", "--depth", "1", origin, str(clone)], None)
        body = Path(tmp) / "PR_BODY.md"
        body.write_text(_body(on), encoding="utf-8")
        if run(["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"], clone).strip():
            known = _existing_pr(run, clone, branch, env)
            if known:
                return known
        else:
            run(["git", "checkout", "-b", branch], clone)
            _stage(clone, config, block, on)
            run(["git", "add", config.name, "changelog.d"], clone)
            ident = ["-c", f"user.name={gh_user}", "-c", f"user.email={gh_user}@users.noreply.github.com"]
            run(["git", *ident, "commit", "-m", title], clone)
            run(["git", "push", "origin", f"HEAD:{branch}"], clone)
        create = ["gh", "pr", "create", "--head", branch, "--base", "main", "--title", title, "--body-file", str(body)]
        return run(create, clone, env=env).strip()


def cmd_capacity(args: argparse.Namespace, now: datetime.datetime, run: Run) -> int:
    _layout, remote = remote_cli.load_all(Path(args.config))
    day = args.day or now.astimezone(PARIS).date().isoformat()
    budgets = cap.capacity_budgets(newest_by_host(remote), day)
    for host in remote.hosts:
        refuse_dropped_caps(remote, host, budgets.get(host.name, {}))
    block = cap.render(budgets)
    if args.write:
        path = Path(args.config)
        path.write_text(cap.replace_block(path.read_text(encoding="utf-8"), block), encoding="utf-8")
    print(block, end="")
    return 0


def cmd_peak(args: argparse.Namespace, now: datetime.datetime, run: Run) -> int:
    _layout, remote = remote_cli.load_all(Path(args.config))
    done = remote.history("x").parent / f"rebase-{args.on}.done.json"
    if not due(args.on, now) or done.exists():
        why = f"already done: {done.name}" if done.exists() else f"before {args.on} Paris"
        print(f"actor_budgets_rebase: nothing to do ({why})")
        return 0
    block = cap.render(peak_budgets(remote, now, args.min_days))
    print(block, end="")
    if args.apply:
        url = open_pr(Path(args.config), block, args.on, args.gh_user, run)
        done.write_text(json.dumps({"pr": url, "at": now.isoformat()}), encoding="utf-8")
        print(f"actor_budgets_rebase: opened {url}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    capacity = commands.add_parser("capacity", help="equal capacity share per runner actor of each host")
    capacity.add_argument("--day", default="", help="the day in the basis; default today (Europe/Paris)")
    capacity.add_argument("--write", action="store_true")
    capacity.set_defaults(run=cmd_capacity)
    peak = commands.add_parser("peak", help="the dated re-base to the 7-day peak x 1.5")
    peak.add_argument("--on", required=True, help="the date (Europe/Paris) from which it acts, YYYY-MM-DD")
    peak.add_argument("--min-days", type=float, default=MIN_DAYS)
    peak.add_argument("--apply", action="store_true")
    peak.add_argument("--gh-user", default="", help="the gh login whose token opens the PR (required with --apply)")
    peak.set_defaults(run=cmd_peak)
    for sub in (capacity, peak):
        sub.add_argument("--config", default=remote_cli.default_config())
    return top


def main(argv: list[str] | None = None, *, clock: Callable[[], datetime.datetime] = _now, run: Run = shell) -> int:
    """``clock`` and ``run`` are the seams: the time and the command runner a caller (a test) hands in."""
    args = parser().parse_args(argv)
    if args.command == "peak" and args.apply and not args.gh_user:
        print("actor_budgets_rebase: --apply needs --gh-user", file=sys.stderr)
        return 2
    try:
        return int(args.run(args, clock(), run))
    except cap.CapacityError as exc:
        print(f"actor_budgets_rebase: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except (*remote_cli.ERRORS, ValueError) as exc:
        print(f"actor_budgets_rebase: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
