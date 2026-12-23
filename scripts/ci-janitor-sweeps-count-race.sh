# shellcheck shell=bash
# ci-janitor-sweeps.sh part: reading a status listing refused for a count race (janitor_is_count_race and the
# end-of-tick streak gate). Sourced by ci-janitor-sweeps.sh right after the ledger part; it runs in that shell:
# same variables, options and traps. Not executable on its own.

# ── Count races on a status-filtered listing (#4444 follow-up) ──
#
# A `?status=in_progress` or `?status=queued` listing counts the runs in that
# state and lists them a moment later, so a run changing state in between makes
# the rows disagree with total_count. gh_actions_listing.py reads such a listing
# twice, 2 s apart, and refuses it when both reads disagree, printing ONE line
# that starts with `gh_actions_listing: count race: gh api `. Until now that
# refusal matched no skip cause, so it was recorded failed(unclassified) and the
# tick exited 1: 27 of 881 host ticks between 2026-12-03 and 2026-12-06 (log
# measure), never more than 2 in a row. Now it is a skipped(indeterminate) that
# does not red the tick: the sweep the listing feeds is skipped for this tick
# only, and nothing is decided from a partial listing. A race that persists for
# CI_JANITOR_COUNT_RACE_STREAK_LIMIT consecutive ticks (default 3) is no longer
# a race (a run GitHub counts and never lists, or a broken listing) and reds the
# tick through probe_indeterminate.
janitor_count_races=0
#: 1 once this tick could not carry or clear the streak record: the gate then
#: leaves the record untouched (the fault is already counted), never overwrites it.
janitor_count_race_streak_unusable=0
#: The largest streak the record holds, and the largest limit: the nine digits
#: janitor_count_race_streak_read accepts.
janitor_count_race_streak_max=999999999

# janitor_is_count_race <diagnostic>
# — 0 iff the diagnostic is EXACTLY a settled count race and nothing else: no
#   red evidence anywhere in it (the classifier sees every line first, so a
#   rate limit, an outage or a 403 is never swallowed), the last non-empty line
#   is the tagged refusal naming both reads, and no other line is a listing
#   refusal. Any other listing failure returns 1 and stays a failure.
janitor_is_count_race() {
  local text="$1" line last="" refusals=0
  [[ "$(janitor_classify_gh_failure "${text}")" == "unclassified" ]] || return 1
  while IFS= read -r line; do
    if [[ -n "${line}" ]]; then
      last="${line}"
    fi
    if [[ "${line}" == "gh_actions_listing: "* ]]; then
      refusals=$((refusals + 1))
    fi
  done <<< "${text}"
  [[ "${refusals}" -eq 1 ]] || return 1
  [[ "${last}" =~ ^gh_actions_listing:\ count\ race:\ gh\ api\ [^\ ]+:\ .+\ \(read\ twice,\ [0-9.]+s\ apart\;\ first\ read:\ .+\)$ ]]
}

# janitor_note_count_race <sweep> <what>
# — record a settled count race as skipped(indeterminate) WITHOUT counting it in
#   probe_indeterminate, and count it for the end-of-tick streak gate.
#   Never called in a subshell: it bumps a global counter.
janitor_note_count_race() {
  local sweep="$1" what="$2"
  janitor_record "${sweep}" skipped indeterminate
  janitor_count_races=$((janitor_count_races + 1))
  printf 'ci-janitor: %s: %s — skipped (indeterminate): COUNT RACE, the listing disagreed with its own total_count on both reads (diagnostic above); this sweep decides nothing from it this tick and the next tick reads it again. The tick does not exit non-zero for it unless it repeats for %s consecutive ticks\n' \
    "${sweep}" "${what}" "${CI_JANITOR_COUNT_RACE_STREAK_LIMIT:-3}" >&2
}

# janitor_count_race_state_fault <path> <error>
# — name a streak record this tick could not move, write or remove, and red the
#   tick: a streak that cannot be kept could never report a race that never ends.
janitor_count_race_state_fault() {
  printf 'ci-janitor: FAILED to keep the count-race streak record %s: %s; a race that never ends could not be reported, so this tick exits non-zero\n' \
    "$1" "$(printf '%s' "$2" | tr '\n' ' ')" >&2
  probe_indeterminate=$((probe_indeterminate + 1))
  janitor_count_race_streak_unusable=1
}

# janitor_count_race_streak_open
# — at the START of the tick, before any sweep: move the record of the last tick
#   to <record>.carried. Only the end-of-tick gate writes a record back, so a
#   tick that ends early (one of the exit 1 paths of a sweep) leaves the carry
#   behind and the next open discards it: a tick that never reached the gate
#   breaks the chain; it is never skipped over as if it had not happened. A link
#   or anything else than a regular file at the record is a fault on every tick,
#   raced or quiet, and stays where it is: the gate then writes and removes
#   nothing. A dry run moves nothing.
janitor_count_race_streak_open() {
  local dir="${JANITOR_STATE_DIR:-}" file carried err
  [[ -n "${dir}" && -z "${DRY_RUN}" ]] || return 0
  file="${dir}/count-race-streak"
  carried="${file}.carried"
  if [[ -e "${carried}" || -L "${carried}" ]]; then
    printf 'ci-janitor: the previous tick ended before the count-race streak gate (%s is left over); the consecutive-race count restarts\n' \
      "${carried}" >&2
    if ! err="$(rm -f "${carried}" 2>&1)"; then
      janitor_count_race_state_fault "${carried}" "${err}"
      return 0
    fi
  fi
  if [[ -L "${file}" || ( -e "${file}" && ! -f "${file}" ) ]]; then
    janitor_count_race_state_fault "${file}" "is a link or not a regular file; it is left as it is"
    return 0
  fi
  if [[ -e "${file}" ]] && ! err="$(mv -f "${file}" "${carried}" 2>&1)"; then
    janitor_count_race_state_fault "${file}" "${err}"
  fi
  return 0
}

# janitor_count_race_streak_refuse <reason>
# — say, on one line, why the record cannot be extended.
janitor_count_race_streak_refuse() {
  printf 'ci-janitor: cannot extend the count-race streak: %s; the record is kept and this tick exits non-zero\n' \
    "${1//$'\n'/ }" >&2
}

# janitor_count_race_streak_read <file> — echo the recorded streak, 0 when absent.
#   Returns 1, naming the record, when it is a link or not a regular file (never
#   opened: a FIFO would block the tick), when reading or sizing it fails (with the
#   failed command and its error), or when it is not exactly what the writer writes (a canonical decimal count and ONE newline; the trailing x keeps
#   command substitution from stripping newlines, and the byte size catches the
#   NUL bytes it drops): an unknown streak is never restarted from 0.
janitor_count_race_streak_read() {
  local file="$1" value count size
  if [[ ! -e "${file}" && ! -L "${file}" ]]; then
    printf '0'
    return 0
  fi
  if [[ -L "${file}" || ! -f "${file}" ]]; then
    janitor_count_race_streak_refuse "${file} is a link or not a regular file"
    return 1
  fi
  if ! value="$(cat "${file}" 2>&1 && printf x)"; then
    janitor_count_race_streak_refuse "cat ${file} failed: ${value}"
    return 1
  fi
  value="${value%x}"
  count="${value%$'\n'}"
  if ! size="$(wc -c 2>&1 < "${file}")"; then
    janitor_count_race_streak_refuse "wc -c on ${file} failed: ${size}"
    return 1
  fi
  if [[ "${count}"$'\n' != "${value}" || ! "${count}" =~ ^(0|[1-9][0-9]{0,8})$ \
      || "${size//[[:space:]]/}" != "$(( ${#count} + 1 ))" ]]; then
    janitor_count_race_streak_refuse "$(printf '%s reads %q, not a decimal count' "${file}" "${value}")"
    return 1
  fi
  printf '%s' "${count}"
}

# janitor_count_race_streak_keep <carried> <record>
# — put a record the gate could not read back where the operator finds it, so
#   every later raced tick refuses it again until it is repaired.
janitor_count_race_streak_keep() {
  local carried="$1" file="$2" err
  [[ -z "${DRY_RUN}" && "${carried}" != "${file}" ]] || return 0
  if ! err="$(mv -f "${carried}" "${file}" 2>&1)"; then
    janitor_count_race_state_fault "${carried}" "${err}"
  fi
}

# janitor_count_race_streak_write <file> <streak>
# — store the streak (0 removes the record) and drop the carry. A count is
#   written into the carry and renamed over the record, so it is published by one
#   rename that also drops the carry, never before a cleanup that could still fail
#   (a leftover carry would make the next open restart a chain it then extends).
#   A failure is named and reds the tick (janitor_count_race_state_fault). A dry
#   run writes nothing.
janitor_count_race_streak_write() {
  local file="$1" streak="$2" err
  [[ -z "${DRY_RUN}" ]] || return 0
  if [[ "${streak}" -eq 0 ]]; then
    err="$(rm -f "${file}.carried" "${file}" 2>&1)" && return 0
  else
    err="$(mkdir -p "${file%/*}" 2>&1 && printf '%s\n' "${streak}" 2>&1 > "${file}.carried" \
      && mv -f "${file}.carried" "${file}" 2>&1)" && return 0
  fi
  janitor_count_race_state_fault "${file}" "${err}"
}

# janitor_count_race_streak_report <streak> <limit>
# — say where the streak stands; at the limit it is no longer a race: red.
janitor_count_race_streak_report() {
  local streak="$1" limit="$2"
  [[ "${streak}" -gt 0 ]] || return 0
  if [[ "${streak}" -ge "${limit}" ]]; then
    printf 'ci-janitor: COUNT RACE PERSISTS: a status listing has disagreed with its own total_count on %s consecutive ticks (limit %s) — that is not a transient race but a run GitHub counts and never lists, or a broken listing; the sweeps it feeds have not run for %s ticks; operator diagnosis, the tick exits non-zero\n' \
      "${streak}" "${limit}" "${streak}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
  else
    printf 'ci-janitor: count race on %s listing(s) this tick; consecutive race ticks %s of %s before the tick reds\n' \
      "${janitor_count_races}" "${streak}" "${limit}" >&2
  fi
}

# janitor_count_race_streak_gate
# — at the end of the tick: a tick with a count race extends the streak carried
#   from the last tick (janitor_count_race_streak_open), a tick without one ends
#   it. At CI_JANITOR_COUNT_RACE_STREAK_LIMIT consecutive race ticks it is no
#   longer a race: say so loudly and red the tick. The count stops at
#   janitor_count_race_streak_max, so the reader accepts every count written here
#   and every accepted limit can be reached.
#   JANITOR_STATE_DIR is set by the slot-marker part before any sweep runs; a
#   harness that splices one sweep out may leave it unset, and a tick with no
#   race then has no record to end. A race with nowhere to count it reds.
janitor_count_race_streak_gate() {
  local dir="${JANITOR_STATE_DIR:-}" limit="${CI_JANITOR_COUNT_RACE_STREAK_LIMIT:-3}" streak=0 file source
  if [[ ! "${limit}" =~ ^[1-9][0-9]{0,8}$ ]]; then
    printf 'ci-janitor: FATAL: CI_JANITOR_COUNT_RACE_STREAK_LIMIT=%q is not a count from 1 to %s\n' \
      "${limit}" "${janitor_count_race_streak_max}" >&2
    exit 1
  fi
  if [[ -z "${dir}" ]]; then
    [[ "${janitor_count_races}" -eq 0 ]] && return 0
    printf 'ci-janitor: JANITOR_STATE_DIR is unset, so the count-race streak cannot be kept; the tick exits non-zero\n' >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    return 0
  fi
  [[ "${janitor_count_race_streak_unusable}" -eq 0 ]] || return 0
  file="${dir}/count-race-streak"
  source="${file}.carried"
  [[ -z "${DRY_RUN}" ]] || source="${file}"
  if [[ "${janitor_count_races}" -gt 0 ]]; then
    if ! streak="$(janitor_count_race_streak_read "${source}")"; then
      janitor_count_race_streak_keep "${source}" "${file}"
      probe_indeterminate=$((probe_indeterminate + 1))
      return 0
    fi
    [[ "${streak}" -ge "${janitor_count_race_streak_max}" ]] || streak=$((streak + 1))
  fi
  janitor_count_race_streak_write "${file}" "${streak}"
  janitor_count_race_streak_report "${streak}" "${limit}"
}
