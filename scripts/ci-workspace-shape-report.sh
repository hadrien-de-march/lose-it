#!/usr/bin/env bash
#
# ci-workspace-shape-report.sh — the offence REPORT and repair advice for ``ci-workspace-shape-guard.sh``.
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

_print_offence_report() {
  local offence
  echo "=========================================================================="
  echo "ci-workspace-shape-guard: REFUSING — this CI workspace is not a complete checkout"
  echo "=========================================================================="
  echo "workspace: $WORKSPACE"
  echo "runner:    $RUNNER"
  echo "offences:  ${#offences[@]}"
  echo
  for offence in "${offences[@]}"; do
    echo "  * $offence"
  done
  echo
}

_print_host_state_note() {
  echo "Why this is not a code failure: actions/checkout cannot repair a partial"
  echo "or sparse workspace. It reports 'Path ... not uptodate; will not remove"
  echo "from working tree' and exits GREEN, so the lane dies later on a missing"
  echo "file and reads as flaky CI. The workspace is host state: every rerun on"
  echo "this runner inherits it, and a rerun that lands on a healthy workspace"
  echo "passes, which is why this looks intermittent."
  echo
}
# The removal command for ONE offending key, in the scope that key actually
# lives in.
#
# This always printed a bare ``git config --unset <key>``, which acts on the
# LOCAL scope. The guard reads EFFECTIVE values, so it legitimately reports a
# key set anywhere -- and a cone-mode workspace keeps ``core.sparseCheckoutCone``
# in ``.git/config.worktree``. The printed command then found nothing to unset,
# exited 5, and took the rest of the repair down with it before the promisor
# cleanup and the refetch ever ran (agent-review MEDIUM on hstack#1818).
#
# ``--show-scope`` names where the effective value comes from, so the emitted
# command targets that file. A scope this cannot read is REPORTED in the
# command line rather than guessed at: printing a plausible-looking unset that
# silently acts on the wrong file is how the original defect read as fine.
# RETURNS 3 rather than exiting, and never guesses. Every caller reads this
# through a command substitution, so an ``exit`` here would leave only the
# subshell and the report would carry on -- the same reason ``_config_value``
# returns instead of exiting, documented beside it.
#
# The first version wrote ``2>/dev/null | head -n 1``, which swallowed a failed
# ``--show-scope`` and fell through to a bare ``git config --unset``: the
# LOCAL-only command this function exists to avoid, the one that exits 5 on a
# worktree-scoped key and aborts the rest of the advertised repair. A helper
# that cannot read the scope must say so, not print the failure mode as advice
# (agent-review MEDIUM on hstack#1818, round 2).
#
# NO ``head`` EITHER. ``_summarise_list`` in the sibling module already refuses
# that shape: under ``set -o pipefail`` the SIGPIPE ``head`` legitimately causes
# can fail a producer that succeeded. The first line is taken with parameter
# expansion, which cannot signal anyone.
_unset_command_for() {
  local key="$1" raw="" scope="" errfile="" why="" rc=0
  errfile="$(mktemp)" || return 3
  raw="$(_git config --show-scope --get "$key" 2>"$errfile")" || rc=$?
  why="$(tr '\n' ' ' < "$errfile")"
  rm -f "$errfile"
  if [[ "$rc" -ne 0 ]]; then
    printf '%s' "${why:-no diagnostic}"
    return 3
  fi
  raw="${raw%%$'\n'*}"
  scope="${raw%%$'\t'*}"
  _unset_command_for_scope "$scope" "$key"
}

# Print the `git config --<scope> --unset KEY` command for a --show-scope scope (rc 3 on an unknown one).
_unset_command_for_scope() {
  local scope="$1" key="$2"
  case "$scope" in
    worktree) printf 'git config --worktree --unset %s' "$key" ;;
    local) printf 'git config --local --unset %s' "$key" ;;
    global) printf 'git config --global --unset %s' "$key" ;;
    system) printf 'git config --system --unset %s' "$key" ;;
    *)
      printf '%s' "git config --show-scope reported an unrecognised scope '${scope}'"
      return 3
      ;;
  esac
}



# The repair, tailored to what THIS workspace has set, in the order that
# leaves a tree this guard accepts:
#
#   * ``core.sparseCheckout false`` first. This does NOT spare the
#     ``disable`` below from needing credentials -- it needs them either
#     way on a promisor remote, as the credential note now says -- it
#     just leaves the config in the state the rerun expects.
#   * ``git sparse-checkout disable`` re-materialises the excluded paths
#     and clears their skip-worktree bits.
#   * ``rm -f`` on the pattern file, because ``disable`` leaves it behind
#     and assertion 2 refuses a workspace that still carries it.
#   * ``--unset`` for exactly the keys this workspace has set.
#   * the refetch only when a partial-clone marker was found.
_print_repair_commands() {
  local key
  echo "Repair, on the runner, as the runner user:"
  echo
  echo "  cd '$WORKSPACE'"
  echo "  git config core.sparseCheckout false"
  echo "  git sparse-checkout disable"
  echo "  rm -f '$SPARSE_PATTERN_FILE'"
  local removal removal_rc
  for key in ${offending_config_keys[@]+"${offending_config_keys[@]}"}; do
    removal_rc=0
    removal="$(_unset_command_for "$key")" || removal_rc=$?
    if [[ "$removal_rc" -ne 0 ]]; then
      # Loud, in the CALLER, because only here is an exit an exit: printing a
      # repair whose first command may abort the repair is worse than printing
      # none, and this workspace is already being refused.
      _fail_guard "cannot determine which config scope holds '${key}' (${removal:-no diagnostic}), so the repair commands for this workspace cannot be trusted. Read it with: git -C '$WORKSPACE' config --show-scope --get ${key}"
    fi
    echo "  $removal"
  done
  if [[ "$partial_clone_offences" -gt 0 ]]; then
    echo "  git fetch --refetch origin"
  fi
  echo
  echo "Then rerun the job: actions/checkout re-materialises the tree by itself"
  echo "once the sparse and promisor settings are gone."
  echo
}

_print_promisor_credential_note() {
  [[ "$partial_clone_offences" -gt 0 ]] || return 0
  echo "Note on repairing a PARTIAL clone, measured on this fleet rather than"
  echo "reasoned about (hstack#1818):"
  echo
  echo "  1. This repair needs credentials for 'git sparse-checkout disable'"
  echo "     ITSELF, not only for the refetch: disabling materialises the excluded"
  echo "     paths, and on a 'blob:none' remote that is a fetch. By hand it fails"
  echo "     with 'could not fetch <oid> from promisor remote'. No ordering"
  echo "     postpones that, so none should be described as if it did."
  echo "  2. 'git fetch --refetch' with the filter STILL configured refetches"
  echo "     WITH the filter and changes nothing (measured: 102M -> 117M, versus"
  echo "     147M once unfiltered). Unset 'remote.origin.partialclonefilter'"
  echo "     first."
  echo "  3. Unset the filter BEFORE 'remote.origin.promisor'. The other order"
  echo "     leaves git believing it holds every object while blobs are still"
  echo "     missing -- a worse state than the one being repaired."
  echo "  4. Delete '.git/info/sparse-checkout' explicitly. 'git sparse-checkout"
  echo "     disable' clears the CONFIG and leaves the pattern file behind, so"
  echo "     the workspace stays one 'core.sparseCheckout=true' from excluding"
  echo "     the tree again, with 'git status' clean throughout."
  echo
  echo "Inside a job the runner's 'http.<url>.extraheader' auth header is already"
  echo "present. By hand on the box it is not, so supply one, for example:"
  echo
  echo "  git -c http.extraheader=\"AUTHORIZATION: basic \$(printf 'x-access-token:%s' \"\$TOKEN\" | base64)\" \\"
  echo "      fetch --refetch origin"
}

_report_and_refuse() {
  {
    _print_offence_report
    _print_host_state_note
    _print_repair_commands
    _print_promisor_credential_note
    echo "=========================================================================="
  } >&2
}
