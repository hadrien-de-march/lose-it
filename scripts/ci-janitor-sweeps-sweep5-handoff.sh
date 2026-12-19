# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 15 of 15: sweep 5 slot handling and the hand-off request lifecycle.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

while [[ "${slot_index}" -lt "${#slot_ids[@]}" ]]; do
  slot_id="${slot_ids[${slot_index}]}"
  slot_name="${slot_names[${slot_index}]}"
  slot_status="${slot_statuses[${slot_index}]}"
  slot_busy="${slot_busy_flags[${slot_index}]}"
  slot_index=$(( slot_index + 1 ))
  # An unusable id or name makes this roster row PERMANENTLY invisible to the
  # scan: it can never be correlated against the assignment set, never key a
  # streak file and never be handed to the host layer, so a leak on it could not
  # be seen however long it lasts. Skipping it quietly would report the pool
  # clean while part of the roster was never looked at, so each one poisons the
  # tick (below) while the remaining runners are still swept to completion.
  if [[ ! "${slot_id}" =~ ^${SLOT_RUNNER_ID_RE}$ ]]; then
    echo "ci-janitor: sweep-5 CANNOT TRACK a registered runner: the roster row for name $(printf '%s' "${slot_name}" | tr -d '[:cntrl:]') carries id $(printf '%s' "${slot_id}" | tr -d '[:cntrl:]'), which is not a positive decimal runner id, so no job assignment can ever be matched to it" >&2
    slot_untrackable=$(( slot_untrackable + 1 ))
    continue
  fi
  if ! slot_runner_name_is_safe "${slot_name}"; then
    echo "ci-janitor: sweep-5 CANNOT TRACK runner id ${slot_id}: its registered name $(printf '%s' "${slot_name}" | tr -d '[:cntrl:]') is not a safe single path component (separator, leading dot, leading dash, or control character), so it cannot key a streak file or be handed to the host layer" >&2
    slot_untrackable=$(( slot_untrackable + 1 ))
    continue
  fi
  # Keyed by the NAME so the healthy path and the post-hand-off backoff always
  # find and clear the one record that belongs to this registration, whatever id
  # it carries; the runner ID lives INSIDE the record, and a mismatch there makes
  # a re-registration under a reused name open its own streak at zero instead of
  # inheriting the age of the registration it replaced.
  slot_streak_file="${slot_streak_dir}/${slot_name}"
  # A runner whose job rows could not all be read is left UNTOUCHED: it is never
  # reported healthy (which would exonerate a possibly-leaked slot and wipe the
  # streak) and never handed over (which would restart a runner that may be
  # working). It was already counted untrackable when the row was rejected, so
  # the tick reddens without this branch counting it a second time.
  case "${slot_indeterminate_ids}" in
    *" ${slot_id} "*)
      echo "untracked: runner ${slot_name} (id ${slot_id}, GitHub status ${slot_status}) is left untouched this tick — a job row naming it could not be read (above), so whether a job still holds its slot is unknown in both directions; its leak streak is neither extended nor cleared"
      continue
      ;;
  esac
  slot_assigned=0
  case "${slot_assigned_ids}" in *" ${slot_id} "*) slot_assigned=1 ;; esac
  if [[ "${slot_busy}" != "busy" || "${slot_assigned}" -eq 1 ]]; then
    # Healthy: either GitHub does not consider the slot taken at all, or it has
    # a live job assigned to this exact runner. Drop any accrued streak so a
    # future episode starts from zero.
    if [[ "${slot_busy}" == "busy" ]]; then
      echo "alive: runner ${slot_name} (id ${slot_id}) is busy WITH a job assigned to it by GitHub — a working runner, never a leaked slot"
    fi
    # Recorded on the DRY_RUN path too: the observation is a fact about the pool
    # either way, and only the acting on it below is gated on the flag.
    slot_healthy_names="${slot_healthy_names}${slot_name}"$'\n'
    # -L as well as -e so a DANGLING symlink at this name is carried into the
    # clear and REFUSED there as the unaccounted entry it is, rather than failing
    # -f and being skipped as an absence: an entry under the state directory that
    # this sweep cannot account for is a fault the operator must see, on the tick
    # that reveals it, whichever runner happens to be healthy.
    if [[ ( -e "${slot_streak_file}" || -L "${slot_streak_file}" ) && -z "${DRY_RUN}" ]] \
        && ! slot_streak_clear "${slot_streak_file}" "the runner was observed healthy"; then
      exit 1
    fi
    continue
  fi
  # Candidate: busy on GitHub, no non-completed job anywhere that names it.
  # That verdict is reached by ELIMINATION, so it only holds while the
  # assignment set is COMPLETE. A job row the scan could not attribute to any
  # runner (above) may be the very job holding THIS slot, and nothing in it says
  # otherwise, so no busy runner may be called leaked on this tick: each one is
  # left exactly as an id-keyed indeterminate runner is — neither reported
  # healthy nor handed over, streak neither extended nor cleared. Runners proven
  # healthy above are already past this point and keep their streak clearing.
  if [[ "${slot_unattributed_jobs}" -gt 0 ]]; then
    echo "untracked: runner ${slot_name} (id ${slot_id}, GitHub status ${slot_status}) is left untouched this tick — ${slot_unattributed_jobs} job row(s) in the in-progress scan named no usable runner (above), so one of them may be the job holding THIS slot and its absence from the assignment set proves nothing; its leak streak is neither extended nor cleared"
    continue
  fi
  # A streak this process cannot read or parse is a hard stop, never an age of
  # zero: the state file is write-only from here, so a swallowed read fault
  # would exit every tick cleanly while the leak never accumulated to a hand-off.
  if ! slot_first_seen="$(slot_streak_first_seen "${slot_streak_file}" "${slot_id}" "${slot_now}" "${slot_streak_stale_seconds}")"; then
    exit 1
  fi
  slot_held=$(( slot_now - slot_first_seen ))
  slot_last_job="$(awk -F'\t' -v rid="${slot_id}" '$1 == rid { line = $0 } END { print line }' "${slot_job_evidence}")"
  if [[ -n "${slot_last_job}" ]]; then
    slot_evidence="last job row seen on it was $(printf '%s' "${slot_last_job}" | cut -f4) (run $(printf '%s' "${slot_last_job}" | cut -f3), job status $(printf '%s' "${slot_last_job}" | cut -f2))"
  else
    slot_evidence="no job row referenced it in any of the ${slot_run_count} in-progress run(s) scanned"
  fi
  if [[ "${slot_held}" -lt "${slot_leak_seconds}" ]]; then
    echo "watch: runner ${slot_name} (id ${slot_id}, GitHub status ${slot_status}) has been busy with NO assigned job for ${slot_held}s, below the ${slot_leak_seconds}s leak line — ${slot_evidence}; a slot reads unassigned for seconds between jobs, so this is not yet a leak"
    if [[ -n "${DRY_RUN}" ]]; then
      echo "DRY RUN: would extend the leak streak for runner ${slot_name} (started ${slot_first_seen})"
      continue
    fi
    if ! slot_streak_write "${slot_streak_file}" "${slot_id}" "${slot_first_seen}" "${slot_now}"; then
      exit 1
    fi
    continue
  fi
  echo "reclaim: LEAKED SLOT on runner ${slot_name} (id ${slot_id}, GitHub status ${slot_status}) — GitHub has reported it busy with NO non-completed job assigned to it for ${slot_held}s (>= ${slot_leak_seconds}s leak line, unbroken observations); ${slot_evidence}. It advertises capacity it cannot deliver, so the slot is handed to the host layer for a drain-gated listener restart"
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY RUN: would request a host-layer reclaim of runner ${slot_name} (id ${slot_id})"
    continue
  fi
  if ! slot_write_reclaim_request "${slot_reclaim_dir}/${slot_name}" "${slot_id}" \
      "${slot_status}" "${slot_held}" "${slot_evidence}" "${slot_now}"; then
    exit 1
  fi
  slot_reclaimed=$(( slot_reclaimed + 1 ))
  # Backoff: the request is out, so the clock restarts. Without it the same
  # runner would be re-requested on EVERY tick until GitHub clears the flag.
  #
  # DEFERRED to the end of the sweep rather than performed here, because the
  # streak file is the only evidence of this episode that outlives the tick and
  # the request alone is not the hand-off: the gates below can still exit 1 on a
  # row that has nothing to do with THIS runner (an indeterminate head, an
  # untrackable roster row), and host-janitor-tick.sh then stops before its
  # reclaim loop, so nothing consumes the request this tick. Clearing the streak
  # here would leave that leak with a zero-age streak while its hand-off is still
  # only pending, so the moment the request is consumed, proven over or expired
  # at its cap, a leak that was already confirmed starts its persistence window
  # again, purely because of an unrelated fault in the same tick.
  #
  # The RECORD travels with the path so a drain that fails partway can put back
  # what it already removed (see the drain below). A runner name is proven to
  # carry no control character above, and a tab is one, so no field here can
  # contain the delimiter.
  slot_pending_streak_clears="${slot_pending_streak_clears}${slot_streak_file}"$'\t'"${slot_id}"$'\t'"${slot_first_seen}"$'\t'"${slot_now}"$'\n'
done

# ── The hand-off request lifecycle ──────────────────────────────────────────
# A request is dropped ONLY on evidence that its episode ENDED, and this sweep
# has exactly one such piece of evidence: the roster loop above OBSERVING that
# runner healthy again — not busy, or busy with a job GitHub assigns to it —
# which is the same observation that clears its leak streak. Absence of that
# observation proves nothing at all: a runner left untouched this tick (an
# indeterminate job row, an incomplete assignment set, an untrackable roster row,
# a registration that has vanished from the roster) was never seen to recover, so
# its request STAYS.
#
# Dropping every request on every sweep — what this used to do — is the failure
# that rule removes. The request is written with its streak already cleared, so
# it is the ONLY record of a CONFIRMED episode that outlives the tick: a host
# layer that crashed between the two lost that record and sent the leak back to a
# zero-age streak for another full persistence window. That is a silent
# under-reclaim, and a leaked slot that is never collected is precisely what this
# sweep exists to prevent, so absence of proof KEEPS.
#
# Keeping on absence alone would make a request whose end is never observed
# immortal, which is why the age cap above bounds it, and why reaching that cap
# is LOUD rather than a silent expiry: a request nothing consumed for a whole cap
# means a broken host layer, not routine housekeeping.
#
# It runs AFTER the roster loop, which is what makes the proof available at all,
# and therefore also after every probe. A probe fault, or a per-runner state
# fault inside that loop, exits before this point and leaves every request
# exactly as the previous tick left it. A request WRITTEN by the loop just above
# can never be dropped here: its runner was judged leaked, so it is not in the
# healthy set, and its epoch was stamped this second, so it is not near the cap.
#
# Under DRY_RUN nothing on disk is created, removed or written at all, and when
# the leak sweep is declared off no sweep-5 state is touched at all. The glob
# needs no mkdir: with no directory it simply matches nothing. EVERY entry is
# recognised BEFORE any decision, so an entry this sweep never wrote is refused
# as loudly as before, whether or not the decision would have removed it.
#
# The ONE failure state of this lifecycle, counted rather than flagged so a tick
# that hits it more than once still reports how many. Two events raise it, and
# they are the same defect seen twice — the lifecycle reached a state it must not
# report as a clean run:
#   * a request whose age this process cannot MEASURE. It is KEPT, because an age
#     nobody can read is no licence to delete, but it can no longer be bounded by
#     the cap, so the lifecycle has lost the only guard that stops that request
#     being immortal.
#   * a request EXPIRED at the cap. Reaching the cap means nothing consumed a
#     CONFIRMED leak for a whole cap, which diagnoses a broken host layer, and
#     the expiry additionally destroys the only record of that episode.
# Both used to be reported on stderr ALONE, so an otherwise clean sweep exited 0
# and the host tick recorded a healthy tick over a fault it had itself just
# diagnosed — a real failure reported as a clean result. The count is turned into
# exit 1 by a gate at the end of the script, beside the other fail-closed sweep-5
# gates, which is already the code every caller reads as a host-maintenance
# failure, so no caller needs new code. Placing the gate there also keeps it
# BEFORE the deferred streak drain, which is required: a non-zero tick stops
# host-janitor-tick.sh before its reclaim loop, so nothing handed over this tick
# is consumed and the streak evidence behind it must survive.
slot_handoff_faults=0
if [[ -z "${DRY_RUN}" && -z "${slot_leak_disabled}" ]]; then
  for slot_stale_request in "${slot_reclaim_dir}"/*; do
    # -L as well as -e so a DANGLING symlink is seen as the unexpected entry it
    # is and refused below, rather than skipped as an absence. An unmatched glob
    # satisfies neither and is the empty-directory case.
    [[ -e "${slot_stale_request}" || -L "${slot_stale_request}" ]] || continue
    if ! slot_stale_request_is_recognised "${slot_stale_request}"; then
      echo "ci-janitor: sweep-5 REFUSES to reset the hand-off directory ${slot_reclaim_dir} (the entry it does not recognise is named above) — the host layer could act on a stale episode, so this tick FAILS rather than delete an entry this sweep did not write or skip the reset in silence" >&2
      exit 1
    fi
    # The entry NAME is the runner name: the recogniser above has already proven
    # it is a safe single path component.
    slot_request_runner="${slot_stale_request##*/}"
    if slot_name_was_proven_healthy "${slot_request_runner}" "${slot_healthy_names}"; then
      echo "handoff: dropping the host hand-off request for runner ${slot_request_runner} — this tick OBSERVED that runner healthy again, which PROVES the episode behind the request is over; leaving it would have the host layer restart a listener that has already recovered"
      if ! slot_rm_err="$(rm -f "${slot_stale_request}" 2>&1)"; then
        echo "ci-janitor: sweep-5 cannot drop the ended-episode reclaim request ${slot_stale_request}: $(printf '%s' "${slot_rm_err}" | tr '\n' ' ') — the host layer would act on an episode this tick has proven over" >&2
        exit 1
      fi
      continue
    fi
    # An age this process cannot measure is not a licence to delete: the refusal
    # is named by the reader and the request stays exactly where it is.
    #
    # The request surviving is the SAFE half; it is not the whole answer. This
    # entry is now outside the age cap for as long as the fault lasts, so the
    # lifecycle can no longer bound it, and a tick that carried on to exit 0 told
    # the host layer a state-integrity failure was a clean sweep. The fault is
    # therefore counted and raised as exit 1 by the gate at the end.
    if ! slot_request_epoch_value="$(slot_request_epoch "${slot_stale_request}")"; then
      slot_handoff_faults=$(( slot_handoff_faults + 1 ))
      continue
    fi
    # 10# pins base 10: a stamped epoch is fixed-width digits and bash would read
    # a leading zero as octal, aborting the tick mid-sweep. A stamp in the FUTURE
    # (a clock stepped backwards) yields a negative age, which is below the cap
    # and therefore KEEPS the request — the safe direction on both sides.
    slot_request_age=$(( slot_now - 10#${slot_request_epoch_value} ))
    if [[ "${slot_request_age}" -lt "${slot_request_max_age_seconds}" ]]; then
      echo "handoff: the host hand-off request for runner ${slot_request_runner} STAYS (${slot_request_age}s old, cap ${slot_request_max_age_seconds}s) — nothing this tick observed proves that episode ended, and this request is the only record of it"
      continue
    fi
    echo "ci-janitor: sweep-5 EXPIRED the host hand-off request for runner ${slot_request_runner}: it stood UNCONSUMED for ${slot_request_age}s, at or past the ${slot_request_max_age_seconds}s cap (SLOT_RECLAIM_REQUEST_MAX_AGE_SECONDS=${SLOT_RECLAIM_REQUEST_MAX_AGE_SECONDS}, floored at ${SLOT_RECLAIM_REQUEST_AGE_FLOOR_LEAK_WINDOWS} leak windows of ${slot_leak_seconds}s) — nothing ever observed that runner healthy again, so the episode was never PROVEN over and the request is dropped on the cap ALONE; a host layer that never consumed a hand-off for that long needs operator diagnosis, and a slot that is still leaking is re-reported after a fresh persistence window" >&2
    # Counted BEFORE the removal, so the tick is already unhealthy whichever way
    # the removal goes: the diagnosis is the expiry itself, not whether the entry
    # could then be unlinked. An expiry that only ever reached stderr let an
    # otherwise clean tick exit 0, and a host tick that reports success is the one
    # signal an operator has that no diagnosis is waiting.
    slot_handoff_faults=$(( slot_handoff_faults + 1 ))
    if ! slot_rm_err="$(rm -f "${slot_stale_request}" 2>&1)"; then
      echo "ci-janitor: sweep-5 cannot drop the EXPIRED reclaim request ${slot_stale_request}: $(printf '%s' "${slot_rm_err}" | tr '\n' ' ') — it stays past its cap and is re-reported as expired on every tick until the entry can be removed" >&2
      exit 1
    fi
  done
fi

# A count race this tick extends the consecutive-race streak; a long one reds the
# tick through probe_indeterminate (see janitor_count_race_streak_gate).
janitor_count_race_streak_gate
# Split the sweep-2 skip counter for the exit-code contract below: a genuine
# PR-coverage gap (coverage_runless) is a benign operator advisory, while a
# probe/data fault (probe_indeterminate) means a reaping decision was skipped
# and a superseded/hung run may still burn a slot — a host-maintenance failure.
runless_skipped=$((coverage_runless + probe_indeterminate))
echo "ci-janitor: reaped=${reaped} superseded/orphaned queued/in_progress/pending runs, retriggered=${retriggered} cancelled PR runs rerun directly, breaker_skipped=${breaker_skipped} cancel-thrash heads backed off, runless_skipped=${runless_skipped} uncovered/indeterminate heads left unchanged (coverage_runless=${coverage_runless} probe_indeterminate=${probe_indeterminate}), main_reaped=${main_reaped} superseded Main CI runs, hung_reaped=${hung_reaped} dead-runner zombies, slot_reclaimed=${slot_reclaimed} leaked runner slots handed to the host layer, slot_untrackable=${slot_untrackable} registered runners the leak scan could not see, slot_unattributed_jobs=${slot_unattributed_jobs} in-progress job rows that named no usable runner, zombie_reaped=${zombie_reaped} stranded/wedged runs holding a concurrency slot, attempt_ceiling_reached=${attempt_ceiling_reached} heads at the exact-head attempt ceiling, no_decision_escalated=${no_decision_escalated} permanently-undecidable heads announced, deterministic_refused=${deterministic_refused} heads with a repeated ci-lane-failure not rerun, stale_base_escalated=${stale_base_escalated} un-rerunnable stale-base heads announced, throttle_deferred=${throttle_deferred} reruns deferred while the base pool was drained, rerun_grace=${rerun_grace} orphaned explicit reruns spared while still moving"
# Exit-code contract — host-janitor-tick.sh and .github/workflows/ci-janitor.yml
# BOTH decouple on these codes; changing them requires updating both callers:
#   0  = clean tick.
#   1  (and 97 from the gh() PR-mutation guard) = HOST-MAINTENANCE failure. A
#        janitor action FAILED (recorded by the outcome ledger: a cancel or
#        rerun whose failure was unclassified, a permission_403 on a mutation,
#        or a mutation-guard refusal) OR a
#        sweep hard-failed mid-tick (real cancel/probe/rerun/decision error,
#        #4437) OR a per-row probe/data fault (probe_indeterminate: a sweep-1
#        branch probe that failed without a proven 404, or a sweep-2 per-head
#        probe) left coverage indeterminate so its reaping decision was
#        skipped OR sweep 5 could not even look at part of the runner roster
#        (slot_untrackable) OR sweep 5 read a job row it could not attribute to
#        any runner (slot_unattributed_jobs), which leaves its assignment set
#        incomplete OR the sweep-5 hand-off lifecycle hit its failure state
#        (slot_handoff_faults: a request whose age could not be measured, so it
#        can no longer be bounded, or one EXPIRED unconsumed at its cap, which
#        diagnoses a host layer that collected no confirmed leak for a whole cap)
#        — in every case a runner slot may still be burning.
#        The tick is UNHEALTHY and must alert loudly.
#   3  = PR-COVERAGE advisory. ALL host self-healing sweeps completed AND every
#        sweep-2 probe succeeded, but >=1 open PR head is GENUINELY runless (no
#        CI run exists to rerun; e.g. a docs-only draft such as #4876). This is
#        an operator advisory, NOT a maintenance failure: it is surfaced and
#        recorded but must NOT red the host tick. Conflating it with 1 kept the
#        janitor permanently red on one lingering runless PR and trained
#        operators to ignore the reds that actually mean a burning slot.
# probe_indeterminate is checked FIRST: it is the genuine-fault class and must
# win over a co-occurring benign coverage advisory in the same tick.
janitor_outcome_summary total
# A mandatory mutation that FAILED (recorded by janitor_guarded, each named with
# its cause and remedy above) is the red the outcome ledger deferred to here:
# every sweep has now run, and a run that failed to be cancelled or rerun may
# still burn a slot. Checked before every other gate, because it is the one
# class where the janitor itself tried to act and could not.
janitor_failed_mutations="$(janitor_ledger_failed_count)"
if [[ "${janitor_failed_mutations}" -gt 0 ]]; then
  echo "ci-janitor: FAILED: ${janitor_failed_mutations} janitor action(s) failed this tick (each named above with its cause and remedy; see the 'ci-janitor: outcomes' lines) — every sweep still ran, but a run that could not be cancelled or rerun may still burn a slot" >&2
  exit 1
fi
if [[ "${probe_indeterminate}" -gt 0 ]]; then
  echo "ci-janitor: FAILED CLOSED: ${probe_indeterminate} PR head(s) had a probe/data fault — coverage indeterminate, reaping decision skipped, a superseded/hung run may still burn a slot; uncovered or indeterminate PR head(s) require operator diagnosis; no PR state or head was mutated" >&2
  exit 1
fi
# A roster row sweep 5 could not even track makes its scan PARTIAL: a leaked slot
# on that runner is invisible to every future tick as well, so slot_reclaimed
# above says nothing about it. Reporting a clean tick here is the exact
# hidden-failure shape the sweep exists to remove.
if [[ "${slot_untrackable}" -gt 0 ]]; then
  echo "ci-janitor: FAILED CLOSED: sweep-5 could not track ${slot_untrackable} registered runner(s) (each named above) — the leak scan never looked at them, so slot_reclaimed=${slot_reclaimed} does NOT mean the pool is clean; the registration needs operator diagnosis; no run, PR or runner was mutated" >&2
  exit 1
fi
# A job row that names no usable runner leaves the assignment set INCOMPLETE, so
# no busy runner could be judged leaked by elimination this tick (each was named
# and left untouched above). A genuine leak is therefore still unreported, which
# is the same hidden-failure shape as an unseen roster row.
if [[ "${slot_unattributed_jobs}" -gt 0 ]]; then
  echo "ci-janitor: FAILED CLOSED: sweep-5 read ${slot_unattributed_jobs} in-progress job row(s) that named no usable runner (each named above) — its assignment set is INCOMPLETE, so no busy runner could be judged leaked by elimination and slot_reclaimed=${slot_reclaimed} does NOT mean the pool is clean; the job rows need operator diagnosis; no run, PR or runner was mutated" >&2
  exit 1
fi
# The hand-off lifecycle raised its failure state (see where it is counted). Both
# events it counts are diagnoses of a broken state that a clean exit would hide:
# an unmeasurable age leaves a request the cap can no longer bound, and an expiry
# means a CONFIRMED leak went uncollected for a whole cap. Reported on stderr
# alone they were invisible to launchd, to the workflow and to any operator
# reading the tick result, which is the same hidden-failure shape as the two
# gates above.
if [[ "${slot_handoff_faults}" -gt 0 ]]; then
  echo "ci-janitor: FAILED CLOSED: the sweep-5 hand-off lifecycle hit its failure state on ${slot_handoff_faults} request(s) (each named above) — either an age this tick could not measure, leaving that request outside the ${slot_request_max_age_seconds}s cap until the fault is fixed, or a request EXPIRED unconsumed at that cap, which means the host layer never collected a CONFIRMED leak for a whole cap; both need operator diagnosis and a leaked runner slot may still be burning; no run, PR or runner was mutated" >&2
  exit 1
fi
# Every fail-closed gate above has been passed, so this tick can only leave with
# a code host-janitor-tick.sh treats as reaching its reclaim loop: 0 here, or the
# coverage advisory below, which it classifies as a healthy tick. Only now is a
# handed-over request certain to be acted on, so only now may the streak evidence
# behind it be dropped — see the hand-off branch in the sweep loop above.
#
# The drain is ALL-OR-NOTHING with respect to what the next sweep reads. Clearing
# one record at a time and exiting on the first failure left the earlier runners
# cleared while this tick still exited non-zero: host-janitor-tick.sh then never
# reaches its reclaim loop, so NO request handed over on this tick was consumed,
# and those already-cleared runners went back to a zero age — a confirmed leak
# made to wait a whole fresh persistence window the moment its pending request is
# consumed, proven over or expired, while the runner whose removal failed kept
# its age and was re-requested at once. So the first failure stops the drain and
# every record already removed is put back, leaving all of the handed-over
# runners in the ONE state their still-pending requests agree with.
slot_drain_failed=0
slot_drained=""
while IFS=$'\t' read -r slot_handed_streak slot_handed_id slot_handed_first slot_handed_last; do
  [[ -n "${slot_handed_streak}" ]] || continue
  if [[ "${slot_drain_failed}" -eq 1 ]]; then
    continue
  fi
  if ! slot_streak_clear "${slot_handed_streak}" "a reclaim request was handed over"; then
    slot_drain_failed=1
    continue
  fi
  slot_drained="${slot_drained}${slot_handed_streak}"$'\t'"${slot_handed_id}"$'\t'"${slot_handed_first}"$'\t'"${slot_handed_last}"$'\n'
done <<< "${slot_pending_streak_clears}"
if [[ "${slot_drain_failed}" -eq 1 ]]; then
  if ! slot_restore_streaks "${slot_drained}"; then
    echo "ci-janitor: sweep-5 could NOT put back every leak streak the failed drain had already removed (each named above) — the runners whose record is now missing will re-accrue their leak age from zero, so their confirmed leak waits one more persistence window" >&2
  fi
  exit 1
fi

if [[ "${coverage_runless}" -gt 0 ]]; then
  echo "ci-janitor: FAILED CLOSED (PR-coverage advisory, exit 3): ${coverage_runless} genuinely-runless open PR head(s) require operator diagnosis; all host self-healing sweeps completed and every probe succeeded, so the host tick is healthy; no PR state or head was mutated" >&2
  exit 3
fi
