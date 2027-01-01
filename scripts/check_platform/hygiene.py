"""``host`` rows ``hygiene_*``: is anything left lying around that will bite the next session or the next claim?

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``hygiene`` section. Read-only:
the rows never prune, release, move or delete; each one that is not PASS names the command a person runs.

* ``hygiene_shared_checkout_on_main``: FAIL when the checkout every worktree shares is on another branch than the
  deploy branch or on none; WARN when it is more than one commit behind the remote branch it last fetched;
* ``hygiene_worktrees_missing``: WARN on a registered worktree whose folder is gone, the locked ones counted apart
  (``git worktree prune`` skips those). One that a running claim is still making is not gone, it has yet to arrive;
* ``hygiene_untracked_in_shared_checkout``: WARN on an untracked file whose NAME looks like a secret's. Names only: no
  file is opened;
* ``hygiene_git_config_entries``: WARN over 5,000 ``[branch]`` sections in the shared ``.git/config``, FAIL over
  10,000. Every git command of every worktree reads that whole file: 27,102 sections cost 77 ms of CPU per command,
  against 17 ms with none (measured 2026-12-23);
* ``hygiene_claim_locks``: WARN on a worktree claim lock that names no worktree. Nothing owns it, yet it refuses its
  slot name to every later claim.

On a CI runner (``GITHUB_ACTIONS``) there is no shared checkout: one NA row.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status
from check_platform.shared_checkout import being_made, git, listed, main_root, registered

SECTION: Final = "host"
PLACE: Final = 220
CHECKOUT_ROW: Final = "hygiene_shared_checkout_on_main"
MISSING_ROW: Final = "hygiene_worktrees_missing"
UNTRACKED_ROW: Final = "hygiene_untracked_in_shared_checkout"
CONFIG_ROW: Final = "hygiene_git_config_entries"
LOCKS_ROW: Final = "hygiene_claim_locks"
SECRET_NAMES: Final = (".env.bak*", "*token*", "*.pem")
#: Measured 2026-12-23 on the reference: 4,008 sections stay once the unused ones are gone.
CONFIG_WARN_ABOVE: Final = 5_000
CONFIG_FAIL_ABOVE: Final = 10_000
BRANCH_SECTION: Final = re.compile(rb'^\s*\[branch\s+"', re.MULTILINE)
#: The head of any section, never a bracket in a comment or in a value.
SECTION_HEAD: Final = re.compile(rb"^[ \t]*\[[^\]\r\n]+\]", re.MULTILINE)
SHOWN: Final = 8

CHECKOUT_TARGET: Final = "the shared checkout is on the deploy branch, at most one commit behind its remote"
MISSING_TARGET: Final = "0 registered worktrees whose folder is gone"
UNTRACKED_TARGET: Final = "0 untracked files named like a secret in the shared checkout"
CONFIG_TARGET: Final = (f"at most {CONFIG_WARN_ABOVE:,} [branch] sections in the shared git config; "
                        f"FAIL over {CONFIG_FAIL_ABOVE:,}")
LOCKS_TARGET: Final = "0 worktree claim locks that name no worktree"


def _named(names: list[str]) -> str:
    more = f" (+{len(names) - SHOWN} more)" if len(names) > SHOWN else ""
    return ", ".join(names[:SHOWN]) + more


def checkout_row(ctx: Context) -> Row:
    root, branch = main_root(ctx), ctx.evidence.branch
    found = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    where = (str(root),)
    if found != branch:
        said = "on no branch (a detached HEAD)" if found == "HEAD" else f"on branch {found!r}"
        return Row(CHECKOUT_ROW, SECTION, Status.FAIL, said, CHECKOUT_TARGET, where,
                   f"look at what is uncommitted there, then `git -C {root} checkout {branch}` and "
                   f"`git -C {root} pull --ff-only origin {branch}`; branches live in worktrees")
    behind = int(git(root, "rev-list", "--count", f"HEAD..origin/{branch}").strip())
    said = f"on {branch}, {behind} commit(s) behind the origin/{branch} it last fetched"
    if behind > 1:
        return Row(CHECKOUT_ROW, SECTION, Status.WARN, said, CHECKOUT_TARGET, where,
                   f"`git -C {root} pull --ff-only origin {branch}`")
    return Row(CHECKOUT_ROW, SECTION, Status.PASS, said, CHECKOUT_TARGET, where)


def missing_row(ctx: Context) -> Row:
    # The claim first, then the folder: a claim that ends in between has moved its folder in.
    gone = [entry for entry in registered(ctx.repo_root)
            if not being_made(entry) and not Path(entry["worktree"]).exists()]
    if not gone:
        return Row(MISSING_ROW, SECTION, Status.PASS, "0 missing", MISSING_TARGET)
    paths, locked = [entry["worktree"] for entry in gone], sum("locked" in entry for entry in gone)
    action = "read `git worktree prune --dry-run`, then run `git worktree prune`"
    if locked:
        action += (f"; prune skips the {locked} locked one(s): `git worktree unlock <path>` first, once the lock's "
                   "owner is proven gone")
    return Row(MISSING_ROW, SECTION, Status.WARN,
               f"{len(gone)} registered but gone ({locked} locked): {_named(paths)}"[:VALUE_CHARS], MISSING_TARGET,
               tuple(paths[:SHOWN]), action)


def untracked_row(ctx: Context) -> Row:
    root = main_root(ctx)
    names = git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    hits = sorted(name for name in names if any(fnmatch.fnmatch(Path(name).name, like) for like in SECRET_NAMES))
    if not hits:
        return Row(UNTRACKED_ROW, SECTION, Status.PASS, "0", UNTRACKED_TARGET)
    return Row(UNTRACKED_ROW, SECTION, Status.WARN, f"{len(hits)} file(s): {_named(hits)}"[:VALUE_CHARS],
               UNTRACKED_TARGET, tuple(hits[:SHOWN]),
               f"move each one out of {root} (only the names were read), and rotate what it holds if that folder is "
               "synced or shared")


def config_row(ctx: Context) -> Row:
    root = main_root(ctx)
    path = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()) / "config"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    if SECTION_HEAD.search(raw) is None:
        raise MeasureError(f"read {path}", f"no section in its {len(raw)} bytes: not a git config")
    count = len(BRANCH_SECTION.findall(raw))
    status = (Status.FAIL if count > CONFIG_FAIL_ABOVE else Status.WARN if count > CONFIG_WARN_ABOVE else Status.PASS)
    action = ("" if status is Status.PASS else
              f"delete the merged local branches (`git -C {root} branch --merged` lists them; `git branch -d` removes "
              "a branch and its section), then remove the sections of branches that no longer exist "
              f"(`git -C {root} config --remove-section branch.<name>`)")
    return Row(CONFIG_ROW, SECTION, status, f"{count:,} [branch] sections, {len(raw):,} bytes", CONFIG_TARGET,
               (str(path),), action)


def _lock_key(root: Path) -> str:
    """The repository part of ``worktree-claim.sh``'s lock names: the SHA-1 of the checkout's path, 12 digits."""
    return hashlib.sha1(str(root).encode(), usedforsecurity=False).hexdigest()[:12]


def _ownerless(ctx: Context, lock: Path) -> bool:
    """A lock without its ``worktree_path``. A claim writes its folder first and its metadata within seconds, so a
    young one is a claim being taken; one that is gone since the listing was released."""
    try:
        return not (lock / "worktree_path").exists() and ctx.now.timestamp() - lock.stat().st_mtime > 3600
    except FileNotFoundError:
        return False


def locks_row(ctx: Context) -> Row:
    folder = Path(os.environ.get("HSTACK_WORKTREE_LOCK_TMPDIR") or "/tmp")
    if not folder.is_dir():
        raise MeasureError(f"list {folder}", "the folder of the claim locks does not exist")
    locks = [path for path in listed(folder, f"hstack-worktree-{_lock_key(main_root(ctx))}-*.lock")
             if path.is_dir()]
    empty = [path.name for path in locks if _ownerless(ctx, path)]
    if not empty:
        return Row(LOCKS_ROW, SECTION, Status.PASS, f"0 of {len(locks)} claim lock(s)", LOCKS_TARGET)
    return Row(LOCKS_ROW, SECTION, Status.WARN, f"{len(empty)} of {len(locks)}: {_named(empty)}"[:VALUE_CHARS],
               LOCKS_TARGET, tuple(empty[:SHOWN]),
               "`bash scripts/worktree-claim.sh clean --dry-run` lists them; once no session holds the slot, "
               "`bash scripts/worktree-claim.sh release <slot> --force`")


def collect(ctx: Context) -> list[Row]:
    if os.environ.get("GITHUB_ACTIONS"):
        return [Row("hygiene", SECTION, Status.NA, "a CI runner has no shared checkout", CHECKOUT_TARGET)]
    return [
        *guarded(CHECKOUT_ROW, SECTION, CHECKOUT_TARGET, lambda: checkout_row(ctx)),
        *guarded(MISSING_ROW, SECTION, MISSING_TARGET, lambda: missing_row(ctx)),
        *guarded(UNTRACKED_ROW, SECTION, UNTRACKED_TARGET, lambda: untracked_row(ctx)),
        *guarded(CONFIG_ROW, SECTION, CONFIG_TARGET, lambda: config_row(ctx)),
        *guarded(LOCKS_ROW, SECTION, LOCKS_TARGET, lambda: locks_row(ctx)),
    ]
