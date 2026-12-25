#!/usr/bin/env python3
"""What the pre-push guard set may skip, and which pushes it can judge (loseit-reference-2026-12/b1).

Ported from the reference consumer's ``prepush_route.py``, narrowed to the parts every repository needs.

A skip is never a free-text excuse. ``HSTACK_PREPUSH_GUARDS=skip:<reason>`` skips only when ``<reason>`` is,
word for word, an APPROVED WAIVER: an entry of the registry (``pr_push.prepush_skip_rulings`` in ``.hstack.yaml``,
default ``scripts/prepush_skip_rulings.json``) AS THE PUSH'S BASE REF HOLDS IT, so an entry exists only once a
reviewed PR merged it, with the ruling it carries (``ruling``, ``ruling_url``, ``approved_by``, ``decided``). A
comment never authorizes a skip (every agent posts under the operator's login), and the branch's own copy of the
registry is not read. A waiver may name ``guards`` to skip only those; every guard it skips is NAMED in the output.
Any other reason, or an unreadable registry, runs the whole set and says why.

The set judges HEAD (the runner tests that exact commit), so a push that may send another commit is refused.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SKIP_ENV: Final = "HSTACK_PREPUSH_GUARDS"
SKIP_PREFIX: Final = "skip:"
#: ``agent_pytest_remote``'s "no result, retry later" exit, forwarded unchanged.
EXIT_NO_RESULT: Final = 75
#: A guard is red (and not inherited): the push is refused.
EXIT_RED: Final = 4
EXIT_USAGE: Final = 2
WAIVER_FIELDS: Final = ("reason", "ruling", "ruling_url", "approved_by", "decided")
BRANCH_WIDE: Final = ("--all", "--branches", "--mirror")


class SkipValueError(ValueError):
    """``HSTACK_PREPUSH_GUARDS`` is set but is not ``skip:<non-empty reason>``."""


@dataclass(frozen=True)
class Ruling:
    """The approved waiver a skip rests on."""

    ruling: str
    url: str
    approved_by: str
    guards: tuple[str, ...]  # empty means every guard


def skip_reason(value: str, env_name: str = SKIP_ENV) -> str | None:
    """The reason of ``skip:<reason>``; ``None`` when unset; a malformed value raises (never guessed at)."""
    if not value.strip():
        return None
    if not value.startswith(SKIP_PREFIX) or not value[len(SKIP_PREFIX):].strip():
        raise SkipValueError(f"{env_name}={value!r} is not understood; the only form is {SKIP_PREFIX}<reason> "
                             "(unset it to run the guard set)")
    return value[len(SKIP_PREFIX):].strip()


def _waiver(entry: object, where: str) -> dict[str, object]:
    if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and str(entry[k]).strip()
                                              for k in WAIVER_FIELDS):
        raise ValueError(f"{where}: a waiver lacks one of {', '.join(WAIVER_FIELDS)}: {entry!r}")
    guards = entry.get("guards", [])
    if not isinstance(guards, list) or not all(isinstance(g, str) for g in guards):
        raise ValueError(f"{where}: a waiver's `guards` must be a list of guard names: {entry!r}")
    return entry


def approved_waivers(repo_root: Path, base: str, path: str, timeout: float | None = None) -> list[dict[str, object]]:
    """The waivers ``path`` holds AT ``base``; raises naming what is unreadable, ``TimeoutExpired`` past ``timeout``."""
    proc = subprocess.run(["git", "-C", str(repo_root), "show", f"{base}:{path}"],
                          capture_output=True, text=True, check=False, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"git show {base}:{path} exited {proc.returncode}: {proc.stderr.strip()[:200]}")
    data = json.loads(proc.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("waivers"), list):
        raise ValueError(f"{base}:{path} has no `waivers` list")
    return [_waiver(entry, f"{base}:{path}") for entry in data["waivers"]]


def skip_ruling(repo_root: Path, reason: str, base: str, path: str, timeout: float | None = None) -> Ruling | str:
    """The approved waiver whose reason is exactly ``reason``, or why the reason does not skip (the set runs)."""
    try:
        waivers = approved_waivers(repo_root, base, path, timeout)
    except (RuntimeError, ValueError) as exc:
        return f"the approved-waiver registry is unreadable ({exc}), so the guard set runs"
    for waiver in waivers:
        if str(waiver["reason"]).strip() == reason:
            guards = waiver.get("guards", [])
            return Ruling(str(waiver["ruling"]), str(waiver["ruling_url"]), str(waiver["approved_by"]),
                          tuple(str(g) for g in guards) if isinstance(guards, list) else ())
    return (f"the skip reason is not an approved waiver in {base}:{path} ({len(waivers)} approved; a comment "
            "never authorizes a skip), so the guard set runs")


def skipped_guards(ruling: Ruling, names: tuple[str, ...]) -> tuple[str, ...]:
    """Which of the declared guards the ruling skips: all of them, or the ones it names."""
    return names if not ruling.guards else tuple(n for n in names if n in ruling.guards)


def _commit_of(repo_root: Path, rev: str) -> str | None:
    proc = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
                          capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _named_refspecs(push_args: list[str]) -> list[str] | None:
    """The refspecs of the push, or None when it may send branches it does not name: an implicit or matching-branches
    push (`origin`, `origin :`), a branch-wide option, or an option the reader does not understand."""
    from pr_push_static_preflight import read_shape  # lazy: a render without it refuses loudly (ImportError names it)

    shape, positionals = read_shape(push_args)
    specs = positionals[1:]
    if (shape.unreadable or any(arg in BRANCH_WIDE for arg in push_args) or not specs
            or any(spec.lstrip("+") == ":" for spec in specs)):
        return None
    return specs


def sent_commits(repo_root: Path, push_args: list[str]) -> list[str]:
    """The commits the push sends to branches, read from its arguments; ``["HEAD"]``, with a WARN that says why, when
    they do not settle it (see :func:`_named_refspecs`, or a source git cannot resolve here, such as `refs/heads/*`)."""
    from pr_push_static_preflight import _refspec_is_tag_or_delete  # lazy, as in _named_refspecs

    named = _named_refspecs(push_args)
    specs = [spec for spec in named or []
             if not spec.startswith("^") and not _refspec_is_tag_or_delete(repo_root, spec)]  # `^` only excludes
    commits = {source: _commit_of(repo_root, source) for source in (s.lstrip("+").partition(":")[0] for s in specs)}
    missing = [source for source, commit in commits.items() if commit is None]
    if commits and not missing:
        return list(dict.fromkeys(commit for commit in commits.values() if commit is not None))
    why = ("the push's arguments do not name what it sends" if named is None else
           f"git cannot resolve the push source(s) {', '.join(missing)} here" if missing else
           "the push's arguments name no branch to send")
    print(f"prepush-static: WARN {why}, so the checked-out commit (HEAD) is judged", file=sys.stderr, flush=True)
    return ["HEAD"]


def sources_not_at_head(repo_root: Path, push_args: list[str]) -> str | None:
    """Why the push may send a commit other than the HEAD the guard set tests, or None when it cannot."""
    specs = _named_refspecs(push_args)
    remedy = "; push one branch from its checked-out commit, e.g. `scripts/pr-push.sh origin HEAD:<branch>`"
    if specs is None:
        return f"`git push {shlex.join(push_args)}` may send commits other than the tested HEAD{remedy}"
    head = _commit_of(repo_root, "HEAD")
    for spec in specs:
        source = spec.lstrip("+").split(":", 1)[0]
        commit = _commit_of(repo_root, source) if source else head
        if head is None or commit != head:
            return (f"push source {source!r} resolves to {commit or 'nothing'}, not the tested HEAD "
                    f"{head or '(unreadable)'}{remedy}")
    return None


def checked_out_branch(repo_root: Path) -> str:
    """The checked-out branch, or an empty string on a detached HEAD; any other git failure is a ``ValueError``."""
    proc = subprocess.run(["git", "-C", str(repo_root), "symbolic-ref", "--quiet", "--short", "HEAD"],
                          capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 1):  # 1 is `--quiet`'s answer for a detached HEAD
        raise ValueError(f"git symbolic-ref HEAD exited {proc.returncode} in {repo_root}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def destination_branch(repo_root: Path, push_args: list[str]) -> str:
    """The one remote branch the push updates, whose PR base judges it; ``ValueError`` when it names several.

    ``HEAD:topic`` is ``topic`` whatever is checked out; a bare ``HEAD`` (or no branch refspec) is the checked-out
    branch. Deletions and tags move no branch, so they name no destination."""
    from pr_push_static_preflight import _refspec_is_tag_or_delete, read_shape  # lazy, as in sources_not_at_head

    names: set[str] = set()
    for spec in read_shape(push_args)[1][1:]:
        if _refspec_is_tag_or_delete(repo_root, spec):
            continue
        source, _, explicit = spec.lstrip("+").partition(":")
        target = explicit or source
        if target.startswith("refs/") and not target.startswith("refs/heads/"):
            continue  # judged before the prefix goes: `refs/heads/refs/b` is the branch `refs/b`
        name = target.removeprefix("refs/heads/")
        if not explicit and name in ("HEAD", "@"):
            name = checked_out_branch(repo_root)
        if not name:
            raise ValueError(f"the push refspec {spec!r} names no single branch; push one branch at a time")
        names.add(name)
    if len(names) > 1:
        raise ValueError(f"the push updates several branches ({', '.join(sorted(names))}), which may have different PR "
                         "bases; push one branch at a time")
    name = names.pop() if names else checked_out_branch(repo_root)
    if not name:
        raise ValueError(f"the push names no destination branch and HEAD is on none in {repo_root}")
    return name


def destination_refusal(repo_root: Path, push_args: list[str]) -> str | None:
    """Why the push has no single destination branch to judge it against, or None when it has one."""
    try:
        destination_branch(repo_root, push_args)
    except ValueError as exc:
        return str(exc)
    return None


def retry_line(push_args: list[str]) -> str:
    return ("no CI runner gave the guard set a result, so nothing was pushed; retry: "
            + shlex.join(["bash", "scripts/pr-push.sh", *push_args]))
