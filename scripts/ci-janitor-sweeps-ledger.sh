# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 3 of 15: closed-PR lookup and the outcome ledger every sweep reaps through.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# janitor_closed_prs_of_run <prs_csv>
# — echo `closed|<n,n>` when EVERY PR the run belongs to is closed, `open|<n>`
#   naming the first one still open, `none|` when the run names no PR (`-`),
#   or `indeterminate|<why>`. ALWAYS returns 0: the token is the decision.
janitor_closed_prs_of_run() {
  local prs="$1" pr state closed=""
  if [[ -z "${prs}" || "${prs}" == "-" ]]; then
    printf 'none|'
    return 0
  fi
  for pr in ${prs//,/ }; do
    if [[ ! "${pr}" =~ ^[1-9][0-9]*$ ]]; then
      printf 'indeterminate|malformed PR number %q' "${pr}"
      return 0
    fi
    if ! state="$(janitor_pr_state "${pr}")"; then
      printf 'indeterminate|%s' "${state}"
      return 0
    fi
    if [[ "${state}" == "open" ]]; then
      printf 'open|%s' "${pr}"
      return 0
    fi
    closed+="${pr},"
  done
  printf 'closed|%s' "${closed%,}"
}

# ── The outcome ledger (ported from the QTP donor) ─────────────
#
# A cancel or rerun helper that hits an error it cannot classify says so and
# `exit 1`s. It used to end the WHOLE tick there: every later sweep was skipped,
# so one stuck run in sweep 1 left sweeps 2-5 undone until an operator noticed,
# and the log could not say whether the cause would clear by itself. Operator
# ruling on the donor (2026-09-07): red on mutations, green on probes.
#
# Each mutation now runs under janitor_guarded, in a subshell, so its `exit 1`
# ends the helper and not the tick. What killed it is classified from its own
# stderr, recorded in a per-tick ledger, printed with a remedy, and the tick
# goes on to the next row and the next sweep. The red is not lost: a `failed`
# mutation, or a skip whose cause leaves a decision unverified, turns the tick
# red at the END, through the fail-closed gates below the summary line, after
# every sweep has run. #4437's rule is untouched: a failed cancel is never
# counted as reaped.
#
# Outcomes: reaped | rerun | noop | skipped(<cause>) | failed(<cause>).
# Skip causes (JANITOR_SKIP_CAUSES):
#   cannot_be_rerun     GitHub refuses to re-run this run; no tick can change it.
#   attempt_in_progress an attempt is still executing; the next tick re-asks.
#   workflow_changed    the workflow file changed since the run was created.
#   permission_403      the token lacks a permission. On a MANDATORY mutation
#                       this is `failed` (the run keeps its slot and no later
#                       tick can free it); on a probe it is a loud green skip.
#   rate_limited        GitHub API rate limit: the decision is UNVERIFIED this
#                       tick. Reds the tick at the end.
#   api_outage          HTTP 5xx / network fault: handled like rate_limited.
#   indeterminate       the janitor could read but not decide. Reds the tick.
#   github_refuses_cancel  GitHub refused cancel and force-cancel of an old
#                       queued run on a deleted branch (janitor_reap).
# A programming error stays FATAL on the spot: an unknown outcome, an
# unclassified skip cause, an unknown role or return code at a call site.
#
# CI_JANITOR_OUTCOME_FILE, when set, receives a copy of every
# `ci-janitor: outcomes …` line (a workflow can turn them into annotations).
JANITOR_LEDGER="$(mktemp)"
#: Every classified skip cause; anything else is `failed`.
JANITOR_SKIP_CAUSES="cannot_be_rerun attempt_in_progress workflow_changed permission_403 rate_limited api_outage indeterminate github_refuses_cancel"
#: The causes that leave a reaping decision UNVERIFIED and so red the tick at
#: the END, never mid-sweep.
JANITOR_TICK_REDDENING_CAUSES="rate_limited api_outage indeterminate"
#: janitor_guarded's own verdicts on a helper that EXITED instead of returning.
JANITOR_GUARD_SKIPPED=92
JANITOR_GUARD_FAILED=93

# janitor_classify_gh_failure <text>
# — echo the skip cause a gh/API failure text belongs to, or `unclassified`.
#   RED EVIDENCE FIRST, as a rule rather than case by case. The text is the
#   helper's whole stderr: GitHub's diagnostic AND the janitor's own context
#   (a run or workflow name, a PR title), and a benign phrase can sit in either.
#   So every class that reds the tick or fails a mutation -- rate_limited,
#   permission_403, api_outage -- is tested before any benign one, and a benign
#   phrase can never hide a limit, an outage or a denial behind it: "cannot be
#   rerun; API rate limit exceeded (HTTP 403)" is rate_limited (the donor's
#   #8471), "cannot be rerun; Resource not accessible (HTTP 403)" and a denied
#   cancel of a run named "Build workflow files" are permission_403. Among the
#   red classes a PRIMARY rate limit is an HTTP 403 whose body says "rate
#   limit", so rate_limited precedes permission_403. A bare "forbidden" is
#   deliberately not a pattern: the gh() mutation guard prints it, and that is a
#   programming error. The gh quota shim's own refusal ("<tool>/gh: QUOTA FLOOR -
#   N of 5000 REST calls left ... refused before it was sent") is the same rate
#   limit, met before GitHub was asked: rate_limited.
janitor_classify_gh_failure() {
  local text
  text="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr '\n' ' ')"
  case "${text}" in
    *"rate limit"*|*"http 429"*|*"secondary rate"*|*"abuse detection"*|*"/gh: quota floor"*)
      printf 'rate_limited' ;;
    *"http 50"[0-9]*|*"bad gateway"*|*"service unavailable"*|*"gateway timeout"*|*"connection reset"*|*"connection refused"*|*"no such host"*|*"i/o timeout"*|*"tls handshake"*|*"unexpected eof"*|*"could not resolve"*|*"network is unreachable"*)
      printf 'api_outage' ;;
    *"http 403"*|*"resource not accessible"*|*"must have admin"*)
      printf 'permission_403' ;;
    *"already running"*|*"already in progress"*|*"is in progress"*|*"currently running"*)
      printf 'attempt_in_progress' ;;
    *"workflow file"*|*"has been modified"*|*"was modified"*|*"workflow has changed"*)
      printf 'workflow_changed' ;;
    *"cannot be rerun"*|*"cannot be re-run"*|*"cannot be retried"*|*"more than 30 days"*|*"over a month ago"*)
      printf 'cannot_be_rerun' ;;
    *)
      printf 'unclassified' ;;
  esac
}

# janitor_cause_remedy <cause> — the one-line remedy printed beside every skip.
janitor_cause_remedy() {
  case "$1" in
    cannot_be_rerun)
      printf 'GitHub refuses to re-run this run (its own message is quoted above) and no tick can change that — the head needs a NEW COMMIT, or an operator rerun of the exact job if GitHub still allows one' ;;
    attempt_in_progress)
      printf 'an attempt of this run is still executing; the next tick re-asks once it ends' ;;
    workflow_changed)
      printf 'the workflow file changed since this run was created and GitHub will not replay it — push a commit for a fresh run' ;;
    permission_403)
      printf 'the token lacks this permission (a runner listing needs Administration: read; a cancel or rerun needs actions: write; a PR comment needs issues: write) — grant it to the token this layer runs with, or rely on the other janitor layer' ;;
    rate_limited | api_outage)
      printf 'GitHub API %s — this decision is UNVERIFIED and the tick exits non-zero at the end; the next tick retries' \
        "$([[ "$1" == rate_limited ]] && printf 'rate limit' || printf '/ network fault')" ;;
    indeterminate)
      printf 'the janitor could read but not decide (see the diagnostic above) — the tick exits non-zero at the end; the next tick re-asks' ;;
    github_refuses_cancel)
      printf 'GitHub refuses to cancel this run, also by force — it is listed and does not fail the tick; the next tick asks again' ;;
    *)
      printf 'no remedy is known for %s — the UNCLASSIFIED class; read the diagnostic above' "$1" ;;
  esac
}

# janitor_record <sweep> <outcome> [cause]
# — append one ledger row. FATAL on an unknown outcome or a skip whose cause is
#   not classified: the ledger is the incident record, so it never carries a
#   token nobody defined.
janitor_record() {
  local sweep="$1" outcome="$2" cause="${3:--}"
  case "${outcome}" in
    reaped|rerun|noop|failed) ;;
    skipped)
      case " ${JANITOR_SKIP_CAUSES} " in
        *" ${cause} "*) ;;
        *)
          printf 'ci-janitor: FATAL: %s recorded a skipped outcome with the unclassified cause %q — only one of [%s] is a skip cause; anything else is failed\n' \
            "${sweep}" "${cause}" "${JANITOR_SKIP_CAUSES}" >&2
          exit 1
          ;;
      esac
      ;;
    *)
      printf 'ci-janitor: FATAL: %s recorded the unknown outcome %q\n' "${sweep}" "${outcome}" >&2
      exit 1
      ;;
  esac
  printf '%s\t%s\t%s\n' "${sweep}" "${outcome}" "${cause}" >> "${JANITOR_LEDGER}"
}

# janitor_cause_reds_tick <cause> — 0 iff the cause leaves a decision UNVERIFIED.
janitor_cause_reds_tick() {
  case " ${JANITOR_TICK_REDDENING_CAUSES} " in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

# janitor_record_fault <sweep> <what> <err_text>
# — classify a gh/API failure, record it, print the remedy beside it, and echo
#   the cause (skipped for a classified cause, failed for an unclassified one).
janitor_record_fault() {
  janitor_record_cause "$1" "$2" "$(janitor_classify_gh_failure "$3")"
}

# janitor_record_cause <sweep> <what> <cause>
# — record an already-classified cause, print its remedy, and echo it back.
janitor_record_cause() {
  local sweep="$1" what="$2" cause="$3"
  if [[ "${cause}" == "unclassified" ]]; then
    janitor_record "${sweep}" failed unclassified
    printf 'ci-janitor: %s: %s — FAILED (unclassified: none of [%s] matches the diagnostic above); recorded, the tick exits non-zero after every sweep has run\n' \
      "${sweep}" "${what}" "${JANITOR_SKIP_CAUSES}" >&2
  else
    janitor_record "${sweep}" skipped "${cause}"
    printf 'ci-janitor: %s: %s — skipped (%s): %s\n' \
      "${sweep}" "${what}" "${cause}" "$(janitor_cause_remedy "${cause}")" >&2
  fi
  printf '%s' "${cause}"
}

# janitor_classify_diag_dir <dir>
# — echo ONE cause for every failed gh call a contained helper made, one record
#   each (the gh() wrapper writes them). A failure dominates: any unclassified
#   call makes the whole exit unclassified, then permission_403, rate_limited
#   and api_outage in that order; a benign cause is reported only when EVERY
#   failed call was benign, so an earlier benign refusal can never mask a later
#   call that failed for another reason. No failed call at all is no evidence
#   for a benign cause: unclassified.
janitor_classify_diag_dir() {
  local dir="$1" record cause causes=" " rank
  for record in "${dir}"/call.*; do
    [[ -f "${record}" ]] || continue
    causes+="$(janitor_classify_gh_failure "$(cat "${record}")") "
  done
  for rank in unclassified permission_403 rate_limited api_outage attempt_in_progress workflow_changed cannot_be_rerun; do
    case "${causes}" in
      *" ${rank} "*) printf '%s' "${rank}"; return 0 ;;
    esac
  done
  printf 'unclassified'
}

# janitor_classify_exit <sweep> <what> <role> <sub_rc> <diag_dir>
# — record why a contained helper EXITED. Returns JANITOR_GUARD_SKIPPED for a
#   classified skip, JANITOR_GUARD_FAILED for a failure. <role> `mandatory` makes permission_403 a failure (red on
#   mutations); `probe` keeps it a loud green skip.
janitor_classify_exit() {
  local sweep="$1" what="$2" role="$3" sub_rc="$4" diag_dir="$5" cause
  if [[ "${sub_rc}" -eq 97 ]]; then
    janitor_record "${sweep}" failed mutation_guard
    printf 'ci-janitor: %s: %s — the gh() mutation guard refused a call (exit 97): a programming error, recorded as failed\n' \
      "${sweep}" "${what}" >&2
    return "${JANITOR_GUARD_FAILED}"
  fi
  cause="$(janitor_classify_diag_dir "${diag_dir}")"
  if [[ "${role}" == "mandatory" && "${cause}" == "permission_403" ]]; then
    janitor_record "${sweep}" failed permission_403
    printf 'ci-janitor: %s: %s (helper exited %s) — FAILED (permission_403 on a MANDATORY mutation: the run keeps its slot and no later tick can free it); the tick exits non-zero after every sweep has run. Remedy: %s\n' \
      "${sweep}" "${what}" "${sub_rc}" "$(janitor_cause_remedy permission_403)" >&2
    return "${JANITOR_GUARD_FAILED}"
  fi
  cause="$(janitor_record_cause "${sweep}" "${what} (helper exited ${sub_rc})" "${cause}")"
  if janitor_cause_reds_tick "${cause}"; then
    probe_indeterminate=$((probe_indeterminate + 1))
  fi
  [[ "${cause}" == "unclassified" ]] && return "${JANITOR_GUARD_FAILED}"
  return "${JANITOR_GUARD_SKIPPED}"
}

# janitor_guarded <sweep> <what> <role> <helper> [args...]
# — run a helper whose fatal path is `exit` so that the exit ends the helper and
#   not the tick, and classify what killed it. <role> is `mandatory` (the helper
#   MUTATES: a cancel, a rerun) or `probe` (an optional read); an unknown role
#   is FATAL. Returns the helper's OWN code when it RETURNED (per its contract);
#   JANITOR_GUARD_SKIPPED when it exited for a classified skip cause, and
#   JANITOR_GUARD_FAILED when it exited as a failure. Both sit outside every
#   helper's own return codes (the rerun helper returns 0, 1 or 2).
#   The CAUSE is read from GitHub's own words only: the stderr of every gh call
#   that FAILED inside the helper, one record per call (captured by the gh()
#   wrapper under JANITOR_GH_DIAG_DIR, aggregated by janitor_classify_diag_dir),
#   never the helper's prose, which carries free text
#   such as run, workflow and branch names. A helper that exited without any
#   failed gh call has no evidence for a benign cause, so it is `unclassified`,
#   a failure.
#   Nothing the helper said is hidden: its stderr is relayed verbatim.
janitor_guarded() {
  local sweep="$1" what="$2" role="$3" rc_file diag_dir sub_rc rc
  shift 3
  if [[ "${role}" != "mandatory" && "${role}" != "probe" ]]; then
    printf 'ci-janitor: FATAL: janitor_guarded called with the unknown role %q for %s (%s) — mandatory|probe only, explicit at every call site\n' \
      "${role}" "${what}" "${sweep}" >&2
    exit 1
  fi
  rc_file="$(mktemp)"
  diag_dir="$(mktemp -d)"
  sub_rc=0
  # The SUBSHELL is the containment: the helper's `exit` ends it, not the tick.
  # The rc file is written on the RETURN path only, so a missing rc IS the exit.
  # stdout and stderr stream through untouched.
  ( export JANITOR_GH_DIAG_DIR="${diag_dir}"; rc=0; "$@" || rc=$?; printf '%s' "${rc}" > "${rc_file}" ) \
    || sub_rc=$?
  rc="$(cat "${rc_file}")"
  if [[ "${rc}" =~ ^[0-9]+$ ]]; then
    rm -rf "${rc_file}" "${diag_dir}"
    return "${rc}"
  fi
  rc=0
  janitor_classify_exit "${sweep}" "${what}" "${role}" "${sub_rc}" "${diag_dir}" || rc=$?
  rm -rf "${rc_file}" "${diag_dir}"
  return "${rc}"
}

# janitor_reap <sweep> <run_id> <context> [held] [run_facts]
# — janitor_cancel_run under the ledger. 0 iff this layer CONFIRMED the cancel
#   (the caller counts it); every other outcome is recorded here and returns 1.
janitor_reap() {
  local sweep="$1" run_id="$2" context="$3" held="${4:-}" run_facts="${5:-}" rc=0
  janitor_guarded "${sweep}" "cancel of run ${run_id} (${context})" mandatory \
    janitor_cancel_run "${run_id}" "${context}" "${held}" "${run_facts}" || rc=$?
  case "${rc}" in
    0)
      # A dry run cancels nothing, so it records nothing as reaped.
      if [[ -n "${DRY_RUN}" ]]; then
        janitor_record "${sweep}" noop
      else
        janitor_record "${sweep}" reaped
      fi
      return 0
      ;;
    1) janitor_record "${sweep}" noop; return 1 ;;
    4)
      janitor_record_cause "${sweep}" "cancel of run ${run_id} (${context})" github_refuses_cancel > /dev/null
      return 1
      ;;
    "${JANITOR_GUARD_SKIPPED}"|"${JANITOR_GUARD_FAILED}") return 1 ;;
    *)
      printf 'ci-janitor: FATAL: janitor_guarded returned the unknown code %s for run %s (%s)\n' \
        "${rc}" "${run_id}" "${context}" >&2
      exit 1
      ;;
  esac
}

# janitor_outcome_summary <scope>
# — print `ci-janitor: outcomes <scope> reaped=… rerun=… noop=… skipped(<cause>)=… failed=…`
#   over one sweep's ledger rows (or every row for `total`), mirrored into
#   CI_JANITOR_OUTCOME_FILE when set. Each sweep prints its line the moment it
#   finishes, so a later crash still leaves the record. Causes appear only when
#   non-zero, in JANITOR_SKIP_CAUSES order (BSD awk has no asort).
janitor_outcome_summary() {
  local scope="$1" counts line
  counts="$(awk -F '\t' -v scope="${scope}" -v causes="${JANITOR_SKIP_CAUSES} unclassified mutation_guard" '
    scope == "total" || $1 == scope {
      n[$2]++
      if ($2 == "skipped") { s[$3]++ }
      if ($2 == "failed") { f[$3]++ }
    }
    END {
      printf "reaped=%d rerun=%d noop=%d", n["reaped"] + 0, n["rerun"] + 0, n["noop"] + 0
      m = split(causes, order, " ")
      for (i = 1; i <= m; i++) { if (s[order[i]] > 0) { printf " skipped(%s)=%d", order[i], s[order[i]] } }
      printf " failed=%d", n["failed"] + 0
      for (i = 1; i <= m; i++) { if (f[order[i]] > 0) { printf " failed(%s)=%d", order[i], f[order[i]] } }
    }' "${JANITOR_LEDGER}")"
  line="ci-janitor: outcomes ${scope} ${counts}"
  echo "${line}"
  if [[ -n "${CI_JANITOR_OUTCOME_FILE:-}" ]]; then
    echo "${line}" >> "${CI_JANITOR_OUTCOME_FILE}"
  fi
}

# janitor_ledger_failed_count — echo how many `failed` rows the ledger holds.
janitor_ledger_failed_count() {
  awk -F '\t' '$2 == "failed" { n++ } END { print n + 0 }' "${JANITOR_LEDGER}"
}

# janitor_probe_outcome <diagnostic>
# — the word a status probe prints for its failed read: RACED for a count race
#   (skipped this tick, red only once its streak reaches the limit), FAILED for
#   anything else. A race tick then writes no FAILED line, so the board row of
#   the janitor's unit is not red for one (founders' platform owner, 2026-12-24).
janitor_probe_outcome() {
  if janitor_is_count_race "$1"; then
    printf 'RACED (count race)'
  else
    printf 'FAILED'
  fi
}

# janitor_contain_probe_fault <sweep> <what> [gh_diagnostic]
# — the probe half of the donor's 2026-09-07 ruling, red on mutations, green
#   on probes. A sweep-level READ failed: a run listing, the open-PR listing,
#   the Main CI head/run-list/decision, a per-run sweep-4 probe. It used to
#   `exit 1` on the spot, so one rate-limited listing in sweep 1 left sweeps 2-5
#   undone for the whole tick. Now the fault is recorded in the ledger
#   (classified from GitHub's own words when the caller passes them, else
#   `skipped(indeterminate)`) and counted in probe_indeterminate. The caller
#   skips ONLY what that read covered and the tick goes on to the next sweep.
#   The red is kept: probe_indeterminate fails the tick CLOSED at the END.
#   A settled COUNT RACE (janitor_is_count_race, count-race part) is the one
#   exception: recorded skipped(indeterminate) but not counted, so it reds the
#   tick only through the end-of-tick streak gate.
#   Never called in a subshell: it bumps a global counter.
janitor_contain_probe_fault() {
  local sweep="$1" what="$2" diagnostic="${3:-}"
  if [[ -n "${diagnostic}" ]] && janitor_is_count_race "${diagnostic}"; then
    janitor_note_count_race "${sweep}" "${what}" "${diagnostic}"
    return 0
  fi
  if [[ -n "${diagnostic}" ]]; then
    janitor_record_fault "${sweep}" "${what}" "${diagnostic}" >/dev/null
  else
    janitor_record_cause "${sweep}" "${what}" indeterminate >/dev/null
  fi
  probe_indeterminate=$((probe_indeterminate + 1))
}
