"""Section ``ci``: did the pool's guest record reach every repository it covers (hstack#4855).

The scaler publishes ``POOL_GUEST_RECORD`` (``hcloud_ci_scaler_pool_guest_record.py``) to every repository a guest
box's probe listed, for that repository's weekly shard wall check. A repository the scaler's GitHub App is not
installed on refuses the write. The scaler proves it from the installation's own repository list, logs a WARN
instead of failing its exit code (so its daemon row stays green and a real failure still shows there), and states
it in ``hcloud-ci-scaler.pool-guest-record.unpublished.json`` beside its served ledger on every tick that publishes:

* WARN ``scaler_guest_record_unpublished/<repo>``: one row per repository the App is not installed on, naming the fix;
* PASS ``scaler_guest_record_unpublished``: the newest tick found the App installed on every repository it covers;
* NA: no ``check_platform.pool_served_ledger``, or no state file beside it (no guest boxes, or an older scaler);
* UNMEASURED: the file was last written over ``STALE_SECONDS`` ago (the scaler is not ticking, or dies earlier);
* UNKNOWN: the file cannot be read, or names a repository that is not ``owner/name``.

Every other publish failure is not graded here: the scaler logs it FATAL and fails its exit code, which the daemon
row shows.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "ci"
ROW = "scaler_guest_record_unpublished"
#: The state file's name and schema version; equal to the scaler's (a test pins both).
STATE_NAME = "hcloud-ci-scaler.pool-guest-record.unpublished.json"
STATE_VERSION = 1
VARIABLE = "POOL_GUEST_RECORD"
#: The scaler ticks every minute and rewrites the file on each tick that publishes.
STALE_SECONDS = 1800
TARGET = f"the scaler's GitHub App is installed on every repository the pool's {VARIABLE} covers"
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Unpublished:
    """The state file: when the scaler last wrote it, and ``repo -> why`` for each repository lacking the App."""

    updated: datetime
    uninstalled: dict[str, str]


def _state(path: Path) -> Unpublished:
    """The scaler's state; an unreadable or misshapen file raises naming it."""
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(node, dict) or node.get("v") != STATE_VERSION:
            raise ValueError(f"expected a version-{STATE_VERSION} state object, got {str(node)[:200]}")
        uninstalled = node["uninstalled"]
        if not isinstance(uninstalled, dict) or not all(
                isinstance(repo, str) and _REPO_RE.fullmatch(repo) and isinstance(why, str)
                for repo, why in uninstalled.items()):
            raise ValueError(f"uninstalled must map owner/name to a reason, got {uninstalled!r}"[:300])
        return Unpublished(parse_instant(str(node["updated"])), dict(uninstalled))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _warn(ctx: Context, state: Unpublished, repo: str, evidence: tuple[str, ...]) -> Row:
    value = f"{VARIABLE} not published to {repo} as of {ctx.when(state.updated)}: {state.uninstalled[repo]}"
    return Row(f"{ROW}/{repo}", SECTION, Status.WARN, value[:VALUE_CHARS], TARGET, evidence,
               action=f"install the scaler's GitHub App on {repo} (or add it to the installation's selected "
                      f"repositories); until then {repo}'s weekly shard wall check reads every shard on a guest "
                      "box as UNMEASURED")


def _rows(ctx: Context, path: Path) -> list[Row]:
    evidence = (str(path),)
    if not path.exists():
        return [Row(ROW, SECTION, Status.NA, f"no guest record state at {path}: no pool scaler on this host "
                                             "publishes a guest record", TARGET, evidence)]
    state = _state(path)
    age = (ctx.now - state.updated).total_seconds()
    if age > STALE_SECONDS:
        return [Row(ROW, SECTION, Status.UNMEASURED, f"last written {ctx.when(state.updated)} ({age / 60.0:.0f} min "
                                                     "ago)", TARGET, evidence,
                    action="the scaler stopped writing it, so it is not ticking or its guest record step dies "
                           "before it publishes: read its launchd log for FATAL and bring it back")]
    if not state.uninstalled:
        return [Row(ROW, SECTION, Status.PASS, f"the tick of {ctx.when(state.updated)} found the App installed on "
                                               f"every repository it publishes {VARIABLE} to", TARGET, evidence)]
    return [_warn(ctx, state, repo, evidence) for repo in sorted(state.uninstalled)]


def collect(ctx: Context) -> list[Row]:
    ledger = ctx.board.pool_served_ledger
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset",
                    "no target")]
    path = expand(ledger, ctx.home).with_name(STATE_NAME)
    return guarded(ROW, SECTION, TARGET, lambda: _rows(ctx, path))
