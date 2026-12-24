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
# only, and nothing is decided from a partial listing. One listing that races on
# CI_JANITOR_COUNT_RACE_STREAK_LIMIT consecutive ticks (default 3) is no longer
# a race (a run GitHub counts and never lists, or a broken listing) and reds the
# tick through probe_indeterminate. Each listing keeps its own streak: races that
# move from one listing to another between ticks are separate races, not one that
# lasts.

#: The listings that raced this tick, one per line: the request path without its
#: page number, so every sweep that reads one listing counts it once.
janitor_count_race_listings=""
#: 1 once this tick could not carry or clear the streak record: the gate then
#: leaves the record untouched (the fault is already counted), never overwrites it.
janitor_count_race_streak_unusable=0
#: The largest streak the record holds for a listing, and the largest limit: the nine digits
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

# janitor_count_race_listing <diagnostic>
# — echo which listing raced: the path of the tagged refusal in a diagnostic
#   janitor_is_count_race accepted, without the page number the reader appends
#   last (a race on page 1 and one on page 2 are the same listing's).
janitor_count_race_listing() {
  local listing="${1##*gh_actions_listing: count race: gh api }"
  listing="${listing%%: *}"
  if [[ "${listing}" =~ ^(.*)[?\&]page=[0-9]+$ ]]; then
    listing="${BASH_REMATCH[1]}"
  fi
  printf '%s' "${listing}"
}

# janitor_note_count_race <sweep> <what> <diagnostic>
# — record a settled count race as skipped(indeterminate) WITHOUT counting it in
#   probe_indeterminate, and note its listing for the end-of-tick streak gate.
#   Never called in a subshell: it extends a global list.
janitor_note_count_race() {
  local sweep="$1" what="$2" listing
  listing="$(janitor_count_race_listing "$3")"
  janitor_record "${sweep}" skipped indeterminate
  if [[ $'\n'"${janitor_count_race_listings}" != *$'\n'"${listing}"$'\n'* ]]; then
    janitor_count_race_listings+="${listing}"$'\n'
  fi
  printf 'ci-janitor: %s: %s — skipped (indeterminate): COUNT RACE, the listing disagreed with its own total_count on both reads (diagnostic above); this sweep decides nothing from it this tick and the next tick reads it again. The tick does not exit non-zero for it unless this listing (%s) races on %s consecutive ticks\n' \
    "${sweep}" "${what}" "${listing}" "${CI_JANITOR_COUNT_RACE_STREAK_LIMIT:-3}" >&2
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
#   raced or quiet, dry or not, and stays where it is: the gate then writes and
#   removes nothing. A dry run moves nothing.
janitor_count_race_streak_open() {
  local dir="${JANITOR_STATE_DIR:-}" file carried err
  [[ -n "${dir}" ]] || return 0
  file="${dir}/count-race-streak"
  carried="${file}.carried"
  if [[ -L "${file}" || ( -e "${file}" && ! -f "${file}" ) ]]; then
    janitor_count_race_state_fault "${file}" "is a link or not a regular file; it is left as it is"
    return 0
  fi
  [[ -z "${DRY_RUN}" ]] || return 0
  if [[ -e "${carried}" || -L "${carried}" ]]; then
    printf 'ci-janitor: the previous tick ended before the count-race streak gate (%s is left over); the consecutive-race count restarts\n' \
      "${carried}" >&2
    if ! err="$(rm -f "${carried}" 2>&1)"; then
      janitor_count_race_state_fault "${carried}" "${err}"
      return 0
    fi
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

# janitor_count_race_streak_rows_valid <record without its last newline>
# — 0 iff every line is "<count> <listing>", a canonical decimal count from 1,
#   and no listing has two lines: which of two counts is right is not known.
janitor_count_race_streak_rows_valid() {
  local row listing seen=$'\n'
  while IFS= read -r row; do
    [[ "${row}" =~ ^[1-9][0-9]{0,8}\ [^[:space:]]+$ ]] || return 1
    listing="${row#* }"
    [[ "${seen}" != *$'\n'"${listing}"$'\n'* ]] || return 1
    seen+="${listing}"$'\n'
  done <<< "$1"
}

# janitor_count_race_streak_accept <record without its last newline>
# — echo the "<count> <listing>" lines of a valid record; 1 for any other text.
#   A bare count, the form from before each listing had its own streak, is
#   accepted. It does not say which listing raced, so no listing can continue it:
#   that is said, nothing is echoed, and every listing starts at 1.
janitor_count_race_streak_accept() {
  if [[ "$1" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
    printf 'ci-janitor: the count-race streak record holds one count (%s) and no listing; each listing starts its own streak at 1\n' "$1" >&2
    return 0
  fi
  janitor_count_race_streak_rows_valid "$1" || return 1
  printf '%s' "$1"
}

# janitor_count_race_streak_read <file> — echo the recorded "<count> <listing>" lines, nothing when absent.
#   Returns 1, naming the record, when it is a link or not a regular file (never
#   opened: a FIFO would block the tick), when reading or sizing it fails (with the
#   failed command and its error), or when it does not have the form the writer
#   gives it (valid lines and ONE final newline; the trailing x keeps command
#   substitution from stripping newlines, and the byte size catches the NUL bytes
#   it drops): an unknown streak is never restarted from 0.
janitor_count_race_streak_read() {
  local file="$1" value rows size
  [[ -e "${file}" || -L "${file}" ]] || return 0
  if [[ -L "${file}" || ! -f "${file}" ]]; then
    janitor_count_race_streak_refuse "${file} is a link or not a regular file"
    return 1
  fi
  if ! value="$(cat "${file}" 2>&1 && printf x)"; then
    janitor_count_race_streak_refuse "cat ${file} failed: ${value}"
    return 1
  fi
  value="${value%x}"
  rows="${value%$'\n'}"
  if ! size="$(wc -c 2>&1 < "${file}")"; then
    janitor_count_race_streak_refuse "wc -c on ${file} failed: ${size}"
    return 1
  fi
  if [[ "${rows}"$'\n' == "${value}" && "${size//[[:space:]]/}" == "$(( ${#rows} + 1 ))" ]] \
    && janitor_count_race_streak_accept "${rows}"; then
    return 0
  fi
  janitor_count_race_streak_refuse "$(printf '%s reads %q, not one "<count> <listing>" line per listing' "${file}" "${value}")"
  return 1
}

# janitor_count_race_streak_next <recorded rows>
# — echo the rows of this tick: every listing that raced, one tick more than the
#   record gives it, up to janitor_count_race_streak_max. A recorded listing that
#   did not race this tick is left out: its streak ended.
janitor_count_race_streak_next() {
  local listing row count
  while IFS= read -r listing; do
    [[ -n "${listing}" ]] || continue
    count=0
    while IFS= read -r row; do
      [[ "${row#* }" != "${listing}" ]] || count="${row%% *}"
    done <<< "$1"
    [[ "${count}" -ge "${janitor_count_race_streak_max}" ]] || count=$((count + 1))
    printf '%s %s\n' "${count}" "${listing}"
  done <<< "${janitor_count_race_listings}"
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

# janitor_count_race_streak_write <file> <rows>
# — store the rows (none removes the record) and drop the carry. They are
#   written into the carry and renamed over the record, so published by one
#   rename that also drops the carry, never before a cleanup that could still fail
#   (a leftover carry would make the next open restart a chain it then extends).
#   A failure is named and reds the tick (janitor_count_race_state_fault). A dry
#   run writes nothing.
janitor_count_race_streak_write() {
  local file="$1" rows="$2" err
  [[ -z "${DRY_RUN}" ]] || return 0
  if [[ -z "${rows}" ]]; then
    err="$(rm -f "${file}.carried" "${file}" 2>&1)" && return 0
  else
    err="$(mkdir -p "${file%/*}" 2>&1 && printf '%s\n' "${rows}" 2>&1 > "${file}.carried" \
      && mv -f "${file}.carried" "${file}" 2>&1)" && return 0
  fi
  janitor_count_race_state_fault "${file}" "${err}"
}

# janitor_count_race_streak_report <rows> <limit>
# — say where each listing's streak stands; at the limit it is no longer a race:
#   red. Never called in a subshell: it bumps a global counter.
janitor_count_race_streak_report() {
  local limit="$2" streak listing
  while read -r streak listing; do
    [[ -n "${listing}" ]] || continue
    if [[ "${streak}" -ge "${limit}" ]]; then
      printf 'ci-janitor: COUNT RACE PERSISTS: the listing %s has disagreed with its own total_count on %s consecutive ticks (limit %s) — that is not a transient race but a run GitHub counts and never lists, or a broken listing; every sweep that met the race decided nothing from it; operator diagnosis, the tick exits non-zero\n' \
        "${listing}" "${streak}" "${limit}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
    else
      printf 'ci-janitor: count race on the listing %s this tick; consecutive race ticks %s of %s before the tick reds\n' \
        "${listing}" "${streak}" "${limit}" >&2
    fi
  done <<< "$1"
}

# janitor_count_race_streak_gate
# — at the end of the tick: each listing that raced extends its own streak
#   carried from the last tick (janitor_count_race_streak_open), and a listing
#   that did not race ends its streak. At CI_JANITOR_COUNT_RACE_STREAK_LIMIT
#   consecutive race ticks of ONE listing it is no longer a race: say so loudly,
#   naming it, and red the tick. A count stops at janitor_count_race_streak_max,
#   so the reader accepts every count written here and every accepted limit can
#   be reached.
#   JANITOR_STATE_DIR is set by the slot-marker part before any sweep runs; a
#   harness that splices one sweep out may leave it unset, and a tick with no
#   race then has no record to end. A race with nowhere to count it reds.
janitor_count_race_streak_gate() {
  local dir="${JANITOR_STATE_DIR:-}" limit="${CI_JANITOR_COUNT_RACE_STREAK_LIMIT:-3}" rows="" file source
  if [[ ! "${limit}" =~ ^[1-9][0-9]{0,8}$ ]]; then
    printf 'ci-janitor: FATAL: CI_JANITOR_COUNT_RACE_STREAK_LIMIT=%q is not a count from 1 to %s\n' \
      "${limit}" "${janitor_count_race_streak_max}" >&2
    exit 1
  fi
  if [[ -z "${dir}" ]]; then
    [[ -z "${janitor_count_race_listings}" ]] && return 0
    printf 'ci-janitor: JANITOR_STATE_DIR is unset, so the count-race streak cannot be kept; the tick exits non-zero\n' >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    return 0
  fi
  [[ "${janitor_count_race_streak_unusable}" -eq 0 ]] || return 0
  file="${dir}/count-race-streak"
  source="${file}.carried"
  [[ -z "${DRY_RUN}" ]] || source="${file}"
  if [[ -n "${janitor_count_race_listings}" ]]; then
    if ! rows="$(janitor_count_race_streak_read "${source}")"; then
      janitor_count_race_streak_keep "${source}" "${file}"
      probe_indeterminate=$((probe_indeterminate + 1))
      return 0
    fi
    rows="$(janitor_count_race_streak_next "${rows}")"
  fi
  janitor_count_race_streak_write "${file}" "${rows}"
  janitor_count_race_streak_report "${rows}" "${limit}"
}
