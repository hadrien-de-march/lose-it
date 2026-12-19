# shellcheck shell=bash
# runner-self-heal.sh, part 3 of 5 (loop). Sourced by runner-self-heal.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_new_loop_message_since() {
  # Whether the bytes appended to log $1 SINCE byte offset $2 contain at least one
  # FURTHER ``Job cancellation request $3 received``.
  #   0 = the loop wrote again, 1 = it did not, 2 = the appended region could not
  #   be read (reason in ``_CANCEL_LOOP_ERR``).
  # The whole-file tail cannot answer this question at all: it still holds the old
  # repeats for as long as they stay inside the tail window, whether or not the
  # loop is still running. Only the newly written region can.
  local path="$1" from="$2" guid="$3" sink new_text count
  _CANCEL_LOOP_ERR=""
  sink="$(mktemp)"
  if ! new_text="$(tail -c "+$(( from + 1 ))" "$path" 2>"$sink")"; then
    _CANCEL_LOOP_ERR="cannot read the bytes appended to ${path} since the re-confirmation began: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 2
  fi
  rm -f "$sink"
  [[ -n "$new_text" ]] || return 1
  if ! _count_matches "Job cancellation request ${guid} received" "$new_text"; then
    _CANCEL_LOOP_ERR="cannot count further repeats of cancellation request ${guid} in the region appended to ${path}: ${_COUNT_MATCHES_ERR:-<no stderr>}"
    return 2
  fi
  count="$_COUNT_MATCHES"
  (( ${count:-0} > 0 ))
}

_cancellation_loop_baseline() {
  # The byte boundary the pre-kill re-confirmation measures NEW loop evidence
  # from: the newest diag log of runner dir $1 and its size AT THE INSTANT THE
  # RE-CONFIRMATION BEGINS, in ``_CANCEL_LOOP_LOG`` / ``_CANCEL_LOOP_BASE_SIZE``.
  # 0 = baselined, 1 = there is no diag log to measure (nothing can ever prove
  # the loop is still spinning, so the caller must leave the runner alone),
  # 2 = UNOBSERVABLE with the reason in ``_CANCEL_LOOP_ERR``.
  local rc
  _CANCEL_LOOP_BASE_SIZE=""
  _newest_diag_log "$1"
  rc=$?
  [[ "$rc" -eq 0 ]] || return "$rc"
  _file_stamp "$_CANCEL_LOOP_LOG" || return 2
  _CANCEL_LOOP_BASE_SIZE="${_FILE_STAMP##*:}"
}

_cancellation_loop_advanced() {
  # The pre-kill re-confirmation. $1 = runner dir, $2 = the guid decided on.
  #   0 = the SAME loop is still WRITING: a further cancellation message for that
  #       job was appended AFTER this re-confirmation began — it is genuinely
  #       still spinning right now;
  #   1 = no further loop message arrived within the budget, or the loop is gone:
  #       the runner recovered on its own and must be left alone;
  #   2 = UNOBSERVABLE, reason in ``_CANCEL_LOOP_ERR``.
  # Neither freshness NOR mere growth can answer this. Freshness cannot, because a
  # cancellation that completes during the ownership checks between the decision
  # and here leaves the log inside the freshness window with its old repeating
  # tail. Growth cannot either: once the cancellation finishes the Listener goes on
  # writing ORDINARY lines, so ANY new byte would be read as proof the loop is
  # still spinning while the tail merely still holds the old repeats — killing a
  # runner that had already recovered. What must advance is the EVIDENCE OF THE
  # LOOP, so the repeating message is re-derived from the newly written region
  # alone rather than from the whole tail.
  #
  # The boundary is taken HERE and NOWHERE EARLIER. Measuring from a size stamped
  # back at the DECISION cannot answer "is it still spinning", only "did it write
  # at some point since then" — and every byte between the decision's stat and
  # this call is already spent: the decision stats the log BEFORE it reads the
  # tail, so a final cancellation line landing in that gap is a line the decision
  # ITSELF observed, yet it sits past the decision's recorded size and would be
  # re-read here as fresh proof; and a genuinely post-decision line written while
  # the ownership checks ran is equally consistent with a cancellation that has
  # since completed. Both shapes killed a runner that had already recovered.
  # Baselining at the start of the re-confirmation makes the evidence strictly
  # newer than the question, so only a loop that is spinning DURING the budget can
  # answer it. The measured loop wrote ~2 KB/s of exactly that message, so a live
  # one answers within a fraction of a second while a finished one never answers.
  local dir="$1" want_guid="$2" polls=0 rc mrc
  local base_path base_size now_size from
  _cancellation_loop_baseline "$dir"
  rc=$?
  [[ "$rc" -eq 0 ]] || return "$rc"
  base_path="$_CANCEL_LOOP_LOG"
  base_size="$_CANCEL_LOOP_BASE_SIZE"
  while :; do
    _cancellation_loop_guid "$dir"
    rc=$?
    [[ "$rc" -eq 2 ]] && return 2
    [[ "$rc" -eq 0 && "$_CANCEL_LOOP_GUID" == "$want_guid" ]] || return 1
    now_size="${_FILE_STAMP##*:}"
    # Same file, not truncated: the new region starts where the baseline saw the
    # end. A ROTATED (different newest path) or TRUNCATED (shorter) log was
    # created/rewritten after the baseline, so every byte of it is new.
    if [[ "$_CANCEL_LOOP_LOG" == "$base_path" ]] && (( ${now_size:-0} >= ${base_size:-0} )); then
      from="${base_size:-0}"
    else
      from=0
    fi
    _new_loop_message_since "$_CANCEL_LOOP_LOG" "$from" "$want_guid"
    mrc=$?
    [[ "$mrc" -eq 2 ]] && return 2
    [[ "$mrc" -eq 0 ]] && return 0
    (( polls >= CANCEL_LOOP_ADVANCE_WAIT * 5 )) && return 1
    sleep 0.2
    polls=$((polls + 1))
  done
}

_cancellation_loop_state_path() {
  # The evidence file for runner DIRECTORY $1, in ``_CANCEL_LOOP_STATE_PATH``.
  # Keyed by the runner's FULL identity, not its basename: runners may be nested
  # arbitrarily (the scan is depth-unbounded on purpose), so ``/pool/a/gpu`` and
  # ``/pool/b/gpu`` are two different runners with one basename. Sharing a record
  # made each overwrite the other's observation every tick, so with different
  # looping guids NEITHER ever reached a second consecutive observation and
  # neither was ever healed. The basename is kept as a human-readable prefix and
  # a digest of the canonical directory disambiguates; a digest is used rather
  # than an encoded path because a deeply nested runner would otherwise exceed
  # the filesystem name limit. 0 = keyed, 2 = no usable digest tool (reason in
  # ``_CANCEL_LOOP_ERR``) — never a guessed key that could collide.
  #
  # The readable prefix is TRUNCATED because a runner BASENAME is unbounded too.
  # The suffix this appends (``-`` + 16 digest chars + ``.cancel-loop``) is 29
  # bytes, so an unbounded prefix takes any basename of 227+ bytes past the
  # 255-byte component limit almost every filesystem enforces: EVERY observation
  # then fails with "file name too long", a second consecutive observation is
  # unreachable, and that runner can never be healed. Truncation costs nothing
  # because the prefix is decoration for a human reading the state directory —
  # the DIGEST is the whole identity, so two runners sharing a truncated prefix
  # still key to different files.
  local dir="$1" sha_err sum_err digest base
  _CANCEL_LOOP_STATE_PATH=""
  _CANCEL_LOOP_ERR=""
  sha_err="$(mktemp)"
  sum_err="$(mktemp)"
  if ! digest="$(printf '%s' "$dir" | shasum -a 256 2>"$sha_err")"; then
    digest="$(printf '%s' "$dir" | sha256sum 2>"$sum_err")" || digest=""
  fi
  digest="${digest%% *}"
  if [[ -z "$digest" ]]; then
    _CANCEL_LOOP_ERR="cannot derive a state key for ${dir}: shasum said [$(_clip_file_for_log "$sha_err" 150)] and sha256sum said [$(_clip_file_for_log "$sum_err" 150)]"
    rm -f "$sha_err" "$sum_err"
    return 2
  fi
  rm -f "$sha_err" "$sum_err"
  base="$(basename "$dir")"
  # BYTES, not characters. ``${base:0:N}`` counts CHARACTERS, so under a UTF-8
  # locale a basename of 63 four-byte characters yields a 252-byte prefix which,
  # with the 29-byte suffix, exceeds the 255-byte filename limit the budget was
  # calculated against. Every observation then fails to record, the guard can
  # never reach a SECOND consecutive observation, and the runner is silently
  # unhealable forever -- the same shape as the unwritable state directory this
  # function already reports (round-3 review MEDIUM). ``LC_ALL=C`` inside the
  # subshell makes the expansion byte-oriented; it costs one fork, and only on
  # the state-path derivation.
  local base_prefix
  base_prefix="$(LC_ALL=C; printf '%s' "${base:0:${CANCEL_LOOP_KEY_PREFIX_MAX}}")"
  _CANCEL_LOOP_STATE_PATH="${CANCEL_LOOP_STATE_DIR}/${base_prefix}-${digest:0:16}.cancel-loop"
}

_cancellation_loop_persisted() {
  # Three ANSWERS, never two:
  #   0 = the SAME guid was already recorded on the PREVIOUS tick — act on it;
  #   1 = FIRST observation, and it WAS recorded — wait for the next tick;
  #   2 = the observation could NOT be recorded; reason in ``_CANCEL_LOOP_ERR``.
  # 1 and 2 were once the same answer, so an UNWRITABLE state directory was
  # reported as a clean first observation: no record ever existed, the runner
  # could therefore never reach a SECOND consecutive observation, and so it could
  # never become eligible for healing — silently, forever. Requiring two
  # consecutive observations is what stops a burst during an ordinary
  # cancellation, or one unlucky read, from killing a live job, so a failure to
  # record that evidence has to be reported, not collapsed into success.
  local dir="$1" guid="$2" state prev sink
  _CANCEL_LOOP_ERR=""
  _cancellation_loop_state_path "$dir" || return 2
  state="$_CANCEL_LOOP_STATE_PATH"
  sink="$(mktemp)"
  if ! mkdir -p "$CANCEL_LOOP_STATE_DIR" 2>"$sink"; then
    _CANCEL_LOOP_ERR="cannot create the state directory ${CANCEL_LOOP_STATE_DIR}: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 2
  fi
  prev=""
  # An ABSENT record is the ordinary first-observation case; a record that exists
  # but cannot be READ is the same hidden failure as an unwritable directory.
  if [[ -e "$state" ]] && ! prev="$(cat "$state" 2>"$sink")"; then
    _CANCEL_LOOP_ERR="cannot read the previous observation ${state}: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 2
  fi
  # ``2>`` FIRST so the shell reports a failing ``>"$state"`` into the sink
  # rather than onto the healer stderr with no runner name attached.
  if ! printf '%s\n' "$guid" 2>"$sink" >"$state"; then
    _CANCEL_LOOP_ERR="cannot record the observation in ${state}: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 2
  fi
  rm -f "$sink"
  [[ "$prev" == "$guid" ]]
}

_cancellation_loop_forget() {
  # Two ANSWERS:
  #   0 = the record is GONE, or provably unusable as a previous observation;
  #   1 = it could neither be removed NOR invalidated; reason in
  #       ``_CANCEL_LOOP_ERR`` — a runner-scoped integrity error for the caller.
  # A record that survives a failed removal makes the NEXT observation of the same
  # guid look like a second CONSECUTIVE one, and a second observation is the whole
  # licence to terminate a process. Reporting that failure and returning success
  # left exactly that shortcut in place, and it is not a rare shape: unlinking
  # needs write permission on the state DIRECTORY while overwriting needs it only
  # on the FILE, so a record inside a read-only directory cannot be removed yet
  # CAN still be rewritten by a later tick. A failed unlink therefore falls back to
  # overwriting the record with a sentinel no cancellation id can equal — that is
  # what actually destroys its evidentiary value, and it leaves the runner needing
  # two fresh observations again. Only when the overwrite ALSO fails does the
  # failure propagate, because then nothing here can stop the stale id from being
  # read as a prior observation.
  local dir="$1" state sink
  if ! _cancellation_loop_state_path "$dir"; then
    _CANCEL_LOOP_ERR="cannot address the cancellation-loop record: ${_CANCEL_LOOP_ERR:-<no reason>}"
    return 1
  fi
  state="$_CANCEL_LOOP_STATE_PATH"
  [[ -e "$state" ]] || return 0
  sink="$(mktemp)"
  if rm -f "$state" 2>"$sink"; then
    rm -f "$sink"
    return 0
  fi
  # ``2>`` FIRST so the shell reports a failing redirection into the sink rather
  # than onto the healer stderr with no runner name attached.
  if ! printf '%s\n' "$CANCEL_LOOP_CLEARED_SENTINEL" 2>>"$sink" >"$state"; then
    _CANCEL_LOOP_ERR="cannot clear the cancellation-loop record ${state}, and could not invalidate it either: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 1
  fi
  rm -f "$sink"
}

_forget_cancellation_record() {
  # The ONE clear site: every caller goes through this so none of them can quietly
  # drop the failure. A record that could neither be removed nor invalidated is a
  # runner-scoped INTEGRITY error — it can shorten the two-tick guard to a single
  # observation on the next tick — so it is logged with the runner name and
  # surfaced in the exit status, exactly like an unrecordable observation.
  _cancellation_loop_forget "$1" && return 0
  log "${name}: ${_CANCEL_LOOP_ERR:-<no reason>} — the next observation of the same job could therefore be read as a second consecutive one and license a kill after ONE observation (integrity error)"
  integrity_failed=$((integrity_failed + 1))
  integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
}

healed=0
checked=0
# Track kickstart FAILURES (launchctl refused to relaunch) across the whole run.
# A refused kickstart leaves that runner OFFLINE, so the tick must NOT report
# success — but it must first keep healing every OTHER runner (do not early-exit),
# then exit nonzero with a summary naming the failed labels.
kick_failed=0
failed_labels=""
# Track cancellation-loop TERMINATION failures (the stuck Worker was proved, and
# survived SIGTERM+SIGKILL, or a signal was refused, or its exit could not be
# confirmed). That runner is still holding its slot, so the tick must not report
# success — reported separately from a kickstart refusal because the two name
# different mutations, and an operator reading "kickstart FAILED" about a kill
# that was refused would go and look at launchd for nothing.
kill_failed=0
kill_failed_runners=""
# Track runner-scoped INTEGRITY failures (a CONFIGURED runner — it has a
# ``.runner`` — that we could not evaluate because its ``.service`` is unreadable,
# its plist has no readable/usable internal Label, its ``_diag`` could not be read,
# or its cancellation-loop observation could not be recorded). Such a runner may be
# loaded-but-dead yet we cannot probe or kickstart it, so it stays OFFLINE; the
# tick must surface it in the exit status (exit 4) rather than skip-and-exit-0 and
# hide it from monitoring. Distinct from the DELIBERATE benign skips (no
# ``.service`` => unmanaged/run.sh, an EMPTY ``.service``), which are NOT integrity
# failures and keep exit 0.
integrity_failed=0
integrity_runners=""
# Enumerate candidate runners by the PRESENCE of a ``.runner`` file, NOT a name
# glob and NOT a single-level directory scan. The configure step names the dir
# ``actions-runner-*`` by default, but an operator can name it anything
# (``m4-runner-1``) OR nest it arbitrarily (``<root>/ci/gpu``,
# ``<root>/a/b/c/d/e``) — a valid, configured runner with ``.runner``/``.service``
# must still be healed regardless of nesting depth. A single-level
# ``"$RUNNERS_ROOT"/*/`` glob visits only IMMEDIATE children, and a fixed
# ``-maxdepth N`` silently DROPS any runner nested deeper than N (leaving it
# OFFLINE) even though the root contract puts NO limit on nesting depth. So
# discover ``.runner`` at ANY depth. The ONE subtree we must NOT descend is each
# runner's own ``_work`` (its job checkouts): traversing it is expensive AND a
# checked-out repo can itself vendor a ``.runner`` fixture, a foreign false
# positive — so ``_work`` is pruned. That prune, not an arbitrary depth cap, is
# the real bound the search needs. But a BLANKET ``-name _work -prune`` also drops
# a legitimate runner installed AT ``<root>/_work`` (its ``.runner`` sits directly
# inside the ``_work`` dir), leaving that runner OFFLINE. So prune a ``_work`` dir
# ONLY when it does NOT itself directly contain a ``.runner``: a runner's own
# job-checkout ``_work`` has no direct ``.runner`` -> pruned (bounds cost, blocks a
# foreign vendored ``.runner`` deep in a checkout); a runner literally NAMED
# ``_work`` directly contains ``.runner`` -> NOT pruned, so it is discovered.
# Discovery stays depth-unbounded for every other path. (BSD/macOS ``find``
# accepts ``! -exec test -e {}/.runner ;`` — the ``{}`` is substituted inside the
# argument.) NUL-delimited so a pool path containing spaces/newlines is handled
# intact; a find scan ERROR (an unreadable sub-tree) fails LOUD rather than
# silently healing only the readable subset.
scan_out="$(mktemp)"
scan_err="$(mktemp)"
find "$RUNNERS_ROOT" -type d -name _work ! -exec test -e "{}/.runner" ";" -prune -o -name .runner -type f -print0 >"$scan_out" 2>"$scan_err"
find_rc=$?
if [[ "$find_rc" -ne 0 ]]; then
  log "scanning ${RUNNERS_ROOT} for runners FAILED (find rc=${find_rc}): $(_clip_file_for_log "$scan_err" 200) — refusing (healed nothing)"
  rm -f "$scan_out" "$scan_err"
  exit 2
fi
rm -f "$scan_err"
