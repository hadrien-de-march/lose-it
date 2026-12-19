#!/usr/bin/env bash
# Operator kill-switch shared by EVERY own-pr entry point, for BOTH executors.
# SOURCE this early — before lease acquisition, before any worktree claim, and
# before any executor spend — so a disabled state refuses before touching a
# checkout.
#
# WHY IT IS SHARED (hstack#1620). This file used to be
# ``_codex_own_pr_killswitch.sh`` and every disable knob in the tree was
# codex-scoped: there was no ``CLAUDE_OWN_PR_DISABLED``, and
# ``claude-own-pr-daemon.sh`` neither sourced a killswitch helper nor checked
# any sentinel. So an operator who believed they had cut all autonomous own-pr
# activity had cut half of it — the codex half. Observed downstream: with
# ``~/.codex/codex-own-pr-daemon.disabled`` in place, an own-pr run still
# checked a consumer worktree out onto ``own-pr/25`` and cleaned it, discarding
# gitignored working state that git does not carry. The reasoning already
# written into this file's own header — that a half-covered switch leaves a
# hole while the operator believes all autonomous spend is cut — applied
# verbatim to the Claude side, where the hole was the whole executor.
#
# USAGE — the executor is a REQUIRED positional argument:
#
#     source "${SCRIPT_DIR}/_own_pr_killswitch.sh" codex
#     source "${SCRIPT_DIR}/_own_pr_killswitch.sh" claude
#
# It is required rather than defaulted because a sourced file with no argument
# inherits the CALLER's ``$1``. ``codex-own-pr.sh 1234`` would then hand this
# file a PR number as its executor, and a silent default would happily pick an
# executor nobody asked for. Anything that is not exactly ``codex`` or
# ``claude`` is a hard error (exit 2) naming what arrived — an explicit enum,
# never a fallback.
#
# THREE LAYERS OF SWITCH, all honoured:
#
#   1. SHARED — stops BOTH executors. This is the one an operator wants when
#      they mean "all autonomous own-pr activity, off".
#        file : $OWN_PR_DISABLE_FILE   (default ~/.hstack/own-pr.disabled)
#        env  : OWN_PR_DISABLED=1
#   2. PER-EXECUTOR — stops one executor only. A codex sentinel must NOT
#      silence Claude and vice versa; that separation is the point.
#        codex : $CODEX_OWN_PR_DISABLE_FILE  (default ~/.codex/codex-own-pr.disabled)
#                CODEX_OWN_PR_DISABLED=1
#        claude: $CLAUDE_OWN_PR_DISABLE_FILE (default ~/.claude/claude-own-pr.disabled)
#                CLAUDE_OWN_PR_DISABLED=1
#   3. LEGACY DAEMON — the older daemon-scoped names, kept working so a
#      sentinel already in the field keeps its meaning.
#        codex : $CODEX_OWN_PR_DAEMON_DISABLE_FILE
#                (default ~/.codex/codex-own-pr-daemon.disabled)
#                CODEX_OWN_PR_DAEMON_DISABLED=1
#        claude: $CLAUDE_OWN_PR_DAEMON_DISABLE_FILE
#                (default ~/.claude/claude-own-pr-daemon.disabled)
#                CLAUDE_OWN_PR_DAEMON_DISABLED=1
#
# Re-enable by removing the file / unsetting the env var.
#
# Sourcing this file ``exit 0`` (a clean refusal, matching the daemon
# launchers' ``exit 0``) when disabled; otherwise it is a no-op and control
# returns to the caller. Exit 0 rather than an error so a batch loop cleanly
# SKIPS each PR instead of aborting the whole run.

# Two invocation forms:
#   source .../_own_pr_killswitch.sh <executor>            -> exit 0 if engaged
#   bash   .../_own_pr_killswitch.sh --check <executor>    -> exit 3 if engaged
#
# ``--check`` exists because a long-lived daemon has WORK TO DO before it can
# honour the switch: it must terminate its in-flight children first. A sourced
# helper that exits on the spot cannot give it that chance, and a caller that
# exits the poll loop while background children keep running has a kill-switch
# in name only (hstack#1620 review round 1 HIGH).
_own_pr_ks_mode="source"
if [[ "${1:-}" == "--check" ]]; then
  _own_pr_ks_mode="check"
  shift
fi
_own_pr_ks_executor="${1:-}"
case "$_own_pr_ks_executor" in
  codex|claude) ;;
  *)
    printf 'own-pr killswitch: executor argument must be exactly "codex" or "claude", got %q.\n' \
      "$_own_pr_ks_executor" >&2
    printf '  A sourced file with no argument inherits the caller %s, so this is never defaulted.\n' '$1' >&2
    printf '  Fix the caller: source .../_own_pr_killswitch.sh <codex|claude>\n' >&2
    exit 2
    ;;
esac

# Make a configured sentinel override ABSOLUTE before it is classified.
#
# The classifier walks path components from the filesystem ROOT. Handed a
# RELATIVE override it would walk the wrong chain entirely: with
# ``OWN_PR_DISABLE_FILE=.control/own-pr.disabled`` and an unsearchable
# ``./.control``, the ``[[ -f ]]`` probe is indeterminate but the walk inspects
# ``/.control``, finds it genuinely missing, reports ``absent`` — and the switch
# FAILS OPEN, which is the one outcome this file exists to prevent (hstack#1620
# review round 1 HIGH).
#
# Resolved against the caller's PHYSICAL working directory, matching what the
# codex daemon launcher does with its own override before calling the same
# classifier. ``cd -P`` + ``pwd -P`` is portable on bash 3.2 / BSD where
# ``readlink -f`` is absent. A parent that cannot be canonicalised is left
# absolute-but-unresolved on purpose: the decision is NOT taken here, and the
# classifier below re-reads the resolved path and treats an inaccessible
# ancestor as ENGAGED, so this fallback can never widen the switch.
#
# Both spellings below are PHYSICAL on purpose, because the kernel is:
#
#   * ``cd -P``, not ``cd``. Bash's default ``cd`` is LOGICAL -- it collapses
#     ``..`` against the string of the path it is remembering, BEFORE following
#     any symlink. With ``OWN_PR_DISABLE_FILE=link/../own-pr.disabled`` and
#     ``link`` pointing outside the launch directory, the operator's sentinel
#     lands where the KERNEL resolves it (beside the link's TARGET) while this
#     helper computed the launch directory instead, found nothing, and the
#     switch FAILED OPEN -- measured, not argued (agent-review HIGH on
#     hstack#1633 round 41). ``-P`` follows the link first, as ``open(2)`` does.
#   * ``pwd -P``, not ``$PWD``. ``$PWD`` is the LOGICAL path the shell walked
#     in, so the same override reached through a symlinked cwd resolves to a
#     different string than the one the kernel uses.
#
# ``unset CDPATH`` because a CDPATH exported into the daemon environment makes
# ``cd <relative>`` search that list first and silently land in an unrelated
# directory -- the same fail-open by another route. The subshell keeps the
# unset local to this resolution.
#
# Python's ``_absolute_against_cwd`` (``codex_own_pr/daemon.py``) has always
# been physical: ``os.path.realpath`` and ``os.getcwd()`` both resolve symlinks.
# Two gates that disagree about where one operator sentinel lives is the defect
# this file exists to prevent, so the parity is now pinned by a test that
# SOURCES this function instead of restating it.
_own_pr_ks_absolute() {
  local path="$1"
  [[ -z "$path" || "$path" == /* ]] && { printf '%s' "$path"; return 0; }
  local dir base abs
  dir="$(dirname "$path")"
  base="$(basename "$path")"
  if abs="$(unset CDPATH; cd -P -- "$dir" 2>/dev/null && pwd -P)"; then
    printf '%s/%s' "$abs" "$base"
    return 0
  fi
  # The fallback used to be ``printf '%s/%s' "$(pwd -P)" "$path"``, which reads
  # a FAILED ``pwd -P`` as the empty string and still returns success. An
  # ancestor of the daemon's cwd becoming unsearchable therefore turned a
  # relative override into a ROOT-relative path: ``.control/own-pr.disabled``
  # was checked as ``/.control/own-pr.disabled``, an indeterminate sentinel
  # rendered as ``absent``, and the shared kill-switch failed OPEN -- the one
  # direction this file exists to prevent (agent-review HIGH on hstack#1633
  # round 46).
  #
  # So it REFUSES instead of guessing, the same way the ancestor walk refuses.
  # The caller renders an unresolvable path as engaged, not as absent.
  local cwd=""
  if ! cwd="$(pwd -P 2>/dev/null)" || [[ -z "$cwd" ]]; then
    return 1
  fi
  printf '%s/%s' "$cwd" "$path"
}

# Walk the ANCESTOR chain of $1 from the filesystem ROOT and print the first
# prefix whose contents this process cannot see. Prints NOTHING when the walk
# reached the final component with every ancestor traversable, and nothing when
# an ancestor is GENUINELY missing -- absence of a parent is absence of the
# sentinel, which the caller renders as ``absent``.
#
# Extracted from ``_own_pr_ks_classify`` (round-9 review MEDIUM: that function
# was 31 executable lines, over the fleet's 30-line cap). The walk is the part
# that has grown with every round of this review, so it is the part that has to
# stand on its own; the classifier is left as the three-step composition it
# describes.
_own_pr_ks_blocked_ancestor() {
  local rest="${1#/}"
  local prefix=""
  local comp
  while [[ "$rest" == */* ]]; do
    comp="${rest%%/*}"
    rest="${rest#*/}"
    prefix="${prefix}/${comp}"
    if [[ ! -e "$prefix" ]]; then
      if [[ -L "$prefix" ]]; then
        # A SYMLINK whose target could not be resolved. ``-e`` FOLLOWS the
        # link, so it answers false both for a dangling link and for one whose
        # target lies below a directory this process may not search -- and the
        # second is not absence. Classifying it as absent failed the switch
        # OPEN on the most ordinary layout there is, ``$HOME/.hstack`` being a
        # symlink (round-7 review HIGH). ``-L`` is true for a symlink whatever
        # its target, which is exactly the distinction ``-e`` cannot make.
        printf '%s' "$prefix"
      fi
      # Genuinely MISSING (ENOENT): the sentinel cannot be below it, so the
      # walk stops here with NOTHING blocking.
      return 0
    fi
    if [[ ! -d "$prefix" || ! -x "$prefix" ]]; then
      # EXISTS but is not a searchable directory (permission / ENOTDIR): we
      # cannot look inside, so presence is INDETERMINATE — fail CLOSED.
      printf '%s' "$prefix"
      return 0
    fi
  done
  return 0
}

# Classify a sentinel path as present / absent / indeterminate.
#
# ``[[ -f X ]]`` is false BOTH when X is absent AND when ANY component of its
# path is unsearchable, so a chmod-000 ANCESTOR (a locked $HOME above
# ~/.codex, not only the immediate directory) would silently REOPEN the
# switch. The ancestor walk above reports the blocking path when an existing
# ancestor is not searchable, so an INDETERMINATE presence is treated as
# ENGAGED and names the blocking path. Same classification the codex daemon
# launcher already applies (hstack#1471); the Claude side must not ship a
# knowingly weaker switch than the codex side.
_own_pr_ks_classify() {
  local target="$1"
  local blocker
  if [[ -f "$target" ]]; then
    printf 'present'
    return 0
  fi
  blocker="$(_own_pr_ks_blocked_ancestor "$target")"
  if [[ -n "$blocker" ]]; then
    printf 'blocked:%s' "$blocker"
    return 0
  fi
  # The walk above stops at the last SLASH, so it never inspects the FINAL
  # component -- and ``-f`` at the top has already answered for a link that
  # resolves to a regular file. A link still here therefore either does not
  # resolve at all (dangling, or a target below a directory this process may
  # not search) or resolves to something that is not a file, and NEITHER of
  # those is the "nothing was ever created here" fact ``absent`` asserts. That
  # is the same indeterminacy an unresolvable ANCESTOR gets above, so it gets
  # the same fail-CLOSED answer: an operator who plants the sentinel as a
  # symlink was reported as having planted nothing, and the switch read OPEN
  # (round-8 review HIGH on hstack#1633).
  # And a final component that EXISTS as something other than a regular file
  # -- a directory, a FIFO, a socket, a device -- is not absence either: ``-f``
  # was false, the walk never looked at it, and ``absent`` was printed while
  # the Python classifier (``os.stat`` succeeds) read the SAME path as
  # engaged, so the two gates disagreed on one shared sentinel (round-12
  # review MEDIUM on hstack#1633). Fail CLOSED; the reason names its kind.
  if [[ -L "$target" || -e "$target" ]]; then
    printf 'blocked:%s' "$target"
    return 0
  fi
  printf 'absent'
  return 0
}

# What kind of object sits at $1, for the blocked-on-the-path-itself reason.
_own_pr_ks_object_kind() {
  local p="$1"
  if [[ -L "$p" ]]; then printf 'symlink that does not resolve to a regular file'
  elif [[ -d "$p" ]]; then printf 'directory'
  elif [[ -p "$p" ]]; then printf 'fifo'
  elif [[ -S "$p" ]]; then printf 'socket'
  elif [[ -b "$p" || -c "$p" ]]; then printf 'device'
  else printf 'non-regular object'
  fi
}

_own_pr_ks_shared_file="$(_own_pr_ks_absolute "${OWN_PR_DISABLE_FILE:-$HOME/.hstack/own-pr.disabled}")" || _own_pr_ks_shared_file=""
if [[ "$_own_pr_ks_executor" == "codex" ]]; then
  _own_pr_ks_exec_file="$(_own_pr_ks_absolute "${CODEX_OWN_PR_DISABLE_FILE:-$HOME/.codex/codex-own-pr.disabled}")" || _own_pr_ks_exec_file=""
  _own_pr_ks_legacy_file="$(_own_pr_ks_absolute "${CODEX_OWN_PR_DAEMON_DISABLE_FILE:-$HOME/.codex/codex-own-pr-daemon.disabled}")" || _own_pr_ks_legacy_file=""
  _own_pr_ks_exec_env="${CODEX_OWN_PR_DISABLED:-0}"
  _own_pr_ks_legacy_env="${CODEX_OWN_PR_DAEMON_DISABLED:-0}"
  _own_pr_ks_exec_env_name="CODEX_OWN_PR_DISABLED"
  _own_pr_ks_legacy_env_name="CODEX_OWN_PR_DAEMON_DISABLED"
else
  _own_pr_ks_exec_file="$(_own_pr_ks_absolute "${CLAUDE_OWN_PR_DISABLE_FILE:-$HOME/.claude/claude-own-pr.disabled}")" || _own_pr_ks_exec_file=""
  _own_pr_ks_legacy_file="$(_own_pr_ks_absolute "${CLAUDE_OWN_PR_DAEMON_DISABLE_FILE:-$HOME/.claude/claude-own-pr-daemon.disabled}")" || _own_pr_ks_legacy_file=""
  _own_pr_ks_exec_env="${CLAUDE_OWN_PR_DISABLED:-0}"
  _own_pr_ks_legacy_env="${CLAUDE_OWN_PR_DAEMON_DISABLED:-0}"
  _own_pr_ks_exec_env_name="CLAUDE_OWN_PR_DISABLED"
  _own_pr_ks_legacy_env_name="CLAUDE_OWN_PR_DAEMON_DISABLED"
fi

_own_pr_ks_engaged=0
_own_pr_ks_reason=""
for _own_pr_ks_candidate in \
    "shared:$_own_pr_ks_shared_file" \
    "executor:$_own_pr_ks_exec_file" \
    "legacy:$_own_pr_ks_legacy_file"; do
  _own_pr_ks_scope="${_own_pr_ks_candidate%%:*}"
  _own_pr_ks_path="${_own_pr_ks_candidate#*:}"
  # An empty path is ``_own_pr_ks_absolute`` having REFUSED: the physical
  # working directory could not be read, so a relative override cannot be
  # resolved and this sentinel's state is unknown. Unknown is not absent, and
  # the whole point of a kill switch is that it fails CLOSED.
  if [[ -z "$_own_pr_ks_path" ]]; then
    _own_pr_ks_engaged=1
    _own_pr_ks_reason="the ${_own_pr_ks_scope} kill-switch path is a relative override and the physical working directory could not be read, so whether the sentinel exists is UNKNOWN; refusing to run rather than reporting it absent"
    break
  fi
  _own_pr_ks_state="$(_own_pr_ks_classify "$_own_pr_ks_path")"
  case "$_own_pr_ks_state" in
    present)
      _own_pr_ks_engaged=1
      _own_pr_ks_reason="${_own_pr_ks_scope} sentinel file present: ${_own_pr_ks_path}"
      break
      ;;
    blocked:*)
      # Name the ANCESTOR the classifier actually found unsearchable, not the
      # sentinel path it was asked about. Those differ, and only the first is
      # actionable: an operator told "presence indeterminate under
      # ~/.hstack/own-pr.disabled" still has to go hunting for WHICH directory
      # in the chain refused, while "/Users/x/.hstack is not searchable" is a
      # chmod away from resolved (hstack#1620 review round 1 MEDIUM).
      _own_pr_ks_engaged=1
      _own_pr_ks_blocker="${_own_pr_ks_state#blocked:}"
      if [[ "$_own_pr_ks_blocker" == "$_own_pr_ks_path" ]]; then
        # The classifier blocked on the sentinel PATH ITSELF — the final
        # component is a symlink it cannot read as a file. Calling that an
        # ancestor would send the operator hunting up a chain that is fine.
        _own_pr_ks_reason="${_own_pr_ks_scope} sentinel ${_own_pr_ks_path} presence INDETERMINATE — the path itself exists as a $(_own_pr_ks_object_kind "$_own_pr_ks_path"), not a regular file — failing closed"
      else
        _own_pr_ks_reason="${_own_pr_ks_scope} sentinel ${_own_pr_ks_path} presence INDETERMINATE — ancestor not searchable: ${_own_pr_ks_blocker} — failing closed"
      fi
      break
      ;;
  esac
done

if [[ $_own_pr_ks_engaged -eq 0 ]]; then
  if [[ "${OWN_PR_DISABLED:-0}" == "1" ]]; then
    _own_pr_ks_engaged=1
    _own_pr_ks_reason="OWN_PR_DISABLED=1"
  elif [[ "$_own_pr_ks_exec_env" == "1" ]]; then
    _own_pr_ks_engaged=1
    _own_pr_ks_reason="${_own_pr_ks_exec_env_name}=1"
  elif [[ "$_own_pr_ks_legacy_env" == "1" ]]; then
    _own_pr_ks_engaged=1
    _own_pr_ks_reason="${_own_pr_ks_legacy_env_name}=1"
  fi
fi

if [[ $_own_pr_ks_engaged -eq 1 ]]; then
  printf '%s-own-pr: DISABLED by operator kill-switch — refusing to run (no %s spend, no worktree claim).\n' \
    "$_own_pr_ks_executor" "$_own_pr_ks_executor" >&2
  printf '  reason: %s\n' "$_own_pr_ks_reason" >&2
  printf '  re-enable: rm -f %q (shared) / %q (%s) / %q (legacy);\n' \
    "$_own_pr_ks_shared_file" "$_own_pr_ks_exec_file" "$_own_pr_ks_executor" \
    "$_own_pr_ks_legacy_file" >&2
  printf '             or unset OWN_PR_DISABLED / %s / %s.\n' \
    "$_own_pr_ks_exec_env_name" "$_own_pr_ks_legacy_env_name" >&2
  # ``--check`` reports ENGAGED as a distinct status so the caller can act
  # before it exits — a daemon must terminate its in-flight children first, and
  # a bare ``exit 0`` would deny it that. The sourced form keeps exit 0: a batch
  # loop must SKIP each PR, not abort the whole run.
  if [[ "$_own_pr_ks_mode" == "check" ]]; then
    exit 3
  fi
  exit 0
fi

# ``--check`` is EXECUTED, not sourced, so it must report "open" explicitly;
# the sourced form falls through and returns control to the caller.
if [[ "$_own_pr_ks_mode" == "check" ]]; then
  exit 0
fi

unset _own_pr_ks_mode _own_pr_ks_executor _own_pr_ks_shared_file \
  _own_pr_ks_exec_file _own_pr_ks_legacy_file _own_pr_ks_exec_env \
  _own_pr_ks_legacy_env _own_pr_ks_exec_env_name _own_pr_ks_legacy_env_name \
  _own_pr_ks_engaged _own_pr_ks_reason _own_pr_ks_candidate _own_pr_ks_scope \
  _own_pr_ks_path _own_pr_ks_state _own_pr_ks_blocker
