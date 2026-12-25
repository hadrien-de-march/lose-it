# shellcheck shell=bash
# ci-janitor-sweeps.sh, sweep 0: pytest partitions a finished job left running on this host.
# Sourced by ci-janitor-sweeps.sh at this point of the run; it runs in that shell: same variables,
# options and traps. Not executable on its own.
#
# Deliberately narrower than a kill by name: the exact argument the lane executor writes, no runner above the
# process, a minimum age and a completed owning run of this repository are ALL required, and one failed status
# probe signals nothing. A fault here is recorded and reds the tick at its end; the API sweeps below still run.

if [[ -n "${CI_JANITOR_ORPHAN_REAPER_DISABLED:-}" ]]; then
  echo "ci-janitor: sweep 0 (orphaned pytest partitions) NOT RUN: CI_JANITOR_ORPHAN_REAPER_DISABLED is set"
else
  orphan_reaper=(python3 "${SWEEPS_DIR}/reap_orphaned_ci_partitions.py" --repo "${REPO}"
    --min-age-seconds "${CI_JANITOR_ORPHAN_MIN_AGE_SECONDS:-1800}")
  if [[ -n "${DRY_RUN}" ]]; then
    orphan_reaper+=(--dry-run)
  fi
  if ! "${orphan_reaper[@]}"; then
    echo "ci-janitor: sweep 0 (orphaned pytest partitions) FAILED CLOSED: no unverified process was signalled (cause on the line above); recorded, the tick exits non-zero after every sweep has run" >&2
    janitor_record orphaned-partitions failed unclassified
  fi
  unset orphan_reaper
fi
