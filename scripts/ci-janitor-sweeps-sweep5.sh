# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 14 of 15: sweep 5: leaked runner slots, roster and streaks.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# Sweep 5 is the only sweep that reads the runner ROSTER, and that endpoint is
# gated on a permission the run-cancellation endpoints sweeps 1-4 use do not
# need: Administration: read. A token carrying only actions:write therefore 403s
# here on every tick, so the failure is classified rather than reported as a
# generic probe error, and the message names the permission, the endpoint and
# both remedies.
#
# DEGRADATION IS OPERATOR-DECLARED, NEVER INFERRED. Reading a 403 as "the
# consumer does not want this sweep" would turn a mis-scoped token into a silent
# clean-pool report, which is the exact hidden failure this sweep exists to
# remove: nothing distinguishes a pool with no leak from a pool nobody could
# look at. So a 403 reds the tick, and a consumer that will not grant the
# permission says so through CI_JANITOR_SLOT_LEAK_DISABLED, which announces on
# EVERY tick that a leaked slot is invisible. Sweeps 1-4 are unaffected either
# way: their reaping never depended on the roster.
slot_leak_disabled="${CI_JANITOR_SLOT_LEAK_DISABLED:-}"
if [[ -n "${slot_leak_disabled}" ]]; then
  echo "ci-janitor: sweep-5 NOT RUN: CI_JANITOR_SLOT_LEAK_DISABLED is set, so the runner roster of ${REPO} was never probed — a leaked runner slot on this pool is INVISIBLE to this tick, and the slot_reclaimed count below says nothing about whether the pool holds one; no sweep-5 state was touched either (its state directory was neither validated nor claimed, no leak streak was read or written, and no pending hand-off was cleared), so sweep-5 state cannot red this tick while it is off"
  slot_roster=""
elif ! slot_roster="$(gh api "repos/${REPO}/actions/runners?per_page=100" --paginate \
    --jq '.runners[] | [(.id|tostring), (.name // ""), (.status // ""), (.busy|tojson)] | @tsv' 2>"${probe_err}")"; then
  slot_roster_err="$(tr '\n' ' ' < "${probe_err}")"
  slot_roster_hint=""
  case "${slot_roster_err}" in
    *403* | *"Resource not accessible"* | *"Must have admin rights"* | *"admin rights"*)
      slot_roster_hint=" — this endpoint requires the Administration: read permission (fine-grained administration:read, classic scope repo), which a token carrying only actions:write does NOT have; grant it to the token this tick runs with, or set CI_JANITOR_SLOT_LEAK_DISABLED=1 to declare the leak sweep off and accept that a leaked slot goes unreported"
      ;;
  esac
  echo "ci-janitor: sweep-5 runner-roster probe FAILED for ${REPO} (GET repos/${REPO}/actions/runners): ${slot_roster_err}${slot_roster_hint}" >&2
  exit 1
fi
# TAB is IFS WHITESPACE, so ``IFS=$'\t' read`` folds a RUN of tabs into a SINGLE
# delimiter and drops every empty field between them. The --jq above emits
# ``(.name // "")`` and ``(.status // "")`` precisely so a roster row with an
# absent field still arrives with four columns, and tab-IFS destroys exactly
# that: an id/name/EMPTY-status/busy row arrives as THREE fields, so the busy
# literal lands in slot_status and slot_busy is left EMPTY. A BUSY runner then
# reads as idle, is exonerated in silence, and its leak stays invisible for as
# long as the field is absent — the one shape this sweep exists to remove.
# Retabbing the separators to US (0x1f), which is NOT IFS whitespace, makes every
# delimiter significant, so an empty field stays an empty field. Only separators
# are rewritten: @tsv escapes any tab INSIDE a value as the two characters \t.
slot_ids=(); slot_names=(); slot_statuses=(); slot_busy_flags=(); slot_busy_count=0
while IFS=$'\x1f' read -r slot_id slot_name slot_status slot_busy_json slot_extra; do
  # Only a wholly empty line is skipped (the trailing newline of the probe
  # output). A row with an EMPTY id is not blank, so it flows on to the
  # untrackable checks and is reported, never dropped without a word.
  [[ -z "${slot_id}${slot_name}${slot_status}${slot_busy_json}${slot_extra}" ]] && continue
  # More columns than the four the probe emits means this row does not have the
  # shape the correlation reads, so which value is the id, the name and the busy
  # flag is a guess. Guessing "idle" here would exonerate a runner that may be
  # holding a slot, so the row is declared untrackable and poisons the tick.
  if [[ -n "${slot_extra}" ]]; then
    echo "ci-janitor: sweep-5 CANNOT TRACK a registered runner: its roster row carries MORE than the four id/name/status/busy columns the probe emits (trailing $(printf '%s' "${slot_extra}" | tr -d '[:cntrl:]' | cut -c1-80)), so no column can be trusted to be the runner id or the busy flag" >&2
    slot_untrackable=$(( slot_untrackable + 1 ))
    continue
  fi
  # The two STRING columns are still @tsv-encoded, so they are decoded back to
  # what GitHub reported before anything is keyed off them: the name keys the
  # streak file and NAMES the hand-off, and the host layer matches that name
  # against the agentName in the runner config, which carries the original
  # spelling. Left doubly-escaped, a name holding a backslash reaches the host
  # layer as a name no registration has, so the leaked slot is never reclaimed.
  # An escape @tsv cannot emit means the row did not come through the transport
  # this parser inverts, so the row is untrackable rather than decoded by guess.
  if ! slot_tsv_decode "${slot_name}"; then
    echo "ci-janitor: sweep-5 CANNOT TRACK the registered runner carrying id $(printf '%s' "${slot_id}" | tr -d '[:cntrl:]' | cut -c1-40): its roster NAME carries an escape sequence the @tsv transport cannot emit ($(printf '%s' "${slot_name}" | tr -d '[:cntrl:]' | cut -c1-80)), so the name that would key its streak and name its hand-off is not the name GitHub reported" >&2
    slot_untrackable=$(( slot_untrackable + 1 ))
    continue
  fi
  slot_name="${slot_tsv_decoded}"
  if ! slot_tsv_decode "${slot_status}"; then
    echo "ci-janitor: sweep-5 CANNOT TRACK runner id $(printf '%s' "${slot_id}" | tr -d '[:cntrl:]' | cut -c1-40): its roster STATUS carries an escape sequence the @tsv transport cannot emit ($(printf '%s' "${slot_status}" | tr -d '[:cntrl:]' | cut -c1-80)), so the row did not arrive through the transport this parser inverts and no column on it can be trusted" >&2
    slot_untrackable=$(( slot_untrackable + 1 ))
    continue
  fi
  slot_status="${slot_tsv_decoded}"
  # The busy flag arrives as RAW JSON (tojson) so the CONSUMER decides what it
  # means. A producer-side ``if .busy then "busy" else "idle" end`` decides for
  # it and destroys the evidence: an absent key, an explicit null and a genuine
  # false all collapse onto "idle" — a runner whose state GitHub never reported
  # is exonerated in silence — while any non-boolean truthy value (a string, a
  # number, an object) collapses onto "busy". tojson keeps the two boolean
  # literals distinguishable from every impostor: a JSON string "true" arrives
  # quoted, null arrives as null, a number as digits. Only true and false are a
  # reading; everything else is a row this sweep cannot judge, and the fail-safe
  # verdict is NOT idle, because idle is the verdict that hides a held slot.
  case "${slot_busy_json}" in
    true) slot_busy="busy" ;;
    false) slot_busy="idle" ;;
    *)
      echo "ci-janitor: sweep-5 CANNOT TRACK runner id $(printf '%s' "${slot_id}" | tr -d '[:cntrl:]'): GitHub reported its busy flag as $(printf '%s' "${slot_busy_json}" | tr -d '[:cntrl:]' | cut -c1-40), not the JSON boolean true or false, so whether it holds a slot was never stated and reading it as idle would exonerate a runner that may be holding one" >&2
      slot_untrackable=$(( slot_untrackable + 1 ))
      continue
      ;;
  esac
  slot_ids+=("${slot_id}"); slot_names+=("${slot_name}")
  slot_statuses+=("${slot_status}"); slot_busy_flags+=("${slot_busy}")
  [[ "${slot_busy}" == "busy" ]] && slot_busy_count=$(( slot_busy_count + 1 ))
done <<< "${slot_roster//$'\t'/$'\x1f'}"

# The identity of the three state directories is PROVEN here, at the last point
# before which nothing has touched the disk. The hand-off reset below removes
# files and the streak helpers remove and write them, and a glob traverses a
# symlinked directory transparently, so a pre-existing symlink here would have an
# ordinary tick delete the contents of whatever directory it names. The check is
# on the DIRECTORIES rather than on the paths the glob returns, because no
# property of those paths distinguishes that case. It runs even under DRY_RUN,
# which writes nothing: an unsound state directory is a configuration fault the
# operator must see on the tick that reveals it, not one tick later.
#
# Soundness is the BELT: it proves the three paths are real, non-symlink
# directories this user owns. PROVENANCE is the guarantee, and it is checked
# straight afterwards on the root: a directory can satisfy every soundness test
# and still be an operator tree that was never janitor state, in which case the
# streak files this sweep deletes are not files this sweep wrote. Soundness runs
# first because it only ever calls stat, so the provenance refusal below is still
# reached before anything is read, written or deleted.
#
# The whole block is SKIPPED when the leak sweep is declared off, and so is every
# other state access below it: the knob announces that sweep 5 was NOT RUN, so
# sweep 5 must touch NO sweep-5 state at all — no directory validation, no marker
# claim, no streak read or write, no hand-off clear — and must not be able to
# fail the tick on state that is now irrelevant. Validating or claiming a
# directory the sweep has declared it will not use both contradicts the
# announcement and reds a tick over a sweep nobody asked to run; mutating it
# would additionally change state under an operator who was told nothing ran.
# Sweeps 1-4 keep their own state and are unaffected either way.
if [[ -z "${slot_leak_disabled}" ]]; then
  if ! slot_state_adopt_legacy "${CI_JANITOR_SLOT_STATE_LEGACY_DIR:-}" "${slot_state_dir}"; then
    echo "${SLOT_STATE_REFUSAL_TAIL}" >&2
    exit 1
  fi
  for slot_dir in "${slot_state_dir}" "${slot_streak_dir}" "${slot_reclaim_dir}"; do
    if ! slot_state_dir_is_sound "${slot_dir}"; then
      echo "${SLOT_STATE_REFUSAL_TAIL}" >&2
      exit 1
    fi
  done
  if ! slot_state_dir_is_ours "${slot_state_dir}" "${slot_state_marker}" \
      "${SLOT_STATE_MARKER_OWNER}" "${slot_now}"; then
    echo "${SLOT_STATE_REFUSAL_TAIL}" >&2
    exit 1
  fi
  slot_state_marker_refresh "${slot_state_marker}"
fi

# Build the set of runner ids GitHub currently has a non-completed job assigned
# to. The scan covers EVERY in-progress run in the repo regardless of workflow:
# a runner occupied by any workflow job is legitimately busy, so filtering by
# workflow path here would manufacture false leaks. Skipped entirely when no
# runner is busy — with no candidate there is nothing to exonerate.
slot_assigned_ids=" "
# Runners named by a job row this sweep could not read. Their assignment state is
# unknown in BOTH directions, so they are excluded from the verdict entirely
# rather than defaulted either way. Same space-delimited membership idiom.
slot_indeterminate_ids=" "
# Job rows this sweep could not attribute to ANY runner: GitHub stated no runner
# id on them, or stated something that is not one, WHILE reporting a status a job
# only reaches on a runner. A row whose status legitimately names no runner (a
# queued or undispatched-completed one) is not counted here whatever its id says,
# because it holds no slot either way. Such a row may well be the
# job occupying a slot, and nothing in it says whose, so the assignment set is
# INCOMPLETE for the tick. Candidacy here is reached by ELIMINATION — busy with
# no assignment found — and an incomplete assignment set makes that elimination
# unsound for every busy runner at once, which is why this is a tick-wide count
# and not an id-keyed set like the one above.
slot_unattributed_jobs=0
slot_run_count=0
if [[ "${slot_busy_count}" -gt 0 ]]; then
  if ! slot_active_runs="$(gh api "repos/${REPO}/actions/runs?status=in_progress&per_page=100" \
      --paginate --jq '.workflow_runs[] | (.id|tostring)' 2>"${probe_err}")"; then
    # Read once: the text logged is the text classified and the text recorded.
    if ! slot_diagnostic="$(cat "${probe_err}")"; then
      echo "ci-janitor: sweep-5 in-progress run probe FAILED for ${REPO}, and its diagnostic cannot be read" >&2
      exit 1
    fi
    echo "ci-janitor: sweep-5 in-progress run probe $(janitor_probe_outcome "${slot_diagnostic}") for ${REPO}: ${slot_diagnostic//$'\n'/ }" >&2
    janitor_is_count_race "${slot_diagnostic}" || exit 1
    # A settled count race: without the run list no busy runner can be judged
    # by elimination, so every busy runner is left untouched this tick (no
    # streak opened, extended or cleared) and the tick goes on.
    janitor_note_count_race slot-leak "sweep-5 in-progress run listing (every busy runner left untouched)" \
      "${slot_diagnostic}"
    for slot_index in "${!slot_ids[@]}"; do
      if [[ "${slot_busy_flags[${slot_index}]}" == "busy" ]]; then
        slot_indeterminate_ids+="${slot_ids[${slot_index}]} "
      fi
    done
    slot_active_runs=""
  fi
  while read -r slot_run_id; do
    [[ -z "${slot_run_id}" ]] && continue
    slot_run_count=$(( slot_run_count + 1 ))
    if ! slot_run_jobs="$(gh api "repos/${REPO}/actions/runs/${slot_run_id}/jobs?per_page=100" \
        --paginate --jq '.jobs[] | [(.runner_id|tojson), (.status|tojson), (.name // "")] | @tsv' 2>"${probe_err}")"; then
      echo "ci-janitor: sweep-5 job-assignment probe FAILED for run ${slot_run_id}: $(tr '\n' ' ' < "${probe_err}")" >&2
      exit 1
    fi
    # Same US retabbing as the roster parse above, and for the same reason: a
    # job row whose ``(.status // "")`` is empty would otherwise collapse and
    # shift the job NAME into the status column, so the evidence line would
    # report a job status that is really a job name.
    while IFS=$'\x1f' read -r slot_job_runner_json slot_job_status_json slot_job_name; do
      # Only a wholly empty line is skipped (the trailing newline of the probe
      # output); every row that carries anything at all is classified below.
      [[ -z "${slot_job_runner_json}${slot_job_status_json}${slot_job_name}" ]] && continue
      # The runner id follows the same consumer-decides rule as the status just
      # below, for the same reason. ``select((.runner_id // 0) > 0)`` used to
      # normalise a null or absent id to 0 and drop the row inside jq, BEFORE
      # the shell could see what state that job was in: the two facts "GitHub
      # says no runner is assigned" and "GitHub did not tell us the runner" both
      # arrived as the same silent omission. A RUNNING job whose runner was not
      # stated then left the assignment set looking complete while the job it
      # describes was occupying somebody, and candidacy here is reached by
      # ELIMINATION, so every busy runner read as unassigned and accrued a leak
      # streak it had not earned. tojson carries the value through raw and the
      # three cases are separated here: a usable id, a STATED absence, and a
      # value that states nothing usable at all.
      slot_job_runner=""
      slot_job_id_unusable=""
      case "${slot_job_runner_json}" in
        null) ;;
        *)
          if [[ "${slot_job_runner_json}" =~ ^${SLOT_RUNNER_ID_RE}$ ]]; then
            slot_job_runner="${slot_job_runner_json}"
          else
            # NOT reported here. Whether an unusable id is a data fault or the
            # ordinary shape of an undispatched job is decided by the job STATUS,
            # and the one place that knows which statuses legitimately name no
            # runner is the stated-absence gate just below. Reporting at this
            # point consulted the id alone, and 0 is precisely the value the
            # jobs API states on a job it has not put on a runner: a perfectly
            # ordinary QUEUED row then reddened the tick and blocked every
            # hand-off for as long as anything was queued. So the finding is
            # only recorded, and the status gate below decides — one status set,
            # no second copy of it here.
            slot_job_id_unusable=1
          fi
          ;;
      esac
      if [[ -z "${slot_job_runner}" ]]; then
        # A stated absence — a null, or the 0 the API states for the same thing —
        # is the NORMAL shape for a job GitHub has not dispatched yet, and for
        # one that finished without ever being dispatched: neither holds a slot,
        # so neither says anything about any runner and the row is dropped
        # exactly as before. A job in any OTHER state is on a runner by
        # definition, so an absent or unusable id there is a data fault wearing
        # the shape of an ordinary absence — surfaced, never silently dropped.
        # An id this scan cannot read is equally irrelevant on an exempt status:
        # the row is dropped for its status whatever the id says, so nothing is
        # attributed on the strength of a value that was never understood.
        case "${slot_job_status_json}" in
          '"completed"' | '"queued"' | '"waiting"' | '"requested"' | '"pending"') continue ;;
          *)
            if [[ -n "${slot_job_id_unusable}" ]]; then
              echo "ci-janitor: sweep-5 CANNOT ATTRIBUTE a job row in run ${slot_run_id}: its runner_id reads $(printf '%s' "${slot_job_runner_json}" | tr -d '[:cntrl:]' | cut -c1-40) while its status reads $(printf '%s' "${slot_job_status_json}" | tr -d '[:cntrl:]' | cut -c1-40), and that is not a POSITIVE decimal runner id (a zero, a zero-padded value or anything non-numeric names no runner that can exist) on a state a job only reaches ON a runner, so the job it describes may be holding a slot on a runner this scan cannot name" >&2
            else
              echo "ci-janitor: sweep-5 CANNOT ATTRIBUTE a job row in run ${slot_run_id}: GitHub names no runner on it while reporting its status as $(printf '%s' "${slot_job_status_json}" | tr -d '[:cntrl:]' | cut -c1-40), a state a job only reaches on a runner, so the job may be holding a slot this scan cannot name" >&2
            fi
            slot_unattributed_jobs=$(( slot_unattributed_jobs + 1 ))
            continue
            ;;
        esac
      fi
      # Same consumer-decides rule as the roster busy flag, and the same defect
      # if the producer decides instead: ``(.status // "")`` mapped an absent or
      # null status onto the empty string, which is not "completed", so the row
      # fell through as a LIVE assignment. The runner was credited with a job
      # GitHub never said it was running, reported healthy, and had its accrued
      # leak streak WIPED — a leaked slot made permanently invisible by a field
      # that was missing rather than by any evidence of work. tojson keeps the
      # states distinguishable from null and from non-strings, and the accepted
      # set is spelled out: an unexpected value is untrackable, never a job.
      case "${slot_job_status_json}" in
        '"completed"') slot_job_status="completed" ;;
        '"queued"') slot_job_status="queued" ;;
        '"in_progress"') slot_job_status="in_progress" ;;
        '"waiting"') slot_job_status="waiting" ;;
        '"requested"') slot_job_status="requested" ;;
        '"pending"') slot_job_status="pending" ;;
        *)
          echo "ci-janitor: sweep-5 CANNOT TRACK runner id $(printf '%s' "${slot_job_runner}" | tr -d '[:cntrl:]' | cut -c1-40): a job row naming it in run ${slot_run_id} carries status $(printf '%s' "${slot_job_status_json}" | tr -d '[:cntrl:]' | cut -c1-40), which is not one of the Actions job states, so whether that job still holds the slot was never stated; crediting it as a live assignment would report a possibly-leaked runner healthy and wipe its streak" >&2
          slot_untrackable=$(( slot_untrackable + 1 ))
          # The correlation for THIS runner is now indeterminate in BOTH
          # directions, so neither verdict may be reached from it: crediting the
          # row would exonerate a possibly-leaked runner, and ignoring it would
          # hand over a runner that may be working. The per-runner loop leaves it
          # alone entirely — no report of health, no streak opened, extended or
          # cleared — and the untrackable count above reddens the tick.
          case "${slot_indeterminate_ids}" in
            *" ${slot_job_runner} "*) ;;
            *) slot_indeterminate_ids+="${slot_job_runner} " ;;
          esac
          continue
          ;;
      esac
      printf '%s\t%s\t%s\t%s\n' "${slot_job_runner}" "${slot_job_status}" \
        "${slot_run_id}" "${slot_job_name}" >> "${slot_job_evidence}"
      # Only a job GitHub has NOT completed keeps a slot. A completed row is
      # kept above purely as evidence of what the runner last worked on.
      [[ "${slot_job_status}" == "completed" ]] && continue
      case "${slot_assigned_ids}" in
        *" ${slot_job_runner} "*) ;;
        *) slot_assigned_ids+="${slot_job_runner} " ;;
      esac
    done <<< "${slot_run_jobs//$'\t'/$'\x1f'}"
  done <<< "${slot_active_runs}"
  # Only a busy runner can ever open a streak or be handed over, so the state
  # dirs are created only on the path that actually writes into them. Under
  # DRY_RUN nothing on disk is created or written at all — the roster and job
  # probes above already ran for real, which is the whole of what a dry run
  # needs to demonstrate.
  if [[ -z "${DRY_RUN}" ]]; then
    for slot_dir in "${slot_streak_dir}" "${slot_reclaim_dir}"; do
      if ! slot_mkdir_err="$(mkdir -p "${slot_dir}" 2>&1)"; then
        echo "ci-janitor: sweep-5 cannot create state dir ${slot_dir}: $(printf '%s' "${slot_mkdir_err}" | tr '\n' ' ') — leak streaks cannot be tracked and a leaked slot would go unreported" >&2
        exit 1
      fi
    done
  fi
fi

# The runner names THIS tick OBSERVED healthy again, one per line. It is the only
# proof this sweep can produce that a leak episode ENDED, and the hand-off
# lifecycle below reads it. A name ABSENT from it was not observed healthy, which
# is a different fact from having been observed recovered.
slot_healthy_names=""
# Streak files whose runner was handed over on this tick, one path per line.
# The clear is DEFERRED to the end of the sweep (see the hand-off branch below).
slot_pending_streak_clears=""
slot_index=0
