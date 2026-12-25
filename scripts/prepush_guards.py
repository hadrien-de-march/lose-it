#!/usr/bin/env python3
"""The pre-push guard set `scripts/pr-push.sh` runs on a CI RUNNER before it pushes (loseit-reference-2026-12/b1).

Ported from the reference consumer's ``prepush_guards.py``, ``prepush_route.py`` and ``prepush_inherited_red.py``,
which were its own guard list in code. Here the list is declared in ``.hstack.yaml`` (``pr_push.prepush_guards``,
``hstack.pr_push_guards_policy``): each guard is a pytest selection the exact-commit route
(``agent_pytest_remote.py``) runs on a runner against the pushed HEAD. This host runs no test, ever.

* **Selection.** A guard with ``when_changed`` runs only when ``<PR base>...HEAD`` touches one of its prefixes;
  every other guard always runs. The base is the PR base of the DESTINATION branch
  (``origin HEAD:topic`` reads ``topic``'s PR, whatever is checked out; ``pr_push_base_ref``).
* **Parallel groups.** Guards of one ``group`` run at once, one runner job each; groups run in ascending order, and a
  red group stops the later ones (they are named NOT RUN).
* **Reused green** (``agent_pytest_green``, loseit-reference-2026-12/n8): a guard whose files a run this host recorded
  already proved green at HEAD is a PASS naming that run, with no second run and no slot.
* **Skip rulings** (``prepush_route``): ``HSTACK_PREPUSH_GUARDS=skip:<reason>`` skips only an approved waiver of the
  base ref's registry, and every skipped guard is named.
* **Inherited red** (``prepush_inherited_red``): a guard whose tests fail the same way (place and error lines) on the
  PR's merge base too is a WARN naming the base run.

Exit status: 0 (nothing red; WARN, SKIP and NOT SELECTED lines name what was not run); 4 a guard is red and the push
is refused; 75 a guard has NO result (no runner, a refusal: nothing was pushed, retry); 2 a usage or config error.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parent))

from prepush_inherited_red import Dispatch, NoResult, Run, judge_red  # noqa: E402
from prepush_route import (  # noqa: E402
    EXIT_NO_RESULT,
    EXIT_RED,
    EXIT_USAGE,
    SKIP_ENV,
    Ruling,
    SkipValueError,
    checked_out_branch,
    destination_branch,
    destination_refusal,
    retry_line,
    skip_reason,
    skip_ruling,
    skipped_guards,
    sources_not_at_head,
)

if TYPE_CHECKING:
    from hstack.pr_push_guards_policy import PrePushGuard

from push_lane_settings import (  # noqa: E402
    ConfigUnavailableError,
    declares_guards,
    parse_yaml_text,
    read_guards_settings,
    refuse_removed_config,
)
from push_lane_settings import _names as names_of  # noqa: E402

PREFIX = "prepush-guards:"
OFF_ENV = "PR_PUSH_STATIC_PREFLIGHT"
#: The registry an unreadable config falls back to (the policy default), so a waiver can still be judged.
DEFAULT_RULINGS_PATH = "scripts/prepush_skip_rulings.json"


def configured_prepush(repo_root: Path) -> tuple[tuple[PrePushGuard, ...], str]:
    """``pr_push.prepush_guards`` and the waiver registry path, read through ``pr_push_config`` imported on demand.

    A render that does not ship ``pr_push_config.py`` (a consumer that excludes it) raises ``ImportError``, which
    ``main`` refuses (exit 2) naming both ways out. It is not an unreadable config, so no skip waiver excuses it.

    A ``python3`` without the hstack package cannot validate a DECLARED guard, so it refuses one; a config that
    declares none, read with the shipped YAML reader, needs no package and holds no push back.
    """
    try:
        import pr_push_config
    except ImportError as exc:
        raise ImportError(f"scripts/pr_push_config.py cannot be imported: {exc}") from exc
    try:
        return pr_push_config.configured_prepush(repo_root)
    except pr_push_config.ConfigUnavailableError as exc:
        cause = exc.__cause__
        if isinstance(cause, ModuleNotFoundError) and cause.name == "hstack" and not declares_guards(repo_root):
            read_guards_settings(repo_root)  # an invalid `prepush_guards_mode` still refuses
            return (), DEFAULT_RULINGS_PATH
        raise ConfigUnavailableError(str(exc)) from exc


@dataclass(frozen=True)
class Verdict:
    """One guard's line: PASS, WARN (inherited red), FAIL, NO RESULT, SKIP, NOT SELECTED or NOT RUN."""

    guard: str
    status: str
    detail: str


def guard_base(root: Path, push_args: list[str]) -> str:
    """The freshly fetched PR base of the branch the push updates, or ``NoResult``.

    Unlike the static preflight there is no `origin/main` fallback, because selection, waivers and the inherited-red
    probe must all read the real base.

    ``pr_push_base_ref`` is imported here, so a render without it fails only a guard that needs the base, loudly."""
    from pr_push_base_ref import BaseUnreadable, base_branch, fetch_base

    try:
        return fetch_base(root, base_branch(root, destination_branch(root, push_args), checked_out_branch(root)))
    except (BaseUnreadable, ValueError, OSError) as exc:
        raise NoResult(f"cannot establish the PR base for {root}: {exc}") from exc


@dataclass(frozen=True)
class Backend:
    """Everything that touches a runner or the network; tests pass fakes, so no test runs anywhere."""

    dispatch: Dispatch
    head: Callable[[list[str]], str]
    base: Callable[[Path], str]
    #: The URL of a recorded run that proves this selection green at this commit, or an empty string.
    reuse: Callable[[str, list[str]], str] = lambda _sha, _argv: ""


def say(line: str) -> None:
    print(f"{PREFIX} {line}", flush=True)


def refuse(line: str) -> None:
    """What holds the push back goes to stderr, so a caller that keeps only stderr still reads the cause."""
    print(f"{PREFIX} {line}", file=sys.stderr, flush=True)


def git_changed(repo_root: Path, base: str) -> tuple[str, ...]:
    """Every path ``<base>...HEAD`` touches (``-z``, ``--no-renames``: a move lists source and destination)."""
    proc = subprocess.run(["git", "-C", str(repo_root), "diff", "--name-only", "-z", "--no-renames", f"{base}...HEAD"],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise NoResult(f"git diff --name-only {base}...HEAD exited {proc.returncode} in {repo_root}: "
                       f"{proc.stderr.strip()} (fetch {base} and retry)")
    return tuple(dict.fromkeys(path for path in proc.stdout.split("\0") if path))


def selected(guard: PrePushGuard, changed: tuple[str, ...]) -> bool:
    return not guard.when_changed or any(p.startswith(guard.when_changed) for p in changed)


def run_guard(guard: PrePushGuard, sha: str, changed: tuple[str, ...], repo_root: Path, base: str,
              backend: Backend) -> Verdict:
    """One guard at ``sha``; a red is judged for inheritance, a missing result is NO RESULT."""
    try:
        reused = backend.reuse(sha, list(guard.pytest))
        if reused:
            return Verdict(guard.name, "PASS", f"REUSED run {reused}: already green at {sha[:7]}, not run again")
        head: Run = backend.dispatch(sha, list(guard.pytest))
        if head.rc == 0:
            return Verdict(guard.name, "PASS", f"run {head.url or head.runner}")
        judged = judge_red(guard, head, changed, repo_root, base, backend.dispatch)
    except NoResult as exc:
        return Verdict(guard.name, "NO RESULT", str(exc))
    return Verdict(guard.name, "WARN" if judged.warn else "FAIL", judged.detail)


def run_group(group: list[PrePushGuard], sha: str, changed: tuple[str, ...], repo_root: Path, base: str,
              backend: Backend) -> list[Verdict]:
    """Every guard of the group at once, one runner job each; verdicts in declared order."""
    with ThreadPoolExecutor(max_workers=len(group)) as pool:
        futures = [pool.submit(run_guard, g, sha, changed, repo_root, base, backend) for g in group]
        return [future.result() for future in futures]


def run_groups(guards: list[PrePushGuard], sha: str, changed: tuple[str, ...], repo_root: Path, base: str,
               backend: Backend) -> list[Verdict]:
    """Ascending groups; a group with a FAIL stops the later ones (named NOT RUN)."""
    verdicts: list[Verdict] = []
    stopped = ""
    for number, members in groupby(sorted(guards, key=lambda g: g.group), key=lambda g: g.group):
        group = list(members)
        if stopped:
            verdicts += [Verdict(g.name, "NOT RUN", f"group {stopped} is red") for g in group]
            continue
        verdicts += run_group(group, sha, changed, repo_root, base, backend)
        stopped = str(number) if any(v.status == "FAIL" for v in verdicts) else ""
    return verdicts


def apply_skip(guards: tuple[PrePushGuard, ...], repo_root: Path, base: str, path: str,
               value: str) -> tuple[list[Verdict], list[PrePushGuard]]:
    """The SKIP verdicts of an approved waiver and the guards still to run; a refused skip runs them all, named."""
    reason = skip_reason(value)
    if reason is None:
        return [], list(guards)
    ruling = skip_ruling(repo_root, reason, base, path)
    if not isinstance(ruling, Ruling):
        say(f"WARNING skip {reason!r} not honoured: {ruling}")
        return [], list(guards)
    names = skipped_guards(ruling, tuple(g.name for g in guards))
    detail = f"skipped by ruling {ruling.ruling} ({ruling.url}), approved by {ruling.approved_by}: {reason}"
    return [Verdict(n, "SKIP", detail) for n in names], [g for g in guards if g.name not in names]


def verdict_exit(verdicts: list[Verdict]) -> int:
    statuses = {v.status for v in verdicts}
    return EXIT_RED if "FAIL" in statuses else EXIT_NO_RESULT if "NO RESULT" in statuses else 0


def base_identity(repo_root: Path, backend: Backend | None) -> tuple[str, str] | None:
    """(the waiver env name, the waiver registry path) declared by the PR base's `.hstack.yaml`, or None.

    Used when the checkout's own config is unreadable: the base is the last config known to be reviewed, so a waiver
    given under the repository's own ``<PREFIX>_PREPUSH_GUARDS`` is still judged against its own registry.
    """
    if backend is None:
        return None
    try:
        base = backend.base(repo_root)
        proc = subprocess.run(["git", "-C", str(repo_root), "show", f"{base}:.hstack.yaml"], capture_output=True,
                              text=True, check=False)
        if proc.returncode != 0:
            say(f"WARNING the PR base's config could not be read to locate the waiver registry: git show {base}:"
                f".hstack.yaml exited {proc.returncode}: {proc.stderr.strip()[:200]}")
            return None
        data = parse_yaml_text(proc.stdout, f"{base}:.hstack.yaml")
        block = data.get("pr_push")
        registry = block.get("prepush_skip_rulings") if isinstance(block, dict) else None
        return (names_of(f"{base}:.hstack.yaml", data).prepush_env,
                registry if isinstance(registry, str) and registry else DEFAULT_RULINGS_PATH)
    except (ConfigUnavailableError, NoResult) as exc:
        say(f"WARNING the PR base's config could not be used to locate the waiver registry: {exc}")
        return None


def unreadable_outcome(repo_root: Path, backend: Backend, skip_value: str, config_off: bool,
                       exc: Exception) -> tuple[int, str]:
    """The (exit status, line) for a guard list that cannot be read: a refusal, unless an approved waiver applies.

    ``PR_PUSH_STATIC_PREFLIGHT=off`` does NOT excuse an unreadable guard list on its own (the guards are a separate
    gate from the static preflight, and a push that skipped them silently is the failure this refuses): only an
    approved waiver of the base ref's registry that skips EVERY guard does, because the guard names are unknown.
    """
    head = f"REFUSED: the guard list is unreadable, so nothing was judged: {exc}"
    if not config_off:
        return EXIT_USAGE, head
    try:
        reason = skip_reason(skip_value)
        if reason is None:
            return EXIT_USAGE, f"{head} ({OFF_ENV}=off does not skip the guards; only an approved skip waiver)"
        registry = (base_identity(repo_root, backend) or ("", DEFAULT_RULINGS_PATH))[1]
        ruling = skip_ruling(repo_root, reason, backend.base(repo_root), registry)
    except (SkipValueError, NoResult) as err:
        return EXIT_USAGE, f"{head} (the waiver could not be judged: {err})"
    if not isinstance(ruling, Ruling) or ruling.guards:
        why = ruling if isinstance(ruling, str) else f"ruling {ruling.ruling} names only some guards"
        return EXIT_USAGE, f"{head} (no approved waiver skips every guard: {why})"
    return 0, (f"WARNING the guard list cannot be read ({exc}); skipped by ruling {ruling.ruling} ({ruling.url}), "
               f"approved by {ruling.approved_by}: {reason}")


def run_all(repo_root: Path, push_args: list[str], backend: Backend, skip_value: str = "",
            config_off: bool = False) -> int:
    """The whole guard set for one push; returns the exit status (module docstring)."""
    try:
        refuse_removed_config(repo_root)
        guards, rulings_path = configured_prepush(repo_root)
    except ConfigUnavailableError as exc:
        code, line = unreadable_outcome(repo_root, backend, skip_value, config_off, exc)
        (refuse if code else say)(line)
        return code
    if not guards:
        say("no guard declared (pr_push.prepush_guards in .hstack.yaml is empty): nothing to run")
        return 0
    refusal = sources_not_at_head(repo_root, push_args) or destination_refusal(repo_root, push_args)
    if refusal:
        refuse(f"REFUSED: {refusal}")
        return EXIT_USAGE
    try:
        verdicts, code = judge(repo_root, guards, rulings_path, backend, skip_value)
    except (NoResult, SkipValueError) as exc:
        refuse(f"REFUSED: {exc}" if isinstance(exc, SkipValueError) else f"NO RESULT: {exc}")
        return EXIT_USAGE if isinstance(exc, SkipValueError) else EXIT_NO_RESULT
    for v in verdicts:
        (refuse if v.status in ("FAIL", "NO RESULT", "NOT RUN") else say)(f"{v.status} {v.guard}: {v.detail}")
    if code == EXIT_NO_RESULT:
        refuse(retry_line(push_args))
    return code


def judge(repo_root: Path, guards: tuple[PrePushGuard, ...], rulings_path: str, backend: Backend,
          skip_value: str) -> tuple[list[Verdict], int]:
    base = backend.base(repo_root)
    changed = git_changed(repo_root, base)
    verdicts, to_run = apply_skip(guards, repo_root, base, rulings_path, skip_value)
    todo = [g for g in to_run if selected(g, changed)]
    verdicts += [Verdict(g.name, "NOT SELECTED", "the diff touches none of " + ", ".join(g.when_changed))
                 for g in to_run if g not in todo]
    if todo:
        sha = backend.head([a for g in todo for a in g.pytest])
        verdicts += run_groups(todo, sha, changed, repo_root, base, backend)
    return verdicts, verdict_exit(verdicts)


def lazy_backend(root: Path, push_args: list[str]) -> Backend:
    """The runner route and the push's base, both imported when a guard first needs them: a repository declaring no
    guard never loads them."""
    def dispatch(sha: str, argv: list[str]) -> Run:
        from prepush_remote import make_dispatch

        return make_dispatch(root)(sha, argv)

    def head(argv: list[str]) -> str:
        from prepush_remote import head_sha

        return head_sha(root, argv)

    def reuse(sha: str, argv: list[str]) -> str:
        from prepush_remote import reused_run

        return reused_run(root, sha, argv)

    return Backend(dispatch=dispatch, head=head, base=lambda repo_root: guard_base(repo_root, push_args), reuse=reuse)


def guards_env(root: Path, backend: Backend | None = None) -> tuple[str, str]:
    """(the skip waiver's env name from ``repo.env_var_prefix``, ``pr_push.prepush_guards_mode``).

    An unreadable checkout config reads the name from the PR base's (``base_identity``); run_all refuses it next."""
    try:
        names, mode = read_guards_settings(root)
    except ConfigUnavailableError:
        identity = base_identity(root, backend)
        return (identity[0] if identity else SKIP_ENV), "canonical"
    return names.prepush_env, mode


def run_cli(root: Path, push_args: list[str], backend: Backend) -> int:
    """The guard set for one push, after the mode and the waiver variable are read (they may need the base)."""
    skip_env, mode = guards_env(root, backend)
    if mode == "off":
        say("pr_push.prepush_guards_mode is off: this repository runs its own guard set; nothing to run")
        return 0
    skip_reason(os.environ.get(skip_env, ""), skip_env)
    return run_all(root, push_args, backend, os.environ.get(skip_env, ""), os.environ.get(OFF_ENV) == "off")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    known, rest = parser.parse_known_args(argv)
    push_args = rest[1:] if rest[:1] == ["--"] else rest
    started = time.monotonic()
    try:
        code = run_cli(known.repo_root, push_args, lazy_backend(known.repo_root, push_args))
    except SkipValueError as exc:
        refuse(f"REFUSED: {exc}")
        return EXIT_USAGE
    except ImportError as exc:
        refuse(f"REFUSED: a script this guard set imports is missing from this render ({exc}); sync it, or set "
               "`pr_push.prepush_guards_mode: off` if this repository runs its own guard set")
        return EXIT_USAGE
    say(f"exit {code} ({time.monotonic() - started:.0f} s)")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
