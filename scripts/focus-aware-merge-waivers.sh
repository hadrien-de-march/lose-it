# shellcheck shell=bash
# focus-aware-merge.sh, part 2 of 4 (waivers). Sourced by focus-aware-merge.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

ENV_VAR_PREFIX="$(resolve_env_var_prefix)"
[[ -n "$ENV_VAR_PREFIX" ]] || {
  printf 'focus-aware-merge: could not resolve env_var_prefix from .hstack.yaml — cannot construct the tests-green waiver knob names; refusing (a merge that set the wrong knob names would silently run the FULL gate and defeat the focus waiver).\n' >&2
  exit 1
}

# The consumer knobs the opt-in deferral route sets (run_deferral_route_merge).
# Kept as named constants so the loud announcement and the exports cannot drift.
#   * pr-ci/expected and the focus-review/deferred-ci/ family (trailing "/" is a
#     PREFIX match, hstack#1414) are the placeholders a deferred lane stamps.
#   * PRESENCE=managed-drift-guard: that guard is never exempt-able; it must be
#     COMPLETED+SUCCESS (absent or non-terminal refuses).
#   * REQUIRED_CHECKS=agent-review: the required-check gate is narrowed to the
#     review on this route only; no deferral route, no narrowing.
readonly WAIVER_EXEMPT_SEED="pr-ci/expected,focus-review/deferred-ci/"
# OPERATOR RULING 2026-09-16 — the CANONICAL three-part shape for
# managed-drift-guard, which is one guard protected by three DIFFERENT knobs
# doing three different jobs. An earlier revision of this PR set this to
# `none` and moved the guard into WAIVER_NEVER_EXEMPT, on the stated ground
# that "the window SHEDS managed-drift-guard". That ground was FALSE, and
# `templates/ci/workflows/ci.yml.j2` says so in the job's own comment: "NOT
# shed by a focus window, and it needs neither focus job." It runs INSIDE the
# window and takes about a second. So:
#
#   EXEMPT (it is on the derived exempt list, not in WAIVER_NEVER_EXEMPT):
#     the exemption keeps the row off the BAD-ROWS refusal while it is
#     non-terminal. MEASURED CAVEAT, do not restate the rationale without it:
#     a QUEUED guard still REFUSES, because the presence gate below demands
#     COMPLETED+SUCCESS independently of any exemption
#     (guarded-gh-pr-merge.sh: `_row_name ... in tests_green_presence_names
#     and _row_status == "COMPLETED" and _row_conclusion == "SUCCESS"`).
#     The exemption changes WHICH refusal you get, never the outcome. The net
#     contract is simply: this guard must be COMPLETED+SUCCESS.
#   PRESENT (named here): an ABSENT row REFUSES. Without this, a head that
#     never ran the guard at all merges unchecked — the hole the previous
#     revision opened (agent-review DESIGN_CONFLICT on #1919). This match is
#     EXACT, not a prefix, so a resharded `managed-drift-guard (templates)`
#     ALONE also refuses. That is the fail-CLOSED direction and is pinned by
#     a test so a later "fix" has to be deliberate.
#   NEVER WAIVE-FAILED (it is excluded from the WAIVE_FAILED list below):
#     a row that actually reported FAILURE still refuses, which is the
#     #1855 hole and the reason none of this is optional.
#
# `refuse_on_stale_map` does NOT substitute for any of it: that proves a
# derived IMPACT MAP, not managed-path drift (`check_managed_drift.sh`). Two
# different checks of two different things.
readonly WAIVER_PRESENCE="managed-drift-guard"
readonly WAIVER_REQUIRED_CHECKS="agent-review"

# Every env var through which a waiver can reach the guarded gate, in BOTH
# resolution forms the gate honours (``<PREFIX>_X`` first, then bare ``X``).
# The wrapper SETS the prefixed forms under the waiver and CLEARS this whole
# list when no waiver applies, so an inherited environment can never grant a
# waiver this wrapper did not decide to grant.
readonly WAIVER_ENV_VARS=(
  "${ENV_VAR_PREFIX}_TESTS_GREEN_EXEMPT_CHECK_NAMES"
  TESTS_GREEN_EXEMPT_CHECK_NAMES
  "${ENV_VAR_PREFIX}_TESTS_GREEN_PRESENCE_CHECKS"
  TESTS_GREEN_PRESENCE_CHECKS
  "${ENV_VAR_PREFIX}_REQUIRED_PR_CHECKS"
  REQUIRED_PR_CHECKS
  "${ENV_VAR_PREFIX}_TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES"
  TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES
)

die() {
  printf 'focus-aware-merge: %s\n' "$1" >&2
  exit 1
}

usage() {
  printf 'usage: bash scripts/focus-aware-merge.sh <pr-number> [extra gh pr merge args...]\n' >&2
  exit 2
}

pr_number="${1:-}"
if [[ -z "$pr_number" ]]; then
  usage
fi
if [[ ! "$pr_number" =~ ^[0-9]+$ ]]; then
  die "PR number must be a positive integer, got '${pr_number}'"
fi
shift
# Remaining args ("$@") are passed through to the guarded gate; the resolved
# repository is added when the caller did not already provide the same slug.

TARGET_REPOSITORY="$(resolve_repository)"
[[ -n "$TARGET_REPOSITORY" ]] || die "could not resolve repo.github from .hstack.yaml"
[[ "$TARGET_REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || \
  die "repo.github resolved to invalid repository slug '${TARGET_REPOSITORY}'"

# A focus window, its exact-head marker, the guarded merge, and the mandatory
# verification dispatch are one repository-scoped decision. Accepting a
# pass-through --repo that differs from the local hstack identity would let a
# marker in repository A waive PR N in repository B. Parse every gh spelling
# before any observation and refuse a split identity loudly.
requested_repository=""
expect_repository_value="false"
requested_head_pin=""
expect_head_pin_value="false"
for arg in "$@"; do
  if [[ "$expect_repository_value" == "true" ]]; then
    [[ -n "$arg" ]] || die "--repo/-R requires an owner/name value"
    if [[ -n "$requested_repository" && "$requested_repository" != "$arg" ]]; then
      die "conflicting repository arguments '${requested_repository}' and '${arg}'"
    fi
    requested_repository="$arg"
    expect_repository_value="false"
    continue
  fi
  if [[ "$expect_head_pin_value" == "true" ]]; then
    [[ -n "$arg" ]] || die "--match-head-commit requires a SHA"
    [[ -z "$requested_head_pin" ]] || die "duplicate --match-head-commit arguments are not allowed"
    requested_head_pin="$arg"
    expect_head_pin_value="false"
    continue
  fi
  case "$arg" in
    --repo|-R) expect_repository_value="true" ;;
    --match-head-commit) expect_head_pin_value="true" ;;
    --match-head-commit=*)
      candidate="${arg#--match-head-commit=}"
      [[ -n "$candidate" ]] || die "--match-head-commit requires a SHA"
      [[ -z "$requested_head_pin" ]] || die "duplicate --match-head-commit arguments are not allowed"
      requested_head_pin="$candidate"
      ;;
    --repo=*)
      candidate="${arg#--repo=}"
      [[ -n "$candidate" ]] || die "--repo requires an owner/name value"
      if [[ -n "$requested_repository" && "$requested_repository" != "$candidate" ]]; then
        die "conflicting repository arguments '${requested_repository}' and '${candidate}'"
      fi
      requested_repository="$candidate"
      ;;
    -R?*)
      candidate="${arg#-R}"
      if [[ -n "$requested_repository" && "$requested_repository" != "$candidate" ]]; then
        die "conflicting repository arguments '${requested_repository}' and '${candidate}'"
      fi
      requested_repository="$candidate"
      ;;
  esac
done
[[ "$expect_repository_value" == "false" ]] || die "--repo/-R requires an owner/name value"
[[ "$expect_head_pin_value" == "false" ]] || die "--match-head-commit requires a SHA"
if [[ -n "$requested_repository" && "$requested_repository" != "$TARGET_REPOSITORY" ]]; then
  die "repository mismatch: this checkout belongs to ${TARGET_REPOSITORY}, not ${requested_repository}"
fi
# The guarded helper otherwise falls back to the checkout remote, which can be
# a different repository from the trusted .hstack.yaml identity used for the
# marker, PR, and dispatch probes above.  Forward exactly one validated repo
# argument on both waiver and full-gate paths.
guarded_args=("$@")
if [[ -z "$requested_repository" ]]; then
  guarded_args+=(--repo "$TARGET_REPOSITORY")
fi

[[ -f "$GUARDED_MERGE" ]] || die "guarded-gh-pr-merge.sh not found next to this script at ${GUARDED_MERGE}"
# FATAL, like the two above: the route knobs are read through this helper.
[[ -f "$FOCUS_MERGE_KNOBS" ]] || die "focus_merge_knobs.py not found next to this script at ${FOCUS_MERGE_KNOBS}"
