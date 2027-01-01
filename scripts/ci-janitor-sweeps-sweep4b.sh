# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 13 of 15: sweep 4b: zombie runs nothing inside can move again.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

janitor_outcome_summary hung

# ── 4b. ZOMBIE runs — a live run nothing inside can ever move again ─────────
# Sweep 4 needs an in_progress job past its runner-enforced cap. A ZOMBIE has no
# in_progress job at all — exactly the row sweep 4 calls "alive: between jobs /
# queued under saturation" and skips on every tick — yet GitHub still reports
# the run live, so it keeps its concurrency slot and the run on the current head
# waits behind it with zero jobs. Two measured shapes, one root (the donor
# repository's incidents, decided by scripts/ci_janitor_zombie_run.py):
#   * STRANDED — every job terminal and the run never closes;
#   * WEDGED   — a job queued forever behind CANCELLED siblings while an idle
#                runner carrying its labels sits free.
# The oracle is PURE and unit-tested; what it guarantees is re-stated because
# this sweep cancels runs: a run with NO jobs is the VICTIM shape (legitimately
# queued behind the held slot) and is never reaped; a WEDGE needs the same job
# state beside a measured idle runner in TWO observations, spaced apart (the
# witness file below); the wedge idle line is THIS run's own sweep-4 stale
# line, so the two sweeps can never disagree about how long a job may sit.
#
# The cancel goes through janitor_cancel_run with held="held" (readback, then
# force-cancel while the run is still live) — the recovery both incidents needed
# by hand. Making the run TERMINAL is all this sweep does; sweep 2 reruns the
# newest cancelled exact-head run on the NEXT tick, so the cancel lands before
# any rerun is attempted.
#
# A per-run fault (a jobs probe, the oracle, the pre-cancel revalidation) is
# counted in probe_indeterminate and the NEXT run is still swept, so one bad row
# can neither hide a zombie behind it nor skip sweep 5; the tick reds at the end.

# zombie_runner_listing — `ok|<json array of {status,busy,labels}>`, `off|<why>`
# or `failed|<why>`. ALWAYS returns 0 (stdout-token contract). The roster needs
# Administration: read, like sweep 5; a consumer that declared sweep 5 off
# (CI_JANITOR_SLOT_LEAK_DISABLED) has declared the roster unreadable, so it is
# not probed. The gh EXIT and the body's SHAPE are both proven before anything
# iterates it: a 403 body is not an array of pages.
#   CI_JANITOR_RUNNER_PROBE_TOKEN (optional): a token with Administration: read,
# used for this ONE read. A workflow's own GITHUB_TOKEN can never hold that
# permission, and nothing else here needs it.
zombie_runner_listing() {
  local raw err
  if [[ -n "${CI_JANITOR_SLOT_LEAK_DISABLED:-}" ]]; then
    printf 'off|CI_JANITOR_SLOT_LEAK_DISABLED declares the runner roster unreadable for this token'
    return 0
  fi
  err="$(mktemp)"
  if ! raw="$(GH_TOKEN="${CI_JANITOR_RUNNER_PROBE_TOKEN:-${GH_TOKEN:-}}" \
      gh api "repos/${REPO}/actions/runners?per_page=100" --paginate --slurp 2>"${err}")"; then
    printf 'failed|GET repos/%s/actions/runners failed (it needs the Administration: read permission; grant it, give a token that holds it as CI_JANITOR_RUNNER_PROBE_TOKEN, or set CI_JANITOR_SLOT_LEAK_DISABLED to declare the roster unreadable): %s' \
      "${REPO}" "$(tr '\n' ' ' < "${err}")"
    rm -f "${err}"
    return 0
  fi
  if ! raw="$(jq -c 'if type == "array" and all(.[]; type == "object" and (.runners | type) == "array")
      then [.[].runners[] | {status, busy, labels}] else error("not an array of pages carrying a runners array") end' \
      <<< "${raw}" 2>"${err}")"; then
    printf 'failed|the runner listing has an unexpected shape: %s' "$(tr '\n' ' ' < "${err}")"
    rm -f "${err}"
    return 0
  fi
  rm -f "${err}"
  printf 'ok|%s' "${raw}"
}

# zombie_witness_dir_usable <dir> — 0 when <dir> may hold witness files (created
# here when absent). A witness is a file the oracle WRITES, so the directory must
# be a real directory this user owns: through a symlink, or in a directory
# somebody else controls, a planted run-<id>.json link would redirect that write.
# Refusing costs WEDGED confirmation for the tick (said loudly by the caller),
# never a wrong reap — an absent witness can only ever read as a first sighting.
zombie_witness_dir_usable() {
  local dir="$1" mkdir_err
  if [[ -L "${dir}" ]]; then
    printf 'ci-janitor: sweep-4b witness directory %s is a SYMLINK — refusing to write through it; point CI_JANITOR_WITNESS_DIR at a real directory owned by the user this tick runs as\n' "${dir}" >&2
    return 1
  fi
  if [[ -e "${dir}" && ! -d "${dir}" ]]; then
    printf 'ci-janitor: sweep-4b witness path %s exists but is NOT a directory\n' "${dir}" >&2
    return 1
  fi
  if [[ ! -e "${dir}" ]] && ! mkdir_err="$({ mkdir -p "${dir}" && chmod 700 "${dir}"; } 2>&1)"; then
    printf 'ci-janitor: sweep-4b cannot create the witness directory %s: %s\n' \
      "${dir}" "$(printf '%s' "${mkdir_err}" | tr '\n' ' ')" >&2
    return 1
  fi
  if [[ ! -O "${dir}" ]]; then
    printf 'ci-janitor: sweep-4b witness directory %s is NOT owned by the user this tick runs as — refusing to write into it\n' "${dir}" >&2
    return 1
  fi
}

# zombie_row_payload <run_started_at> <jobs_json> <runners_state>
# — the oracle's stdin. The runners key is OMITTED unless the listing was
#   proven (`ok|`): "I could not look" must stay distinct from "I looked and the
#   pool was full" — the first leaves a wedge unprovable (never reaped), the
#   second is a capacity wait.
zombie_row_payload() {
  local started="$1" jobs="$2" runners_state="$3"
  case "${runners_state}" in
    "ok|"*)
      jq -nc --arg started "${started}" --argjson jobs "${jobs}" --argjson runners "${runners_state#ok|}" \
        '{run: {status: "in_progress", run_started_at: $started}, jobs: $jobs, runners: $runners}' ;;
    *)
      jq -nc --arg started "${started}" --argjson jobs "${jobs}" \
        '{run: {status: "in_progress", run_started_at: $started}, jobs: $jobs}' ;;
  esac
}

# zombie_decide <payload> <now_epoch> <wedge_idle_seconds> <witness_file|"">
# — the oracle's `<verdict>|<why>` token. Non-zero only when the oracle PROCESS
#   failed (its own stderr says why); every decidable case exits 0 with a token.
#   An empty <witness_file> (DRY_RUN, or an unusable directory) leaves the WEDGE
#   arm unconfirmable, which is the fail-safe direction.
zombie_decide() {
  local payload="$1" now="$2" wedge_idle="$3" witness_file="$4"
  local args=(--now-epoch "${now}" --settle-grace-seconds "${zombie_settle_seconds}"
    --wedge-idle-seconds "${wedge_idle}" --witness-window-seconds "${zombie_witness_seconds}")
  if [[ -n "${witness_file}" ]]; then
    args+=(--witness-file "${witness_file}")
  fi
  python3 "${SWEEPS_DIR}/ci_janitor_zombie_run.py" "${args[@]}" <<< "${payload}"
}

# zombie_still_same_attempt <run_id> <attempt> <judged_jobs> — 0 while the run is
# still the exact non-completed attempt the oracle judged, every job included (a
# queued job that STARTS changes neither attempt nor status, as in sweep 4); 1
# when it moved (a rerun, a close, a job); 2 when a re-read itself failed.
zombie_still_same_attempt() {
  local run_id="$1" attempt="$2" judged_jobs="$3" state jobs
  if ! state="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
      --jq '"\(.run_attempt) \(.status)"' 2>"${probe_err}")"; then
    return 2
  fi
  if [[ "${state%% *}" != "${attempt}" || "${state##* }" == "completed" ]]; then
    echo "skip: sweep-4b run ${run_id} changed since it was judged (attempt ${attempt} -> ${state%% *}, status ${state##* }) — NOT cancelling"
    return 1
  fi
  if ! jobs="$(gh_api_slurp_jq "${probe_err}" "${ZOMBIE_JOBS_JQ}" \
      "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
    return 2
  fi
  if [[ "${jobs}" != "${judged_jobs}" ]]; then
    echo "skip: sweep-4b run ${run_id} has a job that moved since it was judged — NOT cancelling a run that is alive"
    return 1
  fi
}

# zombie_prune_witnesses <dir> <live_ids> — drop the witness of every run no
# longer in the live listing: it can never be confirmed again, and keeping it
# would grow the directory by one file per run forever. Only plain
# run-<digits>.json files are touched; anything else in the directory is left.
zombie_prune_witnesses() {
  local dir="$1" live="$2" file id rm_err
  for file in "${dir}"/run-*.json; do
    [[ -f "${file}" && ! -L "${file}" ]] || continue
    id="${file##*/run-}"
    id="${id%.json}"
    [[ "${id}" =~ ^[0-9]+$ ]] || continue
    case "${live}" in *" ${id} "*) continue ;; esac
    if ! rm_err="$(rm -f "${file}" 2>&1)"; then
      printf 'ci-janitor: sweep-4b could not drop the stale witness %s: %s\n' \
        "${file}" "$(printf '%s' "${rm_err}" | tr '\n' ' ')" >&2
    fi
  done
}

zombie_reaped=0
# The job rows the oracle reads; sorted, because GitHub promises no job order and a reorder is not movement.
ZOMBIE_JOBS_JQ='[.[].jobs[] | {status, conclusion, started_at, completed_at, labels}] | sort'
zombie_settle_seconds="$(positive_int_or_default CI_JANITOR_ZOMBIE_SETTLE_SECONDS \
  "${CI_JANITOR_ZOMBIE_SETTLE_SECONDS:-300}" 300 18)"
zombie_witness_seconds="$(positive_int_or_default CI_JANITOR_ZOMBIE_WITNESS_SECONDS \
  "${CI_JANITOR_ZOMBIE_WITNESS_SECONDS:-900}" 900 18)"
zombie_witness_dir="${CI_JANITOR_WITNESS_DIR:-${TMPDIR:-/tmp}/ci-janitor-witness-${REPO//\//-}}"
zombie_now="$(date +%s)"
zombie_runners_state=""
zombie_witness_ok=0
zombie_live_ids=" "
zombie_rows=""
while IFS=$'\t' read -r run_id run_name run_workflow_path run_event run_head_sha \
    run_display_title run_started run_attempt; do
  [[ -z "${run_id}" ]] && continue
  zombie_live_ids+="${run_id} "
  case "${janitor_cancelled_ids}" in *" ${run_id} "*) continue ;; esac
  # Only rows sweep 4 derived a stale line for; utc_epoch_of already parsed
  # this start there (a malformed one is skipped there, so never reaches here).
  case "${zombie_stale_lines}" in *" ${run_id}="*) ;; *) continue ;; esac
  started_epoch="$(utc_epoch_of "${run_started}")"
  if [[ $(( zombie_now - started_epoch )) -ge "${zombie_settle_seconds}" ]]; then
    zombie_rows+="${run_id}"$'\t'"${run_name}"$'\t'"${run_started}"$'\t'"${run_attempt}"$'\n'
  fi
done <<< "${inprog}"
if [[ -n "${zombie_rows}" ]]; then
  zombie_runners_state="$(zombie_runner_listing)"
  case "${zombie_runners_state%%|*}" in
    ok) ;;
    off)
      echo "ci-janitor: sweep-4b WEDGED detection is OFF this tick — ${zombie_runners_state#off|}; STRANDED runs are still reaped (they need no pool reading)" ;;
    failed)
      echo "ci-janitor: sweep-4b runner listing FAILED — ${zombie_runners_state#failed|}; WEDGED detection is OFF this tick (STRANDED runs are still reaped) and the tick reds at the end" >&2
      probe_indeterminate=$((probe_indeterminate + 1)) ;;
    *)
      printf 'ci-janitor: FATAL: zombie_runner_listing returned an unknown token %q\n' "${zombie_runners_state}" >&2
      exit 1 ;;
  esac
  if [[ -n "${DRY_RUN}" ]]; then
    echo "ci-janitor: sweep-4b DRY RUN — no witness is read or written, so a WEDGE can never be confirmed this tick"
  elif zombie_witness_dir_usable "${zombie_witness_dir}"; then
    zombie_witness_ok=1
  else
    echo "ci-janitor: sweep-4b WEDGED confirmation is OFF this tick (witness directory refused above); the tick reds at the end" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
  fi
fi
while IFS=$'\t' read -r run_id run_name run_started run_attempt; do
  [[ -z "${run_id}" ]] && continue
  zombie_stale="${zombie_stale_lines#* "${run_id}"=}"
  zombie_stale="${zombie_stale%% *}"
  if ! zombie_jobs="$(gh_api_slurp_jq "${probe_err}" "${ZOMBIE_JOBS_JQ}" \
      "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
    echo "ci-janitor: sweep-4b jobs probe FAILED for ${run_name} run ${run_id}: $(tr '\n' ' ' < "${probe_err}") — not decided this tick; the next run still is" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  zombie_witness=""
  [[ "${zombie_witness_ok}" -eq 1 ]] && zombie_witness="${zombie_witness_dir}/run-${run_id}.json"
  if ! zombie_decision="$(zombie_decide "$(zombie_row_payload "${run_started}" "${zombie_jobs}" \
      "${zombie_runners_state}")" "${zombie_now}" "${zombie_stale}" "${zombie_witness}")"; then
    echo "ci-janitor: sweep-4b zombie oracle FAILED for ${run_name} run ${run_id} (its diagnostic is above) — not decided this tick" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  case "${zombie_decision}" in
    "alive|at least one job is in_progress"*) ;;
    "alive|"*) echo "alive: ${run_name} run ${run_id} — ${zombie_decision#alive|}" ;;
    "indeterminate|"*)
      echo "ci-janitor: sweep-4b decision INDETERMINATE for ${run_name} run ${run_id}: ${zombie_decision#indeterminate|} — NOT cancelling; unreadable job data never reads as a zombie" >&2
      probe_indeterminate=$((probe_indeterminate + 1)) ;;
    "reap|"*)
      zombie_same=0
      zombie_still_same_attempt "${run_id}" "${run_attempt}" "${zombie_jobs}" || zombie_same=$?
      if [[ "${zombie_same}" -eq 2 ]]; then
        echo "ci-janitor: sweep-4b pre-cancel revalidation FAILED for ${run_name} run ${run_id}: $(tr '\n' ' ' < "${probe_err}")" >&2
        probe_indeterminate=$((probe_indeterminate + 1))
      elif [[ "${zombie_same}" -eq 0 ]]; then
        echo "cancel: ZOMBIE ${run_name} run ${run_id} — ${zombie_decision#reap|}"
        if janitor_reap zombie "${run_id}" "sweep-4b zombie ${run_name} run: ${zombie_decision#reap|}" held \
            && [[ -z "${DRY_RUN}" ]]; then
          zombie_reaped=$((zombie_reaped + 1))
          janitor_cancelled_ids+="${run_id} "
        fi
      fi ;;
    *)
      printf 'ci-janitor: FATAL: the zombie oracle returned an unknown decision %q for run %s — explicit dispatch only\n' \
        "${zombie_decision}" "${run_id}" >&2
      exit 1 ;;
  esac
done <<< "${zombie_rows}"
if [[ -z "${DRY_RUN}" && -z "${zombie_rows}" && -d "${zombie_witness_dir}" ]] \
    && zombie_witness_dir_usable "${zombie_witness_dir}"; then
  zombie_witness_ok=1
fi
# Pruning reads the live listing as COMPLETE: a witness whose run is absent from
# it is deleted. After a failed listing that set is empty, so pruning would wipe
# every saved WEDGE witness on one transient 5xx and restart each confirmation
# window from zero. Nothing is pruned on a listing that was not read.
if [[ "${zombie_witness_ok}" -eq 1 && "${inprog_listing_read}" -eq 1 ]]; then
  zombie_prune_witnesses "${zombie_witness_dir}" "${zombie_live_ids}"
elif [[ "${inprog_listing_read}" -ne 1 ]]; then
  echo "ci-janitor: sweep-4b keeps every saved witness this tick — the in-progress listing was not read, so no run can be shown to have left it"
fi
janitor_outcome_summary zombie

# ── 5. LEAKED runner slots — busy runners with NO job assigned ──
# Sweeps 1-4 all reap RUNS. None of them reaps a SLOT. A self-hosted runner can
# keep its GitHub-side dispatch slot long after the job that claimed it is over,
# and while it does, the pool advertises capacity it cannot deliver.
#
# Measured 2026-07-27 on this repo: a dispatched run sat queued 15+ minutes
# while EVERY runner in the pool reported busy=true and status=offline at once,
# yet ZERO in-progress jobs were assigned to any of them. One of the workers own
# _diag/Worker_*.log had already recorded a terminal job result with its queues
# drained and its temp cleaned, and two of the held slots belonged to runs
# cancelled minutes earlier. The Actions broker certificate was valid and the
# host clock had no measurable skew, so this is NOT the known broker-cert/clock
# failure mode. A three-slot pool presented zero usable slots and nothing in the
# fleet noticed.
#
# DETECTION IS POSITIVE — never inferred from one flag:
#   * busy=true ALONE is the normal state of a runner doing its job.
#   * status=offline ALONE is NOT evidence: a runner mid-job transiently reports
#     offline while its jobs keep completing, so the offline flag NEVER
#     contributes to the verdict here. It is carried into the report as context
#     only, and a reap can never be reached from it.
#   * The leak is the CORRELATION: GitHub reports the runner busy while GitHub
#     ITSELF holds no non-completed job whose runner_id names that runner. Job
#     rows carry runner_id/runner_name; verified live 2026-07-27 against
#     repos/<REPO>/actions/runners and .../runs/<id>/jobs, where the three busy
#     runners each had exactly one in_progress job with a matching runner_id and
#     the runner whose jobs had all completed reported busy=false.
#
# PERSISTENCE — a slot legitimately reads unassigned for SECONDS around the
# accept-lease to job-row transition and the job-finish to busy-clear
# transition. The correlation must therefore hold for an unbroken
# CI_JANITOR_SLOT_LEAK_SECONDS before anything is requested, and any gap longer
# than CI_JANITOR_SLOT_STREAK_STALE_SECONDS (a missed tick, a daemon outage)
# restarts the streak, so a request only ever follows CONSECUTIVE observations.
#
# NEVER KILLS LIVE WORK — this layer issues no cancel, no kill and no runner
# deletion. It cannot: no GitHub API frees a slot, and an Actions token has no
# authority over a runner process. It records a reclaim REQUEST naming the
# runner, and the LOCAL host layer (host-janitor-tick.sh) performs the
# process-level remedy through the canonical runner-maintain.sh drain gate,
# which refuses outright while a Runner.Worker is alive.
#
# SCOPE is repos/<REPO>/actions/runners, the runners registered to THIS repo. An
# org-level pool is not listed there, so a consumer running on org runners finds
# no candidate at all (the fail-safe direction), and a runner shared with a
# sibling repo can never be judged busy-without-work from this repo runs alone.
slot_reclaimed=0
# Registered runners this sweep could NOT even track (unusable id or name). The
# roster scan is then PARTIAL, so slot_reclaimed=0 does not mean the pool is
# clean and the tick must not exit 0 — see the exit-code contract below.
slot_untrackable=0
# Both second knobs below are compared with `[[ x -lt y ]]` / `[[ x -gt y ]]` and
# have no downstream bound of their own, so they take the magnitude cap
# positive_int_or_default offers. 18 is the widest decimal digit count that
# cannot reach 2^63-1 (999999999999999999 < 9223372036854775807), past which the
# comparison operand wraps NEGATIVE and every threshold reads as already passed.
SLOT_KNOB_MAX_DIGITS=18
slot_leak_seconds="$(positive_int_or_default CI_JANITOR_SLOT_LEAK_SECONDS \
  "${CI_JANITOR_SLOT_LEAK_SECONDS:-900}" 900 "${SLOT_KNOB_MAX_DIGITS}")"
slot_streak_stale_seconds="$(positive_int_or_default CI_JANITOR_SLOT_STREAK_STALE_SECONDS \
  "${CI_JANITOR_SLOT_STREAK_STALE_SECONDS:-600}" 600 "${SLOT_KNOB_MAX_DIGITS}")"
# The bound on ONE host hand-off request. A request is dropped on PROOF that its
# episode ended and never on the absence of that proof (see the hand-off
# lifecycle below), so a request whose end is never observed — the runner is
# deregistered mid-episode, or the host layer stops consuming — would otherwise
# sit there forever. This is the explicit bound that stops it, and reaching it is
# a LOUD event naming the runner, the accrued age and the cap.
#
# A day is far above the 900s default leak window, so an episode that is still
# open is re-confirmed and re-stamped many times over long before the cap can
# bite: the cap only ever fires on a request nothing has re-confirmed AND nothing
# has proved over, which is exactly the never-observed-end case it exists for.
# It is deliberately NOT a knob: it is a backstop against an unobservable state,
# not a tuning surface, and a consumer that could shorten it could delete a live
# hand-off by configuration alone.
SLOT_RECLAIM_REQUEST_MAX_AGE_SECONDS=86400
# The cap must never come in BELOW the window the sweep needs to re-confirm an
# episode, or a consumer that widened CI_JANITOR_SLOT_LEAK_SECONDS past the cap
# would have every request expire before the sweep that would have re-stamped it
# could run — an under-reclaim manufactured out of the configuration. Two windows
# leaves room for the tick that re-opens the streak plus the one that re-confirms.
SLOT_RECLAIM_REQUEST_AGE_FLOOR_LEAK_WINDOWS=2
slot_request_max_age_seconds="${SLOT_RECLAIM_REQUEST_MAX_AGE_SECONDS}"
slot_request_age_floor_seconds=$(( slot_leak_seconds * SLOT_RECLAIM_REQUEST_AGE_FLOOR_LEAK_WINDOWS ))
if [[ "${slot_request_max_age_seconds}" -lt "${slot_request_age_floor_seconds}" ]]; then
  slot_request_max_age_seconds="${slot_request_age_floor_seconds}"
fi
slot_state_dir="${CI_JANITOR_SLOT_STATE_DIR:-${TMPDIR:-/tmp}/ci-janitor-slots-${REPO//\//-}}"
slot_streak_dir="${slot_state_dir}/streak"
slot_reclaim_dir="${slot_state_dir}/reclaim"
# The provenance marker: the file whose presence, and whose exact owner line,
# is what makes the directory above janitor state rather than merely a directory
# that looks like one. Named with a leading dot so it can never collide with a
# runner name (the roster scan rejects a leading dot as a state-file key), and it
# lives in the ROOT rather than in the hand-off child, so the reset glob over
# that child never sees it. The owner line names the script and the sweep, and
# the body adds the repo, the epoch of the claim and what lives underneath, so an
# operator finding the directory can tell what owns it; nothing in it is specific
# to a user, a host, a machine path or one repo.
slot_state_marker="${slot_state_dir}/.ci-janitor-slot-state"
SLOT_STATE_MARKER_OWNER="owner=ci-janitor-sweeps.sh sweep-5 (leaked runner slots)"
# Emitted after EVERY state-directory refusal below, which is why it is one
# string: the two refusal paths must never drift into saying different things
# about what the tick did and did not do.
SLOT_STATE_REFUSAL_TAIL="ci-janitor: sweep-5 REFUSES its state directory (named above) — no leak streak is read, written or cleared and no slot is handed to the host layer, so a leaked slot on this pool stays unreported until the directory is fixed"
slot_now="$(date +%s)"
if ! slot_job_evidence="$(mktemp)" || [[ -z "${slot_job_evidence}" ]]; then
  echo "ci-janitor: sweep-5 could not allocate its job-evidence scratch file (host disk or TMPDIR exhausted?) — a leaked slot cannot be evidenced, so this refuses rather than reporting a clean sweep" >&2
  exit 1
fi
# Extend the existing EXIT cleanup so an early exit below cannot strand it.
# SINGLE-quoted, exactly like the probe_err trap installed above, so the two
# names are read at EXIT time and no path value is ever pasted into shell text
# the shell will re-parse. A double-quoted trap embeds whatever mktemp returned
# into that text, and mktemp returns a path built from TMPDIR: a TMPDIR
# carrying a quote and a command separator would then be RUN with the janitor
# credentials when the trap fires, and a plain apostrophe in it breaks the
# cleanup outright. Deferring the expansion removes the whole class rather than
# quoting around it; both variables are assigned above and neither is ever
# reassigned, so the trap can only ever see the paths it is meant to remove.
trap 'rm -f "${probe_err}" "${slot_job_evidence}" "${JANITOR_LEDGER:-}" "${JANITOR_LEDGER:+${JANITOR_LEDGER}.floor}"' EXIT
