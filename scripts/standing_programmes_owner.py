"""Who drives each standing programme, and which of its rows are built in another repository (loseit-reference-2026-12/a3).

A consumer's board once read 9 of 24 programmes STALLED for up to 94 h with nothing saying WHOSE they were, so no
session picked them up. A plan's front matter now declares its owner, beside the managed ``programme`` block::

    ---
    owner: execution          # the room member that drives the programme (a comment gives the evidence)
    hstack_rows: [H1]         # optional: rows whose PRs live in the hstack repository, not this one
    programme:
      id: ...

``owner`` and ``hstack_rows`` may also sit INSIDE ``programme:``; declared in both places with different values is a
named problem. Neither is ever inferred from the plan's prose.

* A programme that is not ``done`` and declares no owner reads WARN or FAIL "no owner declared", naming the plan.
  The level is ``standing_programmes.owner_required`` in the base ``.hstack.yaml``: ``warn`` (the default, so a
  consumer's board does not break at sync), ``fail`` or ``off`` (an unquoted ``off`` is read as off).
  ``standing_programmes.owners`` optionally lists the allowed names (the consumer's room members); an owner
  outside it FAILs whatever the level.
* A STALLED line names the owner beside it (``owner <name>`` or ``owner NONE DECLARED``).
* ``hstack_rows`` names rows of the plan built in the hstack repository (``standing_programmes.hstack_repo``,
  ``<owner>/<repo>``). While one of them is unbuilt, an OPEN PR of that repository whose body carries the line
  ``Programme: <id>`` keeps the programme in flight, as a PR of this repository does. In the hstack repository itself
  this is a no-op. A plan with ``hstack_rows`` and no ``hstack_repo`` knob says so on its stall line.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from standing_programmes_prs import KNOB, Unreadable, naming, parse_listing, yaml_load

if TYPE_CHECKING:
    from check_standing_programmes import Programme

OWNER_KEY = "owner"
ROWS_KEY = "hstack_rows"
REQUIRED_LEVELS = {"warn": "WARN", "fail": "FAIL", "off": ""}
OPEN_ROW_STATES = frozenset({"todo", "building", "operational"})
STALLED = "STALLED"
#: ``() -> {number: body}`` of the other repository's open PRs, read at most once per run.
HstackListing = Callable[[], Mapping[int, str]]
Lines = list[tuple[str, str]]


@dataclass(frozen=True)
class OwnerPolicy:
    """The owner knobs of the base ``.hstack.yaml``'s ``standing_programmes`` block."""

    required: str = "warn"
    owners: tuple[str, ...] | None = None
    hstack_repo: str | None = None


def owner_policy(config_text: str, source: str) -> OwnerPolicy:
    """The owner knobs of a config text; an absent text, block or key is the default. A bad knob is ``Unreadable``."""
    raw = yaml_load(config_text, source) if config_text.strip() else {}
    block = raw.get(KNOB) if isinstance(raw, dict) else None
    if not isinstance(block, dict):
        return OwnerPolicy()
    required, owners, repo = block.get("owner_required", "warn"), block.get("owners"), block.get("hstack_repo")
    required = "off" if required is False else required  # YAML 1.1 reads an unquoted off as false
    if required not in REQUIRED_LEVELS:
        raise Unreadable(f"{source}: {KNOB}.owner_required must be one of {sorted(REQUIRED_LEVELS)}; got {required!r}")
    names = isinstance(owners, list) and owners and all(isinstance(o, str) and o for o in owners)
    if owners is not None and not names:
        raise Unreadable(f"{source}: {KNOB}.owners must be a non-empty list of names; got {owners!r}")
    if repo is not None and not (isinstance(repo, str) and repo.count("/") == 1 and " " not in repo):
        raise Unreadable(f"{source}: {KNOB}.hstack_repo must be '<owner>/<repo>'; got {repo!r}")
    return OwnerPolicy(required, tuple(owners) if owners else None, repo)


def fetch_repo_prs(repo_root: Path, repo: str) -> dict[int, str]:
    """``repo``'s open PRs and their bodies, from ``gh``; any failure is ``Unreadable``, naming the repository."""
    argv = ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "1000", "--json", "number,body"]
    try:
        result = subprocess.run(argv, cwd=repo_root, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise Unreadable(f"cannot run {' '.join(argv)}: {type(exc).__name__}: {exc}") from exc
    if result.returncode:
        raise Unreadable(f"gh pr list --repo {repo} failed (exit {result.returncode}): {result.stderr.strip()}")
    return parse_listing(result.stdout, f"gh pr list --repo {repo}")


def lister(repo_root: Path, policy: OwnerPolicy, injected: Mapping[int, str] | None = None) -> HstackListing | None:
    """The one-shot reader of the other repository's open PRs: ``injected`` when given, else ``gh`` read lazily once."""
    if injected is not None:
        return lambda: dict(injected)
    if policy.hstack_repo is None:
        return None
    repo = policy.hstack_repo
    cache: list[Mapping[int, str]] = []

    def read() -> Mapping[int, str]:
        if not cache:
            cache.append(fetch_repo_prs(repo_root, repo))
        return cache[0]

    return read


def _fields(header: object, key: str) -> list[object]:
    """Every declared value of ``key``: top level first, then inside ``programme:``."""
    block = header.get("programme") if isinstance(header, dict) else None
    return [src[key] for src in (header, block) if isinstance(src, dict) and key in src]


def _owner(header: object, status: str, rel: str, policy: OwnerPolicy) -> tuple[str | None, Lines]:
    values = _fields(header, OWNER_KEY)
    if not values:
        level = REQUIRED_LEVELS[policy.required]
        if status == "done" or not level:
            return None, []
        return None, [(level, f"no owner declared: add a top-level 'owner: <room member>' beside 'programme:' in "
                              f"{rel}, the session that drives it ({KNOB}.owner_required: {policy.required})")]
    if len({str(v) for v in values}) > 1:
        return None, [("FAIL", f"owner is declared twice in {rel} with different values {values!r}")]
    owner = values[0]
    if not isinstance(owner, str) or not owner.strip() or (policy.owners and owner not in policy.owners):
        allowed = f", one of {list(policy.owners)}" if policy.owners else ""
        return None, [("FAIL", f"owner {owner!r} in {rel} must be a non-empty name{allowed}")]
    return owner, []


def _rows(header: object, programme: Programme, rel: str) -> tuple[tuple[str, ...], Lines]:
    values = _fields(header, ROWS_KEY)
    if not values:
        return (), []
    raw = values[0]
    if len(values) > 1 and values[0] != values[1]:
        return (), [("FAIL", f"{ROWS_KEY} is declared twice in {rel} with different values {values!r}")]
    if not isinstance(raw, list) or not raw or not all(isinstance(k, (str, int)) for k in raw):
        return (), [("FAIL", f"{ROWS_KEY} in {rel} must be a non-empty list of row ids, got {raw!r}")]
    keys = tuple(str(k) for k in raw)
    unknown = sorted(set(keys) - {pr.key for pr in programme.prs})
    if unknown:
        return (), [("FAIL", f"{ROWS_KEY} in {rel} names rows the plan does not have: {unknown}")]
    return keys, []


def _stalled(lines: Sequence[tuple[str, str]]) -> bool:
    return any(reason.startswith(STALLED) for _, reason in lines)


def _in_flight(lines: Lines, programme: Programme, rows: Sequence[str], policy: OwnerPolicy,
               hstack: HstackListing | None) -> Lines:
    """``lines`` with the stall replaced by "in flight" when an open PR of ``hstack_repo`` names the programme."""
    if not rows or not _stalled(lines) or hstack is None:
        return lines
    if not any(pr.key in rows and pr.state in OPEN_ROW_STATES for pr in programme.prs):
        return lines
    numbers = naming(hstack(), programme.ident)
    if not numbers:
        return lines
    where = policy.hstack_repo or "the hstack repository"
    flight = ", ".join(f"{where}#{n} (its body names the programme)" for n in numbers)
    return [("OK", f"in flight: {flight}"), *((found, why) for found, why in lines if not why.startswith(STALLED))]


def declared_owner(header: object, status: str, rel: str, policy: OwnerPolicy) -> str | None:
    """The plan's declared owner, ``None`` when it declares none or an invalid one."""
    return _owner(header, status, rel, policy)[0]


def owner_review(header: object, programme: Programme, rel: str, lines: Lines, policy: OwnerPolicy,
                 hstack: HstackListing | None) -> Lines:
    """``lines`` (one plan's graded lines) with the owner findings added, a stall naming its owner, and a stall
    lifted when an open PR of the other repository keeps the programme in flight. Never reads the network itself."""
    owner, problems = _owner(header, programme.status, rel, policy)
    rows, row_problems = _rows(header, programme, rel)
    lines = _in_flight(list(lines), programme, rows, policy, hstack)
    if _stalled(lines):
        note = f"; {ROWS_KEY} declared but {KNOB}.hstack_repo is not set" if rows and policy.hstack_repo is None else ""
        lines = [(found, f"{why}; owner {owner or 'NONE DECLARED'}{note}" if why.startswith(STALLED) else why)
                 for found, why in lines]
    return [*lines, *problems, *row_problems]
