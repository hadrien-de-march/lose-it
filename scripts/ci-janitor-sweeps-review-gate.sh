# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 8 of 15: rerun gates: counters, the review block and futile-rerun notices.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# janitor_counter_forget <dir>
# — drop every recorded tick for this key and echo 0. An already-absent
#   directory is the same benign race as above. Never `rm -rf` a computed path:
#   the tick files are deleted, then the now-empty directory.
janitor_counter_forget() {
  local dir="$1" err
  if [[ ! -d "${dir}" ]]; then
    printf '0'
    return 0
  fi
  if ! err="$( { find "${dir}" -type f -name 'tick.*' -delete && rmdir "${dir}"; } 2>&1 )"; then
    printf 'ci-janitor: could not CLEAR counter %s (%s) — a stale consecutive count may escalate a head that is deciding normally\n' \
      "${dir}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
  fi
  printf '0'
}

# janitor_head_counter <kind> <head_sha> <read|bump|clear>
# — echo the count after the op. ATOMIC BY CONSTRUCTION, not by locking: the
#   scheduled workflow and the host tick may run CONCURRENTLY, and a stored
#   integer under `read; n+1; write` loses updates — two ticks reading 5 both
#   write 6 while issuing two reruns, silently raising the ceiling. A tick is
#   one `mktemp`-created file (O_EXCL), so the count is the number of files and
#   there is nothing to lose. macOS ships no `flock`, so no lock is needed either.
janitor_head_counter() {
  local kind="$1" head_sha="$2" op="$3" dir err
  dir="$(janitor_counter_dir "${kind}" "${head_sha}")"
  if [[ -z "${dir}" ]]; then
    printf '0'
    return 0
  fi
  local __r__counter_dry_run_op=''
  _counter_dry_run_op
  [[ -z "$__r__counter_dry_run_op" ]] || return "$__r__counter_dry_run_op"
  case "${op}" in
    read) janitor_counter_value "${dir}" ;;
    clear) janitor_counter_forget "${dir}" ;;
    bump)
      _counter_record_tick
      janitor_counter_value "${dir}" ;;
    *)
      printf 'ci-janitor: FATAL: unknown counter op %q for %s\n' "${op}" "${kind}-${head_sha}" >&2
      exit 1 ;;
  esac
}

# Record one tick toward the head's ceiling, saying so when it cannot
# Split out of janitor_head_counter for the size cap (#1489) and called in place, so it runs in
# janitor_head_counter's scope.
_counter_record_tick() {
  if ! err="$(mktemp "${dir}/tick.XXXXXXXX" 2>&1 >/dev/null)"; then
    printf 'ci-janitor: could not record a tick in %s (%s) — this head will not accumulate toward its ceiling\n' \
      "${dir}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
  fi
  return 0
}


# A dry run never writes a counter: report what clear or bump would leave
# Split out of janitor_head_counter for the size cap (#1489) and called in place, so it runs in
# janitor_head_counter's scope.
_counter_dry_run_op() {
  if [[ -n "${DRY_RUN:-}" && "${op}" != "read" ]]; then
    # DRY_RUN mutates nothing: a clear reads 0 and a bump records no tick, so
    # the count a dry tick sees is the one the last LIVE tick left.
    case "${op}" in
      clear) printf '0' ;;
      bump) janitor_counter_value "${dir}" ;;
      *) printf 'ci-janitor: FATAL: unknown counter op %q for %s\n' "${op}" "${kind}-${head_sha}" >&2; exit 1 ;;
    esac
    { __r__counter_dry_run_op=0; return 0; }
  fi
  return 0
}


# janitor_prune_counters <open_pr_rows>
# — drop the counter state of every exact head that is no longer an open PR
#   head, so the state directory stays bounded (agent-review LOW). A head that
#   moved can never be rerun again, so its budget can never be read again.
#   Called only with a listing that SUCCEEDED; only entries this file names
#   (`<kind>-<40 hex>`, never a link) are touched.
janitor_prune_counters() {
  local rows="$1" open=" " sha entry base err
  [[ -d "${JANITOR_STATE_DIR}" ]] || return 0
  while IFS=' ' read -r _ sha _; do
    open+="${sha} "
  done <<< "${rows}"
  for entry in "${JANITOR_STATE_DIR}"/*; do
    base="${entry##*/}"
    [[ ! -L "${entry}" && "${base}" =~ ^(attempt|nodecision|reviewblock|commitdate)-([0-9a-f]{40})$ ]] || continue
    case "${open}" in *" ${BASH_REMATCH[2]} "*) continue ;; esac
    if [[ -d "${entry}" ]]; then
      janitor_counter_forget "${entry}" >/dev/null
    elif ! err="$(rm -f "${entry}" 2>&1)"; then
      echo "ci-janitor: could not drop the stale counter state ${entry}: ${err}" >&2
    fi
  done
}

# janitor_review_block_decision <pr_num>
# — echo `cancel`, `keep` or `indeterminate|<cause>`: did the REVIEW BLOCK
#   (scripts/ci-review-block-cancel.sh) cancel this head's run?
#
#   Not "did the review job fail": a MEDIUM-only verdict fails the job too, and
#   the block deliberately cancels NOTHING for it (those findings defer and the
#   parent lands, so a green gate is its only remaining landing precondition).
#   The decision is delegated to the cancelling script itself through its
#   documented read-only CI_REVIEW_BLOCK_DECIDE_ONLY contract, so it can never
#   drift from the condition it tests. That script is fail-open by contract:
#   an ERROR prints no decision but a `::warning` (read as `indeterminate`),
#   while "no current-SHA verdict exists" exits quietly — the review job died
#   before posting one (a crashed runner). That is `none`: there is no verdict
#   to protect and no block, so the head is rerun, review included.
#   A `while read` + `case` picks the decision line: a grep with an or-true
#   escape is the swallow pattern this file bans.
janitor_review_block_decision() {
  local pr_num="$1" decision="" probe_out="" line
  if ! probe_out="$(CI_REVIEW_BLOCK_DECIDE_ONLY=1 GH_RUN_ID="" \
      bash "${SWEEPS_DIR}/ci-review-block-cancel.sh" "${pr_num}" --repo "${REPO}" 2>&1)"; then
    printf 'indeterminate|ci-review-block-cancel.sh exited non-zero: %s' "$(printf '%s' "${probe_out}" | tr '\n' ' ')"
    return 0
  fi
  while IFS= read -r line; do
    case "${line}" in
      cancel|keep) decision="${line}" ;;
    esac
  done <<< "${probe_out}"
  case "${decision}" in
    cancel|keep) printf '%s' "${decision}" ;;
    *)
      if [[ "${probe_out}" == *"::warning"* ]]; then
        printf 'indeterminate|no cancel/keep decision (fail-open path taken): %s' \
          "$(printf '%s' "${probe_out}" | tr '\n' ' ')"
      else
        printf 'none'
      fi ;;
  esac
}

# janitor_review_block_cached <pr_num> <pr_sha>
# — `cancel|<cause>`, or janitor_review_block_decision's own token. A `cancel`
#   for one exact head is remembered for CI_JANITOR_REVIEW_BLOCK_RECHECK_SECONDS
#   (default 1800): the probe and the cause read each start a `gh pr view`
#   (GraphQL) child, and a refused head is refused until a commit lands, so
#   asking every ~180s tick spends the GraphQL budget the host layer shares
#   with the operator (agent-review MEDIUM). The window stays bounded because
#   an `ultramerge` label can turn a HIGH `cancel` into `keep` on the same SHA.
janitor_review_block_cached() {
  local pr_num="$1" pr_sha="$2" file recheck now line epoch decision cause
  file="${JANITOR_STATE_DIR}/reviewblock-${pr_sha}"
  recheck="$(positive_int_or_default CI_JANITOR_REVIEW_BLOCK_RECHECK_SECONDS \
    "${CI_JANITOR_REVIEW_BLOCK_RECHECK_SECONDS:-1800}" 1800 18)"
  now="$(date +%s)"
  if [[ -f "${file}" && ! -L "${file}" ]] && line="$(head -n 1 "${file}")" && [[ "${line}" == *"|cancel|"* ]]; then
    epoch="${line%%|*}"
    if [[ "${epoch}" =~ ^[0-9]+$ ]] && (( now - epoch >= 0 && now - epoch < recheck )); then
      printf 'cancel|%s' "${line#*|cancel|}"
      return 0
    fi
  fi
  decision="$(janitor_review_block_decision "${pr_num}")"
  [[ "${decision}" == "cancel" ]] || { printf '%s' "${decision}"; return 0; }
  cause="$(janitor_review_block_cause "${pr_num}")"
  if [[ -n "${DRY_RUN:-}" ]]; then
    :  # a dry run remembers nothing; the next tick re-asks
  elif [[ "${pr_sha}" =~ ^[0-9a-f]{40}$ ]] && mkdir -p "${JANITOR_STATE_DIR}" \
      && printf '%s|cancel|%s\n' "${now}" "${cause}" > "${file}.tmp.$$" && mv -f "${file}.tmp.$$" "${file}"; then
    :
  else
    echo "ci-janitor: could not remember the review-block decision at ${file} — it is re-asked next tick" >&2
  fi
  printf 'cancel|%s' "${cause}"
}

# janitor_review_block_cause <pr_num>
# — best-effort `DESIGN_CONFLICT=… HIGH=… MEDIUM=…` for the notice, from the
#   read-only scripts/own_pr_review_state.py. ADVISORY ONLY: it never touches
#   the decision, so a failure degrades the message and nothing else — and its
#   diagnostic still reaches stderr (fail-open is not fail-silent).
janitor_review_block_cause() {
  local pr_num="$1" state_json
  if ! state_json="$(python3 "${SWEEPS_DIR}/own_pr_review_state.py" "${pr_num}" --repo "${REPO}" --json)"; then
    printf 'counts unavailable (own_pr_review_state.py could not classify PR #%s — see its diagnostic above)' "${pr_num}"
    return 0
  fi
  if ! jq -r '"DESIGN_CONFLICT=\(.design_conflict // "?") HIGH=\(.high // "?") MEDIUM=\(.medium // "?")"' \
      <<< "${state_json}"; then
    printf 'counts unavailable (own_pr_review_state.py printed no readable JSON for PR #%s)' "${pr_num}"
  fi
}

# janitor_futile_notice_body <kind> <run_id> <evidence> <cause>
# — the notice text for one reason kind. A data table, kept apart from the
#   posting mechanics so each reason is readable on its own.
janitor_futile_notice_body() {
  local kind="$1" run_id="$2" evidence="$3" cause="$4" measured action caveat
  case "${kind}" in
    review_block)
      measured="The janitor will not rerun cancelled run \`${run_id}\` on this head: \`scripts/ci-review-block-cancel.sh\` reports a NON-DEFERRABLE review block (${cause:-cause unavailable}), which is the condition under which it cancels the run itself. Failed jobs: \`${evidence}\`."
      action="**This head needs a COMMIT, not a retrigger** — a rerun re-derives the same verdict on the same code and is cancelled again. Fix the HIGH in-parent, or escalate the DESIGN_CONFLICT with a \`USER DECISION REQUIRED:\` comment."
      caveat="A deferrable (MEDIUM-only) verdict is never refused here: the review block keeps those lanes and the janitor reruns them." ;;
    attempt_ceiling)
      measured="The janitor has STOPPED rerunning cancelled run \`${run_id}\` on this head: ${cause}. Attempts recorded: \`${evidence}\`."
      action="**This head needs a human read, not another retrigger.** Every attempt ran the same code and none produced a verdict. A new commit resets the budget; so does raising \`CI_JANITOR_MAX_HEAD_ATTEMPTS\` if the attempts were eaten by capacity."
      caveat="The ceiling is keyed on the EXACT head SHA, so it can never outlive the code it was measured against." ;;
    no_decision)
      measured="The janitor can neither rerun nor refuse this head and has skipped it every tick: ${cause}. Newest cancelled run: \`${run_id}\`. Jobs: \`${evidence}\`."
      action="**A human needs to look.** If the review job died without a verdict, re-running THAT EXACT JOB (the \`run rerun\` family with \`--job <job-database-id>\`) is the sanctioned recovery — never a whole-workflow dispatch, a close/reopen or an empty commit."
      caveat="Posted once per head after consecutive no-decision ticks; the janitor still takes no action on this PR." ;;
    *)
      janitor_futile_notice_lane_body "${kind}" "${run_id}" "${evidence}" "${cause}"
      return 0 ;;
  esac
  printf '%s\n\n%s\n\n%s\n' "${measured}" "${action}" "${caveat}"
}

# janitor_futile_notice_lane_body <kind> <run_id> <evidence> <cause>
# — the notice text for the two reasons read from durable lane evidence.
janitor_futile_notice_lane_body() {
  local kind="$1" run_id="$2" evidence="$3" cause="$4" measured action caveat
  case "${kind}" in
    deterministic_lane)
      measured="The janitor has STOPPED rerunning cancelled run \`${run_id}\` on this head: the durable \`${JANITOR_LANE_FAILURE_CONTEXT}\` statuses on this exact head record the SAME failure on ${JANITOR_DETERMINISM_MIN_OBSERVATIONS} or more separate attempts — ${cause}."
      action="**This head needs a COMMIT, not a retrigger.** The run reads \`cancelled\` only because the fleet-wide fail-fast cancels every sibling once a lane fails; re-running re-runs the same test on the same code. Fix the named test (or the code it covers) and push."
      caveat="One failing attempt never reaches this notice, and a lane TIMEOUT is never treated as deterministic — both are rerun." ;;
    stale_base)
      measured="The janitor has stopped rerunning cancelled run \`${run_id}\` on this head: ${cause}. Evidence: \`${evidence}\`."
      action="**This head needs the BASE MERGED IN, not a retrigger.** A \`pull_request\` rerun replays the ORIGINAL merge ref, so a defect since fixed on the base is replayed forever. The janitor never pushes; only a human can choose the way through."
      caveat="Claimed only when the head lacks its base tip AND fails deterministically AND the failing tests lie outside anything this PR changes." ;;
    *)
      printf 'ci-janitor: FATAL: unknown futile-rerun notice kind %q\n' "${kind}" >&2
      exit 1 ;;
  esac
  printf '%s\n\n%s\n\n%s\n' "${measured}" "${action}" "${caveat}"
}

# janitor_announce_futile_rerun <pr_num> <head_sha> <run_id> <evidence> <cause> <kind>
# — post the notice ONCE per head per kind. FAIL-OPEN and LOUD: a failed read or
#   post never stops the janitor or changes what it reruns, and its cause always
#   reaches stderr. The comment POST is the ONE PR-adjacent write the gh()
#   guard permits (see its carve-out). CI_JANITOR_FUTILE_NOTICE_DISABLED=1 turns
#   the notices off.
janitor_announce_futile_rerun() {
  local pr_num="$1" head_sha="$2" run_id="$3" evidence="$4" cause="$5" kind="$6"
  local marker existing body post_err
  [[ "${CI_JANITOR_FUTILE_NOTICE_DISABLED:-0}" == "1" ]] && return 0
  marker="${JANITOR_FUTILE_RERUN_MARKER} ${kind} ${head_sha}"
  if [[ -n "${DRY_RUN:-}" ]]; then
    echo "DRY-RUN: would post the ${kind} futile-rerun notice on PR #${pr_num} (head ${head_sha:0:9}) unless '${marker}' is already in the thread"
    return 0
  fi
  if ! existing="$(gh api "repos/${REPO}/issues/${pr_num}/comments" --paginate --jq '.[].body' 2>&1)"; then
    printf 'ci-janitor: futile-rerun notice NOT posted for PR #%s head %s: could not read its comments: %s\n' \
      "${pr_num}" "${head_sha:0:9}" "$(printf '%s' "${existing}" | tr '\n' ' ')" >&2
    return 0
  fi
  case "${existing}" in *"${marker}"*) return 0 ;; esac
  body="$(printf '%s\n\n%s' "${marker}" "$(janitor_futile_notice_body "${kind}" "${run_id}" "${evidence}" "${cause}")")"
  if ! post_err="$(gh api -X POST "repos/${REPO}/issues/${pr_num}/comments" -f body="${body}" 2>&1 >/dev/null)"; then
    printf 'ci-janitor: futile-rerun notice NOT posted for PR #%s head %s: %s\n' \
      "${pr_num}" "${head_sha:0:9}" "$(printf '%s' "${post_err}" | tr '\n' ' ')" >&2
  fi
  return 0
}

# janitor_failed_review_jobs <run_id>
# — echo the review job's name (CI_JANITOR_REVIEW_JOB_NAME, default
#   `Agent PR Review` — the canonical template's name) when that job FAILED in
#   this run, or nothing. Returns 1 when the listing cannot be read.
janitor_failed_review_jobs() {
  local run_id="$1" failed name found=""
  if ! failed="$(gh_api_slurp_jq "${probe_err}" '[.[].jobs[] | select(.conclusion == "failure") | .name] | .[]' \
      "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
    return 1
  fi
  while IFS= read -r name; do
    [[ -n "${name}" && "${name}" == "${CI_JANITOR_REVIEW_JOB_NAME:-Agent PR Review}" ]] && found="${name}"
  done <<< "${failed}"
  printf '%s' "${found}"
}

# janitor_review_gate <pr_num> <pr_sha> <run_id>
# — 0 when the rerun may proceed (JANITOR_RERUN_KEEP names the review job when
#   its DEFERRABLE verdict must stand); 1 when this head is refused or skipped
#   this tick, already said and counted. Only a FAILED review job can be a
#   review block, so the decision is asked only then.
janitor_review_gate() {
  local pr_num="$1" pr_sha="$2" run_id="$3" review decision
  JANITOR_RERUN_KEEP=""
  if ! review="$(janitor_failed_review_jobs "${run_id}")"; then
    echo "ci-janitor: could not read the jobs of cancelled run ${run_id} (PR #${pr_num}): $(tr '\n' ' ' < "${probe_err}") — skipping the head rather than rerunning blind" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    return 1
  fi
  [[ -z "${review}" ]] && return 0
  decision="$(janitor_review_block_cached "${pr_num}" "${pr_sha}")"
  local __r__review_gate_apply_decision=''
  _review_gate_apply_decision
  [[ -z "$__r__review_gate_apply_decision" ]] || return "$__r__review_gate_apply_decision"
  janitor_no_decision_skip "${pr_num}" "${pr_sha}" "${run_id}" "${review}" "${decision#indeterminate|}"
  return 1
}

# Act on the review-block decision: refuse a cancel verdict, rerun on none, rerun and keep on keep
# Split out of janitor_review_gate for the size cap (#1489) and called in place, so it runs in
# janitor_review_gate's scope.
_review_gate_apply_decision() {
  case "${decision}" in
    cancel\|*)
      janitor_head_counter nodecision "${pr_sha}" clear >/dev/null
      janitor_refuse_review_block "${pr_num}" "${pr_sha}" "${run_id}" "${review}" "${decision#cancel|}"
      { __r__review_gate_apply_decision=1; return 0; } ;;
    none)
      janitor_head_counter nodecision "${pr_sha}" clear >/dev/null
      echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — '${review}' FAILED with no verdict on this head (it died before posting one); rerunning it" >&2
      { __r__review_gate_apply_decision=0; return 0; } ;;
    keep)
      janitor_head_counter nodecision "${pr_sha}" clear >/dev/null
      echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — '${review}' FAILED but the review block decided KEEP (deferrable verdict); rerunning the lanes and keeping that verdict" >&2
      JANITOR_RERUN_KEEP="${review}"
      { __r__review_gate_apply_decision=0; return 0; } ;;
  esac
  return 0
}


# janitor_no_decision_skip <pr_num> <pr_sha> <run_id> <review> <why>
# — skip a head whose review-block probe could not decide, count the
#   consecutive ticks, and tell the thread ONCE at max_no_decision. Acting blind
#   is forbidden; an unannounced skip, repeated forever, is the stall this ends.
janitor_no_decision_skip() {
  local pr_num="$1" pr_sha="$2" run_id="$3" review="$4" why="$5" ticks
  ticks="$(janitor_head_counter nodecision "${pr_sha}" bump)"
  echo "ci-janitor: no review-block decision for PR #${pr_num} head ${pr_sha:0:9} (run ${run_id}): ${why} — skipping this tick (consecutive: ${ticks}/${max_no_decision})" >&2
  if [[ "${ticks}" =~ ^[0-9]+$ ]] && (( ticks >= max_no_decision )); then
    janitor_announce_futile_rerun "${pr_num}" "${pr_sha}" "${run_id}" "${review}" \
      "${ticks} consecutive ticks with no cancel/keep decision: ${why}" no_decision
    no_decision_escalated=$((no_decision_escalated + 1))
  fi
  probe_indeterminate=$((probe_indeterminate + 1))
}

# janitor_refuse_review_block <pr_num> <pr_sha> <run_id> <failed_jobs> <cause>
# — say and count a non-deferrable review block, and post its notice.
janitor_refuse_review_block() {
  local pr_num="$1" pr_sha="$2" run_id="$3" failed="$4" cause="$5"
  echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — NOT rerunning cancelled run ${run_id}: the review block cancelled it (${cause}); a rerun re-runs the same review on the same code. This head needs a COMMIT. Failed jobs: ${failed}" >&2
  janitor_announce_futile_rerun "${pr_num}" "${pr_sha}" "${run_id}" "${failed}" "${cause}" review_block
  breaker_skipped=$((breaker_skipped + 1))
}

# janitor_ceiling_gate <pr_num> <pr_sha> <run_id>
# — 0 while this EXACT head has had fewer than max_head_attempts janitor reruns;
#   otherwise says so once in the thread, counts it, and returns 1. Only an
#   attempt the janitor actually SUBMITTED is counted (see the rc=0 arm).
janitor_ceiling_gate() {
  local pr_num="$1" pr_sha="$2" run_id="$3" attempts
  attempts="$(janitor_head_counter attempt "${pr_sha}" read)"
  if [[ ! "${attempts}" =~ ^[0-9]+$ ]] || (( attempts < max_head_attempts )); then
    return 0
  fi
  echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — NOT rerunning cancelled run ${run_id}: this EXACT head has had ${attempts} janitor rerun(s), at or past the ceiling of ${max_head_attempts}. A new commit resets this budget." >&2
  janitor_announce_futile_rerun "${pr_num}" "${pr_sha}" "${run_id}" "${attempts} janitor rerun(s) on this exact head" \
    "the exact-head attempt ceiling (${attempts}/${max_head_attempts}) is reached" attempt_ceiling
  attempt_ceiling_reached=$((attempt_ceiling_reached + 1))
  return 1
}

# ── Cause-aware rerun gates: durable lane-failure evidence ─────────────────
#
# A fail-fast cancel stamps every job `cancelled`, so a run whose lane FAILED
# reads exactly like one the pool starved — no red row survives. A consumer's
# lane fail-fast step can write a durable `ci-lane-failure` commit status on
# the head BEFORE the cancel, naming the lane and its failing tests (and an
# uncapped id list as a `ci-lane-failure-ids` check run). The donor measured
# the cost of not reading it: one head rerun FIFTY times, one attempt an hour,
# on a test that failed every single time.
#
# The classification lives in scripts/ci_janitor_lane_evidence.py. Only a
# `deterministic` verdict — the SAME named test failing on >= MIN_OBSERVATIONS
# separate attempts of this EXACT head — refuses a rerun: one failure is not a
# repeatable one, a lane TIMEOUT is the capacity shape, and an unreadable probe
# must never manufacture a refusal. A repository that publishes no such status
# reads `none` everywhere, and nothing here changes for it.

#: The context this file NAMES in its logs and notices; the oracle owns the
#: classification. The timeout context deliberately has NO shell constant:
#: nothing here may branch on it.
JANITOR_LANE_FAILURE_CONTEXT="ci-lane-failure"
#: Mirrors MIN_OBSERVATIONS in scripts/ci_janitor_lane_attempt_identity.py so a
#: notice can state the number it asserts; a test pins the two equal.
JANITOR_DETERMINISM_MIN_OBSERVATIONS=2
