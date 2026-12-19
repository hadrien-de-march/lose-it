#!/usr/bin/env bash
set -euo pipefail

# Upgrade-in-place guard: an older sourced version may already have
# installed a DEBUG trap that blocks any line containing the raw
# escalation keyword. Clear that trap before this script reaches the
# replacement matcher below.
HOOK_PRIOR_DEBUG_TRAP=""
HOOK_PRIOR_ZSH_TRAPDEBUG=""
if [[ -n "${ZSH_VERSION:-}" ]]; then
  HOOK_PRIOR_ZSH_TRAPDEBUG="$(functions TRAPDEBUG 2>/dev/null)" || HOOK_PRIOR_ZSH_TRAPDEBUG=""
  unset -f TRAPDEBUG 2>/dev/null || true
elif [[ -n "${BASH_VERSION:-}" ]]; then
  HOOK_PRIOR_DEBUG_TRAP="$(trap -p DEBUG)" || HOOK_PRIOR_DEBUG_TRAP=""
  trap - DEBUG
fi

hook_restore_debug_guard() {
  # Clearing the inherited guard above and then REFUSING left the shell with no
  # guard at all: re-sourcing with a stale declared repo disarmed the direct
  # escalation protection a previous successful activation had installed, on
  # the very path this change adds (agent-review HIGH on #1692). Every refusal
  # calls this first.
  #
  # What was cleared is put back VERBATIM. Restoring a guard of this script's
  # own shape instead would silently upgrade an older shell's protection to a
  # version it never agreed to, and would be wrong the moment the two differ;
  # and moving the clear later is not available, because the older guard
  # matches on raw line text and this script's own lines contain the keyword.
  if [[ -n "${HOOK_PRIOR_ZSH_TRAPDEBUG}" ]]; then
    eval "${HOOK_PRIOR_ZSH_TRAPDEBUG}"
  elif [[ -n "${HOOK_PRIOR_DEBUG_TRAP}" ]]; then
    eval "${HOOK_PRIOR_DEBUG_TRAP}"
  fi
  return 0
}

# REFRESH-ONLY mode (hstack#1803). ``source scripts/activate-safety-hooks.sh
# --refresh-installed`` is how ``hstack sync`` keeps an INSTALLED guard current
# after it rewrites the payload, so the guard git executes follows every managed
# update without a manual reinstall. A copy is the right install (a live link
# would point outside the checked chain at an inode nobody guards, and cannot
# carry the baked records -- hstack#1692); a copy that nothing refreshes is the
# 2026-08-24 stale-guard incident. So the refresh is THIS file, not a second
# installer: every check below runs unchanged -- repository identity, the
# exclusive directory chain, the regular-file and mode rules, the staged rename
# and the baked records. It differs in exactly two ways. It stages ONLY the hook
# names that already hold an hstack guard: a name with no hook, or with a
# foreign one, is left exactly as it is and is not refused over, because the
# operator already decided what lives there. And it returns right after the
# rename, before the PATH prepend, the marker export and the DEBUG guard, which
# belong to an interactive activation and not to a sync.
#
# An ARGUMENT rather than an environment variable, so nothing exported in a
# profile can quietly turn every later activation into a refresh that never
# installs a missing guard. Assigned unconditionally first: this file is
# SOURCED, so a value left in the caller's shell must not leak into the next run.
hook_refresh_installed=0
if [[ "${1:-}" == "--refresh-installed" ]]; then
  hook_refresh_installed=1
fi

# Every physical canonicalization in this file goes through here: the path's
# physical directory on stdout, ``cd``'s own diagnostic on stderr, non-zero when
# it cannot be entered. It exists because ``$(cd … && pwd -P)`` has now come
# back with TWO lines twice, from two different causes, and hardening each of
# the nine capture sites separately is how the second one shipped.
#
# ``cd`` PRINTS the directory it chose whenever it found it through ``CDPATH``.
# The first cause was the operator's own exported ``CDPATH`` (agent-review HIGH
# on #1692), closed by clearing it per command. The second is that clearing:
# ``CDPATH=`` is not "no cdpath", it is a cdpath of ONE EMPTY ENTRY -- the
# current directory -- and an INTERACTIVE zsh treats a bare relative name found
# through that entry as a cdpath hit and announces it, ``~``-abbreviated, on
# stdout. Measured under ``zsh -f -i`` (no rc files, zsh 5.9): ``CDPATH= cd -P
# scripts`` prints, ``cd -P scripts`` with CDPATH unset does not, and neither
# ``./scripts`` nor an absolute path prints under any of them. So the documented
# ``cd $REPO && source scripts/activate-safety-hooks.sh`` -- the one command the
# operator actually types -- captured ``~/repo/scripts`` plus the real answer,
# the ``cd`` had SUCCEEDED so the failure branch did not fire, and the two-line
# value failed one step later with the wrong error named (hstack#1907). Every
# automated caller is non-interactive, which is why nothing noticed.
#
# The fix is to never hand ``cd`` a bare relative name: a relative path is
# anchored with ``./`` here, once, and neither shell consults cdpath for a path
# that starts with ``/`` or ``./``. ``CDPATH`` is still cleared, so the
# operator's exported value cannot re-enter through a future call shape; it is
# cleared PER COMMAND because this file is sourced and must not mutate the
# operator shell.
#
# ``cd``'s own stdout is discarded on top of that: a zsh ``chpwd`` hook, or a
# ``cd`` shell function in the operator's rc files, announces the directory
# with CDPATH empty and an anchored path alike, and only ``pwd`` may contribute
# to the captured value. ``cd``'s errors and its exit status still reach the
# refusal checks below, which read stderr and the status, never stdout. An empty argument is refused outright: bash's ``cd ""`` is a
# successful no-op, so an empty value would canonicalize to the CALLER'S
# directory and be compared -- or installed into -- as though it were the path
# that was asked about.
hook_physical_dir() {
  local hook_dir_arg="$1"
  if [[ -z "${hook_dir_arg}" ]]; then
    echo "hook_physical_dir: refusing to canonicalize an empty path" >&2
    return 1
  fi
  case "${hook_dir_arg}" in
    /*) ;;
    *) hook_dir_arg="./${hook_dir_arg}" ;;
  esac
  CDPATH= cd -P -- "${hook_dir_arg}" >/dev/null && pwd -P
}

# Whether two resolved directories are the SAME directory: same device and
# inode (``-ef``), never equal strings. ``pwd -P`` keeps the case the path was
# typed in, so on a case-insensitive volume ``.../HStack/...`` and
# ``.../hstack/...`` name one directory but compare unequal, and a correct
# path typed in another case was refused as "not the root of a checkout"
# (hstack#6402). An empty side is never the same directory.
hook_same_dir() {
  [[ -n "$1" && -n "$2" && "$1" -ef "$2" ]]
}

# Resolve the repo whose hooks we are installing. ``$LOSEIT_REPO``
# NAMES a repo but does not PROVE which one, and every hstack consumer has a
# ``.safety-hooks/bin`` — so a stale value (e.g. a prefix left over from a repo
# rename) satisfied every check below and installed this repo's pre-push guard
# into a DIFFERENT consumer's git common dir (hstack#1689).
#
# This file always ships at ``<repo>/scripts/``, so its own location is the one
# statement about the target that cannot be stale. Derive that, then require the
# two to agree.
if [[ -n "${ZSH_VERSION:-}" ]]; then
  # shellcheck disable=SC2296  # zsh-only expansion; this branch is
  # unreachable under bash, but shellcheck parses the file as bash and
  # does not evaluate reachability, so it reports the syntax regardless.
  HOOK_SELF="${(%):-%x}"
else
  HOOK_SELF="${BASH_SOURCE[0]:-$0}"
fi
# Resolve the path PHYSICALLY before deriving the repo. Both forms above report
# the path the caller USED, not the file it resolves to, so sourcing through a
# symlink (``~/bin/activate-hooks`` -> the real script) put HOOK_SELF_ROOT
# outside the repo, cleared it as though this were a detached copy, and handed
# authority back to a possibly stale variable -- the hole this guard exists to
# close. ``readlink -f`` is not portable to macOS's BSD readlink, so the chain is
# walked here.
#
# The DIRECTORY is canonicalized physically (``cd -P``) before every readlink
# and before the final ``..``. Logical ``cd`` -- the default in bash and zsh --
# processes ``..`` BEFORE following symlinks, so with ``~/bin -> <repo>/scripts``
# a plain ``cd ~/bin/..`` lands in ``~``: the derived repo was ``~``, it cleared
# as a detached copy, and the DECLARED repo got the install -- the cross-repo
# write this whole file exists to prevent (agent-review HIGH on #1692). With
# ``-P`` the ``..`` is taken on the physical path, in both shells; a relative
# symlink target is joined onto that physical directory for the same reason.
#
# A cd/pwd failure here is NOT evidence of a detached copy either. If the
# directory this script lives in is renamed, unmounted, or made unsearchable
# after sourcing, the self side simply disappears -- and an empty self side
# skips the identity comparison entirely, which hands the install back to
# $LOSEIT_REPO (agent-review HIGH on #1692). Resolution failures fail CLOSED,
# with the path and the cause; "there is no repo above me" is decided further
# down, by the marker walk, on a directory that DID resolve.
# Cleared before the probe, because this file is SOURCED: the variable outlives
# the run, in the caller's shell. Setting it only on failure meant one failed
# source -- or any shell that happened to have that name set already -- made
# EVERY later source take the refusal, leaving the hooks inactive on a directory
# that resolved perfectly well (agent-review HIGH on #1692).
# Every canonicalization below goes through ``hook_physical_dir``, which is
# where ``cd``'s habit of PRINTING the directory it chose is dealt with -- for
# the operator's exported ``CDPATH`` (agent-review HIGH on #1692), for the bare
# relative ``scripts`` that the documented ``source
# scripts/activate-safety-hooks.sh`` puts into ``dirname`` here (hstack#1907),
# and for a zsh ``chpwd`` hook or a shell ``cd`` function announcing the
# directory even when CDPATH is empty. The rationale for all three is on the
# function.
hook_self_dir_failed=""
hook_link_hops=0
# "gnu" once GNU stat has answered (see hook_dir_ownmode); empty = not learned yet.
hook_stat_flavour=""
while :; do
  hook_self_dir_error="$(hook_physical_dir "$(dirname "${HOOK_SELF}")" 2>&1 >/dev/null)" || hook_self_dir_failed=1
  if [[ -n "${hook_self_dir_failed}" ]]; then
    echo "ERROR: cannot resolve the directory containing this script ($(dirname "${HOOK_SELF}")): ${hook_self_dir_error:-no diagnostic}" >&2
    echo "       Refusing to activate: without its own repo this script cannot prove the declared one is the same." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if ! hook_self_dir="$(hook_physical_dir "$(dirname "${HOOK_SELF}")")"; then
    echo "ERROR: cannot resolve the physical path of $(dirname "${HOOK_SELF}") (pwd -P failed)." >&2
    echo "       Refusing to activate: without its own repo this script cannot prove the declared one is the same." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  HOOK_SELF="${hook_self_dir}/$(basename "${HOOK_SELF}")"
  [[ -L "${HOOK_SELF}" ]] || break
  # A symlink LOOP would spin here forever; bound it rather than hang the shell
  # the operator is trying to protect.
  hook_link_hops=$((hook_link_hops + 1))
  if (( hook_link_hops > 40 )); then
    echo "ERROR: more than 40 symlink hops resolving ${HOOK_SELF}; refusing to follow a possible loop." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # A readlink that FAILS is not a symlink pointing nowhere -- it is this
  # script losing track of where it lives, mid-resolution. Ignoring the status
  # left an EMPTY target, which resolved the chain to the containing directory
  # and read as a detached copy: the guard skipped, and the possibly-stale
  # variable got the install (agent-review HIGH on #1692). Refuse instead.
  if ! hook_link_target="$(readlink "${HOOK_SELF}")"; then
    echo "ERROR: cannot read the symlink ${HOOK_SELF} while resolving this script's own location." >&2
    echo "       Refusing to activate: without its own path this script cannot prove which repo it belongs to." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  case "${hook_link_target}" in
    /*) HOOK_SELF="${hook_link_target}" ;;
    *) HOOK_SELF="${hook_self_dir}/${hook_link_target}" ;;
  esac
done
# ``hook_self_dir`` is already physical, so its parent is unambiguous; ``-P``
# all the same, so the property does not depend on the loop above.
if ! HOOK_SELF_ROOT="$(hook_physical_dir "${hook_self_dir}/..")"; then
  echo "ERROR: cannot resolve the physical path of ${hook_self_dir}/.. (pwd -P failed)." >&2
  echo "       Refusing to activate: without its own repo this script cannot prove the declared one is the same." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
# A detached COPY of this script (test harnesses, a one-off download) has no
# repo above it. That is not an error and not a cross-repo install; it simply
# leaves the variable as the only available answer.
#
# "No repo above it" must be decided by what the directory IS, not by what it
# currently CONTAINS. Reading a missing or half-synced ``.safety-hooks/bin`` as
# "detached" discarded the one statement about the target that cannot be stale,
# skipped the identity guard below, and installed this repo's pre-push guard
# into whatever OTHER repo the variable named -- the exact hole this guard
# exists to close, reopened by its own detached-copy branch (agent-review HIGH
# on #1692). A checkout mid-sync, or one whose payload has not been rendered
# yet, is still THIS SCRIPT'S REPO.
#
# So: a repository marker counts, and -- for a consumer installed from an
# extracted zip, which is not a git repo and does not have to be -- a directory
# carrying the payload counts. Only when neither holds is there genuinely no
# repo here.
#
# The marker is looked for on the FILESYSTEM, not by asking git. Asking git made
# every git ERROR into proof of detachment: dubious ownership, a malformed
# gitfile, an unreadable object store -- git refuses, and a half-synced checkout
# would then clear its own identity and hand authority straight back to the
# possibly-stale variable, installing into a sibling repo (agent-review HIGH on
# #1692, the same hole one layer down). "Is there a repository here" is a
# question about a ``.git`` entry existing; git is needed only later, to decide
# whether two repositories are the SAME one.
#
# Unreadable directories stop the walk in the KEEP direction: not being able to
# look is not evidence of absence, and keeping the derived repo only ever leads
# to a refusal, never to a cross-repo install.
# The marker is looked for HERE, not up the tree. Walking to an ancestor was
# defensive over-reach and it opened the very hole it was guarding: an
# extracted, non-git consumer sitting inside SOMEBODY ELSE'S checkout found that
# checkout's ``.git``, kept HOOK_SELF_ROOT pointing at the child directory, and
# the install then resolved through ``git -C`` to the ANCESTOR -- writing the
# child's pre-push hook into the parent repository (agent-review HIGH on #1692).
#
# No legitimate case needs the walk. This file always ships at
# ``<repo>/scripts/``, so a checkout has ``<repo>/.git`` right there, and a
# linked worktree has it as a FILE right there. What sits above is somebody
# else's repository.
#
# ``-e`` FOLLOWS symlinks, so a dangling or unreadable ``.git`` symlink would
# read as "no marker" and, paired with an unsynced payload, spell "detached
# copy" again; ``-L`` asks whether the ENTRY exists, which is the real question.
# An unreadable directory answers in the KEEP direction: not being able to look
# is not evidence of absence.
hook_repo_marker=0
if [[ -n "${HOOK_SELF_ROOT}" ]] \
    && { [[ -e "${HOOK_SELF_ROOT}/.git" || -L "${HOOK_SELF_ROOT}/.git" ]] \
         || [[ ! -r "${HOOK_SELF_ROOT}" || ! -x "${HOOK_SELF_ROOT}" ]]; }; then
  hook_repo_marker=1
fi
if [[ -z "${HOOK_SELF_ROOT}" ]] \
    || { [[ "${hook_repo_marker}" -eq 0 ]] \
         && [[ ! -d "${HOOK_SELF_ROOT}/.safety-hooks/bin" ]]; }; then
  HOOK_SELF_ROOT=""
fi

# Whether the repo variable was DECLARED. Unset, this file's own checkout
# stands in for it -- which, from a linked worktree, would name the WORKTREE as
# the shared checkout; see the refusal before the bake.
hook_repo_var_declared=0
if [[ -n "${LOSEIT_REPO:-}" ]]; then
  hook_repo_var_declared=1
  SAFETY_HOOKS_ROOT="${LOSEIT_REPO}"
elif [[ -n "${HOOK_SELF_ROOT}" ]]; then
  # Unset is survivable when this file can locate itself, which is what makes a
  # renamed prefix a warning rather than an outage: the hooks still activate.
  SAFETY_HOOKS_ROOT="${HOOK_SELF_ROOT}"
  echo "WARNING: \$LOSEIT_REPO is not set; using ${SAFETY_HOOKS_ROOT} (this file's own repo)." >&2
else
  echo "ERROR: \$LOSEIT_REPO is not set. Load ~/.zshrc first." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi

# Require the declared repo and this file's own repo to be the SAME repo before
# installing anything into the declared one.
#
# Same DIRECTORY needs no git at all, which is what keeps a consumer installed
# from an extracted zip working: it is not a git repo, and it does not have to
# be to prove it is itself.
#
# Otherwise the two differ, and only git can say whether that is a linked
# WORKTREE (a different path in the same repo — must keep working) or a
# different repo (must not). Compare COMMON dirs: that is exactly the
# distinction, and it is the same command the install below already uses, so a
# symlinked or relative spelling on either side cannot read as a mismatch.
#
# An UNRESOLVABLE side is a refusal, not a warning. Warning and continuing was
# the first shape of this fix and it reopened the very hole: a non-git copy that
# carries a ``.safety-hooks/bin`` would skip the comparison and then install
# into whatever other repo the variable named (review of hstack#1692).
hook_declared_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture the canonicalization diagnostic." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
# ``cd -P``, not logical ``cd``. Logical ``cd`` processes ``..`` TEXTUALLY,
# before following symlinks, so a declared path with a symlink followed by
# ``..`` lands somewhere else than the kernel -- and than ``git -C`` -- would
# go. Measured: with ``A/link -> B/sub``, ``cd "A/link/.." && pwd -P`` gives
# ``A`` while ``cd -P "A/link/.." && pwd -P`` and ``git -C "A/link/.."`` both
# give ``B``. Since round 35 this value IS the install target for a detached
# copy, so the two disagreeing meant the variable named one repo and the guard
# went to another (agent-review HIGH on #1692, round 37).
#
# The self side was already physical; every OTHER canonicalization in this file
# is now physical too, for the same reason and to keep the comparisons
# meaningful -- a logical path compared against a physical one is a mismatch by
# construction. The two that feed the chain rule matter most: a logically
# resolved directory names components the kernel never traverses, so the walk
# would check the wrong chain.
hook_declared_resolved="$(hook_physical_dir "${SAFETY_HOOKS_ROOT}" 2>"${hook_declared_err}")" || hook_declared_resolved=""
# Keep the CAUSE. Reducing every failure to an empty string meant a permission
# error, a rename and a pwd -P failure were indistinguishable downstream, and
# the refusal that followed could not say which had happened (agent-review
# MEDIUM on #1692).
hook_declared_why="$(tr '\n' ' ' < "${hook_declared_err}")"
rm -f "${hook_declared_err}"
if [[ -n "${HOOK_SELF_ROOT}" ]] && ! hook_same_dir "${HOOK_SELF_ROOT}" "${hook_declared_resolved}"; then
  # Every git call below runs with the repository-ROUTING variables cleared.
  # ``$GIT_DIR``, ``$GIT_COMMON_DIR`` and ``$GIT_WORK_TREE`` point git at a
  # repository no matter what ``-C`` says, so a shell already routed at one repo
  # made BOTH identity probes return that repo's common dir: the two sides then
  # "agreed" while naming different directories, the guard passed, and the install
  # went to the routed repo -- the cross-repo write this whole file exists to
  # prevent (agent-review HIGH on #1692). The install itself is unrouted for the
  # same reason: agreeing about identity is worth nothing if the write then lands
  # somewhere else.
  # stderr to its own sink on BOTH probes, and surfaced even when git SUCCEEDS.
  # Replaying it only on the empty-stdout path meant a warning on a successful
  # rev-parse -- a dubious-ownership advisory, a config deprecation -- was
  # invisible while activation continued (agent-review MEDIUM on #1692). The
  # install probe already does this; the identity probes now match it.
  hook_self_git_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture git diagnostics." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
  hook_declared_git_err="$(mktemp)" || { rm -f "${hook_self_git_err}"; echo "ERROR: cannot create a temp file to capture git diagnostics." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
  hook_self_rc=0
  hook_declared_rc=0
  hook_self_git="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${HOOK_SELF_ROOT}" rev-parse --path-format=absolute --git-common-dir 2>"${hook_self_git_err}")" || hook_self_rc=$?
  hook_declared_git="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${SAFETY_HOOKS_ROOT}" rev-parse --path-format=absolute --git-common-dir 2>"${hook_declared_git_err}")" || hook_declared_rc=$?
  (( hook_self_rc == 0 )) || hook_self_git=""
  (( hook_declared_rc == 0 )) || hook_declared_git=""
  # ``git -C`` DISCOVERS on the SELF side too, and that is the same hole the
  # install site had. An extracted, non-git consumer sitting inside somebody
  # else's checkout resolves UPWARD to that checkout's common dir -- so if the
  # declared variable names the enclosing checkout, BOTH probes return the same
  # answer, the comparison passes, and the script activates the wrong repository
  # (agent-review HIGH on #1692). Being inside a repository is not being that
  # repository: the self side has to be its own ROOT, or it is unresolvable.
  hook_self_git_note="$(tr '\n' ' ' < "${hook_self_git_err}")"
  hook_declared_git_note="$(tr '\n' ' ' < "${hook_declared_git_err}")"
  rm -f "${hook_self_git_err}" "${hook_declared_git_err}"
  # Keep each probe's STATUS as well as its stderr: a git that exits non-zero
  # WITHOUT writing anything would otherwise produce a refusal whose stated
  # cause is blank (agent-review MEDIUM on #1692). Only on a NON-ZERO exit --
  # the root check below rejects a side that git resolved successfully, and
  # stamping "git exit 0" over that explanation reported the wrong cause
  # (agent-review MEDIUM on #1692).
  (( hook_self_rc == 0 )) || hook_self_git_note="git exit ${hook_self_rc}${hook_self_git_note:+: ${hook_self_git_note}}"
  (( hook_declared_rc == 0 )) || hook_declared_git_note="git exit ${hook_declared_rc}${hook_declared_git_note:+: ${hook_declared_git_note}}"
  if [[ -n "${hook_self_git}" ]]; then
    # The toplevel probe's OWN stderr, not the common-dir probe's: discarding it
    # left a refusal here explained by an unrelated earlier diagnostic
    # (agent-review MEDIUM on #1692).
    hook_self_top_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture git diagnostics." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
    hook_self_top_rc=0
    hook_self_top="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${HOOK_SELF_ROOT}" rev-parse --path-format=absolute --show-toplevel 2>"${hook_self_top_err}")" || hook_self_top_rc=$?
    hook_self_top_note="$(tr '\n' ' ' < "${hook_self_top_err}")"
    rm -f "${hook_self_top_err}"
    # A SUCCESSFUL probe that still wrote to stderr had its diagnostic dropped:
    # the note was only ever replayed on the non-zero path below, so a git that
    # answered while warning -- a dubious-ownership advisory, a deprecated
    # config key, a filesystem warning -- resolved a toplevel this script then
    # trusted, with the warning discarded (agent-review MEDIUM on #1692).
    if (( hook_self_top_rc == 0 )) && [[ -n "${hook_self_top_note}" ]]; then
      echo "WARNING: git emitted a diagnostic while resolving the toplevel of ${HOOK_SELF_ROOT}: ${hook_self_top_note}" >&2
    fi
    (( hook_self_top_rc == 0 )) || hook_self_top=""
    # The canonicalization keeps its OWN diagnostic. git having just named this
    # directory a toplevel and the shell then failing to enter it is a
    # FILESYSTEM fault -- a permission change, an unmounted volume, a deleted
    # directory -- and reporting it as "not the root of a git repository" is the
    # wrong diagnosis with the real cause thrown away (agent-review MEDIUM on
    # #1692).
    hook_self_cd_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture the canonicalization diagnostic." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
    hook_self_top_resolved="$(hook_physical_dir "${hook_self_top:-/nonexistent}" 2>"${hook_self_cd_err}")" || hook_self_top_resolved=""
    hook_self_cd_note="$(tr '\n' ' ' < "${hook_self_cd_err}")"
    rm -f "${hook_self_cd_err}"
    if ! hook_same_dir "${hook_self_top_resolved}" "${HOOK_SELF_ROOT}"; then
      hook_self_git=""
      if [[ -n "${hook_self_top}" && -z "${hook_self_top_resolved}" ]]; then
        hook_self_git_note="git names ${hook_self_top} as the toplevel of ${HOOK_SELF_ROOT}, but it could not be resolved: ${hook_self_cd_note:-cd failed without a diagnostic}"
      else
        hook_self_git_note="${HOOK_SELF_ROOT} is not the root of a git repository; git resolves it to ${hook_self_top_resolved:-nothing}"
      fi
      (( hook_self_top_rc == 0 )) || hook_self_git_note="${hook_self_git_note} (--show-toplevel: git exit ${hook_self_top_rc}${hook_self_top_note:+: ${hook_self_top_note}})"
    fi
  fi
  if [[ -n "${hook_self_git}" && -n "${hook_self_git_note}" ]]; then
    echo "WARNING: git emitted a diagnostic while resolving ${HOOK_SELF_ROOT}: ${hook_self_git_note}" >&2
  fi
  if [[ -n "${hook_declared_git}" && -n "${hook_declared_git_note}" ]]; then
    echo "WARNING: git emitted a diagnostic while resolving ${SAFETY_HOOKS_ROOT}: ${hook_declared_git_note}" >&2
  fi
  if [[ -z "${hook_self_git}" || -z "${hook_declared_git}" ]]; then
    # Say WHICH side failed and WHY. "not a git repo" was the only thing this
    # refusal ever reported, but a permission error, a dubious-ownership
    # refusal, a malformed gitfile and an unsupported ``--path-format`` all
    # arrive here and are not the same problem to fix (agent-review MEDIUM on
    # #1692). Re-ask only the side that failed, on the failure path only, so a
    # warning on the success path can never pollute the value being compared.
    # Already captured above, so the failing side is not re-probed: a second
    # call could answer differently from the one that actually decided.
    hook_self_why="${hook_self_git_note}"
    hook_declared_why="${hook_declared_git_note}"
    echo "ERROR: \$LOSEIT_REPO names ${SAFETY_HOOKS_ROOT}, which is not the directory this script lives in (${HOOK_SELF_ROOT})," >&2
    echo "       and at least one of the two could not be resolved to a git common dir, so they cannot be shown to be the same repo:" >&2
    echo "         this script = ${HOOK_SELF_ROOT}: ${hook_self_why:-${hook_self_git}}" >&2
    echo "         \$LOSEIT_REPO = ${SAFETY_HOOKS_ROOT}: ${hook_declared_why:-${hook_declared_git}}" >&2
    echo "       Refusing to install ${HOOK_SELF_ROOT}'s pre-push guard into it. Point the variable at this repo, or source that repo's own script." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if ! hook_same_dir "${hook_self_git}" "${hook_declared_git}"; then
    echo "ERROR: \$LOSEIT_REPO names a DIFFERENT repo than the one this script lives in." >&2
    echo "         \$LOSEIT_REPO = ${SAFETY_HOOKS_ROOT} (git dir ${hook_declared_git})" >&2
    echo "       this script = ${HOOK_SELF_ROOT} (git dir ${hook_self_git})" >&2
    echo "       Refusing to install ${HOOK_SELF_ROOT}'s pre-push guard into another repo. Fix the variable." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
fi

# The wrappers and the pre-push payload come from the checkout this script was
# SOURCED from, not from the declared one. The check above established that the
# two are the same REPOSITORY; the same repository is not the same CHECKOUT. A
# worktree's script sourced while the variable still named the shared checkout
# took that checkout's possibly stale pre-push payload and put ITS wrappers
# first on PATH, instead of the copy that was actually sourced (agent-review
# HIGH on #1692). Only a detached copy, which has no checkout of its own, takes
# the payload from the declared repo -- there is nowhere else to take it from.
# Selected AFTER the identity check so that a half-synced checkout named
# against a sibling repo is refused for the cross-repo mismatch, the cause that
# matters, rather than for its missing payload.
#
# The declared side contributes its RESOLVED path, never the raw variable. The
# raw value is a path the operator's shell hands over and nothing owns: if it
# is a symlink another account can rewrite, that account can leave it pointing
# at repo A while the git identity checks and the directory checks above run,
# then repoint it at a repo of its own before the ``cp`` below -- staging THAT
# repo's payload into A's already-approved hooks directory (agent-review HIGH
# on #1692, round 34). ``hook_declared_resolved`` was already computed for the
# identity comparison, so using it costs nothing and removes the second
# dereference entirely; every later use goes through HOOK_TARGET_ROOT, which is
# now a physical path.
HOOK_TARGET_ROOT="${HOOK_SELF_ROOT:-${hook_declared_resolved}}"
if [[ -z "${HOOK_TARGET_ROOT}" ]]; then
  # Only reachable for a detached copy whose declared repo would not resolve:
  # the self side is empty and the identity comparison above never ran. Refuse
  # with the canonicalization's own cause rather than falling back to the raw
  # path, which is the dereference this change exists to remove.
  echo "ERROR: \$LOSEIT_REPO names ${SAFETY_HOOKS_ROOT}, which cannot be resolved to a physical path: ${hook_declared_why:-cd failed without a diagnostic}" >&2
  echo "       This script is a detached copy, so that variable is the only statement about the target, and an unresolvable one cannot be trusted to still name the same directory later." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
# Its physical path, for the root check below. Identical to HOOK_TARGET_ROOT by
# construction now that both sides are resolved -- kept as a separate name
# because the root check reads it, and assigned from it so the two can never
# drift apart again.
hook_target_resolved="${HOOK_TARGET_ROOT}"
# EVERY read and write that concerns the checkout the wrappers and the guard
# come from -- the payload, the toplevel, the common dir, core.hooksPath -- goes
# through HOOK_TARGET_ROOT. Reading core.hooksPath from the DECLARED checkout
# missed a worktree-local one: the worktree's script, sourced while the variable
# still named the shared checkout, installed .git/hooks/pre-push, announced the
# guard, and every push from that worktree ran the worktree's hooks instead
# (agent-review HIGH on #1692). ``git -C <worktree> config --get`` reads both
# the worktree-local config (extensions.worktreeConfig) and the shared one,
# which is exactly the question: where does Git run hooks for THIS checkout.
# The identity checks above are the only place the declared checkout is still
# consulted on its own, because comparing the two sides is their whole point.
HOOK_BIN="${HOOK_TARGET_ROOT}/.safety-hooks/bin"

if [[ ! -d "${HOOK_BIN}" ]]; then
  echo "ERROR: safety hook directory not found: ${HOOK_BIN}" >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
# PHYSICAL, like the hooks directory and the common directory, and for the same
# reason: the exclusivity rule is a statement about a PATH, so it can only be
# made about the path the read actually takes. HOOK_BIN is the source of the
# ``cp`` -- a third INPUT to that rule, not a new mechanism (agent-review HIGH
# on #1692, round 35). A linked worktree beneath a group-writable ancestor
# could be replaced after the identity checks and before the copy, feeding a
# foreign payload into an already-approved common directory. Resolving it once,
# here, means every later read of HOOK_BIN -- the copy, the mode stat, the PATH
# prepend -- names the same inode chain that gets checked.
hook_bin_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture the canonicalization diagnostic." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
hook_bin_resolved="$(hook_physical_dir "${HOOK_BIN}" 2>"${hook_bin_err}")" || hook_bin_resolved=""
hook_bin_why="$(tr '\n' ' ' < "${hook_bin_err}")"
rm -f "${hook_bin_err}"
if [[ -z "${hook_bin_resolved}" ]]; then
  echo "ERROR: cannot resolve the safety hook directory ${HOOK_BIN} to a physical path: ${hook_bin_why:-cd failed without a diagnostic}" >&2
  echo "       Refusing to copy a payload from a path whose components cannot be checked." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
HOOK_BIN="${hook_bin_resolved}"

# Shell FUNCTIONS only: defining them is inert until the DEBUG guard at the very
# end arms them. Everything a later shell can OBSERVE as "hooks active" -- the
# PATH prepend and the LOSEIT_CODEX_SAFETY_HOOKS marker -- is deferred to
# after the last refusal below (see there).
# Classify ONE word of a DEBUG-hook line: 0 = it is the real ``sudo``
# invocation, 1 = a command word that is not sudo (stop scanning the line),
# 2 = a prefix word or assignment the scan steps over.
_hstack_sudo_token_class() {
  local token="$1"
  local normalized_token

  case "$token" in
    *=*)
      return 2
      ;;
  esac

  normalized_token="$token"
  case "$normalized_token" in
    \\sudo|\\/usr/bin/sudo|\\/bin/sudo)
      normalized_token="${normalized_token#\\}"
      ;;
  esac

  # Only match the REAL ``sudo`` invocation — a bare ``sudo`` token
  # (PATH-resolved) or the canonical system absolute paths we expect
  # on macOS/Linux. Relative paths like ``./sudo`` are repo-local
  # helpers, and unrelated absolute paths whose basename happens to
  # be ``sudo`` are not the system escalator this guard is meant to
  # block (hstack#189 review rounds).
  case "$normalized_token" in
    sudo|/usr/bin/sudo|/bin/sudo)
      return 0
      ;;
    env|command|builtin|noglob|time|exec|if|then|do|while|until|!|\;|\&\&|\|\||\|)
      return 2
      ;;
  esac
  return 1
}

_hstack_sudo_command_match() {
  local line="$1"
  local token
  local token_class

  if [[ -n "${ZSH_VERSION:-}" ]]; then
    setopt local_options sh_word_split
  fi

  # DEBUG hooks receive raw shell text, which may include aliases,
  # function bodies, prompt context, or command arguments. The top-level
  # shell guard should only catch an actual ``sudo`` command token; the
  # claude/codex PATH shims remain responsible for prompt/argument text.
  line="${line//&&/ && }"
  line="${line//||/ || }"
  line="${line//;/ ; }"
  line="${line//|/ | }"

  for token in $line; do
    token_class=0
    _hstack_sudo_token_class "$token" || token_class="$?"
    case "$token_class" in
      0)
        printf '%s\n' "$token"
        return 0
        ;;
      2)
        continue
        ;;
      *)
        return 1
        ;;
    esac
  done
  return 1
}

_hstack_block_sudo_line() {
  local line="$1"
  local matched
  if [[ "${LOSEIT_ALLOW_DANGEROUS:-0}" != "1" ]]; then
    if matched="$(_hstack_sudo_command_match "$line")"; then
      echo "Blocked: command token '${matched}' requires explicit user permission." >&2
      echo "Matched safety input: ${line}" >&2
      echo "Re-run with LOSEIT_ALLOW_DANGEROUS=1 only after the user has approved that exact escalation." >&2
      return 1
    fi
  fi
  return 0
}

# Install pre-push hook to block direct pushes to main, including linked worktrees.
#
# ``git rev-parse --git-path hooks/pre-push`` returns a path relative
# to the CALLER's cwd (when the cwd is inside the repo) OR an absolute
# path (when it isn't). If we source this script from a cwd outside
# ``$<PREFIX>_REPO`` (e.g. from a worktree parent directory), the
# returned relative path lands outside the target repo and the pre-push
# guard silently doesn't install — main-branch push protection is off
# and nothing tells the operator. Use ``--path-format=absolute
# --git-common-dir`` instead so the hook target never depends on the
# caller's cwd or on whether ``<PREFIX>_REPO`` itself was absolute.
# stderr goes to its OWN sink, never into the value. ``2>&1`` folded a
# SUCCESSFUL git's warnings into the directory path, so HOOK_GIT_DIR became
# multiline, HOOK_TARGET became a bogus relative path, and the script could
# report "Safety hooks active" while the real common-directory hook was never
# written (agent-review HIGH on #1692).
# ``git -C <dir>`` DISCOVERS: it walks up until it finds a repository. So a
# directory that is not itself a checkout resolves to whatever encloses it, and
# the install lands there. An extracted consumer unpacked inside somebody else's
# checkout therefore wrote ITS pre-push hook into the surrounding repository --
# with the declared variable unset, nothing else in this file could catch it,
# because the self side and the declared side were the same (correct) directory
# and the comparison was rightly skipped (agent-review HIGH on #1692).
#
# The target must be the ROOT of the repository, not merely inside one.
# ``--show-toplevel`` is the discriminator that keeps linked worktrees working:
# a worktree's toplevel IS the worktree directory, even though its COMMON dir
# lives in the main checkout.
hook_toplevel_err="$(mktemp)" || {
  echo "ERROR: cannot create a temp file to capture git's diagnostics." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
}
if ! hook_toplevel="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${HOOK_TARGET_ROOT}" rev-parse --path-format=absolute --show-toplevel 2>"${hook_toplevel_err}")"; then
  hook_toplevel_detail="$(tr '\n' ' ' < "${hook_toplevel_err}")"
  rm -f "${hook_toplevel_err}"
  echo "ERROR: ${HOOK_TARGET_ROOT} is not inside a git repository: ${hook_toplevel_detail:-no diagnostic}" >&2
  echo "       Refusing to install a pre-push guard: there is no repository here to install into." >&2
  hook_restore_debug_guard
  return 1 2>/dev/null || exit 1
fi
# A git that SUCCEEDS can still warn -- a dubious-ownership advisory, a config
# deprecation. Deleting the capture unread made this the one probe here that
# swallowed those, while every other one replays them (agent-review MEDIUM on
# #1692).
hook_toplevel_note="$(tr '\n' ' ' < "${hook_toplevel_err}")"
rm -f "${hook_toplevel_err}"
if [[ -n "${hook_toplevel_note}" ]]; then
  echo "WARNING: git emitted a diagnostic while resolving the toplevel of ${HOOK_TARGET_ROOT}: ${hook_toplevel_note}" >&2
fi
# Substituting the UNCANONICALIZED path on failure made a filesystem error
# come out as "not the ROOT of a git repository" -- the wrong diagnosis, with
# the real cause discarded by ``2>/dev/null`` (agent-review MEDIUM on #1692).
# git just told us this directory is a repository toplevel, so failing to
# resolve it is a fault worth naming, not a fact about repository structure.
hook_toplevel_err="$(mktemp)" || {
  echo "ERROR: cannot create a temp file to capture the canonicalization diagnostic." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
}
if ! hook_toplevel_resolved="$(hook_physical_dir "${hook_toplevel}" 2>"${hook_toplevel_err}")"; then
  hook_toplevel_detail="$(tr '\n' ' ' < "${hook_toplevel_err}")"
  rm -f "${hook_toplevel_err}"
  echo "ERROR: cannot resolve the repository root ${hook_toplevel} that git just reported: ${hook_toplevel_detail:-no diagnostic}" >&2
  echo "       Refusing to activate rather than guessing whether it is the right repo." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
rm -f "${hook_toplevel_err}"
# Reuse the path resolved earlier rather than canonicalizing again with the
# failure silently folded into an empty string: if the directory became
# inaccessible after the git probe, comparing against "" reported that it merely
# SITS INSIDE another repository, which is a statement about repository shape
# standing in for a filesystem fault (agent-review MEDIUM on #1692).
if [[ -z "${hook_target_resolved}" ]]; then
  echo "ERROR: cannot resolve ${HOOK_TARGET_ROOT} to compare it against the repository root git reported: ${hook_declared_why:-no diagnostic}" >&2
  echo "       Refusing to activate rather than reporting a filesystem fault as a repository-shape verdict." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
if ! hook_same_dir "${hook_toplevel_resolved}" "${hook_target_resolved}"; then
  echo "ERROR: ${HOOK_TARGET_ROOT} is not the ROOT of a git repository — it merely sits inside one:" >&2
  echo "         enclosing repository = ${hook_toplevel_resolved}" >&2
  echo "       Refusing to install this repo's pre-push guard into the repository that happens to contain it." >&2
  echo "       If this is an extracted copy, move it outside that checkout, or point \$LOSEIT_REPO at a real checkout." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi

# The SHARED CHECKOUT the commit guard is baked to protect, which is not the
# checkout the payload comes from. Sourced from a linked worktree while the
# variable names the shared checkout, the payload rightly comes from the
# worktree -- but baking the worktree's path REPLACED this prefix's record for
# the shared checkout, and an env-clean commit onto the shared main then went
# through (hstack#1650 review HIGH). The declared checkout was proven above to
# be the same repository; it must also be a checkout ROOT, or the record would
# name a directory git never reports as a toplevel and match nothing.
#
# With the variable UNSET there is no declaration to take: both sides are this
# file's own checkout. From a LINKED WORKTREE that would bake the worktree as
# this prefix's shared checkout, replacing the real record, and an env-clean
# commit onto the shared main then went through (hstack#1650 review HIGH). The
# shared root is not guessed (the main worktree need not be the shared
# checkout): activation refuses before anything is staged, and the installed
# records stay as they are. ``hstack sync``'s refresh from a linked worktree
# does not guess either: it declares the variable from the record the
# installed commit guard already holds, which the checks above then verify
# like any declaration (hstack#6402).
if (( hook_repo_var_declared == 0 )); then
  hook_linked_rc=0
  hook_linked_dirs="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${hook_toplevel_resolved}" rev-parse --path-format=absolute --git-dir --git-common-dir)" || hook_linked_rc=$?
  if (( hook_linked_rc != 0 )); then
    echo "ERROR: \$LOSEIT_REPO is not set, and git could not tell whether ${hook_toplevel_resolved} is a linked worktree (git rev-parse exited ${hook_linked_rc}; its diagnostic is above)." >&2
    echo "       Refusing to record it as the shared checkout. Set \$LOSEIT_REPO to the shared checkout and source this script again." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if [[ "${hook_linked_dirs%%$'\n'*}" != "${hook_linked_dirs#*$'\n'}" ]]; then
    echo "ERROR: \$LOSEIT_REPO is not set, and ${hook_toplevel_resolved} is a LINKED WORKTREE (git dir ${hook_linked_dirs%%$'\n'*}, common dir ${hook_linked_dirs#*$'\n'})." >&2
    echo "       Activating from here would record this worktree as the shared checkout and replace the real record, leaving the shared main unguarded. Nothing was installed." >&2
    echo "       Set \$LOSEIT_REPO to the shared checkout (it may stay set while you source this worktree's script) and source this script again." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
fi
hook_shared_checkout_resolved="${hook_toplevel_resolved}"
if [[ -n "${hook_declared_resolved}" ]] && ! hook_same_dir "${hook_declared_resolved}" "${hook_toplevel_resolved}"; then
  # stderr to its own sink, so a warning on a SUCCESSFUL probe is replayed
  # rather than read back as the path.
  hook_shared_top_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture git diagnostics." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
  hook_shared_top_rc=0
  hook_shared_top="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${hook_declared_resolved}" rev-parse --path-format=absolute --show-toplevel 2>"${hook_shared_top_err}")" || hook_shared_top_rc=$?
  if (( hook_shared_top_rc == 0 )); then
    hook_shared_top="$(hook_physical_dir "${hook_shared_top}" 2>>"${hook_shared_top_err}")" || hook_shared_top_rc=$?
  fi
  hook_shared_top_note="$(tr '\n' ' ' < "${hook_shared_top_err}")"
  rm -f "${hook_shared_top_err}"
  if [[ -n "${hook_shared_top_note}" ]]; then
    echo "WARNING: git emitted a diagnostic while resolving the toplevel of ${hook_declared_resolved}: ${hook_shared_top_note}" >&2
  fi
  if (( hook_shared_top_rc != 0 )) || ! hook_same_dir "${hook_shared_top}" "${hook_declared_resolved}"; then
    echo "ERROR: \$LOSEIT_REPO names ${hook_declared_resolved}, which is not the root of a checkout (git reports: ${hook_shared_top:-nothing}, exit ${hook_shared_top_rc}${hook_shared_top_note:+: ${hook_shared_top_note}})." >&2
    echo "       Refusing to bake a shared-checkout record the commit guard could never match. Point the variable at the shared checkout's root." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # Bake the spelling GIT reports for the toplevel, not the one typed into the
  # variable: on a case-insensitive volume the two may differ in case only, and
  # the record must carry one canonical spelling (hstack#6402).
  hook_shared_checkout_resolved="${hook_shared_top}"
fi

hook_git_dir_err="$(mktemp)" || {
  echo "ERROR: cannot create a temp file to capture git's diagnostics." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
}
if HOOK_GIT_DIR="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES git -C "${HOOK_TARGET_ROOT}" rev-parse --path-format=absolute --git-common-dir 2>"${hook_git_dir_err}")"; then
  hook_git_dir_warning="$(tr '\n' ' ' < "${hook_git_dir_err}")"
  rm -f "${hook_git_dir_err}"
  if [[ -z "${HOOK_GIT_DIR}" ]]; then
    echo "ERROR: git rev-parse --path-format=absolute --git-common-dir returned an empty path for ${HOOK_TARGET_ROOT}" >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # One line, or it is not a path. A warning on a successful rev-parse is worth
  # surfacing, but it must not silently become part of the target.
  if [[ "${HOOK_GIT_DIR}" == *$'\n'* ]]; then
    echo "ERROR: git returned a multi-line common directory for ${HOOK_TARGET_ROOT}; refusing to build a hook path from it:" >&2
    printf '%s\n' "${HOOK_GIT_DIR}" >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if [[ -n "${hook_git_dir_warning}" ]]; then
    echo "WARNING: git emitted a diagnostic while resolving ${HOOK_TARGET_ROOT}: ${hook_git_dir_warning}" >&2
  fi
else
  hook_git_rc=$?
  hook_git_dir_detail="$(tr '\n' ' ' < "${hook_git_dir_err}")"
  rm -f "${hook_git_dir_err}"
  echo "ERROR: failed to resolve git common directory for ${HOOK_TARGET_ROOT} (git exit ${hook_git_rc}): ${hook_git_dir_detail:-no diagnostic}" >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi

HOOK_TARGET="${HOOK_GIT_DIR}/hooks/pre-push"
# Git runs the hooks of ``core.hooksPath`` when it is set, not the ones under
# the common directory. Installing there regardless wrote and validated
# .git/hooks/pre-push, printed "Safety hooks active", and left every push to
# main unguarded -- the guard reporting itself enabled while absent, the exact
# shape this file exists to refuse (agent-review HIGH on #1692, round 23).
# Resolving INTO the configured directory is not the answer either: that path
# is operator-managed and often a TRACKED directory in the worktree, so writing
# this guard there dirties the checkout and overwrites a hook of theirs. So a
# repo that routes its hooks elsewhere is refused, by name, with both remedies.
hook_hookspath_err="$(mktemp)" || {
  echo "ERROR: mktemp failed while checking core.hooksPath for ${HOOK_TARGET_ROOT}" >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
}
hook_hookspath_rc=0
# ``-u GIT_CONFIG`` as well, and ONLY here. That variable makes ``git config``
# read one file INSTEAD of the normal stack, and it is honoured by the config
# command alone -- so it changes this probe's answer without changing what git
# does at push time. Measured on git 2.50.1 in a repo with
# core.hooksPath=.githooks:
#
#   env                          git config --get core.hooksPath   git uses
#   (ambient)                    rc=0 .githooks                    .githooks
#   GIT_CONFIG=/dev/null         rc=1 <empty>                      .githooks
#   GIT_CONFIG_GLOBAL=/dev/null  rc=0 .githooks                    .githooks
#   GIT_CONFIG_SYSTEM=/dev/null  rc=0 .githooks                    .githooks
#
# So a shell exporting GIT_CONFIG made this probe answer "not set", activation
# installed into .git/hooks and announced success, and git kept running
# .githooks/pre-push -- the guard reporting itself enabled where git never
# looks, which is the failure this whole file exists to refuse (agent-review
# HIGH on #1692, round 47).
#
# The GLOBAL and SYSTEM variants are deliberately NOT cleared: they do not
# diverge, because they change the config stack for push-time git exactly as
# they change it here. Clearing them would make the probe read a config stack
# that the push will not use, which is the same defect pointed the other way.
HOOK_CONFIGURED_HOOKS_PATH="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY -u GIT_CEILING_DIRECTORIES -u GIT_CONFIG git -C "${HOOK_TARGET_ROOT}" config --get core.hooksPath 2>"${hook_hookspath_err}")" || hook_hookspath_rc=$?
hook_hookspath_detail="$(tr '\n' ' ' < "${hook_hookspath_err}")"
rm -f "${hook_hookspath_err}"
# The detail was replayed only for an UNEXPECTED status. Status 0 (the key is
# set) and status 1 (git for "not set") are the two paths this script actually
# takes in practice, and on both of them a diagnostic git had written was
# discarded -- so a config warning that explains why core.hooksPath reads the
# way it does never reached the operator (agent-review MEDIUM on #1692).
if (( hook_hookspath_rc == 0 || hook_hookspath_rc == 1 )) && [[ -n "${hook_hookspath_detail}" ]]; then
  echo "WARNING: git config emitted a diagnostic while reading core.hooksPath for ${HOOK_TARGET_ROOT} (exit ${hook_hookspath_rc}): ${hook_hookspath_detail}" >&2
fi
if (( hook_hookspath_rc == 0 )); then
  # Relative hook paths are relative to the checkout when Git runs pre-push.
  # An explicit spelling of the default directory must not disable activation.
  hook_configured_dir="${HOOK_CONFIGURED_HOOKS_PATH}"
  case "${hook_configured_dir}" in
    /*|"") ;;
    *) hook_configured_dir="${HOOK_TARGET_ROOT}/${hook_configured_dir}" ;;
  esac
  hook_path_resolution_failed=0
  hook_configured_resolved="$(hook_physical_dir "${hook_configured_dir}" 2>&1)" || hook_path_resolution_failed=1
  hook_default_resolved="$(hook_physical_dir "${HOOK_GIT_DIR}/hooks" 2>&1)" || hook_path_resolution_failed=1
  if (( hook_path_resolution_failed )); then
    echo "ERROR: cannot resolve core.hooksPath=${HOOK_CONFIGURED_HOOKS_PATH} against ${HOOK_GIT_DIR}/hooks: configured=${hook_configured_resolved}; default=${hook_default_resolved}" >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if [[ -z "${hook_configured_resolved}" || -z "${hook_default_resolved}" || "${hook_configured_resolved}" != "${hook_default_resolved}" ]]; then
    echo "ERROR: ${HOOK_TARGET_ROOT} sets core.hooksPath=${HOOK_CONFIGURED_HOOKS_PATH}, so Git runs the hooks THERE and not the guard this script installs under ${HOOK_GIT_DIR}/hooks. Refusing to report a guard Git would never run. Either unset it (cd ${HOOK_TARGET_ROOT} && git config --unset core.hooksPath, or --unset --worktree if it is worktree-local) and source this script again, or wire ${HOOK_BIN}/pre-push into that hooks directory yourself." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
elif (( hook_hookspath_rc != 1 )); then
  # 1 is git for "not set"; anything else is a config read that FAILED, and an
  # unreadable config cannot establish where Git runs its hooks.
  echo "ERROR: could not read core.hooksPath for ${HOOK_TARGET_ROOT} (git config exit ${hook_hookspath_rc}): ${hook_hookspath_detail:-no diagnostic}; refusing to install a guard without knowing where Git runs its hooks" >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
# The whole point of this file is that the guard ENDS UP THERE. An unchecked cp
# meant an unwritable hooks directory printed "Safety hooks active" and returned
# success with no pre-push guard installed at all -- the safety layer reporting
# itself enabled while absent, which is worse than refusing (agent-review HIGH
# on #1692).
hook_mkdir_failed=""
hook_mkdir_err="$(mkdir -p "$(dirname "${HOOK_TARGET}")" 2>&1)" || hook_mkdir_failed=1
if [[ -n "${hook_mkdir_failed:-}" ]]; then
  # Keep the CAUSE. A permission error, a read-only filesystem and a full disk
  # are three different things to go and fix, and "cannot create" named none of
  # them (agent-review MEDIUM on #1692).
  echo "ERROR: cannot create the hooks directory $(dirname "${HOOK_TARGET}"): ${hook_mkdir_err:-mkdir failed without stderr}" >&2
  echo "       Refusing to report the safety hooks active with no pre-push guard installed." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
# WHERE the write lands, not just what it is called. Every identity check above
# reasons about path NAMES, and ``cp -f`` follows a symlink at the destination:
# if ``hooks/pre-push`` -- or the ``hooks`` directory itself -- points somewhere
# else, activation passes every one of those checks and then writes into a
# sibling repository, reporting success. That is exactly the cross-repo write
# this script exists to prevent, arriving by the one route the name checks
# cannot see (agent-review HIGH on #1692).
#
# So the resolved DIRECTORY is required to be inside the resolved git dir, and
# any existing destination is UNLINKED before the copy: cp then creates a fresh
# regular file rather than writing through whatever was there.
# Each resolution keeps its OWN diagnostic. Reducing every failure to an empty
# value made the refusal say "unresolvable" and nothing else, so a permission
# denial, an unmounted volume and a deleted directory were indistinguishable in
# the activation log (agent-review MEDIUM on #1692).
hook_resolve_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture the canonicalization diagnostic." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
hook_git_dir_resolved="$(hook_physical_dir "${HOOK_GIT_DIR}" 2>"${hook_resolve_err}")" || hook_git_dir_resolved=""
hook_git_dir_why="$(tr '\n' ' ' < "${hook_resolve_err}")"
hook_hooks_dir="$(dirname "${HOOK_TARGET}")"
hook_target_dir_resolved="$(hook_physical_dir "${hook_hooks_dir}" 2>"${hook_resolve_err}")" || hook_target_dir_resolved=""
hook_target_dir_why="$(tr '\n' ' ' < "${hook_resolve_err}")"
rm -f "${hook_resolve_err}"
if [[ -z "${hook_git_dir_resolved}" || -z "${hook_target_dir_resolved}" ]]; then
  echo "ERROR: could not resolve where the pre-push guard would be installed:" >&2
  echo "         git dir     ${HOOK_GIT_DIR} -> ${hook_git_dir_resolved:-unresolvable: ${hook_git_dir_why:-cd failed without a diagnostic}}" >&2
  echo "         hooks dir   ${hook_hooks_dir} -> ${hook_target_dir_resolved:-unresolvable: ${hook_target_dir_why:-cd failed without a diagnostic}}" >&2
  echo "       Refusing to install a guard whose destination cannot be located." >&2
  hook_restore_debug_guard
  return 1 2>/dev/null || exit 1
fi
if [[ "${hook_target_dir_resolved}" != "${hook_git_dir_resolved}"/* && "${hook_target_dir_resolved}" != "${hook_git_dir_resolved}" ]]; then
  echo "ERROR: the hooks directory resolves OUTSIDE this repository's git dir:" >&2
  echo "         ${HOOK_GIT_DIR}/hooks -> ${hook_target_dir_resolved}" >&2
  echo "         git dir              -> ${hook_git_dir_resolved}" >&2
  echo "       Installing here would write ${HOOK_TARGET_ROOT}'s guard into another location. Fix the symlink." >&2
  hook_restore_debug_guard
  return 1 2>/dev/null || exit 1
fi
# From here on the destination is the PHYSICAL path, not the spelling that got
# us here. ``${HOOK_GIT_DIR}/hooks/pre-push`` re-traverses ``hooks`` on EVERY
# later use -- the symlink check just below, the staging directory, the ``mv``,
# and the postconditions that are supposed to prove where the guard landed. So
# a ``hooks`` alias on a path another account can write could satisfy every
# check above and then be repointed before the move: the guard would be
# installed outside the directory that was approved, while the raw-path
# postconditions re-followed the NEW alias and reported success (agent-review
# HIGH on #1692). ``${hook_target_dir_resolved}`` is the directory this script
# has just canonicalized AND proved to be inside the resolved git dir, so
# rebinding to it removes the second traversal rather than trying to re-check
# it. Every later message names the physical path for the same reason: that is
# where the file actually goes.
# From here on the destination is the PHYSICAL path, not the spelling that got
# us here -- see the note on ``hook_target_dir_resolved`` above. Each hook
# name is bound to it inside the install loop below.
# THE PRECONDITION, not one more window. Three review rounds closed three
# pathname races in turn -- a swapped staged file, a renamed stage directory, a
# hook path swapped for a symlink-to-directory before the move -- and every one
# of them needs the SAME thing: another account able to create, remove or
# rename entries in a directory this install writes into or renames under. So
# that is what is refused, for BOTH such directories: the hooks directory (the
# stage directory, the cp and chmod into it, the rename onto the final path and
# the rmdir all happen there) AND its parent, the git common directory, because
# renaming ``hooks`` itself is controlled by the parent -- with a shared-writable
# ``.git`` and a 0755 ``hooks``, another account could replace ``hooks`` after
# the check and recreate the staging pathname with a payload of its own
# (agent-review HIGH on #1692, round 30). But naming two directories was still
# naming INSTANCES: a hooks directory reached through a symlink hangs under
# parents neither of them names, and a group-writable one of those is the same
# hole again (agent-review HIGH on #1692, round 34). So the rule is now the
# whole PATH: every directory component from ``/`` down to each of the two
# resolved directories must be owned by the activating uid or by root, carry no
# group or other write bit, and carry no ACL entry that can GRANT. Checked
# before staging and re-checked right before the rename, the one step that
# writes the final path.
#
# THE BOUNDARY, restated now that it covers the chain. With every component on
# both paths exclusive, no account other than the activator -- or root -- can
# create, rename or replace any component on the path to the guard. That is the
# complete pathname class rather than one more window in it; what remains
# outside it is root, which owns the machine anyway and needs no race to
# subvert a hook. Root-owned system ancestors (``/``, ``/Users``, ``/home``)
# satisfy the rule, which is what makes it usable on a real machine.
#
# THE ACL, because owner plus mode bits do not describe who may write. An ACL
# can grant another account add_file/delete/add_subdirectory on a 0755
# activator-owned hooks directory, and that account can then rename the staged
# directory away, recreate its pathname with a malicious ``pre-push`` and have
# the ``mv`` below install it -- past both of the checks above (agent-review
# HIGH on #1692, round 32). PRESENCE is refused rather than interpreted:
# reading ACL entries means getting a second permission grammar right, in two
# dialects, to decide a question no fleet checkout actually asks.
#
# THE BOUNDARY, drawn on purpose. The chain stops at the common directory. An
# account that can replace the common directory -- that is, write the
# repository root -- controls the repository and every hook in it, with or
# without this script: git itself would run that account's hooks. No activation
# script can defend that, so it is not attempted here; it is git's own trust
# boundary, and this is where the documented guarantee ends, not an oversight.
# With both directories exclusive, nothing below can have an entry swapped
# under it and the staged install is sound by construction; the symlink and
# regular-file checks that follow stay as belt-and-braces. Measured before
# deciding: every fleet checkout's ``.git`` and ``.git/hooks`` is 755 and owned
# by the operator, so no consumer relies on a shared-writable one.
#
# BSD stat (macOS) spells owner+mode ``-f '%u %Mp%Lp'``, GNU stat ``-c '%u %a'``;
# BSD first, GNU as the fallback, both diagnostics kept, and a stat answering
# neither refuses. The write bits are read off the last two octal digits with
# nested parameter expansion rather than ``${var: -2}``, which is the one form
# that works the same under /bin/bash 3.2 and zsh.
#
# ``%Mp`` and not ``%Lp`` alone: ``%Lp`` is the low NINE bits, so it reports
# ``/tmp`` as 777 and DROPS the sticky bit that makes it 1777. Measured before
# choosing -- ``stat -f %Lp /private/tmp`` = 777 while ``ls`` shows
# ``drwxrwxrwt``. Reading only the low bits would refuse every checkout under
# ``/tmp`` (and every test fixture) for a hazard the sticky bit has already
# removed. GNU ``%a`` already includes the high bits.
hook_probe_spoke() {
  # 0 = the probe $1 on directory $2 EXITED 0 but wrote to its stderr sink $3;
  # hook_exclusive_why names it. 1 = the sink is empty.
  #
  # ONE contract for every probe whose output an acceptance is built on: a
  # reading produced by a tool that had something to say is not a clean
  # reading, so it refuses. Round 44 applied this to ``ls -ld`` alone and left
  # ``ls -lde`` and both ``stat`` flavours discarding a success-path warning
  # (deferred agent-review MEDIUM on #1692, hstack#1708) -- a per-site rule
  # misses the next site, a shared helper does not.
  #
  # ``-s`` is a builtin test, so the clean path -- every component on every
  # machine measured -- costs no fork; ``tr`` runs only when there is
  # something to report.
  local what="$1" dir="$2" err_file="$3" note
  [[ -s "${err_file}" ]] || return 1
  note="$(tr '\n' ' ' < "${err_file}")"
  hook_exclusive_why="cannot trust the reading of ${dir} used to check it for exclusivity: ${what} exited 0 but wrote a diagnostic (${note}), and this check accepts a directory only on a clean reading. Inspect it with ls -lde ${dir}"
  return 0
}
hook_dir_owner_and_mode() {
  # Sets hook_dir_ownmode to "<uid> <octal mode>" for $1; on failure sets
  # hook_exclusive_why. Results travel through named GLOBALS, not stdout: the
  # first shape ran this helper in a command substitution, and an assignment
  # made in that subshell never reached the caller, so when both stat flavours
  # failed the refusal carried an EMPTY cause (agent-review MEDIUM on #1692).
  local dir="$1" stat_err ownmode mode_only bsd_note
  hook_dir_ownmode=""
  # ONE scratch file for the whole walk, created by the caller, rather than a
  # mktemp+rm pair per component. The chain rule turned this helper from a
  # twice-per-activation call into a once-per-PATH-COMPONENT one, and at three
  # forks each that made activation 3-4x slower -- measured 0.95s before the
  # chain walk, 3-4.5s after, on a file that shells source at startup. The
  # diagnostic is read immediately after each command, so one reused file is
  # enough; every redirection below truncates it.
  stat_err="${hook_scratch_err}"
  # Each flavour's success is checked against ITS OWN stderr, so the GNU call
  # truncates the sink rather than appending: an appended BSD failure would
  # read as a warning from the GNU call that then succeeded. The BSD
  # diagnostic is carried in a variable for the refusal that needs both.
  #
  # The flavour is LEARNED once per activation (``hook_stat_flavour``): after
  # GNU stat has answered, BSD ``stat -f`` is not tried again, because on a GNU
  # host every component otherwise cost a failing BSD fork before the GNU one
  # -- twice the forks of macOS, on a file shells source at startup. BSD stays
  # first, so macOS runs exactly the one ``stat -f`` per component it always did.
  if [[ "${hook_stat_flavour}" != gnu ]] && ownmode="$(stat -f '%u %Mp%Lp' "${dir}" 2>"${stat_err}")"; then
    ! hook_probe_spoke "stat -f '%u %Mp%Lp'" "${dir}" "${stat_err}" || return 1
  else
    if [[ "${hook_stat_flavour}" == gnu ]]; then
      bsd_note="(BSD stat -f not retried: GNU stat answered earlier in this activation) "
    else
      bsd_note="$(tr '\n' ' ' < "${stat_err}")"
    fi
    if ownmode="$(stat -c '%u %a' "${dir}" 2>"${stat_err}")"; then
      hook_stat_flavour=gnu
      ! hook_probe_spoke "stat -c '%u %a'" "${dir}" "${stat_err}" || return 1
    else
      hook_exclusive_why="cannot stat ${dir} (stat -f '%u %Mp%Lp', then stat -c '%u %a'): ${bsd_note}$(tr '\n' ' ' < "${stat_err}")"
      return 1
    fi
  fi
  case "${ownmode%% *}/${ownmode##* }" in
    *[!0-9]*/*|*/*[!0-7]*|/*|*/) hook_exclusive_why="stat reported an unreadable owner/mode '${ownmode}' for ${dir}"; return 1 ;;
  esac
  # ``%Mp`` prints 0 when nothing special is set, so BSD answers "0775" where
  # GNU ``%a`` answers "775". Drop that leading zero so both flavours produce
  # the SAME string: every refusal quotes this mode, and a diagnostic reading
  # "has mode 0775" on macOS but "has mode 775" on Linux is one more thing for
  # a reader to reconcile. A genuinely special mode (1777) keeps its digit.
  mode_only="${ownmode##* }"
  case "${mode_only}" in
    0???) mode_only="${mode_only#0}"; ownmode="${ownmode%% *} ${mode_only}" ;;
  esac
  hook_dir_ownmode="${ownmode}"
  return 0
}
hook_acl_deny_names_a_principal() {
  # 0 = at least one DENY entry naming a SPECIFIC principal; 1 = none.
  #
  # A deny cannot grant anyone anything, which is why the rule below is about
  # allow entries. It can still REMOVE the access this guard depends on: a deny
  # of search/execute on the hooks directory aimed at one collaborator leaves
  # activation passing for the owner while Git run by that collaborator cannot
  # reach the installed hook, and their pushes go unguarded (agent-review
  # DESIGN_CONFLICT on #1692, round 46; operator chose to close it).
  #
  # ``group:everyone deny ...`` is NOT specific and must stay allowed: every
  # stock macOS home carries ``group:everyone deny delete`` -- measured on this
  # fleet, it is the only ACL entry present anywhere on the chain -- and the
  # walk covers every component from / down, so refusing it would refuse
  # activation on every machine and the guard would protect nothing. That is
  # the constraint that ruled out refusing deny entries outright.
  local entries="$1" line
  while IFS= read -r line; do
    case "${line}" in
      *[[:space:]]deny[[:space:]]*|*[[:space:]]deny) ;;
      *) continue ;;
    esac
    case "${line}" in
      *[[:space:]]group:everyone[[:space:]]*) continue ;;
    esac
    return 0
  # Process substitution, not a here-string. This template group renders with
  # SHELL-style Jinja delimiters, so a doubled left angle bracket opens a
  # template tag: a here-string is a TEMPLATE syntax error here, not a shell
  # one, and the renderer reports "unexpected '<'". Writing the two characters
  # even inside this comment breaks the render for the same reason, which is
  # why the constraint is spelled out in words.
  done < <(printf '%s\n' "${entries}")
  return 1
}
hook_acl_grant_scan() {
  # Classifies the ``ls -lde`` listing $1 for the directory $2. THREE answers,
  # not two: 0 = at least one GRANTING ACL entry, 1 = none, 2 = the scan itself
  # failed, with hook_exclusive_why set.
  #
  # GRANTING, not merely present. Round 32 refused ACL PRESENCE on the two
  # install directories, on the measured ground that no fleet checkout has one.
  # That measurement covered the terminal directories only. Extended to the
  # whole ancestor chain it is false: every stock macOS home directory carries
  # ``group:everyone deny delete``, so presence-refusal would refuse activation
  # on every machine in the fleet, and the remedy (``chmod -N ~``) would strip
  # a protective entry and weaken the home directory.
  #
  # A DENY entry cannot be the mechanism here. The finding needs another
  # account able to CREATE, RENAME or REPLACE a component; a deny entry only
  # takes a right away and grants nobody anything. So the rule refuses entries
  # that can GRANT. This is still not interpreting WHICH rights an entry names
  # -- the discipline round 32 set -- it reads one token, allow versus deny,
  # which is the single bit deciding whether an entry can grant at all.
  # Measured on the real fleet before choosing: 82 of 82 path components pass,
  # the only hits being the stock deny entry on the operator's home.
  #
  # The distinction is the whole point. ``grep`` exits 1 for "no match" but 2
  # for an error -- a bad pattern, an unreadable input -- and 127 when it is
  # not on PATH at all. Reading any non-zero status as "no match" answered
  # ACL-FREE for a directory whose ACL entries ``ls`` had just listed, so both
  # exclusivity checks accepted an ACL-bearing directory and the guard was
  # installed where another account can rearrange entries (agent-review HIGH
  # on #1692, round 33). A scan that did not run is not evidence of absence;
  # it refuses, carrying grep's status and its own diagnostic, the same shape
  # as the two ``ls`` forms and the two ``stat`` flavours.
  local listing="$1" dir="$2" grep_err rc entries
  hook_acl_reason=""
  # FORK-FREE fast path: ``ls -lde`` prints the header line and then one line
  # per ACL entry, so a listing with no second line has no entries at all and
  # cannot have a granting one. That is every directory on this fleet bar one,
  # and skipping the pipeline for them is what keeps the per-component cost at
  # a single ``ls``. It decides only the NO case; anything with entries still
  # goes through the classified scan below.
  entries="${listing#*$'\n'}"
  [[ "${entries}" != "${listing}" ]] || return 1
  grep_err="${hook_scratch_err}"
  # ``grep`` without ``-q``: it must consume all of printf's output, or a
  # pipefail inherited from the operator's shell turns SIGPIPE into 141.
  printf '%s\n' "${entries}" | grep -E '^[[:space:]]*[0-9]+:.*[[:space:]]allow([[:space:]]|$)' >/dev/null 2>"${grep_err}"
  rc="$?"
  case "${rc}" in
    0) hook_acl_reason="grant"; return 0 ;;
    1)
      # No entry can GRANT. A deny aimed at a NAMED account still removes the
      # access the guard needs, so it is refused too -- with its own diagnosis,
      # because "grants rights to another account" would be the wrong thing to
      # go and look for.
      if hook_acl_deny_names_a_principal "${entries}"; then
        hook_acl_reason="targeted-deny"
        return 0
      fi
      return 1
      ;;
  esac
  hook_exclusive_why="cannot scan ${dir} for granting extended-ACL entries: grep exited ${rc}: $(tr '\n' ' ' < "${grep_err}")"
  return 2
}
hook_acl_from_mode_marker() {
  # The ``ls -lde`` entry listing was unavailable for $1. Decide from what the
  # mode marker can still say, and set hook_exclusive_why on refusal.
  # 0 = no ACL observable and none hiding; 1 = refuse.
  local dir="$1" lde_err="$2" lde_note="$3" mode_out
  if ls -lde / >/dev/null 2>&1; then
    hook_exclusive_why="cannot read the extended ACL of ${dir} (ls -lde: ${lde_note}); this ls supports -e -- it answered for / -- so the failure is about this directory and its ACL cannot be observed. Refusing rather than accepting a directory whose ACL could not be read."
    return 1
  fi
  # stderr to its OWN sink, not merged into stdout. ``2>&1`` put any diagnostic
  # into the very string whose first field is parsed as the mode, so an ``ls``
  # that warned before a successful ``drwxr-xr-x+`` listing had the WARNING
  # parsed as the mode: it matched neither refusal arm and the directory came
  # out safe (agent-review HIGH on #1692, round 43).
  if ! mode_out="$(ls -ld "${dir}" 2>"${lde_err}")"; then
    # BOTH diagnostics: an ``ls -lde`` that failed on permissions and one that
    # failed because the platform has no ``-e`` are not the same thing to fix.
    hook_exclusive_why="cannot list ${dir} to check it for a granting extended ACL (ls -lde: ${lde_note}; ls -ld: $(tr '\n' ' ' < "${lde_err}"))"
    return 1
  fi
  # A listing this guard is about to PARSE, produced by an ls that had
  # something to say, is not a reading anyone should build an acceptance on.
  ! hook_probe_spoke "ls -ld" "${dir}" "${lde_err}" || return 1
  hook_mode_listing_shows_no_acl "${dir}" "${mode_out}" "${lde_note}"
}
hook_mode_listing_shows_no_acl() {
  # $1 = the path, $2 = its ``ls -ld`` listing, $3 = the failed ``ls -lde``
  # diagnostic. Reads the permission block and the ACL marker off the listing.
  # 0 = no ACL observable and none hiding; 1 = refuse (hook_exclusive_why set).
  local dir="$1" mode_out="$2" lde_note="$3" mode_field mode_type mode_kind
  # The field has to LOOK like a mode before it is read as one -- an empty
  # listing, a localized header, a format this guard does not know must fail
  # closed instead of falling through the case below as "no marker, therefore
  # no ACL".
  #
  # But the strict part stops at the PERMISSION BLOCK, which POSIX defines.
  # What follows it is a per-platform marker set, and enumerating it was a
  # mistake: `[+@]?$` rejected GNU's `drwxr-xr-x.`, the SELinux
  # security-context marker, which would have refused at the first component
  # and left every RHEL-family host with NO push guard at all (agent-review
  # HIGH on #1692, round 44). Adding `.` to the class would just be the next
  # character in a list nobody can close.
  #
  # So the two ACL markers are matched POSITIVELY below and the rest of the
  # suffix is opaque. That is sound in both directions: on GNU the ACL marker
  # is `+` (measured on coreutils 9.7: a plain directory lists `drwxr-xr-x`
  # and one carrying a POSIX ACL lists `drwxr-xr-x+`), and `.` means a security
  # context and NO acl -- coreutils emits `.` only for the context-only case.
  # On a BSD-marker ls it is `+` or `@`, which round 43 covers.
  #
  # The type character is DERIVED from what the path is, never widened to "any
  # type": this fallback is also reached for the regular FILES of the wrapper
  # directory (``hook_file_is_exclusive_to``, hstack#1702), which GNU ls lists
  # as ``-rwxr-xr-x``. Requiring ``d`` there refused every wrapper entry on
  # every GNU host -- activation failed on all of Linux with "does not begin
  # with a directory permission block" -- while BSD ls, which has ``-e``, never
  # reached this fallback. A symlink (``-d``/``-f`` follow it, ls -ld lists
  # ``l``) or any other type is still refused.
  if [[ -d "${dir}" ]]; then
    mode_type="d"; mode_kind="directory"
  elif [[ -f "${dir}" ]]; then
    mode_type="-"; mode_kind="regular-file"
  else
    hook_exclusive_why="cannot read the mode of ${dir}: it is neither a directory nor a regular file, so this check has no permission block to expect. Inspect it with ls -ld ${dir}"
    return 1
  fi
  mode_field="${mode_out%% *}"
  if [[ "${mode_field:0:1}" != "${mode_type}" || ! "${mode_field:1}" =~ ^[-rwxsStT]{9} ]]; then
    hook_exclusive_why="cannot read the mode of ${dir} from ls -ld: the first field '${mode_field}' does not begin with a ${mode_kind} permission block, so this check cannot tell whether an extended ACL is present. Inspect it with ls -lde ${dir}"
    return 1
  fi
  mode_field="${mode_field:10}"
  # The marker is the only signal left, so every ACCEPTANCE from here has to
  # rest on something OBSERVED. Three cases, and the third is the one that used
  # to be inferred:
  #
  #   ``+``  POSIX ACL entries, and POSIX ACLs have no deny concept, so every
  #          entry IS a grant. Outright refusal.
  #   ``@``  extended attributes, which only a BSD-marker ``ls`` prints -- GNU
  #          has no ``@`` concept at all. Seeing one is therefore evidence that
  #          THIS platform is the one where ``@`` masks ``+`` on a directory
  #          that carries both. So ``-e`` should have worked and did not, its
  #          failure is operational, and the marker cannot answer the question:
  #          refuse. Accepting here was the remaining hole -- the ``/`` probe
  #          above classifies the ls, and an ACL-read fault that takes out
  #          EVERY ``-e`` call, including the probe, walked straight past it
  #          into this fallback (agent-review HIGH on #1692, round 42).
  #   other  no marker: no ACL to hide behind one, on either platform.
  case "${mode_field}" in
    *+*) hook_exclusive_why="${dir} carries an extended ACL (POSIX ACL entries are grants); another account could swap entries under the install. Inspect it with getfacl ${dir}; clear it with setfacl -b ${dir}"; return 1 ;;
    *@*) hook_exclusive_why="cannot read the extended ACL of ${dir} (ls -lde: ${lde_note}), and its mode marker is @ -- an extended-attribute marker, which only an ls with BSD marker semantics prints. On that platform @ REPLACES the + an ACL would otherwise show, so the marker cannot answer the question and the -e that should have answered it failed. Inspect it with ls -lde ${dir}; clear any ACL with chmod -N ${dir}"; return 1 ;;
  esac
  return 0
}
hook_dir_acl_cannot_grant() {
  # Refuses $1 when it carries an ACL entry that can GRANT. Sets
  # hook_exclusive_why.
  #
  # Read off the ACL ENTRY LINES of ``ls -lde``, NOT the ``+`` in the mode
  # string -- measured on this fleet's macOS before choosing, because the ``+``
  # test would have been blind exactly here. ``ls`` prints ONE trailing marker
  # and extended ATTRIBUTES take it: a directory carrying both xattrs and an
  # ACL prints ``@``, not ``+``, and 351 of 351 fleet ``.git``/``.git/hooks``
  # directories measured for this round are ``drwxr-xr-x@``. So on the very
  # directories this guard defends, an added ACL leaves the marker unchanged.
  # ``ls -lde`` lists the entries whatever the marker says. GNU ls has no
  # ``-e`` and no ``@`` concept, so there the ``+`` marker IS the signal and is
  # the fallback; an ``ls`` that answers neither refuses rather than assuming.
  local dir="$1" acl_out why lde_err lde_note
  lde_err="${hook_scratch_err}"
  why="${dir} carries an extended ACL entry that GRANTS rights to another account -- rights the owner and mode bits do not show; that account could swap entries under the install. Inspect it with ls -lde ${dir}; clear it with chmod -N ${dir} (macOS) or setfacl -b ${dir} (Linux)"
  if acl_out="$(ls -lde "${dir}" 2>"${lde_err}")"; then
    # The same clean-reading rule as the ``ls -ld`` fallback: a listing whose
    # ls warned that the ACL metadata was incomplete must not be scanned into
    # an acceptance (deferred agent-review MEDIUM on #1692, hstack#1708).
    ! hook_probe_spoke "ls -lde" "${dir}" "${lde_err}" || return 1
    hook_acl_reason=""
    hook_acl_grant_scan "${acl_out}" "${dir}"
    case "$?" in
      0)
        if [[ "${hook_acl_reason}" == "targeted-deny" ]]; then
          hook_exclusive_why="${dir} carries an extended ACL entry that DENIES rights to a NAMED account -- not to everyone. That cannot grant anyone access, but it can take away the access Git needs: a deny of search or execute here leaves activation passing for you while Git run by that account cannot reach the installed hook, and its pushes go unguarded. Inspect it with ls -lde ${dir}; remove that entry with chmod -a# <index> ${dir} (macOS) or setfacl -x <entry> ${dir} (Linux). A group:everyone deny entry -- the stock one on a macOS home -- is not this and is left alone."
        else
          hook_exclusive_why="${why}"
        fi
        return 1
        ;;
      1) return 0 ;;
      *) return 1 ;;
    esac
  fi
  # ``ls -lde`` failed, and WHY decides everything: an ls without ``-e`` leaves
  # the ``+`` marker as the only signal (the fallback below), while an ``-e``
  # that failed on THIS directory means the ACL is simply unobservable -- and
  # falling through to the marker would then ACCEPT it, because on macOS that
  # test is blind exactly here (extended attributes take the single marker, so
  # an ACL-bearing ``.git`` still prints ``@``). Deciding by parsing the error
  # text would be a guess at wording and locale; instead ask the same question
  # of ``/``, which every account can list on every platform. It answers
  # whether this ``ls`` HAS ``-e``, which is the thing that was being inferred.
  # Read the ``-lde`` diagnostic NOW: the scratch file is shared and the
  # ``ls -ld`` below reuses it.
  lde_note="$(tr '\n' ' ' < "${lde_err}")"
  hook_acl_from_mode_marker "${dir}" "${lde_err}" "${lde_note}"
}
hook_dir_is_exclusive_to() {
  # $1 = directory, $2 = the activating uid. Sets hook_exclusive_why on refusal.
  local dir="$1" uid="$2" owner mode tail2 special
  hook_dir_owner_and_mode "${dir}" || return 1
  owner="${hook_dir_ownmode%% *}"
  mode="${hook_dir_ownmode##* }"
  # The activator or ROOT. Root is admitted because the chain rule below walks
  # system ancestors -- / and /Users are root-owned on every machine -- and
  # because root already owns the machine: an account that can write a
  # root-owned directory can replace this script, git, and the shell running
  # it. Admitting root is what makes the rule usable; it is not a weakening.
  if [[ "${owner}" != "${uid}" && "${owner}" != "0" ]]; then
    hook_exclusive_why="${dir} is owned by uid ${owner}, which is neither this shell's uid ${uid} nor root; another account could swap entries under the install. Source this script as the owner, or chown the directory."
    return 1
  fi
  # The STICKY bit exempts a group/other-writable directory, and must: it is
  # exactly the mechanism that makes ``/tmp`` (mode 1777) safe to have on a
  # trusted path. In a sticky directory an entry may be renamed or unlinked
  # only by ITS owner, the directory's owner, or root -- so another account
  # cannot replace the component this walk is checking, which is the only
  # thing the rule needs. Others may still CREATE new names there, which is
  # harmless: the component already exists and is owned by the activator or
  # root, as the next turn of the walk verifies. Without this exemption the
  # rule would refuse every checkout under /tmp for a hazard the sticky bit has
  # already removed.
  special="${mode%???}"
  tail2="${mode#"${mode%??}"}"
  case "${tail2}" in
    [2367]?|?[2367])
      if [[ "$(( 8#0${special:-0} & 1 ))" -ne 1 ]]; then
        hook_exclusive_why="${dir} has mode ${mode}, which is writable by group or other and is not sticky; another account could swap entries under the install. Fix: chmod go-w ${dir} (or chmod +t ${dir} if it must stay shared, as /tmp is)"
        return 1
      fi
      ;;
  esac
  hook_dir_acl_cannot_grant "${dir}" || return 1
  return 0
}
hook_component_already_checked() {
  # Membership by EXACT string equality against a list, never a lookup in a
  # separator-joined string: a component whose name contained the separator
  # could otherwise forge a match and skip its own check.
  local walk="$1" seen
  for seen in "${hook_seen_components[@]}"; do
    if [[ "${seen}" == "${walk}" ]]; then
      return 0
    fi
  done
  return 1
}
hook_link_chain_is_exclusive() {
  # Symlink mode bits do not grant replacement rights; its owner and the
  # containing directory do. Check every target spelling before dereferencing.
  local hook_link="$1" uid="$2" depth="$3" hook_link_target owner
  hook_dir_owner_and_mode "${hook_link}" || return 1
  owner="${hook_dir_ownmode%% *}"
  if [[ "${owner}" != "${uid}" && "${owner}" != "0" ]]; then
    hook_exclusive_why="${hook_link} is a symlink owned by uid ${owner}, neither this shell's uid ${uid} nor root"
    return 1
  fi
  if ! hook_link_target="$(readlink "${hook_link}" 2>"${hook_scratch_err}")"; then
    hook_exclusive_why="cannot read symlink ${hook_link}: $(cat "${hook_scratch_err}")"
    return 1
  fi
  ! hook_probe_spoke readlink "${hook_link}" "${hook_scratch_err}" || return 1
  if [[ -z "${hook_link_target}" ]]; then
    hook_exclusive_why="symlink ${hook_link} has an empty target"
    return 1
  fi
  case "${hook_link_target}" in
    /*) ;;
    *) hook_link_target="${hook_link%/*}/${hook_link_target}" ;;
  esac
  hook_path_chain_is_exclusive "${hook_link_target}" "${uid}" "$((depth + 1))"
}
hook_chain_walk_can_start() {
  # $1 = the path a chain walk is asked to check, $2 = the symlink depth so far.
  # Refuses (setting hook_exclusive_why) a path the walk cannot cover.
  local dir="$1" depth="$2"
  if (( depth > 40 )); then
    hook_exclusive_why="too many symlink traversals while checking ${dir}"
    return 1
  fi
  case "${dir}" in
    /*) ;;
    *) hook_exclusive_why="${dir} is not an absolute path, so the components above it cannot be checked"; return 1 ;;
  esac
  return 0
}
hook_chain_component_is_exclusive() {
  # One component of hook_path_chain_is_exclusive's walk: $1 = the component,
  # $2 = the activating uid, $3 = the symlink depth. A component already seen at
  # this checkpoint is not re-stat'ed (see the walk's comment).
  local walk="$1" uid="$2" depth="$3"
  hook_component_already_checked "${walk}" && return 0
  if [[ -L "${walk}" ]]; then
    hook_link_chain_is_exclusive "${walk}" "${uid}" "${depth}" || return 1
  else
    hook_dir_is_exclusive_to "${walk}" "${uid}" || return 1
  fi
  hook_seen_components+=("${walk}")
}
hook_path_chain_is_exclusive() {
  # EVERY directory component from / down to $1, checked with the same rule.
  # $2 = the activating uid. Sets hook_exclusive_why on refusal.
  #
  # This REPLACES the two single-directory checks; it does not sit beside them.
  # Checking only the hooks directory and the common directory left every
  # component ABOVE them unchecked, and a hooks directory reached through a
  # symlink can hang under a directory neither of them names: with
  # ``.git/hooks`` linked to ``.git/shared/hooks``, a group-writable
  # ``.git/shared`` lets another account replace the hooks directory after the
  # final check, recreate the observed staging path and have the rename install
  # its own guard (agent-review HIGH on #1692, round 34).
  #
  # It is also the FIFTH pathname surface this file has closed one at a time --
  # the staged file, the stage directory, the hooks directory, the common
  # directory, now an intermediate parent. So the CLASS is closed here rather
  # than the instance, with the rule OpenSSH StrictModes and sudo apply to any
  # path they will trust: every component owned by the activator or root, no
  # group/other write bit, no granting ACL. Root-owned system ancestors satisfy
  # it, which is what makes the rule usable rather than theoretical.
  #
  # THE BOUNDARY, restated now that it has moved. With the whole chain
  # exclusive, no account other than the activator -- or root -- can create,
  # rename or replace ANY component on the path to the guard. That is the
  # complete pathname class, not one more window in it. What remains outside
  # the guarantee is root, which owns the machine anyway and needs no race.
  local dir="$1" uid="$2" rest walk comp depth="${3:-0}"
  hook_chain_walk_can_start "${dir}" "${depth}" || return 1
  rest="${dir#/}"
  walk="/"
  while :; do
    # Each component is examined ONCE per checkpoint. The three paths share a
    # long prefix (/, /Users, the home, the repo), so walking them
    # independently re-stat'ed the same directories nine times per activation:
    # measured 1.1s of CPU, on a file shells source at startup, against 0.7s
    # with this skip. Checking a component twice in the same instant adds no
    # information -- what the re-checks buy is a fresh look before each
    # OPERATION, and every checkpoint starts the list empty, so the three
    # checkpoints remain genuinely independent.
    hook_chain_component_is_exclusive "${walk}" "${uid}" "${depth}" || return 1
    [[ -n "${rest}" ]] || return 0
    comp="${rest%%/*}"
    case "${rest}" in
      */*) rest="${rest#*/}" ;;
      *) rest="" ;;
    esac
    # A repeated slash yields an empty component; skip it rather than re-stat
    # the same directory under a doubled path.
    if [[ -n "${comp}" ]]; then
      case "${walk}" in
        */) walk="${walk}${comp}" ;;
        *) walk="${walk}/${comp}" ;;
      esac
    fi
  done
}
# The PRESERVATION directory holds hooks every installed guard later EXECUTES
# as the operator, so it is held to the same chain rule as the hooks directory
# above it. ``mkdir -p`` created it under the caller's umask -- world-writable
# under umask 000 -- and accepted an existing one without looking at it, so
# another account could replace a preserved hook and have it run as the
# operator on the next allowed commit (hstack#1650 review HIGH). Checking the
# hooks directory secures the NAME ``pre-hstack.d``, not the entries inside
# it. Activation never creates it or moves anything into it (see
# hook_refuse_foreign_hooks): an operator who chooses to chain a hook puts it
# there by hand. Whenever it exists it is part of every exclusivity checkpoint
# below: a plain directory (not a symlink) whose whole chain passes the same
# owner, mode and ACL rule, so an unsafe one is refused before anything is
# installed, and re-checked right before the rename. Uses the caller's uid and
# scratch file (hook_install_dirs_are_exclusive).
hook_preserve_dir_is_safe() {
  local dir="$1"
  if [[ -L "${dir}" || ! -d "${dir}" ]]; then
    hook_exclusive_why="${dir} is a symlink or not a directory; a preserved hook is executed as you, so it may only live in a plain directory whose entry cannot be redirected elsewhere"
    return 1
  fi
  hook_path_chain_is_exclusive "${dir}" "${hook_activator_uid}"
}
hook_install_dirs_are_exclusive() {
  # EVERY directory this install reads a file from or writes an entry into,
  # each checked along its WHOLE path from the root:
  # $1 = the hooks directory, $2 = its parent, the git common directory,
  # $3 = the payload directory the guard is COPIED FROM.
  # All three are physical paths (cd -P then pwd -P), so a symlinked hooks
  # directory or worktree is walked where it really lives, not where it is
  # named. The payload directory is here because a read is as much a trust
  # decision as a write: installing a file this script cannot vouch for is the
  # same defect as installing into a directory it cannot vouch for.
  local hooks_dir="$1" common_dir="$2" payload_dir="$3" rc=0
  hook_exclusive_why=""
  if ! hook_activator_uid="$(id -u 2>&1)"; then
    hook_exclusive_why="cannot determine the activating uid (id -u): ${hook_activator_uid}"
    return 1
  fi
  # One scratch file for every diagnostic in both walks; see the note in
  # hook_dir_owner_and_mode for why it is not one per component.
  hook_scratch_err="$(mktemp)" || { hook_exclusive_why="cannot create a temp file to capture the exclusivity diagnostics"; return 1; }
  # Reset per CHECKPOINT, so each call re-examines every component afresh.
  # Seeded with the empty string, which no path can equal, so the array is
  # never empty -- an empty "${arr[@]}" is an error under `set -u`, which a
  # sourced script inherits from the operator's shell.
  hook_seen_components=("")
  if ! hook_path_chain_is_exclusive "${common_dir}" "${hook_activator_uid}"; then
    rc=1
  elif ! hook_path_chain_is_exclusive "${hooks_dir}" "${hook_activator_uid}"; then
    rc=1
  elif ! hook_path_chain_is_exclusive "${payload_dir}" "${hook_activator_uid}"; then
    rc=1
  # Git follows the configured spelling on every invocation. Its alias parents
  # must be exclusive too, even when its current target is the default directory.
  elif (( hook_hookspath_rc == 0 )) && ! hook_path_chain_is_exclusive "${hook_configured_dir}" "${hook_activator_uid}"; then
    rc=1
  elif [[ -e "${hooks_dir}/pre-hstack.d" || -L "${hooks_dir}/pre-hstack.d" ]] \
      && ! hook_preserve_dir_is_safe "${hooks_dir}/pre-hstack.d"; then
    rc=1
  fi
  rm -f "${hook_scratch_err}"
  hook_scratch_err=""
  return "${rc}"
}
# A FILE this activation trusts must be rewritable by nobody but the activator
# or root -- the file-level counterpart of hook_dir_is_exclusive_to. Directory
# exclusivity governs who may create, rename or unlink ENTRIES; who may rewrite
# an existing file's CONTENTS is governed by that file's own owner, mode and
# ACL (hstack#1702). No sticky-bit exemption: the sticky bit protects entries,
# never contents. Uses the caller's scratch file. Sets hook_exclusive_why.
hook_file_is_exclusive_to() {
  local file="$1" uid="$2" owner mode tail2
  hook_dir_owner_and_mode "${file}" || return 1
  owner="${hook_dir_ownmode%% *}"
  mode="${hook_dir_ownmode##* }"
  if [[ "${owner}" != "${uid}" && "${owner}" != "0" ]]; then
    hook_exclusive_why="${file} is owned by uid ${owner}, which is neither this shell's uid ${uid} nor root; that account can rewrite its contents and you would run them. Fix: chown it to yourself"
    return 1
  fi
  tail2="${mode#"${mode%??}"}"
  case "${tail2}" in
    [2367]?|?[2367])
      hook_exclusive_why="${file} has mode ${mode}, which is writable by group or other; another account can rewrite its contents in place and you would run them. Fix: chmod go-w ${file}"
      return 1
      ;;
  esac
  hook_dir_acl_cannot_grant "${file}" || return 1
  return 0
}
# Every entry of the wrapper directory, not just the two payloads this script
# copies: PATH puts ``${HOOK_BIN}`` FIRST, so its ``git``, ``gh``, ``rm``,
# ``sudo`` (and any other) wrappers run as the operator on every call, and one
# another account can rewrite is a stronger primitive than the push guard
# (hstack#1702). A symlink is refused like a symlinked payload: its target is
# outside everything this script checked. A subdirectory is skipped because
# PATH lookup never executes one. Dot-files are not listed: the ``*`` glob is
# the one form bash and zsh expand alike, and zsh aborts on an UNMATCHED dot
# glob; the two payloads guarantee ``*`` matches. Sets hook_exclusive_why.
hook_bin_entries_are_exclusive() {
  local bin_dir="$1" entry rc=0
  hook_exclusive_why=""
  if ! hook_activator_uid="$(id -u 2>&1)"; then
    hook_exclusive_why="cannot determine the activating uid (id -u): ${hook_activator_uid}"
    return 1
  fi
  hook_scratch_err="$(mktemp)" || { hook_exclusive_why="cannot create a temp file to capture the file-mode diagnostics"; return 1; }
  for entry in "${bin_dir}"/*; do
    if [[ -L "${entry}" ]]; then
      hook_exclusive_why="${entry} is a symlink; it runs from PATH as you, and what it points at is outside every directory this script checked. Replace it with the real file"
      rc=1; break
    fi
    [[ -e "${entry}" && ! -d "${entry}" ]] || continue
    if [[ ! -f "${entry}" ]]; then
      hook_exclusive_why="${entry} is not a regular file; the wrapper directory on PATH may hold only regular files and directories"
      rc=1; break
    fi
    hook_file_is_exclusive_to "${entry}" "${hook_activator_uid}" || { rc=1; break; }
  done
  rm -f "${hook_scratch_err}"
  hook_scratch_err=""
  return "${rc}"
}
if ! hook_install_dirs_are_exclusive "${hook_target_dir_resolved}" "${hook_git_dir_resolved}" "${HOOK_BIN}"; then
  echo "ERROR: the install directories are not exclusively writable by the activator: ${hook_exclusive_why}" >&2
  echo "       Refusing to install the pre-push guard where another account can rearrange entries. Every directory from / down to the hooks directory, the git common directory AND the payload directory must be owned by you or by root, with no group/other write bit and no ACL entry granting rights to another account." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
# STAGE, VALIDATE, then REPLACE. Unlinking the target first -- which is how the
# previous round stopped ``cp`` writing through a symlink -- destroyed a WORKING
# guard before knowing a replacement could be produced: a missing or unreadable
# source left the repository with no pre-push guard at all, which is worse than
# either state this script chooses between (agent-review HIGH on #1692).
#
# The staged copy lives INSIDE the hooks directory, so the final ``mv`` is a
# rename within one filesystem and therefore atomic: an interrupted activation
# leaves either the old guard or the new one, never neither. ``mv`` also
# replaces a LINK at the final path rather than following it, which is why the
# final path is only ever written by rename -- never by ``cp`` or ``chmod``.
#
# Staged in a PRIVATE 0700 DIRECTORY, not a bare exclusive file. An exclusive
# ``mktemp`` file defeated a PRECREATED symlink, but the file was then reopened
# BY PATHNAME for the ``cp`` and the ``chmod``: in a group-writable shared hooks
# directory another account can unlink that file between creation and use and
# plant a symlink at its name, and ``cp -f``/``chmod`` then write to and re-mode
# whatever it points at (agent-review HIGH on #1692). Inside a 0700 directory
# nobody else can create, remove or rename an entry, so a path inside it names
# the inode this script created; if the directory itself is renamed away, every
# path operation below fails ENOENT and refuses loudly -- it cannot be made to
# follow anything. ``mktemp -d`` creates the directory 0700 regardless of umask.
#
# In the hooks directory rather than TMPDIR, because the staged copy has to be
# on the same filesystem as the target for the ``mv`` below to be a rename.
#
# Every refusal from here to the move discards the stage through one helper.
# Not an EXIT/RETURN trap: this file is SOURCED, and a trap would be installed
# into -- and fire in -- the operator's shell.
hook_stage_dir=""
hook_staged=""
hook_discard_stage() {
  local rm_err rmdir_err staged
  if [[ -n "${hook_stage_dir}" ]]; then
    # EVERY staged hook, not just the one being worked on: one stage directory
    # now holds all of them, and rmdir would otherwise fail on a non-empty
    # directory and leave the whole stage behind.
    for staged in "${hook_stage_dir}"/*; do
      [[ -e "${staged}" ]] || continue
      rm_err="$(rm -f "${staged}" 2>&1)" || echo "WARNING: could not remove the staged copy ${staged} while discarding the stage: ${rm_err:-rm failed without stderr}" >&2
    done
    # Path and cause on failure, the same as the success path: ``2>/dev/null
    # || true`` hid a cleanup failure that left a directory behind
    # (agent-review MEDIUM on #1692).
    rmdir_err="$(rmdir "${hook_stage_dir}" 2>&1)" || echo "WARNING: could not remove the staging directory ${hook_stage_dir} while discarding the stage: ${rmdir_err:-rmdir failed without stderr}" >&2
    hook_stage_dir=""
  fi
  return 0
}

# Ownership of a hook already at the target is decided by a line hstack's hooks
# DEFINE, anchored at column 0, whose only purpose is to say so. Two earlier
# markers were wrong in the same direction: the substring ``hstack/pre-`` found
# ANYWHERE classified a foreign dispatcher that merely referenced our hook as
# ours, and ``^INSTALLER_PREFIX=`` is an ordinary variable name any foreign hook
# may define -- both got the consumer's hook overwritten, which is the loss the
# marker exists to prevent (round-3 and round-4 review HIGHs on hstack#1650).
HOOK_MARKER='^# hstack-safety-hook-owner:'
# The pre-push guard every fleet checkout installed BEFORE the ownership line
# existed carries no marker. Read as foreign, it would be preserved and chained
# behind the new guard on the first activation after upgrade, and every allowed
# push would then run BOTH -- two lease checks, two MEDIUM-defer gates, two
# rounds of gh calls. It is recognised by its stdin buffer, an assignment at
# column 0 that no foreign hook has a reason to spell.
HOOK_LEGACY_MARKER='^tmp_input="\$\(mktemp "\$\{TMPDIR:-/tmp\}/hstack-pre-push\.XXXXXX"\)"$'
hook_is_ours() {
  grep -qE -- "${HOOK_MARKER}" "$1" || grep -qE -- "${HOOK_LEGACY_MARKER}" "$1"
}

# The shared-checkout records already baked into an INSTALLED guard, so a
# re-activation MERGES into them rather than replacing them: one hooks
# directory serves this checkout and every linked worktree, and a hand-wired
# one may serve several repositories. Parsed with shlex, never eval'd -- this
# reads a file on disk, and eval on it would be arbitrary code execution. An
# unreadable or unparseable value is an ERROR, not "no records": returning
# empty there would bake a list with every other checkout missing and report
# success (hstack#1650 review HIGH).
_hstack_baked_roots() {
  local target="$1"
  [[ -f "${target}" ]] || return 0
  python3 -c 'import re, shlex, sys
try:
    text = open(sys.argv[1], encoding="utf-8").read()
except OSError as exc:
    sys.exit(
        "ERROR: %s exists but could not be read (%s); refusing to rewrite its "
        "baked roots, because doing so would drop the checkouts it protects"
        % (sys.argv[1], exc)
    )
m = re.search(r"^BAKED_SHARED_ROOTS=", text, re.M)
if not m:
    raise SystemExit(0)
# Lex from the assignment to the END of the file rather than matching
# ``(.*)$``: the value is ONE shell word that legitimately contains newlines,
# one tab-separated record per line, and ``.`` stops at the first of them.
lexer = shlex.shlex(text[m.end():], posix=True)
lexer.whitespace_split = True
try:
    value = next(iter(lexer), "")
except ValueError as exc:
    sys.exit(
        "ERROR: %s carries a BAKED_SHARED_ROOTS value that cannot be parsed "
        "(%s); refusing to rewrite it, because doing so would drop the "
        "checkouts it protects" % (sys.argv[1], exc)
    )
# An unsubstituted template sentinel is not a record.
if "@@HSTACK_SHARED" in value:
    raise SystemExit(0)
sys.stdout.write(value)' "${target}"
}

# Rewrite BAKED_SHARED_ROOTS in the STAGED guard to the union of what the
# installed one carried and the shared checkout's record. The path is DATA: it
# is quoted with shlex.quote, so a checkout path containing a quote cannot
# become shell syntax in the installed hook. The record names the SHARED
# checkout (``hook_shared_checkout_resolved``), never the payload checkout: see
# where that is computed. Split into three named steps -- merge, locate,
# replace -- so each stays inside the function-size cap. No apostrophes in the
# Python: it is carried as a single-quoted shell string, because a heredoc
# cannot appear in a template whose variable-open delimiter is the redirect
# operator.
#
# MERGE. Records are keyed by PREFIX -- one prefix names one checkout, so
# re-activating after a move REPLACES the stale path instead of adding a
# second, unresolvable root the hook would refuse on.
_hstack_merge_root_records() {
  SHARED_ROOTS_EXISTING="$1" SHARED_CHECKOUT_PREFIX="$2" SHARED_CHECKOUT_PATH="$3" \
  python3 -c 'import os, sys
records = {}
for line in os.environ["SHARED_ROOTS_EXISTING"].split("\n"):
    if line.strip():
        records[line.split("\t", 1)[0]] = line
prefix = os.environ["SHARED_CHECKOUT_PREFIX"]
records[prefix] = "%s\t%s" % (prefix, os.environ["SHARED_CHECKOUT_PATH"])
sys.stdout.write("\n".join(records.values()))'
}

# LOCATE the old assignment: prints "<start> <end>" offsets. Its extent is
# SCANNED as a shell word (quote- and escape-aware), because ``.*$`` stops at
# the first physical line of a multi-record value and left the rest behind as
# stray shell source (hstack#1650 review HIGH).
_hstack_baked_value_extent() {
  python3 -c 'import re, sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
opening = re.search(r"^BAKED_SHARED_ROOTS=", text, re.M)
if opening is None:
    sys.exit(
        "ERROR: %s carries no BAKED_SHARED_ROOTS assignment - the installed "
        "hook would fall back to the environment and fail open" % (path,)
    )
i, quote = opening.end(), ""
while i < len(text):
    c = text[i]
    if quote:
        quote = "" if c == quote else quote
    elif c in (chr(39), chr(34)):
        quote = c
    elif c == "\\":
        i += 1
    elif c in " \t\n":
        break
    i += 1
if quote:
    sys.exit(
        "ERROR: %s has an unterminated BAKED_SHARED_ROOTS value - refusing "
        "to rewrite a hook this code cannot parse" % (path,)
    )
print(opening.start(), i)' "$1"
}

# REPLACE: the three steps, in order; any failure leaves the staged file as is.
_hstack_bake_roots() {
  local target="$1" existing="$2" records extent
  records="$(_hstack_merge_root_records "${existing}" "LOSEIT" "${hook_shared_checkout_resolved}")" || return 1
  extent="$(_hstack_baked_value_extent "${target}")" || return 1
  BAKED_RECORDS="${records}" BAKED_EXTENT="${extent}" python3 -c 'import os, shlex, sys
path = sys.argv[1]
start, end = (int(n) for n in os.environ["BAKED_EXTENT"].split())
text = open(path, encoding="utf-8").read()
value = "BAKED_SHARED_ROOTS=%s" % shlex.quote(os.environ["BAKED_RECORDS"])
with open(path, "w", encoding="utf-8") as fh:
    fh.write(text[:start] + value + text[end:])' "${target}"
}

# ONE install path for EVERY hook name, pre-push and the commit guard alike:
# ``<hook name>:<payload file>``. The commit guard (``pre-commit`` in the
# payload) is installed under every hook name git fires BEFORE it creates a
# commit -- ``pre-commit`` (git commit), ``pre-merge-commit`` (a merge that
# commits) and ``pre-applypatch`` (git am) -- because ``pre-commit`` alone
# left ``git merge --no-ff`` and ``git am`` writing to the shared checkout's
# main, and the git PATH wrapper delegates both (hstack#1650 review HIGHs).
# ``cherry-pick`` / ``revert`` / ``rebase`` fire no pre-hook at all; they are
# refused one layer out, by the wrapper. pre-push goes FIRST so that a payload
# defect in it is reported the way it always was, before anything else moves.
#
# The install runs in TWO PHASES: every hook is STAGED first, and only then is
# any final path written. A refusal during staging therefore leaves every hook
# at the target exactly as it was, and the install phase's writes are renames
# into a directory checked immediately before them. A refusal DURING the
# install phase leaves hooks 1..N-1 installed -- each of them either the old
# file or the new one, never neither -- and returns before the PATH prepend and
# the marker export, so a partial activation is never reported as a complete
# one.
#
# A hook that is not hstack's is NEVER moved, renamed or overwritten, and
# activation refuses until the operator decides what happens to it. Relocating
# it cannot be done faithfully: a hook sees itself through ``$0``, and one
# pathname cannot be two files. Moved to ``pre-hstack.d/<name>`` it keeps its
# basename but loses its directory, so a hook that sources helpers beside it
# (``dirname "$0"``) breaks; renamed beside the guard it keeps its directory
# but loses the basename a shared dispatcher selects its checks by. Both were
# review HIGHs on hstack#1650, in turn, and each layout fixed one by causing
# the other -- so no layout is chosen for the consumer. Checked for EVERY hook
# name BEFORE the staging directory exists, so a refusal touches nothing.
hook_refuse_foreign_hooks() {
  local name target foreign=0
  for name in pre-push pre-commit pre-merge-commit pre-applypatch post-checkout; do
    target="${hook_target_dir_resolved}/${name}"
    [[ -e "${target}" || -L "${target}" ]] || continue
    # A DIRECTORY there is refused later with its own diagnosis.
    [[ -d "${target}" ]] && continue
    hook_is_ours "${target}" && continue
    foreign=1
    echo "ERROR: ${target} is not an hstack hook, and activation will not move, rename or overwrite it." >&2
  done
  (( foreign == 0 )) && return 0
  echo "       A hook finds its helpers and its own identity through its path, so no relocation keeps every hook working. Decide per hook, then source this script again:" >&2
  echo "         - if it does NOT depend on its location, move it to ${hook_target_dir_resolved}/pre-hstack.d/<same name>; the hstack guard runs it after its own check on every path that allows the operation;" >&2
  echo "         - otherwise keep it where it is and call the guard from it instead (${HOOK_BIN}/pre-push for pre-push, ${HOOK_BIN}/post-checkout for post-checkout, ${HOOK_BIN}/pre-commit for the others), and do not activate this script for this repository." >&2
  echo "       Nothing was installed; every hook in ${hook_target_dir_resolved} is untouched." >&2
  return 1
}
# A refresh never refuses over a foreign hook: it leaves that name alone and
# stages only the names hstack already owns (hook_refresh_skips).
if (( hook_refresh_installed == 0 )) && ! hook_refuse_foreign_hooks; then
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi

# Whether a refresh leaves this hook name alone: only a regular file hstack
# installed is refreshed (a symlink to one is replaced by a regular file, as a
# full activation does). Always "no" outside refresh mode.
hook_refresh_skips() {
  (( hook_refresh_installed == 1 )) || return 1
  [[ -f "$1" ]] && hook_is_ours "$1" && return 1
  # One exception: the branch guard hstack added after activation (hstack#3870) is installed where it is ABSENT
  # and hstack's commit guard proves a full activation (with the baked records it needs). Never over a foreign
  # hook, never into a pre-push-only checkout. sync_guard_refresh.ADDED_GUARDS asks for exactly this.
  if [[ "${1##*/}" == post-checkout && ! -e "$1" && ! -L "$1" && -f "${1%/*}/pre-commit" ]]; then
    hook_is_ours "${1%/*}/pre-commit" && return 1
  fi
  return 0
}
hook_refreshed_names=""

# ONE staging directory for all of them, created once. It lives INSIDE the
# hooks directory (the ``mv`` below must be a rename, so it has to be on the
# same filesystem) and ``mktemp -d`` creates it 0700 regardless of umask, so no
# other account can create, remove or rename an entry in it and a path inside
# it names the inode this script created.
hook_stage_dir="$(mktemp -d "${hook_target_dir_resolved}/.hstack-staged-hooks.XXXXXX")" || {
  hook_stage_dir=""
  echo "ERROR: could not create a private staging directory in ${hook_target_dir_resolved} to install the pre-push guard and the commit guards." >&2
  echo "       The existing hooks in ${hook_target_dir_resolved} have been left untouched." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
}

# PHASE 1 -- STAGE every hook. Nothing outside the private stage directory is
# touched here: the payloads are read, checked, copied, moded and baked, and a
# refusal at any point leaves every hook at the target exactly as it was.
# Re-checked HERE, right before the one step that READS the payload, exactly as
# it is re-checked before the one step that writes the final path. The first
# check ran before the staging directory existed, so an ancestor of the payload
# swapped in between would otherwise be read without ever being re-examined.
if ! hook_install_dirs_are_exclusive "${hook_target_dir_resolved}" "${hook_git_dir_resolved}" "${HOOK_BIN}"; then
  hook_discard_stage
  echo "ERROR: the install directories stopped being exclusively writable by the activator during activation: ${hook_exclusive_why}" >&2
  echo "       Refusing to copy any safety-hook guard from a path another account can rearrange." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
for hook_pair in "pre-push:pre-push" "pre-commit:pre-commit" \
                 "pre-merge-commit:pre-commit" "pre-applypatch:pre-commit" \
                 "post-checkout:post-checkout"; do
  hook_name="${hook_pair%%:*}"
  hook_source="${hook_pair##*:}"
  hook_staged="${hook_stage_dir}/${hook_name}"
  HOOK_TARGET="${hook_target_dir_resolved}/${hook_name}"
  if hook_refresh_skips "${HOOK_TARGET}"; then
    continue
  fi
  hook_refreshed_names="${hook_refreshed_names:+${hook_refreshed_names} }${hook_name}"
  # The payload must be a REGULAR FILE, and the chain rule is why that has to be
  # said out loud. The rule makes a statement about PATHNAMES: no other account
  # can rearrange the entries on the way to this file. For a regular file that is
  # also a statement about the bytes, because the pathname reaches exactly one
  # inode in a directory nobody else can touch. For a SYMLINK it is not: the link
  # sits safely inside the checked directory and points anywhere on the
  # filesystem, at an inode under nobody's control.
  #
  # Measured before choosing, because both halves are non-obvious:
  #   * ``cp`` always DEREFERENCES the source, so the target's bytes are what get
  #     staged and installed.
  #   * BSD ``stat -f %Lp`` on a symlink reports the LINK's own mode -- 0755 --
  #     not the target's. A 0700 payload behind a link therefore sails through
  #     the ``[57][57]`` r-x gate, warns about nothing, and is installed 0755.
  # Together those silently break the round-27 promise that the installed guard
  # carries the SHIPPED payload's mode (agent-review DESIGN_CONFLICT on #1692,
  # round 36). ``-L`` is tested FIRST because ``-f`` follows the link and answers
  # true for it.
  #
  # Measured impact: of 515 ``.safety-hooks/bin/pre-push`` files under
  # ~/VibeCode, 0 are symlinks or non-regular, and ``hstack sync`` writes through
  # a regular file and never creates one. This refuses nothing that exists.
  hook_payload_file="${HOOK_BIN}/${hook_source}"
  hook_payload_kind=""
  if [[ -L "${hook_payload_file}" ]]; then
    # readlink's CAUSE and STATUS, the same shape the hook-target symlink branch
    # above already uses. ``2>/dev/null || echo 'an unreadable target'`` reduced a
    # permission denial, a dangling link and a link that vanished between the
    # ``-L`` test and the ``readlink`` to one indistinguishable phrase, and threw
    # away the exit status that tells them apart (agent-review MEDIUM on #1692,
    # round 37). The refusal is the same either way -- what changes is whether the
    # operator can see WHY.
    hook_payload_link_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture readlink's diagnostic." >&2; hook_discard_stage; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
    hook_payload_link_rc=0
    hook_payload_link_dest="$(readlink "${hook_payload_file}" 2>"${hook_payload_link_err}")" || hook_payload_link_rc=$?
    hook_payload_link_why="$(tr '\n' ' ' < "${hook_payload_link_err}")"
    rm -f "${hook_payload_link_err}"
    if (( hook_payload_link_rc == 0 )); then
      hook_payload_kind="a SYMLINK to ${hook_payload_link_dest}"
    else
      hook_payload_kind="a SYMLINK whose target could not be read (readlink exit ${hook_payload_link_rc}: ${hook_payload_link_why:-no diagnostic})"
    fi
  elif [[ ! -e "${hook_payload_file}" ]]; then
    hook_payload_kind="missing"
  elif [[ -d "${hook_payload_file}" ]]; then
    hook_payload_kind="a DIRECTORY"
  elif [[ ! -f "${hook_payload_file}" ]]; then
    hook_payload_kind="not a regular file"
  fi
  if [[ -n "${hook_payload_kind}" ]]; then
    hook_discard_stage
    echo "ERROR: the shipped ${hook_name} guard ${hook_payload_file} is ${hook_payload_kind}, not a regular file." >&2
    echo "       Refusing: cp would install the bytes it resolves to while stat reports the link's own mode, so the guard would carry neither the contents nor the permissions this checkout ships. Replace it with the real file (hstack sync writes one)." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  hook_cp_err="$(cp -f "${hook_payload_file}" "${hook_staged}" 2>&1)" || {
    hook_discard_stage
    echo "ERROR: could not stage the ${hook_name} guard at ${hook_staged}: ${hook_cp_err:-cp failed without stderr}" >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  }
  if [[ ! -s "${hook_staged}" ]]; then
    hook_discard_stage
    echo "ERROR: the staged ${hook_name} guard copied from ${hook_payload_file} is EMPTY; git would run a no-op hook." >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # The staged file takes the SHIPPED payload's mode. ``mktemp`` creates 0600 and
  # ``chmod +x`` only ADDED execute bits -- honouring the umask, so under umask
  # 077 the installed guard was 0700: in a group-shared checkout, Git run by any
  # other account could not read it, skipped it, and pushed straight to main
  # (agent-review HIGH on #1692). The payload ships with the mode it is meant
  # to run with (hstack sync writes the executable bit explicitly), so that mode
  # is read and applied verbatim. BSD stat (macOS) spells it ``-f %Lp``, GNU
  # stat ``-c %a``; BSD first, GNU as the fallback, and a stat that answers
  # neither refuses with both diagnostics rather than guessing a mode.
  hook_stat_err="$(mktemp)" || { hook_discard_stage; echo "ERROR: cannot create a temp file to capture stat's diagnostic." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
  if hook_payload_mode="$(stat -f %Lp "${hook_payload_file}" 2>"${hook_stat_err}")"; then
    :
  elif hook_payload_mode="$(stat -c %a "${hook_payload_file}" 2>>"${hook_stat_err}")"; then
    :
  else
    hook_stat_detail="$(tr '\n' ' ' < "${hook_stat_err}")"
    rm -f "${hook_stat_err}"
    hook_discard_stage
    echo "ERROR: cannot read the mode of the shipped ${hook_name} guard ${hook_payload_file} (stat -f %Lp, then stat -c %a): ${hook_stat_detail:-no diagnostic}" >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  rm -f "${hook_stat_err}"
  case "${hook_payload_mode}" in
    [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7]) ;;
    *)
      hook_discard_stage
      echo "ERROR: stat reported an unexpected mode '${hook_payload_mode}' for ${hook_payload_file}; refusing to install a guard with a mode I cannot reproduce." >&2
      echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
      hook_restore_debug_guard; return 1 2>/dev/null || exit 1
      ;;
  esac
  # The mode is copied VERBATIM, so it has to be one Git run by ANY account can
  # use. An executable-but-private payload (0700, 0750) copied faithfully gave a
  # guard that the activator could run and everyone else in a group-shared
  # checkout could not: Git run by another account saw a non-executable hook,
  # skipped it, and allowed the direct push this guard exists to block -- while
  # activation had reported success (agent-review HIGH on #1692). Consistent with
  # the stance on a non-executable payload: a wrong shipped mode is a defect to
  # NAME, not to repair silently. Group AND other need r-x, so each of the last
  # two octal digits must be 5 or 7.
  #
  # READ and EXECUTE are a CAPABILITY the guard needs; WRITE is a HAZARD. The two
  # are not symmetric, which an earlier revision of this comment got wrong when
  # it said an extra group WRITE bit "is not this check's concern". It is. The
  # directory exclusivity established above governs who may create, rename or
  # unlink ENTRIES; rewriting an existing file's CONTENTS is governed by that
  # file's own mode. ``.git/hooks`` is 0755 and therefore searchable by everyone,
  # so a 0775 installed guard can be rewritten in place by any account in its
  # group -- no write access to either checked directory required -- and the
  # activator then EXECUTES that file on every push (agent-review DESIGN_CONFLICT
  # on #1692, round 33).
  #
  # So a payload writable by group or other is REFUSED, by name, with its mode
  # and the remedy (hstack#1702). The earlier shape installed it at
  # ``payload_mode & ~022`` and warned: that protected the installed file's MODE
  # and never its CONTENTS, which were whatever another account had written into
  # the payload before activation copied it.
  #
  # Round 36 of #1692 declined refusing on a premise hstack#1702 measured FALSE:
  # that a host writing a 0775 ``pre-push`` writes a 0775 ``git`` wrapper too,
  # first on PATH, so the group already holds a stronger primitive and refusing
  # defends nothing. ``hstack sync`` no longer writes at the umask (hstack#1699,
  # fixed by #1992: explicit 0755/0644), and git rewrites a worktree file under
  # the process umask ONLY WHEN THAT FILE CHANGES. A checkout under umask 002
  # that changes ``pre-push`` alone -- leaving a branch carrying a Mitigates
  # patch, or pulling the revert of one -- leaves ``pre-push`` 0775 inside 0755
  # directories while ``git``, ``gh``, ``rm`` and ``sudo`` stay 0755. The group
  # then holds exactly one primitive, this one, and a mask on the installed copy
  # does not take it away. A fresh clone under umask 002 is a different route:
  # its directories come out 0775 as well and the chain rule above refuses them.
  #
  # The wrappers themselves are not copied, but PATH puts them FIRST and every
  # agent runs them as the operator, so the same rule is applied to every entry
  # of ``${HOOK_BIN}`` once staging is done (hook_bin_entries_are_exclusive).
  #
  # Measured before refusing: 0 of 194 ``.safety-hooks/bin`` directories on the
  # fleet (4 shared checkouts plus every Claude and Codex worktree) held an
  # entry writable by group or other, not owned by the operator, or not a
  # regular file -- so no existing machine changes behaviour.
  #
  # THE BOUNDARY that remains: this script does not authenticate payload
  # CONTENTS against anything. A byte check against
  # ``.hstack-rendered-hashes.json`` was considered in hstack#1702 and not
  # built: the manifest is a worktree file the activating uid can rewrite as
  # easily as the payload, and the hstack source checkout has none. The mode
  # rule closes the other-account route at its cause instead.
  # All THREE digits, not just group and other. The owner digit was unchecked, and
  # it is the one the INSTALLED file ends up carrying: a root-owned payload mode
  # 0155 passed this gate (group and other are r-x, which is what the activator
  # reads it through), was copied, and the staged file became activator-owned
  # 0155 -- owner execute WITHOUT owner read. `[[ -x ]]` is satisfied by that, so
  # activation reported success while Bash could not read the hook it had just
  # installed, leaving every push running an unusable guard (agent-review HIGH on
  # #1692). The mask below only clears group/other write, so the owner digit is
  # carried through verbatim and has to be right HERE.
  #
  # Zero-padded before the last three are taken: ``stat`` prints the permission
  # bits without leading zeros, so mode 0055 arrives as "55" and slicing three
  # characters off a two-character string would otherwise hand the case a short
  # value. Padding makes that read "055" and refuse, which is correct -- an owner
  # with no bits at all cannot run its own guard either.
  hook_payload_perm="00${hook_payload_mode}"
  hook_payload_perm="${hook_payload_perm#"${hook_payload_perm%???}"}"
  case "${hook_payload_perm}" in
    [57][57][57]) ;;
    *)
      hook_discard_stage
      echo "ERROR: the shipped ${hook_name} guard ${hook_payload_file} has mode ${hook_payload_mode}; every one of owner, group and other must be able to READ and EXECUTE it. Installed as-is it would be either a guard Git skips when another account pushes, or -- when the OWNER digit lacks read, as 0155 does -- a hook whose interpreter cannot read it at all, reported as installed. Fix the payload's mode: chmod 755 ${hook_payload_file}. (Re-running hstack sync is NOT a reliable remedy: it writes managed files at the operator's umask, so it reproduces a non-755 mode -- hstack#1699.)" >&2
      echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
      hook_restore_debug_guard; return 1 2>/dev/null || exit 1
      ;;
  esac
  if (( 8#${hook_payload_mode} & 8#22 )); then
    hook_discard_stage
    echo "ERROR: the shipped ${hook_name} guard ${hook_payload_file} has mode ${hook_payload_mode}, which is writable by group or other: another account can rewrite its CONTENTS in place -- that needs no access to any directory, only to the file -- and the guard installed from it would run those bytes as you on every push." >&2
    echo "       Refusing to install it. Fix the payload mode, then source this script again: chmod go-w ${hook_payload_file}" >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  hook_install_mode="${hook_payload_mode}"
  hook_chmod_err="$(chmod "${hook_install_mode}" "${hook_staged}" 2>&1)" || {
    hook_discard_stage
    echo "ERROR: could not set the staged ${hook_name} guard to the install mode ${hook_install_mode} (shipped payload mode ${hook_payload_mode}): ${hook_chmod_err:-chmod failed without stderr}" >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  }
  if [[ ! -x "${hook_staged}" ]]; then
    hook_discard_stage
    echo "ERROR: the staged ${hook_name} guard is not executable: the shipped payload ${hook_payload_file} has mode ${hook_payload_mode}, and git would silently skip a hook it cannot run. Fix the payload's mode (hstack sync writes it executable)." >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # Executable is not enough: a script is run by its INTERPRETER, which has to
  # READ it. This asks the filesystem about the file that will actually be
  # installed rather than re-deriving the answer from the mode digits -- the mode
  # gate above and this check would have to BOTH be wrong for an unreadable guard
  # to be reported as installed.
  if [[ ! -r "${hook_staged}" ]]; then
    hook_discard_stage
    echo "ERROR: the staged ${hook_name} guard is not readable by this account (shipped payload ${hook_payload_file} has mode ${hook_payload_mode}): a hook Bash cannot read fails at every push while activation would have reported success. Fix the payload's mode: chmod 755 ${hook_payload_file}." >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # The shared-checkout path is BAKED into the staged copy. The guard is reached
  # by processes that never sourced this script -- a GUI IDE, a launchd job, an
  # env-cleaned absolute git call -- and there ``<PREFIX>_REPO`` is unset, so a
  # guard that read the environment matched nothing and let the commit onto
  # shared main through: it failed OPEN in exactly the situations the PATH
  # wrapper cannot cover (hstack#1650 review HIGH). The records already in an
  # installed hstack guard are carried forward (prefix-keyed, so this
  # checkout's own record is replaced, never duplicated); a foreign hook at the
  # target carries none. Baked AFTER the mode checks so the file they examined
  # is the file that lands, and BEFORE the move so nothing on the final path is
  # ever written by anything but the rename.
  #
  # The staged file is made WRITABLE for the rewrite and put back to the install
  # mode straight after. A payload that ships read-only (0555 is a legitimate
  # mode for a hook, and ``hstack sync`` on a umask-022 host writes 0755 only by
  # convention) otherwise made the bake fail with a PermissionError on the copy
  # it had just created. Both chmods target the STAGED file inside the private
  # 0700 directory, so the final path is still only ever written by the rename.
  if grep -q '^BAKED_SHARED_ROOTS=' "${hook_staged}"; then
    hook_chmod_err="$(chmod u+rw "${hook_staged}" 2>&1)" || {
      hook_discard_stage
      echo "ERROR: could not make the staged ${hook_name} guard writable to bake the shared-checkout path into it: ${hook_chmod_err:-chmod failed without stderr}" >&2
      echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
      hook_restore_debug_guard; return 1 2>/dev/null || exit 1
    }
    hook_existing_roots=""
    hook_roots_from="${HOOK_TARGET}"
    # A branch guard installed AFTER activation (hstack#3870) starts from the commit guard's records, so one
    # hooks directory serving several repositories protects all of them from the first install.
    if [[ "${hook_name}" == post-checkout && ! -e "${HOOK_TARGET}" ]]; then
      hook_roots_from="${hook_target_dir_resolved}/pre-commit"
    fi
    if [[ -f "${hook_roots_from}" ]] && hook_is_ours "${hook_roots_from}"; then
      if ! hook_existing_roots="$(_hstack_baked_roots "${hook_roots_from}")"; then
        hook_discard_stage
        echo "ERROR: could not read the shared-checkout records already baked into ${hook_roots_from}; refusing to rewrite a ${hook_name} guard whose records cannot be carried forward (see above)." >&2
        echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
        hook_restore_debug_guard; return 1 2>/dev/null || exit 1
      fi
    fi
    if ! _hstack_bake_roots "${hook_staged}" "${hook_existing_roots}"; then
      hook_discard_stage
      echo "ERROR: could not bake the shared-checkout path ${hook_shared_checkout_resolved} into the staged ${hook_name} guard (see above)." >&2
      echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
      hook_restore_debug_guard; return 1 2>/dev/null || exit 1
    fi
    hook_chmod_err="$(chmod "${hook_install_mode}" "${hook_staged}" 2>&1)" || {
      hook_discard_stage
      echo "ERROR: could not restore the staged ${hook_name} guard to the install mode ${hook_install_mode} after baking: ${hook_chmod_err:-chmod failed without stderr}" >&2
      echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
      hook_restore_debug_guard; return 1 2>/dev/null || exit 1
    }
  elif [[ "${hook_source}" == "pre-commit" ]]; then
    # REQUIRED of the commit guard: without the assignment it can only learn the
    # shared checkout from the environment, and it fails open where that is
    # empty. pre-push uses the records only to SCOPE its bypass and falls back
    # to any known prefix when it cannot attribute the checkout, so a pre-push
    # without them is degraded rather than unsafe.
    hook_discard_stage
    echo "ERROR: the shipped commit guard ${hook_payload_file} carries no BAKED_SHARED_ROOTS assignment, so installed as ${hook_name} it could only read the shared checkout from the environment -- and fail OPEN for every process that has none. Refusing; re-run hstack sync to get the current payload." >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  elif [[ "${hook_source}" == "post-checkout" ]]; then
    # REQUIRED of the branch guard too: it recognises a shared checkout ONLY by these records, so without
    # them it would recognise none and never switch one back (hstack#3870).
    hook_discard_stage
    echo "ERROR: the shipped branch guard ${hook_payload_file} carries no BAKED_SHARED_ROOTS assignment, so installed as ${hook_name} it could never recognise a shared checkout. Refusing; re-run hstack sync to get the current payload." >&2
    echo "       The existing hook at ${HOOK_TARGET} has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
done
if (( hook_refresh_installed == 1 )) && [[ -z "${hook_refreshed_names}" ]]; then
  hook_discard_stage
  echo "No hstack guard is installed in ${hook_target_dir_resolved}, so there is nothing to refresh; nothing was changed."
  hook_restore_debug_guard; return 0 2>/dev/null || exit 0
fi
# The wrappers PATH will run FIRST, held to the payload rule above. Checked
# after staging so a payload keeps its own, more specific refusal, and before
# the first write to a final path so a refusal here leaves every hook as it
# was. Only the owner or root can change a file mode or ACL, so this reading
# cannot be undone by another account before the PATH prepend below.
if ! hook_bin_entries_are_exclusive "${HOOK_BIN}"; then
  hook_discard_stage
  echo "ERROR: the wrapper directory ${HOOK_BIN} holds an entry another account could rewrite: ${hook_exclusive_why}" >&2
  echo "       Refusing to activate: that directory is put FIRST on PATH, so each file in it runs as you. Nothing was installed; every hook is untouched." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi

# PHASE 2 -- INSTALL every staged hook. The exclusivity precondition is
# re-checked once here, immediately before the first write to a final path,
# and the writes that follow are renames within the directory it just
# examined. Checking once per PHASE rather than once per hook is deliberate:
# the three chains share a long prefix and walking them is the expensive part
# of activation (measured at 1.1s of CPU for nine walks), while a per-hook
# re-check buys nothing -- it would re-examine the same three directories in
# the same instant.
# Re-checked HERE, right before the one step that writes the final path.
if ! hook_install_dirs_are_exclusive "${hook_target_dir_resolved}" "${hook_git_dir_resolved}" "${HOOK_BIN}"; then
  hook_discard_stage
  echo "ERROR: the install directories stopped being exclusively writable by the activator during activation: ${hook_exclusive_why}" >&2
  echo "       Refusing to install any safety-hook guard where another account can rearrange entries." >&2
  hook_restore_debug_guard; return 1 2>/dev/null || exit 1
fi
for hook_pair in "pre-push:pre-push" "pre-commit:pre-commit" \
                 "pre-merge-commit:pre-commit" "pre-applypatch:pre-commit" \
                 "post-checkout:post-checkout"; do
  hook_name="${hook_pair%%:*}"
  hook_source="${hook_pair##*:}"
  hook_staged="${hook_stage_dir}/${hook_name}"
  HOOK_TARGET="${hook_target_dir_resolved}/${hook_name}"
  # A name phase 1 did not stage (refresh mode only) has nothing to install.
  if (( hook_refresh_installed == 1 )) && [[ ! -e "${hook_staged}" ]]; then
    continue
  fi
  if [[ -L "${HOOK_TARGET}" ]] && hook_is_ours "${HOOK_TARGET}"; then
    # Our own guard reached through a link: it is REPLACED by a regular file
    # (mv replaces the link, not what it points at). A FOREIGN symlinked hook
    # is preserved below, like any other foreign hook.
    hook_link_err="$(mktemp)" || { echo "ERROR: cannot create a temp file to capture readlink's diagnostic." >&2; hook_restore_debug_guard; return 1 2>/dev/null || exit 1; }
    hook_link_rc=0
    hook_link_dest="$(readlink "${HOOK_TARGET}" 2>"${hook_link_err}")" || hook_link_rc=$?
    hook_link_why="$(tr '\n' ' ' < "${hook_link_err}")"
    rm -f "${hook_link_err}"
    if (( hook_link_rc == 0 )); then
      echo "WARNING: replacing a SYMLINKED ${hook_name} hook at ${HOOK_TARGET} -> ${hook_link_dest} with a regular file." >&2
    else
      echo "WARNING: replacing a SYMLINKED ${hook_name} hook at ${HOOK_TARGET} with a regular file; its target could not be read (readlink exit ${hook_link_rc}: ${hook_link_why:-no diagnostic})." >&2
    fi
  fi
  # ``mv`` REPLACES a symlink that points at a FILE -- verified against real mv:
  # the file it pointed at is untouched and the path becomes a regular file. So no
  # unlink is needed for that case, and one written here against ``cp`` semantics
  # would be a line that never does anything.
  #
  # A symlink pointing at a DIRECTORY is the case that bites, and it is refused
  # below with the plain-directory case, since ``-d`` follows the link.
  # A DIRECTORY at the hook path takes the same route as the symlinked one --
  # ``mv`` files the guard away inside it -- but no unlink applies, so it is
  # refused BEFORE the move rather than detected after. Detecting it afterwards
  # also stranded the staged copy: once ``mv`` has relocated it, ${hook_staged} no
  # longer names the file, so the cleanup on the refusal path could not remove it.
  if [[ -d "${HOOK_TARGET}" ]]; then
    hook_discard_stage
    echo "ERROR: ${HOOK_TARGET} is a DIRECTORY, so installing the guard there would file it away inside instead of creating it." >&2
    echo "       Refusing to report the safety hooks active with no ${hook_name} guard installed. Remove that directory." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  # A foreign hook that APPEARED after hook_refuse_foreign_hooks ran is
  # refused the same way, never replaced: the rename below would destroy it.
  if [[ -e "${HOOK_TARGET}" || -L "${HOOK_TARGET}" ]] && ! hook_is_ours "${HOOK_TARGET}"; then
    hook_discard_stage
    echo "ERROR: the ${hook_name} guard is NOT installed: ${HOOK_TARGET} appeared during activation and is not an hstack hook; it has been left untouched." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  hook_mv_err="$(mv -f "${hook_staged}" "${HOOK_TARGET}" 2>&1)" || {
    hook_discard_stage
    echo "ERROR: could not install the staged ${hook_name} guard at ${HOOK_TARGET}: ${hook_mv_err:-mv failed without stderr}" >&2
    echo "       Refusing to report the safety hooks active with no ${hook_name} guard installed." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  }
  # What must be TRUE afterwards, stated in full rather than as one property.
  # ``-x`` alone was satisfied by a directory, which is how the case above
  # reported success: the guard has to be a REGULAR FILE, not a link, not empty,
  # and executable -- git runs it as a program.
  if [[ -L "${HOOK_TARGET}" ]]; then
    echo "ERROR: ${HOOK_TARGET} is still a symlink after installation; git would run whatever it points at." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if [[ ! -f "${HOOK_TARGET}" ]]; then
    echo "ERROR: ${HOOK_TARGET} is not a regular file after installation; nothing was installed there." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if [[ ! -s "${HOOK_TARGET}" ]]; then
    echo "ERROR: ${HOOK_TARGET} is empty after installation; git would run a no-op hook." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
  if [[ ! -x "${HOOK_TARGET}" ]]; then
    echo "ERROR: ${HOOK_TARGET} was written but is not executable; git would silently skip it." >&2
    hook_restore_debug_guard; return 1 2>/dev/null || exit 1
  fi
done
# The stage directory is empty now; remove it. A leftover empty directory is
# not a safety defect -- every guard IS installed -- so this is a warning with
# the cause, not a refusal that would report present guards as absent.
hook_rmdir_err="$(rmdir "${hook_stage_dir}" 2>&1)" || {
  echo "WARNING: the guards are installed, but the empty staging directory ${hook_stage_dir} could not be removed: ${hook_rmdir_err:-rmdir failed without stderr}" >&2
}
hook_stage_dir=""
unset hook_pair hook_name hook_source
if (( hook_refresh_installed == 1 )); then
  echo "Safety-hook guards refreshed from ${HOOK_BIN} into ${hook_target_dir_resolved}: ${hook_refreshed_names}"
  hook_restore_debug_guard; return 0 2>/dev/null || exit 0
fi

# VALIDATE everything, THEN mutate. Nothing above this line changes what a
# later shell can observe. The PATH prepend and the marker export used to sit
# before the pre-push install, so a refusal there -- core.hooksPath set, an
# unwritable hooks directory, a directory standing where the hook goes --
# returned with PATH already prepended and the marker already exported: a
# fresh interactive shell then carried an "enabled" marker with neither the
# DEBUG guard nor a pre-push hook, and downstream detection mistook that
# partial activation for a complete safety layer (agent-review HIGH on #1692).
# Placing the mutations after the LAST refusal is what makes this hold for
# every refusal, present and future, rather than unwinding each one by hand.
#
# The wrapper directory must be the FIRST PATH entry. Merely finding it later
# is unsafe: normal ``gh``/``git`` lookup stops at an earlier system binary and
# the exec-time guards are inert. Re-prepending an existing late entry is
# intentional; the exact-first case remains idempotent.
case "${PATH}" in
  "${HOOK_BIN}"|"${HOOK_BIN}":*)
    ;;
  *)
    export PATH="${HOOK_BIN}:${PATH}"
    ;;
esac

# AI CLI guard lives as PATH shims at ``.safety-hooks/bin/{claude,codex}``
# (rendered from templates/safety-hooks/bin/{claude,codex}.j2), NOT as
# shell functions in this file. Shell functions only affect the
# activation shell — child processes (``bash -lc '...'``, launchd
# daemons, scripts that shell-out) resolve ``claude`` / ``codex``
# through PATH and would bypass a function entirely. PATH shims are
# inherited by every child process. See CLAUDE.md "Permissionless
# Agent Mode — Enabling Layer" for the full layering.
export LOSEIT_CODEX_SAFETY_HOOKS="enabled"

echo "Safety hooks active from ${HOOK_BIN} (pre-push main guard + shared-checkout commit guard on pre-commit/pre-merge-commit/pre-applypatch + shared-checkout branch guard on post-checkout, installed into ${hook_target_dir_resolved})"
echo "Blocked without LOSEIT_ALLOW_DANGEROUS=1:"
echo "  - git reset --hard"
echo "  - rm -rf /"
echo "  - sudo command tokens"
echo "  - claude / codex with 'sudo' in prompt/args (PATH shim; permissionless path is an ABSOLUTE block — no ALLOW_DANGEROUS bypass)"

if [[ -n "${ZSH_VERSION:-}" ]]; then
  TRAPDEBUG() {
    _hstack_block_sudo_line "${ZSH_DEBUG_CMD:-}" || return 1
    return 0
  }
elif [[ -n "${BASH_VERSION:-}" ]]; then
  shopt -s extdebug
  _hstack_bash_debug_guard() {
    _hstack_block_sudo_line "${BASH_COMMAND:-}" || return 1
    return 0
  }
  trap '_hstack_bash_debug_guard' DEBUG
fi
