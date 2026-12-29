#!/usr/bin/env python3
"""The cheap static gates CI's `quality` job runs, BEFORE a push.

A head that fails one of the seconds-long static checks reaches CI, fails there, and the repair push voids the Agent
Review and `quality` verdicts of the head it replaces: one full review round per repair. `scripts/pr-push.sh` runs
those checks here BEFORE the push, with ``unused_names`` and the merge's own refusals (``merge_checks``).

Two subcommands, both read-only; ``classify`` is network-free, ``run`` reads the PR's base:
* ``classify -- <git push args>`` prints ``run`` or ``skip <reason>``. It skips ONLY a push it positively recognises as
  a dry run, a deletion or tags-only, and only when every option on the line is spelled exactly as it knows it
  (negations such as ``--no-delete`` included). Any other option or spelling (``--repo``, ``--dry``, ``-o``) is
  ``run``, so a misreading costs a needless preflight, never a skipped one.
* ``run --repo-root <dir>`` runs the configured checks against the worktree's
  ``HEAD`` and ``origin/main`` and prints one ``PASS``/``SKIP``/``FAIL``/``NO-ANSWER`` line per check. A FAIL carries
  the checker's output and the command to reproduce it. Exit 0 when no check failed, 1 when any did or gave no answer.

WHICH CHECKS: ``pr_push.static_preflight`` in `.hstack.yaml`, names from ``CHECKS`` below (default: all; ``[]``: none).
The per-push override is ``PR_PUSH_STATIC_PREFLIGHT=off``, read by ``pr-push.sh``, which says so loudly when it fires.

WHAT A CHECK MAY DO, in four distinct outcomes:
* PASS: the checker ran and exited 0; what it only warns about (its ``WARN`` lines) is shown under the PASS line.
* SKIP: its script, or a file of ``NEEDS``, is not in this repository (consumers ship different subsets of hstack's
  scripts), or no merge check could judge the push. No failure, but named on the SKIP line and never counted as a pass.
* FAIL (exited non-zero, or could not start), NO-ANSWER (not finished in ``CHECK_TIMEOUT_SECONDS``): both refuse.

STRICT AS CI (hstack#4356, #4357): an unreadable ``pr_push.static_preflight`` refuses the push;
``full_tree_size_cap`` follows ``ratchet_inherited_failures.py`` (inherited units warn, introduced ones fail).
SPARSE (hstack#4490): ``Check.reads`` names what a check reads from disk; in a sparse worktree whose cone
lacks one, no check runs and the refusal names the directory and the fixes (``pr_push_sparse_cone.py``).

The checks run in parallel, about ten seconds in total on hstack, against the PR's own base (``pr_push_base_ref.py``;
``origin/main`` with a WARNING when it cannot be read). The working tree must match ``HEAD``. CI remains the gate.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pr_push_base_ref import DEFAULT_BASE, preflight_exit, resolve_push_base  # noqa: E402
from pr_push_config import ConfigUnavailableError, configured_static_preflight  # noqa: E402
from pr_push_declared_checks import declared_checks, run_declared  # noqa: E402
from pr_push_preflight_ratchet import base_ref_of, run_ratchet  # noqa: E402
from pr_push_sparse_cone import refuse_outside_cone  # noqa: E402

#: Seconds one check may run before it gave no answer (120 s was too short on 2026-12-22, at load 440-570).
CHECK_TIMEOUT_SECONDS = 600
#: Output lines of a failing check shown in the refusal (the rest is one rerun away).
OUTPUT_LINES_SHOWN = 12
_BASE_ARGS = ("--base", DEFAULT_BASE, "--head", "HEAD", "--repo-root", ".")

# AN ALLOW-LIST, NOT THE GRAMMAR OF `git push`: an option not known exactly makes the push `run`, never a skipped one.
FLAG_OPTIONS = {
    "--dry-run": ("dry_run", True), "--no-dry-run": ("dry_run", False),
    "--delete": ("delete", True), "--no-delete": ("delete", False),
    "--tags": ("tags", True), "--no-tags": ("tags", False),
}
#: Long options that change neither which refs move nor whether the remote moves.
NEUTRAL_LONG = frozenset(
    {"--verbose", "--quiet", "--force", "--set-upstream", "--porcelain", "--progress", "--no-verify", "--verify"}
)
#: Short options: `n` and `d` carry meaning, the others are neutral. Any other
#: letter (`-o <option>`, `-4`) is unknown to this reader.
SHORT_FLAGS = {"n": ("dry_run", True), "d": ("delete", True)}
NEUTRAL_SHORT = frozenset("vqfu")


@dataclass
class PushShape:
    dry_run: bool = False
    delete: bool = False
    tags: bool = False
    unreadable: str = ""


def _read_long(token: str, shape: PushShape) -> None:
    """Apply one exactly spelled `--option`; an unknown one marks the push unreadable."""
    name = token.split("=", 1)[0]
    if name in FLAG_OPTIONS and "=" not in token:
        attribute, value = FLAG_OPTIONS[name]
        setattr(shape, attribute, value)
    elif name not in NEUTRAL_LONG and name != "--force-with-lease":
        shape.unreadable = f"{name} is not an option this reader understands"


def _read_short(token: str, shape: PushShape) -> None:
    """Apply a short cluster like `-fn`; one letter outside the known set makes it unreadable."""
    for char in token[1:]:
        if char in SHORT_FLAGS:
            attribute, value = SHORT_FLAGS[char]
            setattr(shape, attribute, value)
        elif char not in NEUTRAL_SHORT:
            shape.unreadable = f"-{char} is not an option this reader understands"


def read_shape(args: list[str]) -> tuple[PushShape, list[str]]:
    """Split `git push` arguments into their shape and the positionals."""
    shape, positionals, options_done = PushShape(), [], False
    for token in args:
        if options_done or not token.startswith("-") or token == "-":
            positionals.append(token)
        elif token == "--":
            options_done = True
        elif token.startswith("--"):
            _read_long(token, shape)
        else:
            _read_short(token, shape)
    return shape, positionals


def _ref_exists(repo_root: Path, ref: str) -> bool:
    proc = subprocess.run(["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", ref], check=False)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"git show-ref --verify {ref} exited {proc.returncode} in {repo_root}")
    return proc.returncode == 0


def _names_a_branch(repo_root: Path, name: str) -> bool:
    """True when a local branch or ANY remote-tracking branch is called `name`.

    The remote itself is not asked (the preflight is network-free), so a branch that exists only there and was never
    fetched is invisible; every local reading of it is used instead.
    """
    argv = ["git", "-C", str(repo_root), "for-each-ref", "--count=1", "--format=%(refname)"]
    proc = subprocess.run([*argv, f"refs/heads/{name}", f"refs/remotes/*/{name}"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git for-each-ref for branch {name} exited {proc.returncode} in {repo_root}: {proc.stderr.strip()}")
    return bool(proc.stdout.strip())


def _refspec_is_tag_or_delete(repo_root: Path, refspec: str) -> bool:
    """True only when the refspec cannot move a branch: a deletion, or a tag as source AND destination.

    A bare `:` is git matching-branches push, not a deletion. A tag source with a branch destination
    (`refs/tags/v1:refs/heads/feat`) creates or moves a branch, and so does a tag with an UNQUALIFIED destination
    (`v1:feat`): git first looks `feat` up among the remote refs, so it updates an existing branch of that name. The
    DESTINATION therefore decides before the source does, and only a fully qualified `refs/tags/` one is proof.
    """
    spec = refspec.lstrip("+")
    if spec == ":":
        return False
    source, has_colon, dest = spec.partition(":")
    if has_colon and not source:
        return True
    if has_colon:
        return dest.startswith("refs/tags/")
    if source.startswith("refs/") or source == "HEAD":
        return source.startswith("refs/tags/")
    return _ref_exists(repo_root, f"refs/tags/{source}") and not _names_a_branch(repo_root, source)


def classify(repo_root: Path, args: list[str]) -> str:
    """`run`, or `skip <reason>` for a push that moves no branch."""
    shape, positionals = read_shape(args)
    if shape.unreadable:
        return "run"
    if shape.dry_run:
        return "skip dry run (the remote does not move)"
    if shape.delete:
        return "skip deletion (no commit is sent)"
    refspecs = positionals[1:]
    if not refspecs:
        return "skip tags-only push" if shape.tags else "run"
    if all(_refspec_is_tag_or_delete(repo_root, spec) for spec in refspecs):
        return "skip tag or deletion refspecs only"
    return "run"


@dataclass(frozen=True)
class Check:
    name: str
    script: str
    args: tuple[str, ...]
    remedy: str
    #: Working-tree paths or globs it reads besides its script (git-object reads need no checkout).
    reads: tuple[str, ...] = ()

    def argv(self) -> list[str]:
        return [sys.executable, self.script, *self.args]


def _check(name: str, script: str, args: tuple[str, ...], remedy: str, *reads: str) -> tuple[str, Check]:
    return name, Check(name, f"scripts/{script}", args, remedy, reads)


#: Every check the preflight knows, in run order. `hstack.pr_push_policy.
#: PR_PUSH_STATIC_PREFLIGHT_CHECKS` is the same name list; a test pins them equal.
CHECKS: dict[str, Check] = dict(
    [
        _check("function_size_cap", "check_function_size_cap.py", _BASE_ARGS,
               "do what each refusal above asks: a smaller unit, or a line without residue; then commit"),
        _check("full_tree_size_cap", "check_function_size_cap.py", ("--full-tree", *_BASE_ARGS),
               "shrink the named unit; the full-tree gate fails only where quality.full_tree_size_gate is true"),
        _check("private_patch_ratchet", "check_private_patch_ratchet.py", _BASE_ARGS,
               "pass the dependency as a parameter instead of patching a private name (docs/engineering-standards.md)"),
        _check("added_lines", "check_added_lines.py", _BASE_ARGS,
               "fix the line named above, or give it the reason comment the message names, then commit"),
        _check("unused_names", "unused_names.py", _BASE_ARGS, "do what the lines above say, then commit"),
        _check("doc_citations", "check_doc_citations.py", _BASE_ARGS,
               "write the cited doc or repoint the citation named above (docs/engineering-standards.md), then commit"),
        _check("changelog_fragments", "changelog_fragments.py", ("--check",),
               "name the fragment changelog.d/<slug>.<section>.md with a known section, then commit",
               "changelog.d", "CHANGELOG.md"),
        _check("ci_audit_fragments", "ci_audit_fragments.py", ("--check",),
               "fix the fragment shape named above (docs/ci_optimization_audit.d/README.md), then commit",
               "docs/ci_optimization_audit.d", "docs/ci_optimization_audit.md"),
        _check("directives", "check_directives.py", ("--repo-root", "."),
               "give the directive a verified enforcement, or fix the registry entry named above, then commit",
               "scripts/directives*.json", ".claude/settings.json", "templates/agent-safety/scripts/directives.json"),
        _check("standing_programmes", "check_standing_programmes.py",
               ("--repo-root", ".", "--offline", "--working-tree"),  # the branch's headers (hstack#5218)
               "fix the plan header named above, then commit", "docs/plans/*.md"),
        _check("executable_manifest", "generate_executable_manifest.py", ("--check",),
               "python3 scripts/generate_executable_manifest.py --write, then commit", "src/hstack"),
        _check("canonical_paths", "generate_canonical_paths.py", ("--check",),
               "python3 scripts/generate_canonical_paths.py --write, then commit", "templates", "src/hstack"),
        _check("merge_checks", "merge_checks_before_push.py", _BASE_ARGS, "repair what each REFUSED line names, then commit"),
        _check("main_put_back", "main_put_back.py", _BASE_ARGS, "do what the refusal above says, then push again"),
        _check("weekly_test_groups", "weekly_test_groups_gate.py", _BASE_ARGS, "do what each line above says"),
        _check("hot_test_modules", "check_hot_test_modules.py", ("--own-change", DEFAULT_BASE), "do what each line above says"),
    ]
)
DEFAULT_CHECK_NAMES = tuple(CHECKS)
#: What a check cannot run without, besides its script.
NEEDS = {"changelog_fragments": ("changelog.d/",), "unused_names": tuple(f"scripts/{name}.py" for name in (
    "unused_names_config prose_ratchet regrowth_changes regrowth_config function_size_cap function_size_cap_git "
    "function_size_cap_config function_size_cap_ledger function_size_cap_render function_size_cap_tree").split())}


@dataclass(frozen=True)
class Outcome:
    name: str
    status: str  # PASS | SKIP | FAIL | NO-ANSWER
    seconds: float
    detail: str = ""
    started: bool = True  # False: it could not run, so it measured nothing against any base


def reproduce_command(repo_root: Path, check: Check) -> str:
    return f"cd {shlex.quote(str(repo_root))} && " + " ".join(shlex.quote(a) for a in ["python3", *check.argv()[1:]])


def output_excerpt(output: str) -> str:
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    shown = [f"      {line}" for line in lines[:OUTPUT_LINES_SHOWN]]
    if len(lines) > OUTPUT_LINES_SHOWN:
        shown.append(f"      ... {len(lines) - OUTPUT_LINES_SHOWN} more line(s); run the reproduce command")
    return "\n".join(shown) if shown else "      (the checker printed nothing)"


def with_base(check: Check, base: str) -> Check:
    return replace(check, args=tuple(base if arg == DEFAULT_BASE else arg for arg in check.args))


def run_named(repo_root: Path, name: str, base: str = DEFAULT_BASE) -> Outcome:
    """Run the check called `name` against `base`; a name this script does not know is a FAIL, never a skip."""
    check = CHECKS.get(name)
    if check is None:
        known = ", ".join(CHECKS)
        return Outcome(name, "FAIL", 0.0, f"unknown check (this script knows: {known}); fix pr_push.static_preflight or update the script")
    return run_check(repo_root, with_base(check, base))


def run_check(repo_root: Path, check: Check) -> Outcome:
    started = time.monotonic()
    for needed in (check.script, *NEEDS.get(check.name, ())):
        if not (repo_root / needed).exists():
            return Outcome(check.name, "SKIP", 0.0, f"{needed} is not in this repository, so this check cannot judge it")
    try:
        proc = subprocess.run(check.argv(), cwd=str(repo_root), capture_output=True, text=True,
                              check=False, timeout=CHECK_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:  # it carries bytes, even for a text-mode run
        printed = b"\n".join(part for part in (exc.stdout, exc.stderr) if part).decode(errors="replace")
        return Outcome(check.name, "NO-ANSWER", time.monotonic() - started,
                       f"no answer in {CHECK_TIMEOUT_SECONDS} s: it did not finish, so its result is unknown (busy host?)\n"
                       f"{output_excerpt(printed)}\n      reproduce: {reproduce_command(repo_root, check)}")
    except OSError as exc:
        detail = _failure(repo_root, check, f"could not run: {type(exc).__name__}: {exc}", "")
        return Outcome(check.name, "FAIL", time.monotonic() - started, detail, started=False)
    seconds = time.monotonic() - started
    warned = "\n".join(line for line in proc.stdout.splitlines() if line.startswith("WARN "))
    if check.name == "merge_checks" and proc.returncode == 5:  # its NOT_JUDGED
        return Outcome(check.name, "SKIP", seconds, f"none of its checks could judge the push:\n{output_excerpt(warned)}")
    if proc.returncode == 0:
        return Outcome(check.name, "PASS", seconds, f"WARNING it passes, with:\n{output_excerpt(warned)}" if warned else "")
    if proc.returncode == 1 and check.name == "full_tree_size_cap":
        inherited = _inherited_outcome(repo_root, check, seconds)
        if inherited is not None:
            return inherited
    return Outcome(check.name, "FAIL", seconds, _failure(repo_root, check, f"exit {proc.returncode}", proc.stdout + "\n" + proc.stderr))


def _inherited_outcome(repo_root: Path, check: Check, seconds: float) -> Outcome | None:
    """CI's rule for a failed full-tree check; None only when the ratchet scripts are absent (the plain FAIL stands)."""
    if not all((repo_root / "scripts" / name).is_file() for name in ("ratchet_inherited_failures.py", "ratchet_base_record.py")):
        return None
    try:
        proc = run_ratchet(repo_root, check.argv())
        output, code = proc.stdout + "\n" + proc.stderr, proc.returncode
        reason = f"introduced or unprovable over-cap findings (ratchet_inherited_failures.py exit {code})"
    except RuntimeError as exc:
        output, code, reason = "", 2, f"cannot classify inherited findings: {exc}"
    if code != 0:
        return Outcome(check.name, "FAIL", seconds, _failure(repo_root, check, reason, output))
    note = f"WARNING every over-cap unit is inherited from {base_ref_of(check.argv())} (ci.ratchet_inherited):\n" + output_excerpt(proc.stdout)
    return Outcome(check.name, "PASS", seconds, note)


def _failure(repo_root: Path, check: Check, reason: str, output: str) -> str:
    return (f"{reason}\n{output_excerpt(output)}\n"
            f"      reproduce: {reproduce_command(repo_root, check)}\n      remedy: {check.remedy}")


def tree_matches_head(repo_root: Path) -> Outcome:
    """The checkers read the WORKING TREE as well as the commit; a tracked change makes
    their verdict not about the pushed commit (a `--write` left uncommitted passes here and fails in CI)."""
    proc = subprocess.run(["git", "-C", str(repo_root), "diff", "--quiet", "HEAD", "--"], check=False)
    if proc.returncode == 0:
        return Outcome("tree-matches-head", "PASS", 0.0)
    if proc.returncode == 1:
        detail = "tracked files differ from HEAD, so the checks would not judge the pushed commit\n      remedy: commit (or stash) the changes"
    else:
        detail = f"git diff --quiet HEAD exited {proc.returncode} in {repo_root}"
    return Outcome("tree-matches-head", "FAIL", 0.0, detail)


def selected_names(repo_root: Path) -> tuple[str, ...]:
    """The names `.hstack.yaml` lists, or this script's own defaults when it lists none; unreadable raises."""
    configured = configured_static_preflight(repo_root)
    return DEFAULT_CHECK_NAMES if configured is None else configured


def print_outcome(outcome: Outcome) -> None:
    detail = f" — {outcome.detail}" if outcome.detail else ""
    timing = f" ({outcome.seconds:.1f} s)" if outcome.status == "PASS" else ""
    print(f"static-preflight: {outcome.status} {outcome.name}{timing}{detail}")


def _verdict(failed: list[str], silent: list[str], skipped: int, ran: int) -> str:
    said = f"FAILED check(s): {', '.join(failed)}" if failed else f"no check failed ({ran} passed, {skipped} skipped)"
    late = f"; no answer in {CHECK_TIMEOUT_SECONDS} s from {', '.join(silent)}: push refused" if silent else ""
    return said + late


def run_all(repo_root: Path) -> int:
    started = time.monotonic()
    try:
        names, declared = selected_names(repo_root), declared_checks(repo_root)
    except ConfigUnavailableError as exc:
        print(f"static-preflight: FAIL config — policy unreadable, push refused: {exc}\n"
              "      remedy: fix .hstack.yaml, or PR_PUSH_STATIC_PREFLIGHT=off for this one push")
        return 1
    if not names and not declared:
        print("static-preflight: not run: pr_push.static_preflight is an empty list in .hstack.yaml")
        return 0
    known = [CHECKS[name] for name in names if name in CHECKS]
    reads = [(c.name, (c.script, *c.reads)) for c in known] + [(c.name, c.reads) for c in declared]
    if refuse_outside_cone(repo_root, reads):
        return 1
    results = [tree_matches_head(repo_root)]
    base = resolve_push_base(repo_root)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results.extend(pool.map(lambda name: run_named(repo_root, name, base.ref), names))
    results.extend(run_declared(repo_root, declared, base.ref, base.unanswered))
    for outcome in results:
        print_outcome(outcome)
    failed, silent, skipped = ([o.name for o in results if o.status == s] for s in ("FAIL", "NO-ANSWER", "SKIP"))
    ran = sum(1 for o in results[1:] if o.status == "PASS")
    if not failed and not silent and ran == 0:
        print("static-preflight: WARNING no check ran: every configured check was skipped, so nothing was judged")
    print(f"static-preflight: {_verdict(failed, silent, len(skipped), ran)} ({time.monotonic() - started:.1f} s)")
    measured = {c.name for c in known if DEFAULT_BASE in c.args} | {c.name for c in declared if c.uses_base}
    return preflight_exit(base, failed, silent, measured & {o.name for o in results if o.started})


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("classify", "run"):
        sub.add_parser(name).add_argument("--repo-root", required=True, type=Path)
    known, rest = parser.parse_known_args(argv)
    if known.command == "run":
        if rest:
            parser.error(f"run takes no extra arguments, got {rest}")
        return run_all(known.repo_root)
    print(classify(known.repo_root, rest[1:] if rest[:1] == ["--"] else rest))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
