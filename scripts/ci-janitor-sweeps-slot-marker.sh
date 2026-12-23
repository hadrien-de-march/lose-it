# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 7 of 15: sweep-5 state-dir ownership markers and the cause-aware rerun counters.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# Prove that the marker records THIS repository, not merely SOME repository that
# ran this sweep. The owner line is a constant every consumer stamps, so on its
# own it makes two repositories pointed at one CI_JANITOR_SLOT_STATE_DIR accept
# each other state: each would read the other per-runner streaks and DELETE the
# other pending hand-off requests on the reset, silently dropping a reclaim the
# host layer had not yet acted on. Two repositories therefore MUST NOT share one
# state directory — the streaks and the hand-off are per-repository facts and
# nothing about a file under that directory says which repository wrote it — so
# the refusal names both repositories and the fix. Compared against the same REPO
# value the writer below stamps, and case-insensitively, exactly as every other
# repository comparison in this script: GitHub slugs are case-insensitive, so a
# differently-cased spelling of the SAME repository is not a foreign claim.
slot_state_marker_repo_is_ours() {
  local marker="$1" repo_line="$2" claimed
  claimed="${repo_line#repo=}"
  if [[ "${repo_line}" != repo=* || -z "${claimed}" ]]; then
    printf 'ci-janitor: sweep-5 state marker %s carries no repository line on its second line (read %s), so it cannot say which repository claimed the directory around it — REFUSING, because a marker this sweep writes always records one, and nothing in the directory was read, written or deleted\n' \
      "${marker}" "$(printf '%s' "${repo_line}" | tr -d '[:cntrl:]' | cut -c1-80)" >&2
    return 1
  fi
  if ! repository_names_equal "${claimed}" "${REPO}"; then
    printf 'ci-janitor: sweep-5 state marker %s records that the directory around it was claimed by repository %s, but this tick runs for %s — REFUSING, and nothing in the directory was read, written or deleted. The leak streaks and the pending host hand-off requests under it are facts about the OTHER repository, and no property of those files says so, so proceeding would report its runners as this pool leaks and would DELETE reclaim requests the host layer has not acted on yet. Give each repository its own CI_JANITOR_SLOT_STATE_DIR; one directory can only ever belong to one of them\n' \
      "${marker}" "${claimed}" "${REPO}" >&2
    return 1
  fi
  return 0
}

# Prove that the MARKER found in a state directory is the one this sweep writes,
# so that "a file of that name exists" can never stand in for provenance. It must
# be a plain file this user owns whose FIRST line is the exact owner line the
# writer below stamps and whose SECOND line names this repository; anything else
# is somebody elses file that merely occupies the name, or another repository
# state, and the directory around it is then not this sweep janitor state. Returns 1 for a marker that is not ours
# and 2 for one that could not be read, which proves neither.
slot_state_marker_is_ours() {
  local marker="$1" owner="$2" head_lines first_line repo_line
  if [[ -L "${marker}" || ! -f "${marker}" ]]; then
    printf 'ci-janitor: sweep-5 state marker %s is NOT a plain file (a symlink, a directory or a device) — REFUSING, because the marker is the only proof that this sweep owns the directory around it, and nothing in it was read, written or deleted\n' \
      "${marker}" >&2
    return 1
  fi
  if [[ ! -O "${marker}" ]]; then
    printf 'ci-janitor: sweep-5 state marker %s is NOT owned by the user this tick runs as — REFUSING, because a marker this sweep cannot have written proves nothing about the directory around it, and nothing in it was read, written or deleted\n' \
      "${marker}" >&2
    return 1
  fi
  if ! head_lines="$(head -n 2 "${marker}" 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot READ its state marker %s (%s) — REFUSING, because an unreadable marker proves nothing, and nothing in the directory was read, written or deleted\n' \
      "${marker}" "$(printf '%s' "${head_lines}" | tr '\n' ' ' | cut -c1-120)" >&2
    return 2
  fi
  first_line="${head_lines%%$'\n'*}"
  # A marker of a single line leaves the remainder equal to the whole, which is
  # an ABSENT repository line rather than a repository named after the owner.
  repo_line="${head_lines#*$'\n'}"
  if [[ "${repo_line}" == "${head_lines}" ]]; then
    repo_line=""
  fi
  if [[ "${first_line}" != "${owner}" ]]; then
    printf 'ci-janitor: sweep-5 state marker %s does not open with the owner line this sweep stamps (read %s) — REFUSING, because the directory around it is then not janitor state, and nothing in it was read, written or deleted\n' \
      "${marker}" "$(printf '%s' "${first_line}" | tr -d '[:cntrl:]' | cut -c1-80)" >&2
    return 1
  fi
  slot_state_marker_repo_is_ours "${marker}" "${repo_line}"
}

# Put the staged marker in place ATOMICALLY and EXCLUSIVELY, so that exactly ONE
# racing tick can ever claim a directory that carried no marker. Creating a hard
# LINK is the primitive: link creation FAILS when the name already exists, and it
# is atomic on a single filesystem, which the staging file is guaranteed to share
# with the marker because it was staged beside it. A rename that overwrites, and a
# test-then-write, both leave the claim last-writer-wins instead: two first ticks
# for DIFFERENT repositories pointed at one initially empty state directory would
# each pass the no-marker check and then stamp over the other, after which the
# repository validation above answers about whoever wrote LAST and each deletes
# the other pending hand-off requests. The loser does NOT retry the claim: it
# RE-READS the marker that is now present and goes through the ordinary
# validation, so a same-repository winner is accepted and a foreign one is
# refused loudly with the streaks and the pending requests untouched. The staging
# file is removed on every path, winning or losing, so no directory this sweep
# claims is left holding one.
slot_state_marker_link_into_place() {
  local tmp="$1" marker="$2" owner="$3" err
  if err="$(ln "${tmp}" "${marker}" 2>&1)"; then
    rm -f "${tmp}"
    return 0
  fi
  rm -f "${tmp}"
  if [[ -e "${marker}" || -L "${marker}" ]]; then
    slot_state_marker_is_ours "${marker}" "${owner}"
    return $?
  fi
  printf 'ci-janitor: sweep-5 cannot put its state marker in place at %s (%s) and no marker is there afterwards, so nothing else claimed it either — REFUSING, because an unmarked directory can never be proven to be janitor state and every later tick would refuse it\n' \
    "${marker}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
  return 1
}

# CLAIM a state directory by stamping the marker that makes it janitor state from
# here on. Written under a unique name in the SAME directory and then LINKED into
# place by the helper above, so two ticks racing the claim can never expose a
# half-written marker to the other reader, neither has to test the target and then
# write it, and only one of them wins the name.
# Every fault is loud: a directory that could not be claimed is one whose streak
# files could never be proven ours again, so the leak would go unreported forever.
slot_state_dir_write_marker() {
  local dir="$1" marker="$2" owner="$3" now="$4" tmp err
  if ! err="$(mkdir -p "${dir}" 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot create its state directory %s (%s) — REFUSING, because no leak streak can be tracked there and a leaked slot would go unreported\n' \
      "${dir}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
    return 1
  fi
  if ! tmp="$(mktemp "${marker}.XXXXXX" 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot stage its state marker beside %s (%s) — REFUSING, because an unmarked directory can never be proven to be janitor state and every later tick would refuse it\n' \
      "${marker}" "$(printf '%s' "${tmp}" | tr '\n' ' ')" >&2
    return 1
  fi
  if ! err="$({ printf '%s\nrepo=%s\nclaimed_epoch=%s\ncontents=per-runner leak streaks under streak/ and host hand-off requests under reclaim/, both written and DELETED by that sweep\n' \
      "${owner}" "${REPO}" "${now}" > "${tmp}"; } 2>&1)"; then
    rm -f "${tmp}"
    printf 'ci-janitor: sweep-5 cannot write its state marker %s (%s) — REFUSING, because an unmarked directory can never be proven to be janitor state and every later tick would refuse it\n' \
      "${marker}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
    return 1
  fi
  slot_state_marker_link_into_place "${tmp}" "${marker}" "${owner}"
}

# Decide, by PROVENANCE rather than by plausibility, whether the configured state
# directory is one this sweep may read, write and DELETE inside.
#
# Ownership and shape cannot answer that question: a directory this user happens
# to own, holding a file that happens to be named streak/<some runner name>, is
# indistinguishable from janitor state by inspection alone, and an ordinary
# healthy observation of a runner of that name would DELETE that file. So the
# sweep stamps a marker of its own when it takes the directory, and treats no
# directory as janitor state without it. The decision table:
#
#   ABSENT                       -> create it, stamp the marker, proceed. First tick.
#   present WITH our marker      -> ours, proceed.
#   present, no marker, EMPTY    -> adopt it: stamp the marker, proceed. There is
#                                   nothing there to lose, and this is also the
#                                   shape a tick that was interrupted between
#                                   mkdir and the stamp leaves behind.
#   present, no marker, NOT empty -> REFUSE loudly, having read, written and
#                                   deleted nothing.
#   present, no marker, emptiness
#   NOT OBSERVABLE               -> REFUSE loudly. A listing that fails proves
#                                   nothing either way, and only one of the two
#                                   readings can destroy anything.
#
# The guarantee therefore stops depending on what the directory happens to look
# like: a pre-existing tree can never be mistaken for janitor state, whoever owns
# it and whatever it contains. The symlink, non-directory and owner checks above
# remain as defence in depth.
slot_state_dir_is_ours() {
  local dir="$1" marker="$2" owner="$3" now="$4" entries listing_status
  if [[ -e "${marker}" || -L "${marker}" ]]; then
    slot_state_marker_is_ours "${marker}" "${owner}"
    return $?
  fi
  if [[ -d "${dir}" ]]; then
    # Dot entries included, and the EXIT STATUS is captured alongside the output
    # rather than the output being read as the whole answer. This function runs
    # under an if, which disables errexit for everything it calls, so a find that
    # fails while printing NOTHING would otherwise leave entries empty and the
    # directory would be adopted and stamped on a listing that never happened.
    # Any non-zero status is therefore NOT PROVEN EMPTY on its own, whether or
    # not anything was printed: the refusing direction is the one that cannot
    # destroy anything.
    entries="$(find "${dir}" -mindepth 1 -maxdepth 1 2>&1)"
    listing_status=$?
    if [[ "${listing_status}" -ne 0 ]]; then
      printf 'ci-janitor: sweep-5 cannot PROVE its state directory %s is EMPTY: listing it FAILED (find exit %s, output %s) and it carries no %s marker written by this sweep — REFUSING, and nothing in it was read, written or deleted. A listing that fails is not an observation of an empty directory, so adopting the directory on it would stamp the marker over a pre-existing tree whose names collide with the per-runner streak files this sweep keeps (streak/<runner name>) and a later tick would DELETE them\n' \
        "${dir}" "${listing_status}" "$(printf '%s' "${entries}" | tr '\n' ' ' | cut -c1-200)" "${marker##*/}" >&2
      return 1
    fi
    if [[ -n "${entries}" ]]; then
      printf 'ci-janitor: sweep-5 state directory %s EXISTS, is NOT EMPTY (observed %s) and carries no %s marker written by this sweep — REFUSING: it is not janitor state, and nothing in it was read, written or deleted. A pre-existing tree whose names collide with the per-runner streak files this sweep keeps (streak/<runner name>) would otherwise have an ordinary healthy observation DELETE them, and no property of those files distinguishes that case. Point CI_JANITOR_SLOT_STATE_DIR at a path this sweep can claim (absent, or empty) and the next tick stamps the marker itself\n' \
        "${dir}" "$(printf '%s' "${entries}" | tr '\n' ' ' | cut -c1-200)" "${marker##*/}" >&2
      return 1
    fi
  fi
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY RUN: would claim ${dir} as the sweep-5 state directory by stamping ${marker}"
    return 0
  fi
  slot_state_dir_write_marker "${dir}" "${marker}" "${owner}" "${now}"
}

# Prove that one entry of the hand-off directory is a reclaim request THIS sweep
# wrote, before the reset removes it. Every property tested is one the writer
# above guarantees: the entry NAME is the runner name (a safe single path
# component), the entry is a plain file owned by this user, and its first line is
# the runner_id line every request opens with. An entry failing any of them is a
# file this sweep did not write, and the reset is not a licence to empty whatever
# directory it was pointed at, so it is REFUSED rather than deleted.
slot_stale_request_is_recognised() {
  local path="$1" base first_line
  base="${path##*/}"
  if ! slot_runner_name_is_safe "${base}"; then
    printf 'ci-janitor: sweep-5 hand-off entry %s is named by something that is not a safe single path component, so this sweep can never have written it — REFUSING to remove it\n' "${path}" >&2
    return 1
  fi
  if [[ -L "${path}" || ! -f "${path}" ]]; then
    printf 'ci-janitor: sweep-5 hand-off entry %s is NOT a plain file (a symlink, a directory or a device) — REFUSING to remove it, because this sweep only ever writes plain reclaim-request files here\n' "${path}" >&2
    return 1
  fi
  if [[ ! -O "${path}" ]]; then
    printf 'ci-janitor: sweep-5 hand-off entry %s is NOT owned by the user this tick runs as — REFUSING to remove a file this sweep did not write\n' "${path}" >&2
    return 1
  fi
  # An unreadable entry is refused on its own terms, carrying whatever head said:
  # a file this sweep cannot even open is certainly not one it may delete.
  if ! first_line="$(head -n 1 "${path}" 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot READ hand-off entry %s (%s) — REFUSING to remove an entry this sweep cannot recognise\n' \
      "${path}" "$(printf '%s' "${first_line}" | tr '\n' ' ' | cut -c1-120)" >&2
    return 1
  fi
  if ! slot_request_first_line_is_valid "${first_line}"; then
    printf 'ci-janitor: sweep-5 hand-off entry %s does not open with the runner_id line every reclaim request this sweep writes carries (read %s) — REFUSING to remove a file this sweep did not write\n' \
      "${path}" "$(printf '%s' "${first_line}" | tr -d '[:cntrl:]' | cut -c1-60)" >&2
    return 1
  fi
  return 0
}

# Decode ONE @tsv field back into the value GitHub reported, into the global
# slot_tsv_decoded.
#
# @tsv is NOT a raw transport: it escapes a backslash as two characters and a
# tab, newline or carriage return inside a value as the two characters t, n or r
# behind one. Splitting the stream on its delimiters alone therefore yields a
# runner NAME that is not the runner name as soon as it carries a backslash,
# while the host layer matches the hand-off against the agentName in the runner
# config — the ORIGINAL spelling — so the ownership lookup misses and the leaked
# slot is never reclaimed. This is the EXACT inverse of that escaping and nothing
# else: one left-to-right scan, the four escapes @tsv can emit, and a refusal on
# any other, so the producer encoding and this decoding are the same map read in
# opposite directions rather than two independent guesses.
#
# The value is handed back through a global rather than echoed because command
# substitution strips trailing newlines: a name whose last character @tsv encoded
# would come back SHORTER than the name the host layer matches against.
slot_tsv_decoded=""
slot_tsv_decode() {
  local rest="$1" out="" ch next
  while [[ -n "${rest}" ]]; do
    ch="${rest:0:1}"
    rest="${rest:1}"
    if [[ "${ch}" != '\' ]]; then
      out="${out}${ch}"
      continue
    fi
    next="${rest:0:1}"
    rest="${rest:1}"
    local __r__slot_tsv_unescape=''
    _slot_tsv_unescape
    [[ -z "$__r__slot_tsv_unescape" ]] || return "$__r__slot_tsv_unescape"
  done
  slot_tsv_decoded="${out}"
}

# Append the character one TSV escape stands for; an unknown escape fails the decode
# Split out of slot_tsv_decode for the size cap (#1489) and called in place, so it runs in slot_tsv_decode's
# scope.
_slot_tsv_unescape() {
  case "${next}" in
    '\') out="${out}\\" ;;
    t) out="${out}"$'\t' ;;
    n) out="${out}"$'\n' ;;
    r) out="${out}"$'\r' ;;
    *) { __r__slot_tsv_unescape=1; return 0; } ;;
  esac
  return 0
}


# Put back every leak-streak record the post-gate drain had ALREADY removed when
# a later removal in the same drain failed. The drain must be all-or-nothing with
# respect to what the NEXT sweep reads: a failed drain exits this tick non-zero
# and host-janitor-tick.sh then never reaches its reclaim loop, so NONE of the
# requests handed over on this tick was consumed. A streak cleared while its
# request still waits leaves that runner with no accrued age at all, so the day
# its episode does end (or its request reaches the age cap) the leak restarts
# from zero and costs a whole fresh persistence window, while the runner whose
# removal failed keeps its age and is re-requested at once. Restoring the removed
# records puts every handed-over runner back into ONE state, the one the pending
# requests all agree with.
slot_restore_streaks() {
  local drained="$1" path runner_id first last rc=0
  while IFS=$'\t' read -r path runner_id first last; do
    [[ -n "${path}" ]] || continue
    if ! slot_streak_write "${path}" "${runner_id}" "${first}" "${last}"; then
      rc=1
    fi
  done <<< "${drained}"
  return "${rc}"
}

# ── Cause-aware rerun gates: the review block and the exact-head ceiling ──
#
# Sweep 2 used to collapse every cancelled-without-verdict head into one answer
# ("rerun it"). Two of the causes it collapsed have a different correct action,
# measured on the donor fleet:
#   * a NON-DEFERRABLE review block (DESIGN_CONFLICT, or HIGH without the
#     `ultramerge` label). scripts/ci-review-block-cancel.sh cancels the run
#     itself to free the heavy lanes; a rerun re-runs the same review on the
#     same code and is cancelled again. Heads reached SEVEN cancelled attempts
#     that way. It needs a COMMIT, not a retrigger.
#   * a head whose reruns keep dying for a reason nothing here can see. The
#     K-cancel breaker bounds the RATE, and a rate bound alone still reached
#     fifty attempts over two days on an unchanging head. A bound on the TOTAL
#     per EXACT head is what terminates, and a new commit resets it.
# Both refusals post ONE notice per head to the PR thread, where the person
# acting can read it; a correct diagnosis in a host log reaches nobody.

#: Where the per-EXACT-HEAD counters live: one directory per key holding one
#: atomically-created file per recorded tick (see janitor_head_counter). Per
#: repository, so two consumers on one host never share a budget.
JANITOR_STATE_DIR="${CI_JANITOR_STATE_DIR:-${HOME:-/tmp}/.hstack/ci-janitor/${REPO//\//-}}"
#: Total janitor reruns ONE exact head may receive before the janitor stops and
#: says so. Twice the K-cancel breaker's K leaves room for genuine flakes.
JANITOR_MAX_HEAD_ATTEMPTS_DEFAULT=6
#: Consecutive ticks the review-block probe may return no decision for the same
#: head before the thread is told (~30 min at a 180s tick). The skip itself is
#: correct — acting blind is forbidden — but an unannounced skip is forever.
JANITOR_MAX_NO_DECISION_TICKS_DEFAULT=10
#: The line the notice idempotency probe greps for. It carries the reason kind
#: and the head SHA, so one notice is posted per head per reason.
JANITOR_FUTILE_RERUN_MARKER="ci-janitor: futile-rerun notice"

# janitor_counter_dir <kind> <head_sha>
# — echo the counter's directory, created, or nothing (with a LOUD reason) when
#   it cannot be used. A head SHA comes from the API; it is validated before it
#   becomes a path, because an unchecked key is how a traversal reaches the
#   state directory.
janitor_counter_dir() {
  local kind="$1" head_sha="$2" key path err
  key="${kind}-${head_sha}"
  case "${key}" in
    *[!A-Za-z0-9._-]*)
      printf 'ci-janitor: refusing counter key %q — not [A-Za-z0-9._-]; this head has NO ceiling this tick\n' "${key}" >&2
      return 0 ;;
  esac
  path="${JANITOR_STATE_DIR}/${key}"
  # A dry run writes nothing, a directory included; an absent one reads as 0.
  if [[ -n "${DRY_RUN:-}" ]]; then
    printf '%s' "${path}"
    return 0
  fi
  if ! err="$(mkdir -p "${path}" 2>&1)"; then
    printf 'ci-janitor: could not create the counter directory %s (%s) — the exact-head ceiling and the no-decision escalation are INACTIVE this tick; the K-cancel breaker still bounds the rate\n' \
      "${path}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
    return 0
  fi
  printf '%s' "${path}"
}

# janitor_counter_value <dir>
# — echo how many ticks the directory records. An ABSENT directory is 0, not a
#   fault: `clear` removes it and the two janitor layers tick concurrently, so a
#   clear landing between janitor_counter_dir and this scan is routine. A scan
#   that fails on a directory that EXISTS is a real fault, named with the
#   scanner's own words and still read as 0 (every gate here may only DELAY a
#   rerun, never refuse one forever). No pipeline and no `2>/dev/null`: the
#   status is captured explicitly so `set -e` never decides it.
janitor_counter_value() {
  local dir="$1" scan status=0 line count=0
  if [[ ! -d "${dir}" ]]; then
    printf '0'
    return 0
  fi
  scan="$(find "${dir}" -type f -name 'tick.*' -exec printf 'tick\n' ';' 2>&1)" || status=$?
  if (( status != 0 )); then
    if [[ ! -d "${dir}" ]]; then
      printf '0'
      return 0
    fi
    printf 'ci-janitor: could not scan the counter directory %s (find exit %s): %s — treated as 0, so the ceiling does not trip this tick and the remaining sweeps continue\n' \
      "${dir}" "${status}" "$(printf '%s' "${scan}" | tr '\n' ' ')" >&2
    printf '0'
    return 0
  fi
  while IFS= read -r line; do
    [[ "${line}" == "tick" ]] && count=$(( count + 1 ))
  done <<< "${scan}"
  printf '%s' "${count}"
}
