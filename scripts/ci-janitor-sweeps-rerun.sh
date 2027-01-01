# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 4 of 15: rerunning a cancelled run (exact-job plan) and the time/number helpers.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# janitor_rerun_cancelled_run <run_id> <expected_attempt> <head_sha> <pr_num>
#   <pr_branch> <pr_head_repo> <expected_pr_updated_at> <context>
# — restart a cancelled exact-head CI run by re-running ONE EXACT JOB, without
#   changing the PR or commit. Returns 0 only when THIS layer submitted the
#   rerun; 1 for a benign concurrent-layer race or an attempt that is still
#   live or too young (held, see janitor_attempt_may_be_replaced); 2 when no
#   single job restarts the run (reported by name, nothing rerun).
#   Probe/auth/rerun failures stay fatal.
#
# EXACT JOB ONLY. The retry rule is that a retry reruns ONLY the
# exact existing job (`gh run rerun --job <job-database-id>`), never
# `--failed` and never a whole-workflow rerun; the one wider form belongs to the
# own-pr daemons' bounded infra flake-retry harness, and the janitor is not it.
# This helper used to submit `--failed` and, when GitHub refused that, a full
# rerun. It now asks scripts/ci_janitor_rerun_plan.py for the single job whose
# dependents cover every non-successful job (GitHub re-runs a job AND its
# dependents), and submits exactly that one. The canonical fail-fast cancels the
# whole run; the lanes share an upstream, so one rerun restarts them all while
# the review job, which does not depend on it, keeps its verdict (#4987).
janitor_rerun_cancelled_run() {
  local run_id="$1" expected_attempt="$2" head_sha="$3" pr_num="$4"
  local pr_branch="$5" pr_head_repo="$6" expected_pr_updated_at="$7" context="$8"
  local before run_workflow_path event actual_sha actual_branch actual_head_repo pull_numbers
  local run_pr_matches=""
  local status conclusion actual_attempt final_count final_inflight final_pr
  local pr_branch_uri display_title revisions plan attempt_started

  if ! pr_branch_uri="$(urlencode_path_component "${pr_branch}")"; then
    printf 'ci-janitor: FATAL: could not URL-encode PR branch %q before rerun preflight\n' \
      "${pr_branch}" >&2
    exit 1
  fi

  local __r__rerun_preflight=''
  _rerun_preflight
  [[ -z "$__r__rerun_preflight" ]] || return "$__r__rerun_preflight"

  janitor_attempt_may_be_replaced "${run_id}" "${attempt_started}" "${context}" || return 1

  local __r__rerun_build_plan=''
  _rerun_build_plan
  [[ -z "$__r__rerun_build_plan" ]] || return "$__r__rerun_build_plan"

  local __r__rerun_head_still_quiet=''
  _rerun_head_still_quiet
  [[ -z "$__r__rerun_head_still_quiet" ]] || return "$__r__rerun_head_still_quiet"
  local __r__rerun_pr_unchanged=''
  _rerun_pr_unchanged
  [[ -z "$__r__rerun_pr_unchanged" ]] || return "$__r__rerun_pr_unchanged"
  janitor_submit_job_rerun "${run_id}" "${expected_attempt}" "${plan}" "${context}"
}





# janitor_exact_job_plan <run_id> <run_workflow_path> <revisions>
# — the rerun oracle's token on stdout (see scripts/ci_janitor_rerun_plan.py).
#   Returns 1, diagnostic on stderr, only when a probe it needs failed: a
#   workflow revision's text or the run's job listing. `filter=all` lists every
#   attempt, so a job not re-run by a later attempt still shows its result.
#   CI_JANITOR_RERUN_SPARE_JOBS (space-separated job keys, default
#   `agent-review`) names jobs whose SUCCEEDED result the plan avoids re-running.
janitor_exact_job_plan() {
  local run_id="$1" workflow_path="$2" revisions="$3" revision file jobs token rc=0
  local files=() args=() spare
  _plan_fetch_revisions
  for spare in ${CI_JANITOR_RERUN_SPARE_JOBS-agent-review}; do
    args+=(--spare "${spare}")
  done
  [[ -z "${JANITOR_RERUN_KEEP:-}" ]] || args+=(--keep "${JANITOR_RERUN_KEEP}")
  if [[ "${rc}" -eq 0 ]] && ! jobs="$(gh_api_slurp_jq "${probe_err}" \
      '[.[].jobs[] | {id, name, conclusion, run_attempt}]' \
      "repos/${REPO}/actions/runs/${run_id}/jobs?filter=all&per_page=100")"; then
    echo "ci-janitor: job listing FAILED for run ${run_id}: $(tr '\n' ' ' < "${probe_err}")" >&2
    rc=1
  fi
  if [[ "${rc}" -eq 0 ]] && ! token="$(python3 "${SWEEPS_DIR}/ci_janitor_rerun_plan.py" \
      "${args[@]}" <<< "${jobs}")"; then
    echo "ci-janitor: the rerun-plan oracle FAILED for run ${run_id} (its diagnostic is above)" >&2
    rc=1
  fi
  rm -f ${files[@]+"${files[@]}"}
  [[ "${rc}" -eq 0 ]] && printf '%s' "${token}"
  return "${rc}"
}


# janitor_plan_is_actionable <run_id> <context> <plan>
# — 0 for a `job|` plan. For `none|`/`refuse|` it says, by name, why nothing is
#   rerun and returns 1 — the run is REPORTED and left alone, never widened into
#   a `--failed` or whole-workflow rerun. An unknown verdict is FATAL.
janitor_plan_is_actionable() {
  local run_id="$1" context="$2" plan="$3"
  case "${plan%%|*}" in
    job) return 0 ;;
    none|refuse)
      echo "ci-janitor: NOT rerunning run ${run_id} (${context}) — ${plan#*|}. The janitor re-runs ONLY one exact job (gh run rerun --job <job-database-id> --repo ${REPO}); rerun the named job(s) that way by hand once whatever cancelled them is understood." >&2
      return 1 ;;
    *)
      printf 'ci-janitor: FATAL: the rerun-plan oracle returned %q for run %s (%s) — explicit dispatch only\n' \
        "${plan}" "${run_id}" "${context}" >&2
      exit 1 ;;
  esac
}

# janitor_submit_job_rerun <run_id> <expected_attempt> <plan> <context>
# — submit `gh run rerun --job <id>` for a `job|<id>|<key>|<why>` plan.
#   0 = submitted (or simulated under DRY_RUN); 1 = a concurrent layer moved the
#   run first (proven by a re-fetch); anything else is FATAL, as before.
janitor_submit_job_rerun() {
  local run_id="$1" expected_attempt="$2" plan="$3" context="$4"
  local rest job_id job_key why rerun_err
  rest="${plan#job|}"
  job_id="${rest%%|*}"; rest="${rest#*|}"
  job_key="${rest%%|*}"; why="${rest#*|}"
  if [[ ! "${job_id}" =~ ^[1-9][0-9]*$ ]]; then
    printf 'ci-janitor: FATAL: rerun plan for run %s names the unusable job id %q\n' "${run_id}" "${job_id}" >&2
    exit 1
  fi
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY-RUN: would rerun job ${job_id} (${job_key}) of cancelled run ${run_id} attempt ${expected_attempt} (${context}) — ${why}"
    return 0
  fi
  echo "rerun: job ${job_id} (${job_key}) of cancelled run ${run_id} (${context}) — ${why}"
  rerun_err="$(mktemp)"
  if gh run rerun --job "${job_id}" --repo "${REPO}" > /dev/null 2>"${rerun_err}"; then
    rm -f "${rerun_err}"
    return 0
  fi
  janitor_rerun_refusal_was_a_race "${run_id}" "${expected_attempt}" "job ${job_id}" "${context}" "${rerun_err}"
  rm -f "${rerun_err}"
  return 1
}

# janitor_rerun_refusal_was_a_race <run_id> <expected_attempt> <what> <context> <err_file>
# — after a refused rerun submission: return 0 when a concurrent layer provably
#   moved the run first (the benign race); otherwise the refusal is REAL and this
#   exits FATAL naming GitHub's own words. There is no second, wider attempt.
janitor_rerun_refusal_was_a_race() {
  local run_id="$1" expected_attempt="$2" what="$3" context="$4" rerun_err="$5"
  local after after_attempt after_status after_conclusion
  if ! after="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
      --jq '"\(.run_attempt // 1)|\(.status)|\(.conclusion // "null")"' 2>>"${rerun_err}")"; then
    echo "ci-janitor: rerun of ${what} FAILED for run ${run_id} (${context}) and post-failure re-fetch ALSO failed: $(tr '\n' ' ' < "${rerun_err}")" >&2
    exit 1
  fi
  IFS='|' read -r after_attempt after_status after_conclusion <<< "${after}"
  if [[ "${after_attempt}" != "${expected_attempt}" || "${after_status}" == "queued" || "${after_status}" == "in_progress" ]]; then
    echo "no-op: run ${run_id} (${context}) moved to attempt=${after_attempt} status=${after_status} conclusion=${after_conclusion}; concurrent janitor layer beat this rerun"
    return 0
  fi
  echo "ci-janitor: rerun of ${what} FAILED for run ${run_id} (${context}); run remains attempt=${after_attempt} status=${after_status} conclusion=${after_conclusion}: $(tr '\n' ' ' < "${rerun_err}")" >&2
  exit 1
}

# Parse an ISO-8601 "...Z" UTC timestamp (GitHub's committer.date / run
# updated_at) to epoch seconds, tz-ROBUSTLY. The launchd host-fallback layer
# runs in the host's LOCAL timezone (this pool's Mac is Europe/Paris, UTC+2),
# and a bare `date -j -f "%Y-%m-%dT%H:%M:%SZ"` parses the Z-suffixed UTC string
# as LOCAL wall-clock — skewing every age by the host offset (observed: a fresh
# timestamp read as 7200s old). Forcing UTC (-u) on BOTH the BSD (macOS) and GNU
# (Linux CI) branches makes the age exact regardless of host tz. `date +%s`
# (current epoch) is already tz-independent and needs no flag.
utc_epoch_of() {
  local epoch bsd_err gnu_err
  bsd_err="$(mktemp)"
  gnu_err="$(mktemp)"
  # Fast path unchanged: the BSD parser (primary on the macOS CI host) succeeds.
  if epoch="$(date -u -j -f "%Y-%m-%dT%H:%M:%SZ" "$1" +%s 2>"${bsd_err}")"; then
    rm -f "${bsd_err}" "${gnu_err}"
    printf '%s\n' "${epoch}"
    return 0
  fi
  # BSD parse failed; try the GNU (-d) form for the Linux CI backend.
  if epoch="$(date -u -d "$1" +%s 2>"${gnu_err}")"; then
    rm -f "${bsd_err}" "${gnu_err}"
    printf '%s\n' "${epoch}"
    return 0
  fi
  # BOTH backends failed. Surface BOTH stderr so the cause is diagnosable
  # regardless of platform: on macOS the BSD -j -f stderr is the real parse
  # reason (GNU -d does not exist there); on Linux the GNU -d stderr is the real
  # reason (BSD -j -f is an illegal option there). Reporting only one buries the
  # true cause on the other backend.
  printf 'ci-janitor: cannot parse UTC timestamp %q (BSD date -j -f: %s | GNU date -d: %s)\n' \
    "$1" "$(tr '\n' ' ' < "${bsd_err}")" "$(tr '\n' ' ' < "${gnu_err}")" >&2
  rm -f "${bsd_err}" "${gnu_err}"
  return 1
}

# Environment overrides are operator input, so malformed/zero values must not
# crash the janitor under `set -e` or silently disable the circuit-breaker.
# Return the positive integer verbatim, otherwise warn and use the safe default.
#
# The OPTIONAL 4th argument ``max_digits`` additionally bounds MAGNITUDE, for the
# callers that feed the result STRAIGHT into signed bash arithmetic with no
# further check of their own. Shape alone does not protect them: a leading zero
# is already rejected (bash would read it as OCTAL), but "positive decimal" says
# nothing about SIZE, and a value past 2^63-1 WRAPS NEGATIVE — verified on
# /bin/bash 3.2.57, the macOS system shell this runs under. With
# CI_JANITOR_SLOT_LEAK_SECONDS=9223372036854775808 the sweep-5 persistence test
# ``slot_held -lt slot_leak_seconds`` compares against -9223372036854775808, so a
# runner's very FIRST zero-second observation already reads as past the leak line
# and is handed to the host layer for a listener restart: a typo in a knob whose
# only job is to DELAY a reclaim would instead remove the delay entirely. The
# check stays purely TEXTUAL (digit COUNT), so an out-of-range value is never
# itself evaluated as an integer.
#
# Callers that OMIT ``max_digits`` are unchanged, deliberately: they carry their
# own downstream bound and it is stricter than a fallback. derive_job_stale_seconds
# REFUSES an out-of-fleet-bound grace outright, and that hard failure must not
# soften into a silent substitution here.
positive_int_or_default() {
  local knob_name="$1"
  local raw_value="$2"
  local default_value="$3"
  local max_digits="${4:-}"
  local positive_re='^[1-9][0-9]*$'
  if [[ "${raw_value}" =~ ${positive_re} ]]; then
    if [[ -z "${max_digits}" || "${#raw_value}" -le "${max_digits}" ]]; then
      printf '%s\n' "${raw_value}"
      return 0
    fi
    printf 'ci-janitor: %s=%q is a positive integer but exceeds %s digits; a wider value wraps NEGATIVE in signed bash arithmetic and would read as a threshold ALREADY passed, so using safe default %s\n' \
      "${knob_name}" "${raw_value}" "${max_digits}" "${default_value}" >&2
    printf '%s\n' "${default_value}"
    return 0
  fi
  printf 'ci-janitor: invalid %s=%q; using safe default %s\n' \
    "${knob_name}" "${raw_value}" "${default_value}" >&2
  printf '%s\n' "${default_value}"
}

# Convert an operator-supplied minute count without letting Bash signed
# arithmetic wrap. Python performs the bound check before multiplication; an
# out-of-range override gets the safe default and a loud diagnostic.
minutes_to_seconds_or_default() {
  python3 -I - "$1" "$2" "$3" <<'PY'
import sys

name, raw, default_raw = sys.argv[1:]
default = int(default_raw)
maximum_minutes = ((1 << 63) - 1) // 60
try:
    value = int(raw)
except ValueError:
    value = 0
if value <= 0 or value > maximum_minutes:
    print(
        f"ci-janitor: {name}={raw!r} exceeds safe minute range; "
        f"using safe default {default}",
        file=sys.stderr,
    )
    value = default
print(value * 60)
PY
}

# A pull_request run's ``head_sha`` is the immutable event head, but GitHub
# rewrites the nested ``pull_requests`` association to the PR's latest head/base
# tuple. The CI workflow therefore serializes its trigger-time base/head tuple
# into ``run-name``. GitHub stores that display title on the run, so later pushes
# or base advances cannot rewrite the revisions used here. Return both event
# parents: the caller parses each workflow and uses the larger stale line. An
# automatic merge cannot invent a timeout literal absent from both parents, so
# this is conservative (possibly later), never an early cancellation. A legacy
# or malformed title makes destructive timeout inference indeterminate and
# therefore fails closed.
resolve_run_workflow_revisions() {
  local run_id="$1" run_event="$2" run_head_sha="$3" run_display_title="$4"
  local title_pattern
  title_pattern='^hstack-pr-event-v1[[:space:]]pr=([1-9][0-9]*)[[:space:]]base=([0-9a-f]{40})[[:space:]]head=([0-9a-f]{40})$'

  if [[ ! "${run_head_sha}" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'ci-janitor: FATAL: run %s has malformed head_sha %q\n' \
      "${run_id}" "${run_head_sha}" >&2
    return 1
  fi
  if [[ "${run_event}" != "pull_request" ]]; then
    printf '%s\n' "${run_head_sha}"
    return 0
  fi
  if [[ ! "${run_display_title}" =~ ${title_pattern} ]]; then
    printf 'ci-janitor: FATAL: pull_request run %s has no valid immutable event revision title (expected hstack-pr-event-v1 pr=<number> base=<sha> head=<sha>, got %q)\n' \
      "${run_id}" "${run_display_title}" >&2
    return 1
  fi
  local event_pr_number="${BASH_REMATCH[1]}"
  local event_base_sha="${BASH_REMATCH[2]}"
  local event_head_sha="${BASH_REMATCH[3]}"
  if [[ "${event_head_sha}" != "${run_head_sha}" ]]; then
    printf 'ci-janitor: FATAL: pull_request run %s immutable title head does not match Actions head_sha (pr=%s title_head=%s run_head=%s)\n' \
      "${run_id}" "${event_pr_number}" "${event_head_sha}" "${run_head_sha}" >&2
    return 1
  fi
  printf '%s %s\n' "${event_base_sha}" "${event_head_sha}"
}
