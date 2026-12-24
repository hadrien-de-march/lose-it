#!/usr/bin/env bash
# Pooled worktree manager for repo-local agent isolation.
#
# Every agent identity gets a pool of numbered worktree slots:
#   <agent>, <agent>-1, <agent>-2, ...
# That allows multiple concurrent sessions of the same agent to run without
# sharing a physical checkout. Claims are atomic via mkdir-based locking.
#
# Usage:
#   eval $(bash scripts/worktree-claim.sh claim <agent> [--sparse|--full])   # refusal: eval returns/exits 75 (#3870)
#   bash scripts/worktree-claim.sh release [path_or_slot] [--token=T]   # T proves ownership from outside
#   bash scripts/worktree-claim.sh list [agent]
#   bash scripts/worktree-claim.sh prune [agent]
#   bash scripts/worktree-claim.sh clean [agent] [--auto-safe] [--dry-run] [--low-priority]
#     --low-priority: the unlocked survey's live-process probes run at nice 19; the locked removal does not (#3947)
#   bash scripts/worktree-claim.sh sweep-orphans [--dry-run] [--force]
#   bash scripts/worktree-claim.sh prune-branches [agent] [--delete]   # dry run unless --delete
#   bash scripts/worktree-claim.sh status
#
# Bounds (hstack#3309): there is NO per-name slot cap by default. A claim takes the lowest free index of its
# agent, provided the free space on the worktree root's filesystem would stay at or above
# <PREFIX>_WORKTREE_MIN_FREE_GIB (default 20, raise-only: QTP#21389) after a fresh checkout; below it the claim runs
# `clean --auto-safe`, then refuses. <PREFIX>_WORKTREE_POOL_SIZE=N is an explicit OPT-IN cap. A claim stops,
# failing loudly, once <PREFIX>_WORKTREE_MAX_FAILED_SLOTS (default 3) slots in a row could not be prepared
# (hstack#3726).
#
# Recovery note: if a Dropbox/sync conflict or external prune leaves a slot
# directory whose .git file points at a missing .git/worktrees registration,
# inspect the path, then use `release <slot> --force --destroy` to wipe that
# slot or `sweep-orphans --force` for unmanaged registered worktrees.
#
# Layout: this file holds the entry-point env resolution, agent-slug
# primitives (``normalize_agent_slug`` / ``_known_agents``), the ``claim``
# subcommand (the only one tightly coupled to the env / quarantine flow),
# and the dispatcher. Every other subcommand lives in a sibling helper
# file sourced below:
#   * worktree-claim-repo.sh     — the repository a claim works on (sourced first).
#   * worktree-claim-locks.sh    — lock / heartbeat / token primitives.
#   * worktree-claim-classify.sh — worktree state predicates + diagnostics,
#                                  including the live-CWD probe with the
#                                  ``HSTACK_PROC_ROOT`` override (defaults
#                                  via ``"${HSTACK_PROC_ROOT:-/proc}"``).
#   * worktree-claim-sidecar.sh  — incident sidecar + ``incidents`` UX.
#   * worktree-claim-status.sh   — list / status / prune / reclaim-unused /
#                                  touch-heartbeat. Pool-empty error message
#                                  sourced from there: "no agent roster
#                                  configured. Set HSTACK_WORKTREE_AGENTS
#                                  or populate agents in .hstack.yaml."
#   * worktree-claim-clean.sh    — clean.
#   * worktree-claim-release.sh  — release; worktree-claim-release-split.sh — what it does before the mutex.
#   * worktree-claim-sweep.sh    — sweep-orphans.
#   * worktree-claim-preserve.sh — preserve-then-release of stale slots for prune / clean --auto-safe.

set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
default_repo_root="$(cd "${script_dir}/.." && pwd -P)"

# Source the helpers from the canonical-template directory: resolve the symlink chain at ``${BASH_SOURCE[0]}``, so
# they are found through ``scripts/worktree-claim.sh``, the symlink the in-tree dogfooding requires
# (``tests/test_sync.py``). ``dirname "${BASH_SOURCE[0]}"`` named the symlink's ``scripts/`` instead (round-1 HIGH).
# The path this script was invoked by, for the ``bash <script> ...`` recovery hints cmd_claim's helpers
# print. Those helpers live in sourced libraries, where ``${BASH_SOURCE[0]}`` would name the library
# instead (#1489).
_wc_entry="${BASH_SOURCE[0]}"
_wc_source="${BASH_SOURCE[0]}"
while [[ -L "$_wc_source" ]]; do
  _wc_link_dir="$(cd -P "$(dirname "$_wc_source")" >/dev/null && pwd)"  # cd names a directory it cannot enter
  _wc_target="$(readlink "$_wc_source")"
  case "$_wc_target" in
    /*) _wc_source="$_wc_target" ;;
    *)  _wc_source="$_wc_link_dir/$_wc_target" ;;
  esac
done
_wc_dir="$(cd -P "$(dirname "$_wc_source")" >/dev/null && pwd)"
# shellcheck source=worktree-claim-repo.sh
source "$_wc_dir/worktree-claim-repo.sh"
_claim_help_and_exit "${1:-}"

repo_env_prefix_for_repo() {
  local repo_root="$1"

  if [[ -f "$repo_root/.hstack.yaml" ]]; then
    awk '
      /^repo:[[:space:]]*$/ { in_repo=1; next }
      in_repo && /^[^[:space:]]/ { exit }
      in_repo && /^[[:space:]]+env_var_prefix:[[:space:]]*/ {
        line=$0
        sub(/^[[:space:]]+env_var_prefix:[[:space:]]*/, "", line)
        gsub(/[[:space:]]+$/, "", line)
        gsub(/^["'"'"']|["'"'"']$/, "", line)
        print line
        exit
      }
    ' "$repo_root/.hstack.yaml"
  fi
}

repo_slug_for_repo() {
  local repo_root="$1"

  if [[ -f "$repo_root/.hstack.yaml" ]]; then
    awk '
      /^repo:[[:space:]]*$/ { in_repo=1; next }
      in_repo && /^[^[:space:]]/ { exit }
      in_repo && /^[[:space:]]+slug:[[:space:]]*/ {
        line=$0
        sub(/^[[:space:]]+slug:[[:space:]]*/, "", line)
        gsub(/[[:space:]]+$/, "", line)
        gsub(/^["'"'"']|["'"'"']$/, "", line)
        print line
        exit
      }
    ' "$repo_root/.hstack.yaml"
  fi
}

repo_env_prefix="${HSTACK_REPO_ENV_PREFIX:-$(repo_env_prefix_for_repo "$default_repo_root")}"
repo_env_prefix="${repo_env_prefix:-HSTACK}"
repo_slug="$(repo_slug_for_repo "$default_repo_root")"
repo_slug="${repo_slug:-$(basename "$default_repo_root")}"

# The ``*_env_var_name`` locals below hold the NAME of the env var to
# look up (e.g. the string ``"LOSEIT_WORKTREE_ROOT"``), not its value.
# ``resolve_first_nonempty_env`` uses bash indirect expansion
# (``${!name}``) to read the actual value at call time — so exporting
# the repo-scoped name (e.g. ``LOSEIT_WORKTREE_ROOT``) before invoking the
# script is what a Codex / Claude session does to steer a claim to a
# specific worktree pool root.
repo_env_var_name="${repo_env_prefix}_REPO"
worktree_root_env_var_name="${repo_env_prefix}_WORKTREE_ROOT"
pool_size_env_var_name="${repo_env_prefix}_WORKTREE_POOL_SIZE"
min_free_env_var_name="${repo_env_prefix}_WORKTREE_MIN_FREE_GIB"
heartbeat_stale_env_var_name="${repo_env_prefix}_HEARTBEAT_STALE_MINUTES"
claim_token_env_var_name="${repo_env_prefix}_CLAIM_TOKEN"
worktree_slot_env_var_name="${repo_env_prefix}_WORKTREE_SLOT"

# Resolve a value from a chain of env-var NAMES with a literal default.
#
# Usage:
#   resolve_first_nonempty_env PRIMARY_ENV_NAME FALLBACK_ENV_NAME DEFAULT_VALUE
#
# The first two arguments are VARIABLE NAMES (strings), not values;
# bash indirect expansion (``${!name}``) reads the actual env value at
# call time. The function returns, in priority order:
#   1. the value of the env var named by ``primary_env_name``    (if non-empty)
#   2. the value of the env var named by ``fallback_env_name``   (if non-empty)
#   3. the literal ``default_value``                             (may be empty)
#
# Example: ``resolve_first_nonempty_env LOSEIT_WORKTREE_ROOT HSTACK_WORKTREE_ROOT /fallback``
# returns ``$LOSEIT_WORKTREE_ROOT`` when set, else ``$HSTACK_WORKTREE_ROOT``, else ``/fallback``.
resolve_first_nonempty_env() {
  local primary_env_name="$1"
  local fallback_env_name="$2"
  local default_value="${3:-}"
  local value="${!primary_env_name:-}"

  if [[ -z "$value" && -n "$fallback_env_name" ]]; then
    value="${!fallback_env_name:-}"
  fi

  if [[ -n "$value" ]]; then
    printf '%s\n' "$value"
    return 0
  fi

  printf '%s\n' "$default_value"
}

WORKTREE_ROOT="$(resolve_first_nonempty_env "$worktree_root_env_var_name" "HSTACK_WORKTREE_ROOT" "$HOME/ClaudeWorktrees/${repo_slug}")"
# Empty = no per-name cap. The former default of 5 had no rationale and was defeated by renaming the agent.
POOL_SIZE="$(resolve_first_nonempty_env "$pool_size_env_var_name" "HSTACK_WORKTREE_POOL_SIZE" "")"
# PROVENANCE: the operator's free-disk floor for the shared agent host (relayed in hstack#3309).
DEFAULT_MIN_FREE_GIB=20
MIN_FREE_GIB="$(resolve_first_nonempty_env "$min_free_env_var_name" "HSTACK_WORKTREE_MIN_FREE_GIB" "$DEFAULT_MIN_FREE_GIB")"
HEARTBEAT_STALE_MINUTES="$(resolve_first_nonempty_env "$heartbeat_stale_env_var_name" "HSTACK_HEARTBEAT_STALE_MINUTES" "180")"
_claim_resolve_repo_or_refuse "${1:-}" || exit "$?"  # REPO and CLAIM_LOCK_REPO; never HSTACK_REPO for a consumer

_repo_lock_prefix() {
  local repo_key
  if command -v shasum >/dev/null 2>&1; then
    repo_key="$(printf '%s' "${CLAIM_LOCK_REPO}" | shasum | awk '{print substr($1, 1, 12)}')"
  else
    repo_key="$(printf '%s' "${CLAIM_LOCK_REPO}" | cksum | awk '{print $1}')"
  fi
  # Lockdir parent. Resolution order:
  #   1. ``HSTACK_WORKTREE_LOCK_TMPDIR`` — explicit override for callers
  #      that intentionally want an isolated namespace, such as CI jobs.
  #   2. ``/tmp`` — stable default shared by every shell claiming from
  #      the same ``REPO`` / ``WORKTREE_ROOT`` pair.
  #
  # Do not inherit ``TMPDIR`` implicitly here. On macOS each terminal
  # session can have a different ``/var/folders/...`` TMPDIR; using it
  # by default lets two sessions create separate lock dirs for the same
  # physical slot and both believe they own it. CI workflows that need
  # job isolation export ``HSTACK_WORKTREE_LOCK_TMPDIR`` explicitly.
  local lock_tmpdir="${HSTACK_WORKTREE_LOCK_TMPDIR:-/tmp}"
  echo "${lock_tmpdir}/hstack-worktree-${repo_key}"
}

LOCK_PREFIX="$(_repo_lock_prefix)"

# Sidecar namespace for wedged slot state. When a claim detects an
# unsafe slot (poisoned worktree, integrity-reset failure, leftover
# non-worktree path, etc.), the lock dir + worktree dir are migrated
# here atomically so the original slot becomes free for the next
# claim. Operator forensics live in this namespace forever — no time
# pressure — and a dedicated ``incidents`` subcommand lists / shows /
# purges them.
# Derive the incidents tmp dir from the same repo_key the lock
# prefix uses — ``<tmpdir>/hstack-incidents-<sha>/`` rather than
# ``<tmpdir>/hstack-worktree-<sha>-incidents/``. Operator-facing
# path: ``ls /tmp/loseit-incidents-*`` yields every repo's incidents
# without also listing every repo's lock dirs.
# Resolution mirrors ``_repo_lock_prefix`` above: explicit override
# wins; otherwise the stable ``/tmp`` default.
_LOCK_TMPDIR_FOR_INCIDENTS="${HSTACK_WORKTREE_LOCK_TMPDIR:-/tmp}"
INCIDENTS_TMP_DIR="${_LOCK_TMPDIR_FOR_INCIDENTS}/hstack-incidents-${LOCK_PREFIX##*/hstack-worktree-}"
INCIDENTS_WORKTREE_DIR="${WORKTREE_ROOT}/.incidents"
INCIDENT_METADATA_DIR_NAME=".hstack-incident"

# Agent slug primitives. Defined here (rather than in worktree-claim-locks.sh)
# so they sit alongside the env-prefix / repo-slug resolution above — the
# agent roster source of truth is the same .hstack.yaml the prefix lookup
# reads. ``_known_agents`` reads ``HSTACK_WORKTREE_AGENTS`` first (comma-
# separated override) then falls back to the YAML ``agents:`` block.
normalize_agent_slug() {
  local raw="${1:-}"
  raw="$(printf '%s' "$raw" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
  printf '%s\n' "$raw" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//; s/-+/-/g'
}

_known_agents() {
  if [[ -n "${HSTACK_WORKTREE_AGENTS:-}" ]]; then
    while IFS= read -r agent; do
      agent="$(normalize_agent_slug "$agent")"
      [[ -n "$agent" ]] || continue
      printf '%s\n' "$agent"
    done < <(printf '%s\n' "${HSTACK_WORKTREE_AGENTS}" | tr ',' '\n')
    return 0
  fi

  if [[ -f "${REPO}/.hstack.yaml" ]]; then
    awk '
      /^agents:[[:space:]]*$/ { in_agents=1; next }
      in_agents && /^[^[:space:]]/ { exit }
      in_agents && /^  [A-Za-z0-9_-]+:[[:space:]]*/ {
        agent = $0
        sub(/^[[:space:]]+[A-Za-z0-9_-]+:[[:space:]]*/, "", agent)
        gsub(/[[:space:]]+$/, "", agent)
        gsub(/^["'"'"']|["'"'"']$/, "", agent)
        if (length(agent) > 0 && agent != "{}") {
          print agent
        }
      }
    ' "${REPO}/.hstack.yaml" | while IFS= read -r agent; do
      agent="$(normalize_agent_slug "$agent")"
      [[ -n "$agent" ]] || continue
      printf '%s\n' "$agent"
    done
  fi
}

# shellcheck source=worktree-claim-locks.sh
source "$_wc_dir/worktree-claim-locks.sh"
# shellcheck source=worktree-claim-classify.sh
source "$_wc_dir/worktree-claim-classify.sh"
# shellcheck source=worktree-claim-sidecar.sh
source "$_wc_dir/worktree-claim-sidecar.sh"
# shellcheck source=worktree-claim-status.sh
source "$_wc_dir/worktree-claim-status.sh"
# shellcheck source=worktree-claim-clean.sh
source "$_wc_dir/worktree-claim-clean.sh"
# shellcheck source=worktree-claim-release.sh
source "$_wc_dir/worktree-claim-release.sh"
# shellcheck source=worktree-claim-sweep.sh
source "$_wc_dir/worktree-claim-sweep.sh"
# shellcheck source=worktree-claim-lock.sh
source "$_wc_dir/worktree-claim-lock.sh"
# shellcheck source=worktree-claim-create.sh
source "$_wc_dir/worktree-claim-create.sh"
# shellcheck source=worktree-claim-prepare.sh
source "$_wc_dir/worktree-claim-prepare.sh"
# shellcheck source=worktree-claim-admission.sh
source "$_wc_dir/worktree-claim-admission.sh"
# shellcheck source=worktree-claim-exhausted.sh
source "$_wc_dir/worktree-claim-exhausted.sh"
# shellcheck source=worktree-claim-owned.sh
source "$_wc_dir/worktree-claim-owned.sh"
# shellcheck source=worktree-claim-preserve.sh
source "$_wc_dir/worktree-claim-preserve.sh"
# shellcheck source=worktree-mutation-lock.sh
source "$_wc_dir/worktree-mutation-lock.sh"

cmd_claim() {
  local agent
  _claim_parse_args "$@" || return 1   # the agent, and a --sparse/--full override (hstack#4477)
  agent="$(normalize_agent_slug "$agent")"
  if [[ -z "$agent" ]]; then
    echo "ERROR: agent name must contain at least one ASCII letter or digit after normalization." >&2
    return 1
  fi
  local token
  token="$(_session_token)"

  # Track per-slot skip reasons so the pool-exhaustion error at the
  # bottom can emit an actionable summary (which slots were held,
  # which were regular clones, which were stale-but-unsafe-to-reclaim,
  # etc.) instead of just "no free slot for agent X (pool size: N)".
  # The operator can then decide: remove a regular clone, release a
  # held slot, bump an opt-in POOL_SIZE, or prune unsafe paths.
  # claim_failed_slots: the slots this claim took but could not prepare, which bound the walk (hstack#3726).
  local -a slot_skip_reasons=() claim_failed_slots=()
  local WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=0

  # What bounds this claim (hstack#3309): disk admission, then the slot indices to try. A disk refusal sets
  # disk_refusal and last_index=-1, so the scan is skipped and the exhausted-pool path below reaps and reports.
  local disk_refusal='' last_index=-1 __r__claim_admit=''
  _claim_admit_scan
  [[ -z "$__r__claim_admit" ]] || return "$__r__claim_admit"

  for (( i = CLAIM_SPLIT_START; i <= last_index; i++ )); do  # a walk resumed after a hand-off (hstack#5683)
    local __r__claim_try_slot=''
    _claim_try_slot
    [[ -z "$__r__claim_try_slot" ]] || return "$__r__claim_try_slot"
    _claim_below_failure_limit || return 1
  done

  local __r__claim_retry_after_auto_clean=''
  _claim_retry_after_auto_clean
  [[ -z "$__r__claim_retry_after_auto_clean" ]] || return "$__r__claim_retry_after_auto_clean"

  _claim_report_pool_exhausted
  return 1
}
# Capability probes must not touch a claim or create/acquire the mutex.
if [[ ( "${1:-}" == "release-owned" || "${1:-}" == "checkout-owned" ) && $# -eq 2 && "$2" == "--help" ]]; then
  _owned_help "$1"
  exit 0
fi
_claim_repo_guard "$@" || exit "$?"   # a <PREFIX>_REPO naming another repository refuses
_owned_require_explicit_token "$@" || exit 1
# ``clean`` surveys WITHOUT the host mutex and takes it per slot, only around the removal (hstack#2970: one
# sweep held it for 56 minutes and starved every claim). Every other subcommand, and a ``clean`` started
# inside a caller's transaction, is one transaction as before. Top-level prune/reclaim/prune-branches, sweep-orphans
# and release likewise survey unlocked, then take bounded transactions; status/list serialize only an owned heartbeat.
if _clean_surveys_unlocked "$@"; then
  _clean_single_flight "$@"   # one top-level sweep per repository: a second exits at once, naming the first
  CLEAN_PER_SLOT_MUTEX=1
  READ_ONLY_WORKTREE_SCAN=1
elif _maintenance_surveys_unlocked "$@"; then
  MAINTENANCE_PER_SLOT_MUTEX=1
  _maintenance_validate_bound || exit 1
  READ_ONLY_WORKTREE_SCAN=1
elif _sweep_orphans_surveys_unlocked "$@"; then
  SWEEP_PER_CANDIDATE_MUTEX=1
  _maintenance_validate_bound || exit 1
  READ_ONLY_WORKTREE_SCAN=1
elif _claim_surveys_unlocked "$@"; then
  claim_rc=0
  { _claim_budget_gate "${@:2}" && _claim_two_phase "$@"; } || claim_rc=$?   # the actor budget first (row 4)
  _claim_refusal_eval_line "$claim_rc"
  exit "$claim_rc"
elif _read_only_surveys_unlocked "$@"; then
  READ_ONLY_WORKTREE_SCAN=1 READ_ONLY_COMMAND=1
elif ! _release_starts_unlocked "$@"; then  # a top-level release checks first (worktree-claim-release-split.sh)
  _worktree_mutation_start "$@" || exit 1
fi
# Owned operations authenticate before any claim mutation, including heartbeat. The locked maintenance step
# writes nothing but its one candidate: the sweep that started it already refreshed the caller's heartbeat.
case "${1:-}" in
  release-owned|checkout-owned|heartbeat-owned|maintenance-locked-slot|sweep-orphan-locked|prune-branch-locked|claim-split-locked|claim-killed-locked) ;;
  *) [[ "$RELEASE_PHASE" == survey ]] || _auto_heartbeat ;;  # a release's locked step refreshes it
esac

case "$1" in
  # ``(exit ...)``, not ``exit``: a transaction may SOURCE this script, and its shell must go on after the claim.
  claim) shift; claim_rc=0; { _claim_budget_gate "$@" && cmd_claim "$@"; } || claim_rc=$?; _claim_refusal_eval_line "$claim_rc"; (exit "$claim_rc") ;;
  release) shift; cmd_release "$@" ;;
  release-locked) shift; cmd_release_locked "$@" ;;
  release-owned|checkout-owned) cmd_owned "$@" ;;
  list) shift; cmd_list "$@" ;;
  touch-heartbeat) shift; cmd_touch_heartbeat "$@" ;;
  heartbeat-owned) shift; cmd_heartbeat_owned "$@" ;;
  maintenance-locked-slot) shift; cmd_maintenance_locked_slot "$@" ;;
  prune) shift; cmd_prune "$@" ;;
  clean) shift; CLEAN_RUNS_MERGED_STEP=1; cmd_clean "$@" ;;
  clean-locked-slot) shift; cmd_clean_locked_slot "$@" ;;
  claim-split-locked|claim-killed-locked) "cmd_${1//-/_}" "${@:2}" ;;
  reclaim-unused) shift; cmd_reclaim_unused "$@" ;;
  sweep-orphans) shift; cmd_sweep_orphans "$@" ;;
  sweep-orphan-locked) shift; cmd_sweep_orphan_locked "$@" ;;
  prune-branches) shift; cmd_prune_branches "$@" ;;
  prune-branch-locked) shift; cmd_prune_branch_locked "$@" ;;
  status) shift; cmd_status "$@" ;;
  incidents) shift; cmd_incidents "$@" ;;
  sidecar-migrate-stale) shift; cmd_sidecar_migrate_stale "$@" ;;
  *) _claim_usage >&2; exit 1 ;;
esac
