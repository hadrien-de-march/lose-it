#!/usr/bin/env bash
# Assert that a claimed worktree is really where the next git command will run (hstack#4618).
#
# Usage, chained straight after the claim so an empty eval stops here:
#   unset WORKTREE_PATH && eval "$(bash scripts/worktree-claim.sh claim <agent>)" && cd "$WORKTREE_PATH" && bash scripts/worktree-assert.sh
# (the unset keeps an inherited WORKTREE_PATH from standing in for a claim that printed nothing)
#   bash scripts/worktree-assert.sh <path>              # the path, and the current directory, are that worktree
#   bash scripts/worktree-assert.sh --path-only <path>  # the path alone, for callers that use `git -C <path>`
#
# A refused claim prints an eval line that stops the shell (hstack#3870), but a claim that printed NOTHING (the
# script missing, a helper missing after a partial sync, a crash before the dispatch, a killed process) leaves
# `eval ""` at exit 0. Under zsh `cd ""` then succeeds without moving, and the agent's next branch command runs in
# the checkout every session shares (QTP retro finding F5, 2026-11-19). Exits 0 only when the path is non-empty,
# an existing directory, the top level of a LINKED worktree (never the main checkout), and, unless --path-only,
# the top level of the current directory too. Any other outcome exits 1 and names what it saw.
set -euo pipefail

_refuse() {
  echo "worktree-assert: REFUSED: $1. Run no git command here; claim a worktree again and re-assert it." >&2
  exit 1
}

# ``_physical <dir>``: the directory with every symlink resolved (macOS /tmp -> /private/tmp). CDPATH is cleared:
# with CDPATH=. a relative ``.git`` is looked up (and echoed) through it, and the main-checkout check failed open.
_physical() {
  (CDPATH='' cd -- "$1" && pwd -P)
}

# ``_toplevel <dir>``: the physical top level of the git work tree containing <dir>. Outside one it prints git's
# own error and returns 1, so the caller's refusal can quote it.
_toplevel() {
  local top
  top="$(git -C "$1" rev-parse --show-toplevel 2>&1)" || { printf '%s' "$top"; return 1; }
  _physical "$top"
}

# ``_common_dir <top>``: the physical git common dir; git prints it relative to <top> for the main checkout.
_common_dir() {
  local common
  common="$(git -C "$1" rev-parse --git-common-dir)" || return 1
  (CDPATH='' cd -- "$1" && _physical "$common")
}

# ``_require_linked_worktree <top>``: a linked worktree's git dir differs from the common dir; the main checkout's
# is the common dir itself.
_require_linked_worktree() {
  local git_dir common_dir
  git_dir="$(git -C "$1" rev-parse --absolute-git-dir)" || _refuse "git cannot read the git dir of '$1'"
  git_dir="$(_physical "$git_dir")" || _refuse "the git dir '$git_dir' of '$1' is not a readable directory"
  common_dir="$(_common_dir "$1")" || _refuse "git cannot read the common git dir of '$1'"
  # -ef compares device and inode, so a case-insensitive volume cannot hide the main checkout behind a spelling.
  [[ "$git_dir" != "$common_dir" && ! "$git_dir" -ef "$common_dir" ]] ||
    _refuse "'$1' is the MAIN checkout, the one every session shares, not a claimed worktree"
}

# ``_same_toplevel <a> <b>``: two physical paths name the same work-tree top level. Exact text everywhere; on a
# case-insensitive volume (APFS by default) git reports the case stored on disk while the claim computes its root
# from the repo slug, so other spellings are accepted only when they resolve to the same directory (same device and
# inode) AND differ only in case. That is the detection: on a case-sensitive volume the two spellings are two
# directories, or one does not exist, and the paths stay different (hstack#4857). The case comparison is the Unicode
# case fold of Python in UTF-8 mode, after NFC normalisation, so it does not depend on the caller locale: `tr` under
# LC_ALL=C left `É` and `é` apart. A failed comparison refuses; it never reads as a match.
_same_toplevel() {
  local same_casefold
  [[ "$1" == "$2" ]] && return 0
  [[ "$1" -ef "$2" ]] || return 1
  same_casefold="$(PYTHONUTF8=1 python3 -c 'import sys, unicodedata as u; a, b = (u.normalize("NFC", s).casefold() for s in sys.argv[1:]); print(a == b)' "$1" "$2")" ||
    _refuse "cannot compare the case of '$1' and '$2' (the Python error is above)"
  [[ "$same_casefold" == True ]]
}

# ``_require_toplevel <dir> <want> <what>``: <dir>'s work-tree top level is <want>.
_require_toplevel() {
  local top
  top="$(_toplevel "$1")" || _refuse "$3 '$1' is not in a git work tree ($top)"
  _same_toplevel "$top" "$2" || _refuse "$3 '$1' is in the work tree '$top', not '$2'"
}

main() {
  local path_only=0 expected want
  if [[ "${1:-}" == "--path-only" ]]; then path_only=1; shift; fi
  [[ $# -le 1 ]] || _refuse "expected at most one path argument, got $#: $*"
  expected="${1:-${WORKTREE_PATH:-}}"
  [[ -n "$expected" ]] || _refuse "no path given and WORKTREE_PATH is empty or unset: the claim printed nothing"
  [[ -d "$expected" ]] || _refuse "'$expected' is not an existing directory (a refused claim's sentinel, or a stale path)"
  want="$(_physical "$expected")" || _refuse "cannot resolve '$expected'"
  # A claim builds or resets a slot under <pool root>/.claim-staging/ and moves it to the slot path only once it is
  # ready (worktree-claim-stage.sh): whatever `git worktree list` shows, a staging path is never a claimed slot.
  [[ "$want" != */.claim-staging/* ]] ||
    _refuse "'$expected' is a claim's private staging path (.claim-staging), still being built or reset, not a claimed slot"
  _require_toplevel "$want" "$want" "the path"
  _require_linked_worktree "$want"
  [[ "$path_only" -eq 1 ]] || _require_toplevel "$PWD" "$want" "the current directory"
  echo "worktree-assert: OK $want ($(git -C "$want" rev-parse --abbrev-ref HEAD))"
}

main "$@"
