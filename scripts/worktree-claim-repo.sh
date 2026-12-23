#!/usr/bin/env bash
# The repository a worktree claim works on. Sourced by worktree-claim.sh BEFORE anything reads REPO.
#
# A consumer never falls back to HSTACK_REPO. Every shell on the shared host exports HSTACK_REPO, so a consumer
# whose own <PREFIX>_REPO was not exported claimed a worktree of the HSTACK repository instead of its own: measured
# 2026-12-05 21:4x Paris, the agent room runner serving the lvm member claimed ~/ClaudeWorktrees/lvm/lvm with origin
# hadrien-de-march/hstack, and the session it ran there answered from the wrong repository (hstack#5874 fixed that
# runner by exporting LVM_REPO; this fixes the script for every other caller). A consumer resolves <PREFIX>_REPO,
# else the shared checkout of the repository this script belongs to. hstack itself (prefix HSTACK) is unchanged.
#
# HSTACK_WORKTREE_ROOT stays the fallback pool root of every repository: it is the fleet-wide override that
# codex-fix-issue.sh and the rendered codex-fix workflow export for consumers, and src/hstack/worktree/resolver.py
# reads it the same way.

# ``_claim_canonical_root <dir>``: the shared checkout that owns <dir>. A linked worktree resolves to its main
# checkout, like canonical_repo_root in src/hstack/repo_paths.py, so a claim made from inside a slot keys the same
# lock namespace as one made from the checkout. Fails, with git's own message, when <dir> is no git checkout.
# With a second argument ``--lock-key``, a repository whose git dir is not named .git (``--separate-git-dir``) keys
# by that common git dir instead of <dir>: every checkout of it shares the dir, never a checkout path (#6727 review).
_claim_canonical_root() {
  local dir="$1" common
  common="$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir)" || return 1
  case "$common" in
    */.git) (cd "${common%/.git}" && pwd -P) ;;
    *) if [[ "${2:-}" == "--lock-key" ]]; then (cd "$common" && pwd -P); else (cd "$dir" && pwd -P); fi ;;
  esac
}

# The repository this script belongs to; its own root when the copy sits outside any git checkout.
_claim_own_repo_root() {
  if [[ -e "$default_repo_root/.git" ]]; then
    _claim_canonical_root "$default_repo_root"
  else
    printf '%s\n' "$default_repo_root"
  fi
}

# ``<PREFIX>_REPO``, else (hstack) the script root as before, else (a consumer) the repository it belongs to.
_claim_resolve_repo() {
  local value="${!repo_env_var_name:-}"
  if [[ -n "$value" || "$repo_env_prefix" == "HSTACK" ]]; then
    printf '%s\n' "${value:-$default_repo_root}"
    return 0
  fi
  _claim_own_repo_root
}

# The path whose hash names the slot locks (_repo_lock_prefix). A guarded consumer (the case _claim_repo_guard
# checks) keys them by the canonical checkout of this script, so a claim made with <PREFIX>_REPO naming a linked
# worktree and a listing made through the main checkout share ONE namespace (tracker #5708, parent #5879); hstack,
# an explicit HSTACK_REPO_ENV_PREFIX and a copy outside any checkout key them by REPO, as before.
_claim_lock_repo() {
  if [[ "$repo_env_prefix" != "HSTACK" && -z "${HSTACK_REPO_ENV_PREFIX:-}" && -e "$default_repo_root/.git" ]]; then
    _claim_canonical_root "$default_repo_root" --lock-key
  elif [[ -e "$REPO/.git" ]]; then
    # hstack and an explicit prefix: REPO is what the caller chose, but its lock key is the canonical checkout, so
    # `HSTACK_REPO=<checkout>/.` or a symlinked spelling share one namespace with the plain path (#6727 review).
    # A host that exports the physical main checkout (the usual case) keeps the key it had.
    _claim_canonical_root "$REPO" --lock-key
  else
    printf '%s\n' "$REPO"
  fi
}

# ``_claim_resolve_repo_or_refuse <subcommand>``: set REPO and CLAIM_LOCK_REPO. A resolution git refuses (a checkout
# of dubious ownership, say) is said, and a claim prints the eval-safe refusal line, so `eval "$(... claim ...)"`
# never succeeds as an empty eval (tracker #5708, parent #5879). Returns 2 then; the caller exits.
_claim_resolve_repo_or_refuse() {
  if REPO="$(_claim_resolve_repo)" && CLAIM_LOCK_REPO="$(_claim_lock_repo)"; then
    return 0
  fi
  echo "ERROR: worktree-claim: cannot resolve ${repo_env_var_name} or its slot-lock namespace from the checkout" \
    "${default_repo_root} (the git message is above); nothing was done." >&2
  if [[ "${1:-}" == "claim" ]]; then
    # shellcheck source=worktree-claim-exhausted.sh
    source "${BASH_SOURCE[0]%/*}/worktree-claim-exhausted.sh" && _claim_refusal_eval_line 2
  fi
  return 2
}

# ``_claim_repo_guard <subcommand> ...``: a consumer whose <PREFIX>_REPO names ANOTHER repository than the one this
# script belongs to refuses every subcommand, naming both: a stale or copied export sends a claim, a release or a
# clean to the wrong pool. Two cases are not checked: hstack itself, and an explicit HSTACK_REPO_ENV_PREFIX, the
# override that deliberately points this script at another repository (the tests, the Linux portability lane).
# A refused claim still prints the eval-safe refusal line (hstack#3870).
_claim_repo_guard() {
  [[ "$repo_env_prefix" != "HSTACK" && -z "${HSTACK_REPO_ENV_PREFIX:-}" ]] || return 0
  [[ -e "$default_repo_root/.git" ]] || return 0   # a copy outside any checkout has no repository to compare
  # One repository is one shared git directory: the common dirs are compared, never the checkout paths, which differ
  # for two checkouts of a repository whose git dir is not named .git (git init --separate-git-dir; tracker #5708).
  local own_common named_common
  if ! own_common="$(git -C "$default_repo_root" rev-parse --path-format=absolute --git-common-dir)"; then
    echo "ERROR: worktree-claim: cannot resolve the git directory of this script's checkout ${default_repo_root}" \
      "(the git message is above) to check ${repo_env_var_name}=${REPO}. Nothing was done." >&2
  elif ! named_common="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)"; then
    echo "ERROR: worktree-claim: ${repo_env_var_name}=${REPO} is not a git checkout (the git message is above);" \
      "this script belongs to the repository of ${default_repo_root}. Nothing was done. Export" \
      "${repo_env_var_name}=${default_repo_root}, or unset it." >&2
  elif [[ "$named_common" -ef "$own_common" ]]; then
    return 0
  else
    echo "ERROR: worktree-claim: ${repo_env_var_name}=${REPO} names the repository of git directory ${named_common}," \
      "but this script belongs to the repository of git directory ${own_common} (${default_repo_root}). Nothing" \
      "was done. Export ${repo_env_var_name}=${default_repo_root}, or unset it, or run the script of the repository" \
      "you mean." >&2
  fi
  [[ "${1:-}" != "claim" ]] || _claim_refusal_eval_line 2
  return 2
}

_claim_usage() {
  echo "Usage: $0 {claim|release|list|prune|prune-branches|clean|reclaim-unused|sweep-orphans|status|incidents|sidecar-migrate-stale} [args]"
}

# ``_claim_help_and_exit <subcommand>``: help reads no slot, so it answers before the repository, the host mutex and
# the heartbeat. No subcommand at all is a misuse: the usage on stderr, status 1. Anything else returns.
_claim_help_and_exit() {
  case "${1:-}" in
    help|--help|-h) _claim_usage; exit 0 ;;
    '') _claim_usage >&2; exit 1 ;;
  esac
}
