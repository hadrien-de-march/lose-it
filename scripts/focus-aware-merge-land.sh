# shellcheck shell=bash
# focus-aware-merge.sh, part 4 of 4 (land). Sourced by focus-aware-merge.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# The OPT-IN deferral route (focus_review.deferral_route_skips_pending_lanes,
# default false; see focus_merge_routes.sh). An unreadable base config or a
# malformed knob is announced and falls back to the full gate below.
if read_base_config_text; then
  if resolve_route_knobs && deferral_route_applies; then
    run_deferral_route_merge
  fi
else
  printf 'focus-aware-merge: %s — the opt-in deferral route cannot be evaluated; the full gate applies.\n' \
    "$BASE_CONFIG_ERROR" >&2
fi

# No waiver: full tests-green gate applies, exactly as calling the gate
# directly. NO exemption env var reaches the gate — the vacuous-pass hole stays
# closed (a PR whose CI has not run, pr-ci/expected pending, is NOT mergeable).
#
# FAIL CLOSED: it is not enough to merely refrain from SETTING the knobs. The
# gate reads them from the ENVIRONMENT, so a var inherited from an earlier
# operation in the same shell (e.g. a previous focus merge that exported
# <PREFIX>_TESTS_GREEN_PRESENCE_CHECKS=none, or a sourced profile) would still waive
# pending rows on an INACTIVE/ARMING window or after a resolution error —
# reopening the exact outside-focus vacuous-pass path this wrapper exists to
# close. The waiver must be a decision this wrapper MAKES, never one it
# INHERITS, so every waiver-bearing var is explicitly unset before the exec.
unset "${WAIVER_ENV_VARS[@]}"

printf 'focus-aware-merge: no focus waiver for PR #%s — running the FULL guarded gate.\n' "$pr_number" >&2
printf '  Reason: %s\n' "$waiver_reason" >&2
printf '  Cleared any inherited waiver env vars (%s) — the full gate applies.\n' \
  "${WAIVER_ENV_VARS[*]}" >&2
exec bash "$GUARDED_MERGE" "$pr_number" "${guarded_args[@]}"
