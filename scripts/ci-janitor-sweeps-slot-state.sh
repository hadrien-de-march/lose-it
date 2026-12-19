# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 6 of 15: sweep-5 slot state: names, streak records and reclaim requests.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# ── sweep-5 (leaked runner slots) state helpers ──────────────────────────
# A runner name is used verbatim as a state FILENAME and, downstream in the
# host layer, as a command argument. It must therefore be a single safe path
# component: reject every path separator (which also covers every '..'
# traversal, since such a component is always slash-bounded), a leading dot (a
# hidden file survives a glob-based reset and could hoard a streak no reset can
# clear), a leading dash (it would parse as OPTIONS downstream) and any control
# character. A real Actions runner name has none of these.
slot_runner_name_is_safe() {
  case "$1" in
    "" | */* | .* | -* | *[[:cntrl:]]*) return 1 ;;
  esac
  return 0
}

# Prove that ONE per-runner entry under the state directory is something this
# sweep can account for, before it is read, overwritten or removed. The directory
# checks above answer for the three directories; this answers for the ENTRIES
# inside them, which is the same question one level down and needs the same
# answer:
#   * a SYMLINK is refused, DANGLING included. A redirection through a link at
#     streak/<runner name> creates or truncates the file the link names, OUTSIDE
#     the directory the marker proves this sweep owns, and a below-threshold
#     observation of an ordinary busy runner is all it takes to reach the write.
#     -L is tested FIRST and on its own, because a dangling link satisfies
#     neither -e nor -f and would otherwise read as an ABSENCE.
#   * a directory, fifo, socket or device at that name holds something this sweep
#     did not write, so it is refused rather than written through or removed.
#   * a plain file owned by anybody else is refused for the same reason the
#     marker and the hand-off entries are: this sweep writes as the user it runs
#     as, so a file owned by another user is not one it wrote.
# ABSENT is sound and is the normal first observation of a runner.
# Refusing is LOUD in every case: a silent skip would leave a leak accruing no
# streak and a repair would be this sweep deciding what somebody elses file is.
slot_state_entry_is_plain_or_absent() {
  local path="$1" kind="$2"
  if [[ -L "${path}" ]]; then
    printf 'ci-janitor: sweep-5 %s %s is a SYMLINK — REFUSING, and neither that name nor the path it names was read, written or removed. This sweep only ever writes plain files under its state directory, so a link there is not state it wrote, and writing through it would create or truncate a file OUTSIDE the directory the state marker proves this sweep owns\n' \
      "${kind}" "${path}" >&2
    return 1
  fi
  if [[ ! -e "${path}" ]]; then
    return 0
  fi
  if [[ ! -f "${path}" ]]; then
    printf 'ci-janitor: sweep-5 %s %s EXISTS but is NOT a plain file (a directory, a fifo, a socket or a device) — REFUSING, and nothing was read, written or removed, because this sweep only ever writes plain files under its state directory\n' \
      "${kind}" "${path}" >&2
    return 1
  fi
  if [[ ! -O "${path}" ]]; then
    printf 'ci-janitor: sweep-5 %s %s is NOT owned by the user this tick runs as — REFUSING, and nothing was read, written or removed, because a file this sweep cannot have written is not one it may overwrite or delete\n' \
      "${kind}" "${path}" >&2
    return 1
  fi
  return 0
}

# Put the bytes of one state file in place so they can NEVER land anywhere but
# the name asked for. The record is staged in the SAME directory and RENAMED onto
# the target, which is what makes the guarantee hold under a race: rename(2)
# replaces the NAME and never follows a symlink sitting at it, so a link planted
# between the check above and this write is REPLACED rather than written through,
# and no reader can ever see a half-written record. A plain ``> target``
# redirection has neither property — it follows a link at the target and it
# truncates before it writes. Exclusive creation (noclobber, or the ln the marker
# claim uses) is the wrong primitive here for the opposite reason: a streak file
# is UPDATED on every tick of an episode, so a write that refuses an existing
# name would have to unlink first and would reopen the very window this closes.
# The staging name is dot-prefixed, so the hand-off reset glob, the host-layer
# request glob and the per-runner streak lookup can none of them see it, and it
# is removed on every path out, winning or failing.
slot_state_write_file() {
  local target="$1" kind="$2" body="$3" dir tmp err
  if ! slot_state_entry_is_plain_or_absent "${target}" "${kind}"; then
    return 1
  fi
  dir="${target%/*}"
  if ! tmp="$(mktemp "${dir}/.staging.XXXXXX" 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot stage the %s beside %s (%s) — REFUSING, and the target was not touched\n' \
      "${kind}" "${target}" "$(printf '%s' "${tmp}" | tr '\n' ' ')" >&2
    return 1
  fi
  if ! err="$({ printf '%s\n' "${body}" > "${tmp}"; } 2>&1)"; then
    rm -f "${tmp}"
    printf 'ci-janitor: sweep-5 cannot write the staged %s for %s (%s) — REFUSING, and the target was not touched\n' \
      "${kind}" "${target}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
    return 1
  fi
  if ! err="$(mv -f "${tmp}" "${target}" 2>&1)"; then
    rm -f "${tmp}"
    printf 'ci-janitor: sweep-5 cannot put the %s in place at %s (%s) — REFUSING, and the target still holds whatever it held before\n' \
      "${kind}" "${target}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
    return 1
  fi
}

# The ONE shape a runner id may take anywhere in sweep-5: a POSITIVE decimal of
# at most 19 digits, unanchored so it can be embedded in a wider record regex.
#
# Positivity is load-bearing, not cosmetic. A permissive ``[0-9]{1,19}`` accepts
# ``0``, and the Actions jobs API states ``runner_id: 0`` for a job it has not
# put on a runner. Accepted as an id, that row joins the ASSIGNMENT set under
# the name of a runner that cannot exist, so the busy runner really holding the
# slot stays unassigned; candidacy here is reached by ELIMINATION, so that
# runner accrues a leak streak and is eventually handed off — a reclaim of a
# runner doing work, the single worst direction this sweep can fail in. Every
# all-zero form (``0``, ``00``, ``000``) is refused for the same reason.
#
# A leading-zero form such as ``012`` is refused too, deliberately. Nothing in
# the Actions API zero-pads a runner id, so such a value did not come from the
# place this scan believes it did, and reading it as 12 would attribute a job to
# a runner on a guess about the writer. Refusing it routes the row to the
# unattributed / untrackable path, which reddens the tick and BLOCKS a reclaim
# instead of enabling one, so the guess is never needed.
#
# Every site that decides whether something is a runner id uses this: the roster
# row scan, the job-assignment parse, the leak-streak record reader and the
# hand-off request recogniser. A single-site rule drifts, and a site left
# permissive re-opens the reclaim-a-busy-runner path on its own.
SLOT_RUNNER_ID_RE='[1-9][0-9]{0,18}'

# A leak-streak record is EXACTLY the id of the runner that opened the streak
# followed by two space-separated epochs of at most 12 digits, and nothing else:
# ``<runner_id> <first_seen> <last_seen>``.
#
# The id is IN the record because the streak FILE is keyed by the runner NAME,
# and an Actions runner name is REUSABLE: deleting runner id 24 and registering
# the same host again yields a FRESH runner id (say 30) under the SAME name. A
# name-only record would hand id 30 the near-threshold age accrued by id 24, and
# the very first ordinary busy/unassigned transition of the new runner would
# read as already past the leak line — the whole persistence window that makes
# this sweep safe bypassed on a runner nothing has ever observed leaking. A
# record whose id does not match the runner registered under that name today
# therefore restarts the streak (below), which only ever DELAYS a reclaim.
#
# Checking only the FIRST and LAST space-delimited token would let a middle
# token through, and the record ``1 garbage <now>`` would then read as a streak
# opened at epoch 1 and be reclaimed on its very first observation, straight
# past the persistence window. The 12-digit epoch bound keeps every value inside
# a machine integer whatever wrote the file; the id bound is the shared
# positive runner-id shape above, the same one the roster scan accepts. Any
# OTHER shape — including a
# two-epoch record carrying no identity at all — fails this check as a WHOLE and
# is refused BY NAME below, never re-read as if it were a valid streak.
slot_streak_record_is_valid() {
  local record_re="^${SLOT_RUNNER_ID_RE} [0-9]{1,12} [0-9]{1,12}\$"
  [[ "$1" =~ ${record_re} ]]
}

# The first line every reclaim request this sweep writes opens with. One helper,
# read both by the hand-off cleanup and by the legacy-directory adoption, so the
# two can never disagree about what a request looks like.
slot_request_first_line_is_valid() {
  local id_re="^runner_id=${SLOT_RUNNER_ID_RE}\$"
  [[ "$1" =~ ${id_re} ]]
}

# Echo an EXISTING streak record, having proved this process can both READ it and
# PARSE it as a whole. Either fault is a refusal (non-zero, named), never a value
# the caller could mistake for a fresh observation: echoing a zero-age reading on
# a read fault would, with a write-only state file, exit every tick cleanly while
# the streak could never accumulate to a hand-off. Split out of the age
# computation below so each function stays one readable unit inside the size cap.
slot_streak_read_record() {
  local state_file="$1" raw read_err detail
  # An entry that is not a plain file this sweep can account for is refused
  # BEFORE it is opened: reading a streak through a symlink measures the age of
  # whatever file the link names, and a record parsed out of somebody elses file
  # is not an observation of this runner at all.
  if ! slot_state_entry_is_plain_or_absent "${state_file}" "leak streak"; then
    return 1
  fi
  read_err="$(mktemp)"
  if ! raw="$(cat "${state_file}" 2>"${read_err}")"; then
    detail="$(tr '\n' ' ' < "${read_err}")"
    rm -f "${read_err}"
    printf 'ci-janitor: sweep-5 cannot READ leak streak %s (%s) — REFUSING, because reporting a zero-age observation here would exit every tick cleanly while the leak never accumulates to a hand-off\n' \
      "${state_file}" "${detail:-cat failed without stderr}" >&2
    return 1
  fi
  rm -f "${read_err}"
  if ! slot_streak_record_is_valid "${raw}"; then
    printf 'ci-janitor: sweep-5 leak streak %s is MALFORMED (%s) — expected exactly a runner id and two space-separated epochs, of at most 19 and 12 digits; REFUSING, because an age measured from a record this process cannot parse is not an observation\n' \
      "${state_file}" "$(printf '%s' "${raw}" | tr -d '[:cntrl:]' | cut -c1-160)" >&2
    return 1
  fi
  printf '%s\n' "${raw}"
}

# Echo the epoch at which the CURRENT unbroken leak streak for this runner
# started. A record this process cannot read or parse propagates the refusal
# raised above rather than an age. An ABSENT record is not a fault at all — it is
# the normal first observation of a runner and opens the streak at ``now``; so
# does a well-formed record that no longer describes CONSECUTIVE observations
# ending now, and so does one opened by a DIFFERENT runner id than the one
# registered under this name today. Those three restart the clock, which only
# ever DELAYS a reclaim: the one direction that can never touch a healthy runner.
slot_streak_first_seen() {
  local state_file="$1" runner_id="$2" now="$3" stale="$4"
  local raw epochs record_id first last
  # -L as well as -e, so a DANGLING symlink is carried into the read below and
  # REFUSED there as the unaccounted entry it is, instead of satisfying neither
  # -e nor -f and being mistaken for an absent record that opens a fresh streak
  # (which would then be written straight through the link).
  if [[ ! -e "${state_file}" && ! -L "${state_file}" ]]; then
    printf '%s\n' "${now}"
    return 0
  fi
  if ! raw="$(slot_streak_read_record "${state_file}")"; then
    return 1
  fi
  # Compared as TEXT against the roster id, which the caller has already pinned
  # to the same digits-only shape: no arithmetic runs on either side, so a
  # leading zero can never be read as octal here.
  record_id="${raw%% *}"
  epochs="${raw#* }"
  if [[ "${record_id}" != "${runner_id}" ]]; then
    printf 'ci-janitor: sweep-5 restarting leak streak %s: it was opened by runner id %s, but the runner registered under that name today is id %s — a re-registered runner reusing the name is a FRESH identity and must open its own streak at zero, never inherit the age of the registration it replaced\n' \
      "${state_file}" "${record_id}" "${runner_id}" >&2
    printf '%s\n' "${now}"
    return 0
  fi
  # 10# pins base 10 on every use INCLUDING the value echoed back to the caller:
  # bash reads a leading zero as OCTAL, so an 08 would abort the tick mid-sweep.
  first=$(( 10#${epochs%% *} ))
  last=$(( 10#${epochs##* } ))
  if [[ "${first}" -gt "${now}" || "${last}" -gt "${now}" \
        || $(( now - last )) -gt "${stale}" ]]; then
    printf 'ci-janitor: sweep-5 restarting leak streak %s (first=%s last=%s now=%s stale_after=%ss) — the record no longer describes CONSECUTIVE observations ending now, so the age restarts at zero, which only DELAYS a reclaim\n' \
      "${state_file}" "${first}" "${last}" "${now}" "${stale}" >&2
    printf '%s\n' "${now}"
    return 0
  fi
  printf '%s\n' "${first}"
}

# Persist the leak streak of one runner (the runner id that owns it, the streak
# start, and THIS observation). Stamping the id is what lets the next tick tell a
# continuing streak from one inherited by a re-registration under the same name.
# A write failure means the streak can never accumulate, so the runner would
# never be reported however long it leaks — the silent-inert shape, never
# acceptable.
slot_streak_write() {
  local state_file="$1" runner_id="$2" first="$3" now="$4"
  if ! slot_state_write_file "${state_file}" "leak streak" \
      "${runner_id} ${first} ${now}"; then
    printf 'ci-janitor: sweep-5 cannot record the leak streak in %s (the fault is named above) — the streak can never accumulate, so this runner would NEVER be reported\n' \
      "${state_file}" >&2
    return 1
  fi
}

# Drop the leak streak of one runner once it is proven healthy, or after a reclaim
# request (backoff, so a request is never re-emitted every tick). A removal
# failure is LOUD: a surviving record reads as an OLDER streak next tick and
# would bring the next request FORWARD — the one forbidden direction.
slot_streak_clear() {
  local state_file="$1" reason="$2" rm_err detail
  # A removal is as much a licence as a write, so the same entry proof gates it:
  # rm on a link at streak/<runner name> would delete an entry this sweep never
  # wrote, and a repair here would be this sweep deciding what that entry is.
  if ! slot_state_entry_is_plain_or_absent "${state_file}" "leak streak"; then
    return 1
  fi
  rm_err="$(mktemp)"
  if ! rm -f "${state_file}" 2>"${rm_err}"; then
    detail="$(tr '\n' ' ' < "${rm_err}")"
    rm -f "${rm_err}"
    printf 'ci-janitor: sweep-5 cannot clear leak streak %s (%s) after %s — the surviving record reads as an older streak and would bring the next reclaim request FORWARD\n' \
      "${state_file}" "${detail:-rm failed without stderr}" "${reason}" >&2
    return 1
  fi
  rm -f "${rm_err}"
}

# Record one host-layer reclaim request. This process has NO authority over
# runner processes and no GitHub API frees a slot, so the request IS the whole
# remedy this layer can offer: host-janitor-tick.sh reads it and performs the
# restart through the canonical runner-maintain.sh drain gate.
#
# The epoch of the observation that opened the request is stamped INTO it. The
# request now outlives the tick that wrote it (see the hand-off lifecycle below),
# so how long it has stood unconsumed has to be measurable from the request
# itself; an mtime would describe the staged rename that put it in place rather
# than the observation, and it is not a fact the host layer can read back either.
slot_write_reclaim_request() {
  local request_file="$1" runner_id="$2" runner_status="$3" held="$4" evidence="$5" now="$6"
  local body
  body="$(printf 'runner_id=%s\nrunner_status=%s\nheld_seconds=%s\nrequested_epoch=%s\nevidence=%s' \
    "${runner_id}" "${runner_status}" "${held}" "${now}" "${evidence}")"
  if ! slot_state_write_file "${request_file}" "reclaim request" "${body}"; then
    printf 'ci-janitor: sweep-5 cannot write the reclaim request %s (the fault is named above) — the leaked slot cannot be handed to the host layer\n' \
      "${request_file}" >&2
    return 1
  fi
}

# Echo the epoch stamped into one hand-off request: the observation that OPENED
# it, or the later one that re-confirmed the same episode and rewrote it. It is
# what the age cap measures.
#
# A value this process cannot read or parse is a REFUSAL, never a substitute
# reading. A zero would read as an age of decades and DELETE a hand-off nothing
# has proved is over; a now would read as brand new and make it immortal. Neither
# is an observation, so the request is left exactly where it is and the fault is
# named for the operator.
slot_request_epoch() {
  local request_file="$1" line value epoch_re='^[0-9]{1,12}$'
  while IFS= read -r line; do
    case "${line}" in
      requested_epoch=*)
        value="${line#requested_epoch=}"
        if [[ "${value}" =~ ${epoch_re} ]]; then
          printf '%s\n' "${value}"
          return 0
        fi
        printf 'ci-janitor: sweep-5 hand-off request %s carries requested_epoch %s, which is not an epoch of at most 12 digits — REFUSING to age it, so the request STAYS in place\n' \
          "${request_file}" "$(printf '%s' "${value}" | tr -d '[:cntrl:]' | cut -c1-40)" >&2
        return 1
        ;;
    esac
  done < "${request_file}"
  printf 'ci-janitor: sweep-5 hand-off request %s carries no requested_epoch line, so how long it has stood unconsumed cannot be measured — REFUSING to age it, so the request STAYS in place\n' \
    "${request_file}" >&2
  return 1
}

# Whether one runner name is among the names THIS tick observed healthy, which is
# the ONLY proof this sweep has that a leak episode ended. Compared as text, one
# name per line, never through a case pattern: a registered runner name may
# legally carry a glob metacharacter, and a pattern match would then answer about
# a name nothing ever observed.
slot_name_was_proven_healthy() {
  local wanted="$1" observed="$2" name
  while IFS= read -r name; do
    if [[ -n "${name}" && "${name}" == "${wanted}" ]]; then
      return 0
    fi
  done <<< "${observed}"
  return 1
}

# Prove the identity of one sweep-5 state directory before anything reads, writes
# or DELETES inside it. The reset below removes files, and the streak helpers
# remove and write them, so the directory those operations land in must be a REAL
# directory this user owns:
#   * a SYMLINK is refused outright. The reset is a glob over the hand-off child,
#     and a glob traverses a symlinked directory transparently, so a pre-existing
#     link pointing at a directory of ordinary files would have an ordinary tick
#     delete that directory contents. Nothing about the entries the glob returns
#     distinguishes that case, which is why the DIRECTORY is validated here
#     instead of the paths being filtered afterwards.
#   * a non-directory is refused: the streaks and the hand-off both live under it
#     as files.
#   * a directory owned by anybody else is refused: this sweep did not create it,
#     so its contents are not files this sweep wrote.
# A path that does not EXIST is sound — it is the first tick on this host, the
# reset glob matches nothing and mkdir -p creates it further down.
slot_state_dir_is_sound() {
  local dir="$1"
  if [[ -L "${dir}" ]]; then
    printf 'ci-janitor: sweep-5 state directory %s is a SYMLINK — REFUSING, because the hand-off reset globs through it and would delete the contents of whatever directory the link names; point CI_JANITOR_SLOT_STATE_DIR at a real directory owned by the user this tick runs as\n' \
      "${dir}" >&2
    return 1
  fi
  if [[ ! -e "${dir}" ]]; then
    return 0
  fi
  if [[ ! -d "${dir}" ]]; then
    printf 'ci-janitor: sweep-5 state path %s EXISTS but is NOT a directory — REFUSING, because the leak streaks and the host hand-off both live under it as files\n' \
      "${dir}" >&2
    return 1
  fi
  if [[ ! -O "${dir}" ]]; then
    printf 'ci-janitor: sweep-5 state directory %s is NOT owned by the user this tick runs as — REFUSING, because a directory this sweep did not create may hold files it must never delete\n' \
      "${dir}" >&2
    return 1
  fi
  return 0
}
