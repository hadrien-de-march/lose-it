"""Stash guard (hstack#4791): refuse every ``git stash`` subcommand in an agent session, ``list`` and ``show`` included.

git keeps ONE stash list per repository, shared by every worktree of it. On 2026-11-22 a ``git stash pop`` in one
session's worktree popped another session's salvage stash, and on 2026-11-24 four agents in a consumer still ran a
read-only ``git stash list`` although their briefs forbade every form. Refused: bare ``git stash``, every subcommand,
``git -C <path> stash ...`` and the same after ``cd x &&``. A word that merely contains "stash" (a commit message, a
path, ``git log --grep stash``) passes, and scripts that stash internally are not run through this hook.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from agent_bash_guards_shell import Simple

OVERRIDE_KEY = "Stash override:"
# git options before the subcommand that take a separate value (git -C <path> stash ...).
_GIT_OPTIONS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
                                     "--super-prefix", "--config-env"})
# --binary keeps an edited tracked binary file in the patch (plain `git diff` prints only "Binary files differ", so the
# restore would lose it); --no-ext-diff and --no-textconv keep a configured diff driver from writing an unappliable one;
# --no-color and the explicit a/ b/ prefixes keep color.ui=always and diff.noprefix from breaking `git apply`, and
# --no-relative keeps diff.relative=true from dropping a path outside the current directory before the restore, and
# --unified=3 keeps diff.context=0 from writing a zero-context patch that a plain `git apply` rejects (hstack#5233).
# The restore reads HEAD for both the index and the worktree, so a hunk already staged on <paths> is discarded too
# rather than left staged for the next commit (hstack#5109). It is therefore saved on its own: one patch from HEAD to
# the index (--cached) and one from the index to the worktree. A single `git diff HEAD` patch held only HEAD to the
# worktree, so it lost the staged content (index B over HEAD A), all of it when the worktree matched HEAD
# (hstack#5473). The staged patch goes back with --index and the unstaged one on top of it, so the index and the
# worktree both come back. `git apply` fails on an empty patch and `--allow-empty` needs git 2.35, so each apply runs
# only when its patch is non-empty (`test ! -s`); the braces keep a failed staged apply from running the next one.
# `test ! -s` is also true of a MISSING file, so a lost patch or a mistyped <scratch> restored nothing and
# exited 0. The leading `ls` needs both patches (the save always writes both) before anything is applied, and
# names the missing one (hstack#5736). The same command is printed by the git wrapper, claude-block-dangerous.sh,
# own-pr.md and docs/agent-rules/pr-scope-discipline.md; tests/test_agent_bash_guards_pgrep_stash.py holds them equal.
_DIFF_OPTIONS = ("--binary --no-ext-diff --no-textconv --no-color --no-relative --unified=3 --src-prefix=a/ "
                 "--dst-prefix=b/")
SAVE_PATCH = (f"git diff --cached {_DIFF_OPTIONS} -- <paths> > <scratch>.staged.patch && "
              f"git diff {_DIFF_OPTIONS} -- <paths> > <scratch>.unstaged.patch")
RESTORE = "git restore --source=HEAD --staged --worktree -- <paths>"
REAPPLY = ("ls <scratch>.staged.patch <scratch>.unstaged.patch > /dev/null && "
           "{ test ! -s <scratch>.staged.patch || git apply --index <scratch>.staged.patch; } && "
           "{ test ! -s <scratch>.unstaged.patch || git apply <scratch>.unstaged.patch; }")
SAFE_FORMS = ("commit the work on your worktree's own branch (a WIP commit), or save the staged and the unstaged "
              f"changes as two patches with `{SAVE_PATCH} && {RESTORE}` and later, from the repository root, "
              f"`{REAPPLY}`")


def stash_subcommand(words: Sequence[str]) -> str | None:
    """The stash subcommand (``''`` for a bare ``git stash``) when these words run ``git ... stash``, else None."""
    if os.path.basename(words[0]) != "git":
        return None
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in _GIT_OPTIONS_WITH_VALUE else 1
    if i >= len(words) or words[i] != "stash":
        return None
    rest = [w for w in words[i + 1:] if not w.startswith("-")]
    return rest[0] if rest else ""


def refusal(cmd: Simple) -> str | None:
    """Why this simple command is refused as a ``git stash``, or None."""
    sub = stash_subcommand(cmd.words)
    if sub is None:
        return None
    shown = f"git stash {sub}".strip()
    return (f"`{shown}`: git's stash list is shared by EVERY worktree of the repository, so any stash command here can "
            "read, pop, apply or drop another session's work (a pop did on 2026-11-22). Instead, "
            f"{SAFE_FORMS}. A deliberate exception: a line `{OVERRIDE_KEY} <reason>` in the Bash call's description "
            "(logged).")
