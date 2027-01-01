# shellcheck shell=bash
# ci-janitor-sweeps.sh part: the one-hour bound of a dead-runner stale line, and the jobs a repository lets past it.
# Sourced by ci-janitor-sweeps.sh right after the stale-budget part; it runs in that shell. Not executable on its own.

# `ci_janitor_long_jobs` of .hstack.yaml as `hstack sync` renders it beside this file: {workflow file: {job key: the
# minutes it may take}}. Without the file no job is let past the bound.
JANITOR_LONG_JOBS_FILE="${SWEEPS_DIR}/ci_janitor_long_jobs.json"
[[ -f "${JANITOR_LONG_JOBS_FILE}" ]] || JANITOR_LONG_JOBS_FILE=""

# Split out of derive_job_stale_seconds for the size cap (#1489): its Python program that turns the measured
# timeouts and the grace into a dead-runner threshold, loaded once here. The fleet's one hour binds every job the
# long-job list does not cover; with every job covered it still binds the grace.
IFS= read -r -d '' JANITOR_STALE_SECONDS_PY <<'PY' || [[ -n "${JANITOR_STALE_SECONDS_PY}" ]]
import re
import sys

measured, grace_raw = sys.argv[1:]
longest_raw, unlisted_raw, job = measured.split(" ", 2)
if not re.fullmatch(r"[1-9][0-9]*", longest_raw) or not re.fullmatch(
    r"[1-9][0-9]*", grace_raw
):
    print("timeout and grace must be positive decimal integers", file=sys.stderr)
    raise SystemExit(1)
unlisted = int(unlisted_raw)
grace = int(grace_raw)
bounded = max(unlisted, 1) * 60 + grace
if bounded > 3600:
    print(
        "derived dead-runner threshold "
        f"{bounded}s exceeds the canonical fleet bound of 3600s "
        f"(max timeout {unlisted}m of job {job!r} + grace {grace}s); a job that must run "
        "longer is named, with its minutes, in ci_janitor_long_jobs of .hstack.yaml",
        file=sys.stderr,
    )
    raise SystemExit(1)
print(int(longest_raw) * 60 + grace)
PY

# janitor_check_long_jobs
# — every entry of the list must still be needed by the workflow file of THIS checkout. A job that is gone or short
#   again leaves an exception nobody looks at, and the next long job of that name would pass on it. Named and
#   recorded: every sweep still runs and the tick exits non-zero at its end.
janitor_check_long_jobs() {
  [[ -n "${JANITOR_LONG_JOBS_FILE}" ]] || return 0
  local grace workflows workflow path unneeded root="${SWEEPS_DIR%/*}"
  grace="$(positive_int_or_default CI_JANITOR_JOB_STALE_GRACE_SECONDS "${CI_JANITOR_JOB_STALE_GRACE_SECONDS:-900}" 900)"
  if ! workflows="$(jq -rs 'if length == 1 and (.[0] | type) == "object" then .[0] | keys[] else error("not one JSON object") end' \
      "${JANITOR_LONG_JOBS_FILE}")"; then
    echo "ci-janitor: ${JANITOR_LONG_JOBS_FILE} is unreadable (cause on the line above): run hstack sync" >&2
    janitor_record long-jobs failed unclassified
    return 0
  fi
  for workflow in ${workflows}; do
    path="${root}/.github/workflows/${workflow}"
    if ! unneeded="$(python3 -I -c "${JANITOR_WORKFLOW_TIMEOUTS_PY}" "${path}" "${workflow}" "${REPO}" "" "${root}" \
        "${JANITOR_LONG_JOBS_FILE}" "${grace}")"; then
      echo "ci-janitor: ci_janitor_long_jobs names ${workflow}, and ${path} cannot be judged (cause on the line above)" >&2
      janitor_record long-jobs failed unclassified
    elif [[ -n "${unneeded}" ]]; then
      echo "ci-janitor: ci_janitor_long_jobs of .hstack.yaml lets ${unneeded//$'\n'/, } of ${workflow} past the one-hour bound, and ${path} has no such job or its timeout-minutes fit the bound: take the entry out and run hstack sync" >&2
      janitor_record long-jobs failed unclassified
    fi
  done
}

janitor_check_long_jobs
