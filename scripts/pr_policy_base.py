#!/usr/bin/env python3
"""Read the base-owned ``pr_policy`` / ``issues`` knobs of ``.hstack.yaml`` and judge an idle draft (hstack#4328).

``pr_policy.draft_hold`` (``forbidden`` default | ``result_pr``) and ``issues.agent_close`` (``direct`` default |
``ledger_pr``) are policy, so they are read from the BASE revision (``git show origin/<base>:.hstack.yaml``), never
from the worktree: a PR that flips its own value must not be judged against it. ``hstack.pr_policy_knobs`` validates the
same shape at load time; ``tests/test_pr_policy_base.py`` pins that both readers accept and refuse the same inputs.

Usage:
  pr_policy_base.py get <draft_hold|agent_close> [--repo-root DIR] [--base-ref main] [--repo OWNER/NAME]
  pr_policy_base.py idle-drafts [--hours 24] [--now ISO8601] < gh-pr-list.json

With ``--repo`` the knob is the one of THAT repository: read from the checkout when its ``origin`` is that repository,
and from the repository's default branch through ``gh api`` when it is not, so a script run from one checkout never
applies its policy to the drafts of another.

``idle-drafts`` reads ``gh pr list --json number,title,url,updatedAt,commits`` on stdin and prints one line per draft
whose last commit AND last update are both older than ``--hours``.

Exit codes: 0 ok; 2 a malformed value or an unreadable base config (named on stderr); 64 usage.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

KEYS = {
    "draft_hold": ("pr_policy", ("forbidden", "result_pr"), "forbidden"),
    "agent_close": ("issues", ("direct", "ledger_pr"), "direct"),
}
DEFAULT_IDLE_HOURS = 24


class PolicyError(Exception):
    """A malformed knob or an unreadable base config; the message names the key and the revision."""


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PolicyError(f"git {' '.join(args)} could not run in {root}: {exc}") from exc
    if done.returncode != 0:
        raise PolicyError(f"git {' '.join(args)} failed in {root} (rc={done.returncode}): {done.stderr.strip()}")
    return done.stdout


def read_base_config(root: Path, base_ref: str) -> str | None:
    """The base ``.hstack.yaml`` text, or ``None`` when the file is confirmed absent at ``origin/<base_ref>``."""
    revision = f"origin/{base_ref}"
    if not _git(root, "ls-tree", "--name-only", revision, ".hstack.yaml").strip():
        return None
    return _git(root, "show", f"{revision}:.hstack.yaml")


def origin_slug(root: Path) -> str | None:
    """``owner/name`` of the checkout's ``origin``; ``None`` for no checkout, no origin, or a non-GitHub URL.

    Only those three are an absent identity. A git that cannot run, times out or reads a corrupt configuration is
    an operational failure, and it propagates with git's own message instead of selecting the API fallback.
    """
    try:
        done = subprocess.run(["git", "-C", str(root), "config", "--get", "remote.origin.url"],
                              capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PolicyError(f"git config --get remote.origin.url could not run in {root}: {exc}") from exc
    if done.returncode == 1 and not done.stderr.strip():
        return None
    if done.returncode == 128 and "not a git repository" in done.stderr:
        return None
    if done.returncode != 0:
        raise PolicyError(f"git config --get remote.origin.url failed in {root} (rc={done.returncode}): {done.stderr.strip()}")
    url = done.stdout.strip()
    match = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url)
    return match.group(1) if match else None


def _repository_problem(slug: str) -> str:
    """Why ``gh`` cannot read the repository itself ("" when it can), so a 404 on its config is a missing file and
    not a hidden repository; the cause is kept for the error that reports it."""
    try:
        done = subprocess.run(["gh", "api", f"repos/{slug}", "--jq", ".full_name"],
                              capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"the repository probe could not run: {exc}"
    if done.returncode != 0:
        return f"the repository probe failed (rc={done.returncode}): {done.stderr.strip()}"
    return "" if done.stdout.strip() else "the repository probe answered with no repository name"


def read_github_config(slug: str) -> str | None:
    """The ``.hstack.yaml`` on the default branch of ``slug`` (``None`` when the repository has none)."""
    try:
        done = subprocess.run(
            ["gh", "api", f"repos/{slug}/contents/.hstack.yaml", "--jq", ".content"],
            capture_output=True, text=True, check=False, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PolicyError(f"gh api repos/{slug}/contents/.hstack.yaml could not run: {exc}") from exc
    if done.returncode != 0:
        problem = _repository_problem(slug) if "HTTP 404" in done.stderr else ""
        if "HTTP 404" in done.stderr and not problem:
            return None
        detail = f"; {problem}" if problem else ""
        raise PolicyError(
            f"gh api repos/{slug}/contents/.hstack.yaml failed (rc={done.returncode}): {done.stderr.strip()}{detail}"
        )
    try:
        # The API wraps the body every 60 characters; anything else outside the alphabet is corruption, not padding.
        return base64.b64decode("".join(done.stdout.split()), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise PolicyError(f"repos/{slug}/contents/.hstack.yaml did not decode as base64 UTF-8: {exc}") from exc


def _block(text: str, name: str, revision: str) -> dict[object, object] | None:
    try:
        import yaml
    except ImportError as exc:  # a bare system python3 on a runner or in a hook (hstack#4376)
        raise PolicyError(
            f"PyYAML is not importable under {sys.executable}; run this script with an interpreter that has it "
            f"(the project venv, or `pip install pyyaml`) to read {revision}:.hstack.yaml: {exc}"
        ) from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"{revision}:.hstack.yaml is not valid YAML: {exc}") from exc
    if data is None:
        return None
    if not isinstance(data, dict):
        raise PolicyError(f"{revision}:.hstack.yaml must be a mapping at the top level; got {type(data).__name__}")
    if name not in data:
        return None
    block = data[name]
    if not isinstance(block, dict):
        raise PolicyError(f"{revision}:.hstack.yaml: `{name}` must be a mapping when present; got {block!r}")
    return block


def resolve_all(text: str | None, revision: str = "origin/main") -> dict[str, str]:
    """Both knobs of config ``text`` (``None`` = file absent), validated exactly like the loader: unknown keys and
    a bad value in EITHER block fail, whichever knob the caller asked for."""
    values = {key: default for key, (_block_name, _modes, default) in KEYS.items()}
    if text is None:
        return values
    for key, (block_name, modes, default) in KEYS.items():
        block = _block(text, block_name, revision)
        if block is None:
            continue
        unknown = sorted(str(k) for k in block if k != key)
        if unknown:
            raise PolicyError(f"{revision}:.hstack.yaml: `{block_name}` has unknown keys: {', '.join(unknown)}")
        value = block.get(key, default)
        if value not in modes:
            raise PolicyError(
                f"{revision}:.hstack.yaml: `{block_name}.{key}` must be one of {list(modes)}; got {value!r}"
            )
        values[key] = str(value)
    return values


def resolve(text: str | None, key: str, revision: str = "origin/main") -> str:
    """The validated value of ``key`` in config ``text`` (``None`` = file absent = the default)."""
    return resolve_all(text, revision)[key]


def _parse_time(value: object, what: str) -> datetime:
    if not isinstance(value, str):
        raise PolicyError(f"{what} must be an ISO-8601 string; got {value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PolicyError(f"{what} is not an ISO-8601 time: {value!r}") from exc
    if parsed.tzinfo is None:
        raise PolicyError(f"{what} carries no time zone, so it cannot be compared with now: {value!r}")
    return parsed


def _last_commit(entry: dict[str, object]) -> datetime:
    commits = entry.get("commits")
    if not isinstance(commits, list) or not commits:
        raise PolicyError(f"PR #{entry.get('number')}: gh returned no `commits`; cannot date the last commit")
    dates = [_parse_time(c.get("committedDate") if isinstance(c, dict) else None, "committedDate") for c in commits]
    return max(dates)


def idle_drafts(prs: list[dict[str, object]], now: datetime, hours: int = DEFAULT_IDLE_HOURS) -> list[dict[str, object]]:
    """The drafts whose last commit and last update are BOTH older than ``hours`` before ``now``."""
    cutoff = now - timedelta(hours=hours)
    idle = []
    for pr in prs:
        updated = _parse_time(pr.get("updatedAt"), f"PR #{pr.get('number')} updatedAt")
        if updated < cutoff and _last_commit(pr) < cutoff:
            idle.append(pr)
    return idle


def _idle_line(pr: dict[str, object]) -> str:
    return f"#{pr['number']} {pr.get('title', '')!r} last update {pr['updatedAt']} url={pr.get('url', '')}"


def _cmd_idle(args: argparse.Namespace) -> int:
    try:
        prs = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise PolicyError(f"stdin is not JSON from `gh pr list --json`: {exc}") from exc
    if not isinstance(prs, list):
        raise PolicyError(f"stdin must be a JSON list from `gh pr list --json`; got {type(prs).__name__}")
    now = _parse_time(args.now, "--now") if args.now else datetime.now(UTC)
    for pr in idle_drafts(prs, now, args.hours):
        print(_idle_line(pr))
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    target = str(args.repo).strip()
    here = origin_slug(root)
    if target and (here is None or here.casefold() != target.casefold()):
        text, revision = read_github_config(target), f"{target}@default-branch"
    else:
        text, revision = read_base_config(root, args.base_ref), f"origin/{args.base_ref}"
    print(resolve(text, args.key, revision))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    get = sub.add_parser("get", help="print one knob read from the base revision")
    get.add_argument("key", choices=sorted(KEYS))
    get.add_argument("--repo-root", default=".")
    get.add_argument("--base-ref", default="main")
    get.add_argument("--repo", default="", help="OWNER/NAME the knob is read for; default: this checkout")
    get.set_defaults(func=_cmd_get)
    idle = sub.add_parser("idle-drafts", help="print the drafts idle for --hours, from gh JSON on stdin")
    idle.add_argument("--hours", type=int, default=DEFAULT_IDLE_HOURS)
    idle.add_argument("--now", default="")
    idle.set_defaults(func=_cmd_idle)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except PolicyError as exc:
        print(f"pr_policy_base: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
