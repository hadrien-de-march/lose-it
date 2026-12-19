#!/usr/bin/env bash
#
# ci-workspace-shape-checks.sh — the workspace ASSERTIONS for ``ci-workspace-shape-guard.sh``.
#
# SOURCED, never executed: it defines functions and touches none of the state
# itself. It was split out of the guard when that file passed the fleet's
# 400-line limit for new production files (546 lines) — extracting only the
# reporting half, as the review suggested, would have left 419 and still failed
# the cap, so the checks moved too (agent-review MEDIUM on hstack#1818).
#
# The guard keeps the shared state (``offences``, ``offending_config_keys``,
# ``partial_clone_offences``) and ``main``. Sourcing runs these definitions in
# the SAME shell, so those globals are the same variables here — which is why
# this is a source and not a subprocess.
#
# The CI step keys on the GUARD's presence, and these siblings land in the same
# commit as it, so "driver present, sibling missing" is not a reachable state
# on ``main``. A pre-adoption checkout has none of the three and skips.

# Name at most MAX_NAMED_PATHS entries of a newline-separated list,
# indented, with a count for whatever is left over. Written without a
# pipe on purpose: ``printf | head`` under ``set -o pipefail`` can fail
# the whole guard on the SIGPIPE that ``head`` legitimately causes.
_summarise_list() {
  local list="$1" total=0 shown=0 line out=""
  while IFS= read -r line; do
    total=$((total + 1))
    if [[ "$shown" -lt "$MAX_NAMED_PATHS" ]]; then
      out+="        $line"$'\n'
      shown=$((shown + 1))
    fi
  done <<<"$list"
  if [[ "$total" -gt "$shown" ]]; then
    out+="        … and $((total - shown)) more"$'\n'
  fi
  printf '%s' "${out%$'\n'}"
}

# The two sparse-checkout switches. Both are Git Booleans, so a false
# value in any of git's spellings is the DISABLED state, not an offence.
_check_forbidden_config() {
  local key raw normalised
  for key in core.sparseCheckout core.sparseCheckoutCone; do
    normalised="$(_bool_value "$key")" || _fail_guard "could not establish git config '$key' in $WORKSPACE"
    [[ "$normalised" == "true" ]] || continue
    raw="$(_config_value "$key")" || _fail_guard "could not read git config '$key' in $WORKSPACE"
    offences+=("git config '$key' is set to '${raw:-<no value, i.e. true>}' (a true Git Boolean; expected unset or a false value such as false/0/no/off)")
    offending_config_keys+=("$key")
  done
}

# ``extensions.partialClone`` is NOT a Git Boolean: its value is the
# NAME of the promisor remote (``origin``), so ``--type=bool`` fatals on
# it. Any value at all means this repository is a partial clone.
_check_partial_clone_extension() {
  local value
  value="$(_config_value extensions.partialClone)" || _fail_guard "could not read git config 'extensions.partialClone' in $WORKSPACE"
  [[ -n "$value" ]] || return 0
  offences+=("git config 'extensions.partialClone' names promisor remote '$value' — this is a PARTIAL clone (expected unset)")
  offending_config_keys+=("extensions.partialClone")
  partial_clone_offences=$((partial_clone_offences + 1))
}

# Only the KEY NAMES are taken from the listing, and each unique key is judged
# ONCE on its EFFECTIVE value -- the same shape ``_check_forbidden_config`` uses
# for its fixed key list.
#
# ``git config --get-regexp`` lists a key once PER SCOPE, not once per key
# (measured: with ``extensions.worktreeConfig`` enabled -- which is exactly what
# ``git sparse-checkout`` turns on -- a ``remote.origin.promisor`` that is
# ``false`` locally and ``true`` in the worktree prints BOTH lines). Judging
# each line recorded one setting twice: a contradictory offence quoting the
# SHADOWED ``false`` next to the real ``true``, and the same key twice in
# ``offending_config_keys``, so the advertised repair printed its ``--unset``
# twice and the second exits 5 under ``set -euo pipefail``, aborting the rest of
# the repair (agent-review MEDIUM on hstack#1818, round 2).
_check_promisor_remotes() {
  local output rc=0 line key seen=" "
  output="$(_git config --get-regexp '^remote\..*\.(promisor|partialclonefilter)$')" || rc=$?
  if [[ "$rc" -eq 1 ]]; then
    return 0
  fi
  if [[ "$rc" -ne 0 ]]; then
    _fail_guard "'git config --get-regexp' failed with exit $rc in $WORKSPACE"
  fi
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    key="${line%% *}"
    if [[ "$seen" == *" $key "* ]]; then
      continue
    fi
    seen+="$key "
    _record_partial_clone_marker "$key"
  done <<<"$output"
}

# ``remote.<name>.promisor`` is a Git Boolean, and ``false`` is the
# DISABLED state a healthy workspace legitimately carries (measured on a
# clean checkout), so it is normalised before being judged.
# ``remote.<name>.partialclonefilter`` is a filter SPEC (``blob:none``),
# not a Boolean, so any value at all is an offence.
#
# The value is read here rather than passed in from the listing line, because a
# listing line carries the value of ONE scope and the workspace is shaped by the
# effective one. ``git config --get`` (no ``--all``) is that effective value.
_record_partial_clone_marker() {
  local key="$1" expected="unset" value normalised
  value="$(_config_value "$key")" || _fail_guard "could not read git config '$key' in $WORKSPACE"
  if [[ "$key" == *.promisor ]]; then
    expected="unset or false"
    normalised="$(_bool_value "$key")" || _fail_guard "could not establish git config '$key' in $WORKSPACE"
    [[ "$normalised" == "true" ]] || return 0
  fi
  offences+=("git config '$key' is set to '${value:-<no value>}' — this is a PARTIAL clone (expected $expected)")
  offending_config_keys+=("$key")
  partial_clone_offences=$((partial_clone_offences + 1))
}

_resolve_sparse_pattern_file() {
  local path
  path="$(_git rev-parse --git-path info/sparse-checkout)" || _fail_guard "'git rev-parse --git-path info/sparse-checkout' failed in $WORKSPACE"
  [[ "$path" == /* ]] || path="$WORKSPACE/$path"
  SPARSE_PATTERN_FILE="$path"
}

_check_sparse_pattern_set() {
  local sparse patterns
  sparse="$(_bool_value core.sparseCheckout)" || _fail_guard "could not establish git config 'core.sparseCheckout' in $WORKSPACE"
  if [[ "$sparse" == "true" ]]; then
    # ``git sparse-checkout list`` fatals with "this worktree is not
    # sparse" unless core.sparseCheckout parses TRUE, so it is only
    # asked here. When it IS true, an empty list is still an offence
    # via _check_forbidden_config above; this call is what NAMES the
    # patterns.
    patterns="$(_git sparse-checkout list)" || _fail_guard "'git sparse-checkout list' failed in $WORKSPACE while core.sparseCheckout parses true"
    if [[ -n "$patterns" ]]; then
      offences+=("$(printf "'git sparse-checkout list' is not empty — these patterns are the only paths git materialises:\n%s" "$(_summarise_list "$patterns")")")
    fi
  fi
  if [[ -s "$SPARSE_PATTERN_FILE" ]]; then
    offences+=("the sparse pattern file '$SPARSE_PATTERN_FILE' exists and is non-empty — one 'core.sparseCheckout=true' away from excluding the tree again ('git sparse-checkout disable' does NOT remove it, so the repair below deletes it explicitly)")
  fi
}

_check_materialisation_census() {
  local states flagged flagged_count tracked_count
  # ``ls-files -v`` prefixes each tracked path with its cache state:
  # ``H`` cached, ``S`` skip-worktree, and ANY LOWERCASE letter means
  # assume-unchanged (``h`` cached, ``s`` skip-worktree, ``c`` modified,
  # ``m`` unmerged, and so on). Every one of them means git is
  # deliberately not keeping the worktree copy in step, which is how a
  # sparse checkout hides a missing file from ``git status``. Matching
  # the whole lowercase class rather than the three letters ``[Ssh]``
  # is what covers the assume-unchanged variants of the OTHER states;
  # ``?`` (untracked) is not lowercase and is correctly not matched.
  #
  # The COUNT is named alongside the paths because the path list is
  # capped at MAX_NAMED_PATHS. Measured on ``actions-runner-hstack``
  # (2026-09-08, hstack#1818): 655 of 1376 tracked paths were absent
  # from disk with a CLEAN ``git status``. "655 of 1376" is the reading
  # that tells an operator this is a wholesale sparse exclusion rather
  # than a stray bit on one file, and it is the only reading ``git
  # status`` cannot produce at all.
  states="$(_git ls-files -v)" || _fail_guard "'git ls-files -v' failed in $WORKSPACE"
  flagged="$(printf '%s\n' "$states" | sed -n 's/^[[:lower:]S] //p')"
  [[ -n "$flagged" ]] || return 0
  flagged_count="$(printf '%s\n' "$flagged" | wc -l | tr -d '[:space:]')"
  tracked_count="$(printf '%s\n' "$states" | wc -l | tr -d '[:space:]')"
  offences+=("$(printf "%s of %s tracked paths carry the skip-worktree / assume-unchanged bit, so git will NOT materialise them and 'git status' stays SILENT about every one:\n%s" "$flagged_count" "$tracked_count" "$(_summarise_list "$flagged")")")
}

_check_dirty_tracked_paths() {
  local dirty
  dirty="$(_git status --porcelain --untracked-files=no)" || _fail_guard "'git status --porcelain' failed in $WORKSPACE"
  if [[ -n "$dirty" ]]; then
    offences+=("$(printf "tracked paths are modified or deleted immediately after checkout (actions/checkout reports 'not uptodate' for these and still exits green):\n%s" "$(_summarise_list "$dirty")")")
  fi
}

_check_required_paths() {
  local raw path
  raw="${CI_WORKSPACE_SHAPE_REQUIRE_PATHS:-}"
  if [[ -z "${raw// /}" ]]; then
    return 0
  fi
  # Whitespace splitting is the interface: the knob is a path list.
  # shellcheck disable=SC2086
  for path in $raw; do
    if [[ ! -e "$WORKSPACE/$path" ]]; then
      offences+=("required path '$path' is absent from the workspace — a lane step reads it")
    fi
  done
}
