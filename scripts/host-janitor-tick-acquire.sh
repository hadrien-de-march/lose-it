# shellcheck shell=bash
# host-janitor-tick.sh, part 7 of 8: acquiring the per-host tick lock, including the stale-lock steal.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

if ! mkdir "${LOCK_DIR}" 2>"${lock_mkdir_err}"; then
  # Only an existing DIRECTORY is lock contention. Permission, path, I/O, and
  # existing-non-directory failures retain mkdir's original diagnostic and fail
  # loud instead of being misreported as an old lock.
  if [[ ! -d "${LOCK_DIR}" || -L "${LOCK_DIR}" ]]; then
    lock_mkdir_detail="$(tr '\n' ' ' < "${lock_mkdir_err}")"
    rm -f "${lock_mkdir_err}"
    fail "could not create lock ${LOCK_DIR}: ${lock_mkdir_detail:-mkdir failed without stderr}"
  fi
  rm -f "${lock_mkdir_err}"
  # Lock held. Stale (holder crashed without cleanup) → steal it LOUDLY;
  # fresh → another tick is legitimately running, skip this one (logged,
  # exit 0 — overlap is expected scheduling, not a failure).
  stat_err="$(mktemp)"
  if ! lock_epoch="$(stat -f %m "${LOCK_DIR}" 2>"${stat_err}")"; then
    bsd_stat_detail="$(tr '\n' ' ' < "${stat_err}")"
    : >"${stat_err}"
    if ! lock_epoch="$(stat -c %Y "${LOCK_DIR}" 2>"${stat_err}")"; then
      gnu_stat_detail="$(tr '\n' ' ' < "${stat_err}")"
      rm -f "${stat_err}"
      fail "lock ${LOCK_DIR} exists but its mtime is unreadable (BSD stat: ${bsd_stat_detail:-no stderr}; GNU stat: ${gnu_stat_detail:-no stderr}) — inspect and remove it manually"
    fi
  fi
  rm -f "${stat_err}"
  lock_age=$(( $(date +%s) - lock_epoch ))
  if (( lock_age < LOCK_STALE_SECONDS )); then
    echo "host-janitor-tick: lock ${LOCK_DIR} held for ${lock_age}s (< ${LOCK_STALE_SECONDS}s) — another tick is running; skipping this tick"
    exit 0
  fi
  incomplete_lock=""
  if [[ ! -f "${LOCK_DIR}/pid" || -L "${LOCK_DIR}/pid" || \
        ! -f "${LOCK_DIR}/process-start" || -L "${LOCK_DIR}/process-start" ]]; then
    # mkdir wins before either ownership file can exist. A kill in that small
    # setup window leaves an empty/partial directory forever unless age alone
    # can retire it. The path and age were authenticated above, and
    # remove_owned_lock still refuses every unexpected entry, so reclaim only
    # this narrowly-shaped incomplete lock without following metadata symlinks.
    incomplete_lock="1"
    echo "host-janitor-tick: stale lock ${LOCK_DIR} has missing, partial, or unsafe ownership metadata after ${lock_age}s — treating it as an interrupted lock acquisition"
  else
    owner_read_err="$(mktemp)"
    if ! holder_pid="$(cat "${LOCK_DIR}/pid" 2>"${owner_read_err}")"; then
      owner_read_detail="$(tr '\n' ' ' < "${owner_read_err}")"
      rm -f "${owner_read_err}"
      fail "cannot read stale-lock holder PID from ${LOCK_DIR}/pid: ${owner_read_detail:-cat failed without stderr}"
    fi
    : >"${owner_read_err}"
    if ! holder_start="$(cat "${LOCK_DIR}/process-start" 2>"${owner_read_err}")"; then
      owner_read_detail="$(tr '\n' ' ' < "${owner_read_err}")"
      rm -f "${owner_read_err}"
      fail "cannot read stale-lock process identity from ${LOCK_DIR}/process-start: ${owner_read_detail:-cat failed without stderr}"
    fi
    rm -f "${owner_read_err}"
    if [[ ! "${holder_pid}" =~ ^[1-9][0-9]*$ || -z "${holder_start}" ]]; then
      # Redirection creates each metadata file before printf supplies its
      # bytes. A kill in that final setup window can therefore leave both names
      # present while one is empty/truncated. After the authenticated stale-age
      # threshold this is the same interrupted-acquisition shape as a missing
      # file: no complete holder identity was ever published.
      incomplete_lock="1"
      echo "host-janitor-tick: stale lock ${LOCK_DIR} has malformed partial ownership metadata after ${lock_age}s — treating it as an interrupted lock acquisition"
    else
      holder_probe_err="$(mktemp)"
      if kill -0 "${holder_pid}" 2>"${holder_probe_err}"; then
        : >"${holder_probe_err}"
        holder_probe_rc=0
        live_holder_start="$(drop_lifeline_write_end; process_start_identity "${holder_pid}" "${holder_probe_err}")" || holder_probe_rc=$?
        holder_probe_detail="$(tr '\n' ' ' < "${holder_probe_err}")"
        rm -f "${holder_probe_err}"
        if [[ "${holder_probe_rc}" -eq "${IDENTITY_ABSENT_STATUS}" ]]; then
          # kill -0 succeeded and ps then found nothing: the holder exited in
          # between. It is gone, which is the proof this branch was after.
          echo "host-janitor-tick: holder pid ${holder_pid} exited between the liveness probe and the identity probe — the recorded owner is dead"
          live_holder_start=""
        elif [[ "${holder_probe_rc}" -ne 0 ]]; then
          fail "holder pid ${holder_pid} exists but its process identity is unreadable: ${holder_probe_detail:-ps failed without stderr}"
        elif [[ -z "${live_holder_start}" ]]; then
          fail "holder pid ${holder_pid} exists but ps returned an empty process identity"
        fi
        if [[ -n "${live_holder_start}" ]]; then
          if [[ "${live_holder_start}" == "${holder_start}" ]]; then
            echo "host-janitor-tick: lock ${LOCK_DIR} is old (${lock_age}s) but exact holder pid ${holder_pid} / start ${holder_start} is still alive — refusing to steal; skipping this tick"
            exit 0
          fi
          echo "host-janitor-tick: stale lock PID ${holder_pid} was reused (recorded start ${holder_start}; live start ${live_holder_start}) — the recorded owner is dead"
        fi
      else
        kill_probe_detail="$(tr '\n' ' ' < "${holder_probe_err}")"
        : >"${holder_probe_err}"
        holder_probe_rc=0
        live_holder_start="$(drop_lifeline_write_end; process_start_identity "${holder_pid}" "${holder_probe_err}")" || holder_probe_rc=$?
        ps_probe_detail="$(tr '\n' ' ' < "${holder_probe_err}")"
        rm -f "${holder_probe_err}"
        if [[ "${holder_probe_rc}" -eq 0 && -n "${live_holder_start}" ]]; then
          if [[ "${live_holder_start}" == "${holder_start}" ]]; then
            echo "host-janitor-tick: lock ${LOCK_DIR} is old (${lock_age}s) and exact holder pid ${holder_pid} / start ${holder_start} exists although kill -0 was denied (${kill_probe_detail:-no stderr}) — refusing to steal; skipping this tick"
            exit 0
          fi
          echo "host-janitor-tick: stale lock PID ${holder_pid} was reused (recorded start ${holder_start}; live start ${live_holder_start}) — the recorded owner is dead"
        elif [[ "${holder_probe_rc}" -eq "${IDENTITY_ABSENT_STATUS}" ]]; then
          # The ONLY branch that concludes "dead", and it now requires ps to
          # have SAID so. It used to be reached by any failing probe that left
          # stderr empty, which a signal-killed probe also does.
          echo "host-janitor-tick: holder pid ${holder_pid} confirmed dead (kill -0: ${kill_probe_detail:-no stderr}; ps found no process)"
        else
          fail "could not prove stale-lock holder pid ${holder_pid} is dead (kill -0: ${kill_probe_detail:-no stderr}; ps: ${ps_probe_detail:-failed without stderr})"
        fi
      fi
    fi
  fi
  if [[ -n "${incomplete_lock}" ]]; then
    echo "host-janitor-tick: STEALING incomplete stale lock ${LOCK_DIR} (held ${lock_age}s >= ${LOCK_STALE_SECONDS}s; no complete holder identity was ever published)"
  else
    echo "host-janitor-tick: STEALING stale lock ${LOCK_DIR} (held ${lock_age}s >= ${LOCK_STALE_SECONDS}s; holder pid ${holder_pid} confirmed dead)"
  fi
  # Atomic steal. A plain remove_owned_lock + mkdir here is a two-step,
  # non-atomic transition: two ticks can BOTH pass the stale check above, then
  # tick B removes+recreates its own fresh lock while tick A's remove_owned_lock
  # deletes that FRESH lock — both mkdir, both run the sweeps, the per-host mutex
  # is gone, and the accepted two-process K+1 cancellation bound is exceeded.
  # rename(2) is atomic: only ONE racing tick can move a given directory inode
  # out of ${LOCK_DIR}. The loser's mv fails and it SKIPS the tick (exit 0) —
  # losing a steal race is normal disposal, never a fail.
  #
  # The steal target MUST be a GUARANTEED-ABSENT path first (hstack#1432 round-15
  # MEDIUM, mirroring the remove_owned_lock release claim above): ``mv DIR
  # EXISTING_DIR`` NESTS DIR inside EXISTING_DIR (rc 0) instead of renaming it, so a
  # stale ``${LOCK_DIR}.steal.$$.<n>`` dir left by an earlier failed steal — after
  # PID + ${RANDOM} reuse — would swallow the very lock we are stealing (the mv
  # would bury ${LOCK_DIR} inside the stale dir and report success, and the
  # post-steal restore/identity logic below would then operate on the stale outer
  # inode). Draw a fresh ${RANDOM}-suffixed candidate until one is provably absent so
  # the rename can only ever rename, never nest. $$ namespaces the path to THIS
  # process, so no concurrent tick can create it between the absence check and the
  # mv; a collision means only a stale dir from an earlier run, and a different draw
  # avoids it.
  steal_tmp=""
  for _steal_attempt in 1 2 3 4 5; do
    steal_candidate="${LOCK_DIR}.steal.$$.${RANDOM}"
    if [[ ! -e "${steal_candidate}" && ! -L "${steal_candidate}" ]]; then
      steal_tmp="${steal_candidate}"
      break
    fi
  done
  if [[ -z "${steal_tmp}" ]]; then
    fail "could not select an absent steal path for ${LOCK_DIR} after 5 attempts (stale dirs at ${LOCK_DIR}.steal.$$.* from earlier failed steals collide) — refusing to rename the lock into a pre-existing dir; a nesting mv would bury it inside the stale dir and strand the per-host mutex"
  fi
  # A steal-branch failure is one of two very different things: benign
  # contention (another tick won the race — skipping is correct) or a PERSISTENT
  # permission/I/O fault. The old ``2>/dev/null`` masked both as contention, so a
  # real fault would silently exit 0 before the sweeps on every tick with no
  # logged cause. Each branch below captures the operation's stderr, LOGS the
  # cause with ${LOCK_DIR}, and FAILS LOUD on a persistent fault.
  steal_mv_err="$(mktemp)"
  if ! mv -- "${LOCK_DIR}" "${steal_tmp}" 2>"${steal_mv_err}"; then
    steal_mv_detail="$(tr '\n' ' ' < "${steal_mv_err}")"
    rm -f "${steal_mv_err}"
    # Lost race == the SOURCE vanished (another tick renamed ${LOCK_DIR} first):
    # ${LOCK_DIR} is gone now, or mv reported a missing source. Anything else
    # (permission, read-only fs, I/O) left ${LOCK_DIR} in place and is a real
    # fault — never mask it as contention.
    if { [[ ! -e "${LOCK_DIR}" && ! -L "${LOCK_DIR}" ]]; } \
        || grep -qi 'no such file' <<<"${steal_mv_detail}"; then
      echo "host-janitor-tick: lost the stale-lock steal race for ${LOCK_DIR} (another tick renamed it first; mv: ${steal_mv_detail:-no stderr}) — skipping this tick"
      exit 0
    fi
    fail "could not steal stale lock ${LOCK_DIR}; it still exists so this is a persistent permission/I/O error, not a lost race: ${steal_mv_detail:-mv failed without stderr}"
  fi
  rm -f "${steal_mv_err}"
  # Won the rename, but between the stale inspection above and this mv a fresh
  # valid owner could have replaced the stale lock (removed it and mkdir'd a new
  # one). If so, the dir just moved is that LIVE lock, not the stale inode we
  # inspected. The stale inode's mtime is >= LOCK_STALE_SECONDS old; a fresh
  # replacement's mtime is ~now — an identity anchor that holds for BOTH the
  # complete-holder and incomplete-lock branches (a replacement's empty setup
  # window would otherwise read as "incomplete" and be wrongly stolen). On any
  # mismatch, restore the dir and SKIP so the live owner keeps its lock.
  #
  # Restore is NESTING-safe. ``mv <dir> <existing-dir>`` does NOT fail — it moves
  # the source INSIDE the destination and returns 0. If a third tick re-created
  # ${LOCK_DIR} in the meantime, a naive ``mv steal_tmp LOCK_DIR`` would bury
  # steal_tmp at ${LOCK_DIR}/<basename> (returning 0), leaving the displaced
  # owner AND the third tick both holding a lock and both running the sweeps. So
  # restore (1) refuses to nest when ${LOCK_DIR} already exists — the third tick
  # is the legitimate current holder; discard steal_tmp and skip — and (2) after
  # any mv, detects a nested ${LOCK_DIR}/<basename steal_tmp> and un-nests it,
  # because the mv can still race a just-created ${LOCK_DIR} and nest silently.
  #
  # Residual (deliberate, K+1-bounded): if we mis-stole a lock whose live owner
  # then re-created ${LOCK_DIR}, that owner ends this cycle lockless and two
  # ticks may run the sweeps. This is the accepted two-process K+1 cancellation
  # bound, not a new failure mode.
  # Remove PATH; on failure print rm's stderr folded onto one line and fail. The three removals of the
  # stale-lock restore below share it (#1489).
  _steal_rm_reporting() {
    local target="$1" rm_err rm_rc=0
    rm_err="$(mktemp)"
    rm -rf -- "${target}" 2>"${rm_err}" || rm_rc=$?
    [[ "${rm_rc}" -eq 0 ]] || tr '\n' ' ' < "${rm_err}"
    rm -f "${rm_err}"
    return "${rm_rc}"
  }
  restore_stale_and_skip() {
    local steal_base restore_err restore_detail nested restore_rc discard_detail
    steal_base="$(basename "${steal_tmp}")"
    nested="${LOCK_DIR}/${steal_base}"
    if [[ -e "${LOCK_DIR}" || -L "${LOCK_DIR}" ]]; then
      # ${LOCK_DIR} is held by another (legitimate) tick, so the mutex is intact
      # and we discard the moved copy. steal_tmp is a ``*.lock.steal.$$.N`` path,
      # NOT a ``*.lock`` (validate_lock_target requires an exact ``.lock`` suffix)
      # — a failed delete leaves a stray temp dir but can NEVER be mistaken for a
      # lock, so the mutex stays correct and this benign-contention skip stays
      # exit 0. Still surface the delete fault LOUD rather than hiding it.
      echo "host-janitor-tick: ${LOCK_DIR} was re-created by another tick before restore — discarding moved copy ${steal_tmp} without nesting; skipping this tick" >&2
      if ! discard_detail="$(_steal_rm_reporting "${steal_tmp}")"; then
        echo "host-janitor-tick: could not delete discarded moved copy ${steal_tmp} (${discard_detail:-rm failed without stderr}) — a stray temp dir remains under the temp root, but ${LOCK_DIR} is held by another tick so the mutex is intact; skipping this tick" >&2
      fi
      exit 0
    fi
    restore_err="$(mktemp)"
    restore_rc=0
    mv -- "${steal_tmp}" "${LOCK_DIR}" 2>"${restore_err}" || restore_rc=$?
    restore_detail="$(tr '\n' ' ' < "${restore_err}")"
    rm -f "${restore_err}"
    restore_stale_finish
  }
  # After the restore mv: un-nest a copy buried in a re-created ${LOCK_DIR}, or report a restore that
  # failed with no new holder. Always exits. Split out of restore_stale_and_skip (#1489).
  restore_stale_finish() {
    # A same-instant re-created ${LOCK_DIR} makes the mv NEST (returns 0) and
    # bury steal_tmp at ${nested}. Detect it regardless of mv's exit code and
    # un-nest so two locks never coexist.
    if [[ -e "${nested}" || -L "${nested}" ]]; then
      # The restore mv nested steal_tmp INSIDE a re-created ${LOCK_DIR}. If the
      # un-nest fails, the nested entry stays inside the legitimate holder's
      # ${LOCK_DIR}: its own remove_owned_lock ``find … ! -name pid ! -name
      # process-start`` would then treat the nested dir as an unexpected entry
      # and REFUSE its clean release, leaving that lock to linger stale. That is a
      # genuine mutex-protocol inconsistency ("two locks never coexist"), so on a
      # failed un-nest FAIL LOUD and exit NONZERO rather than skip clean.
      echo "host-janitor-tick: restore mv nested ${steal_tmp} into a re-created ${LOCK_DIR} — un-nesting ${nested}; skipping this tick" >&2
      if ! discard_detail="$(_steal_rm_reporting "${nested}")"; then
        echo "host-janitor-tick: could NOT un-nest ${nested} (${discard_detail:-rm failed without stderr}) — it remains inside another tick's ${LOCK_DIR}, whose clean release will now refuse the unexpected entry and leave that lock lingering stale; FAILING this tick so the mutex inconsistency is recorded" >&2
        exit 1
      fi
      exit 0
    fi
    if (( restore_rc != 0 )); then
      # Persistent restore failure with no re-created holder: a real
      # permission/I/O fault (NOT a benign race) prevented lock restoration, and
      # the mis-stolen live owner is left lockless this cycle. Surface the cause
      # LOUDLY and exit NONZERO so launchd records the unhealthy tick — a
      # persistent fault must never be reported as a healthy tick while every
      # sweep was skipped. (The benign discard/un-nest RACES above stay exit 0;
      # only this genuine fault reddens the tick. The EXIT-trap cleanup is not
      # yet installed here, so this exit does not double-run remove_owned_lock.)
      echo "host-janitor-tick: could not restore lock to ${LOCK_DIR} (${restore_detail:-mv failed without stderr}); removing moved copy ${steal_tmp} to avoid a stray directory — displaced owner is lockless this cycle (accepted K+1 bound); FAILING this tick so the persistent restore fault is recorded" >&2
      # Best-effort stray cleanup; the tick already FAILS below regardless. If the
      # rm itself fails, the moved copy persists — say so instead of the message
      # above wrongly implying it was removed.
      if ! discard_detail="$(_steal_rm_reporting "${steal_tmp}")"; then
        echo "host-janitor-tick: also could not remove the moved copy ${steal_tmp} (${discard_detail:-rm failed without stderr}) — a stray temp dir remains under the temp root" >&2
      fi
      exit 1
    fi
    exit 0
  }
  if ! moved_epoch="$(read_dir_epoch "${steal_tmp}")"; then
    echo "host-janitor-tick: could not re-stat stolen lock ${steal_tmp} (was ${LOCK_DIR}) to confirm identity — restoring it and skipping this tick" >&2
    restore_stale_and_skip
  fi
  if [[ "${moved_epoch}" != "${lock_epoch}" ]]; then
    echo "host-janitor-tick: stale lock ${LOCK_DIR} was replaced by a fresh owner between inspection (mtime ${lock_epoch}) and steal (mtime ${moved_epoch}) — restoring it and skipping this tick"
    restore_stale_and_skip
  fi
  # Extra defense for the complete-holder branch: the moved dir must still carry
  # the exact holder pid/start we read while deciding to steal. mtime already
  # proves the inode is unchanged, so this only guards a same-second replacement,
  # but re-reading is cheap and makes the identity match explicit.
  if [[ -z "${incomplete_lock}" ]]; then
    meta_err="$(mktemp)"
    if ! moved_pid="$(cat "${steal_tmp}/pid" 2>"${meta_err}")" \
        || ! moved_start="$(cat "${steal_tmp}/process-start" 2>>"${meta_err}")"; then
      meta_detail="$(tr '\n' ' ' < "${meta_err}")"
      rm -f "${meta_err}"
      # Both metadata files present but unreadable is a permission/I/O fault on
      # our OWN just-moved dir, not the benign "files vanished" identity-drift
      # shape — fail loud. Missing files == drift → restore and skip.
      if [[ -e "${steal_tmp}/pid" && -e "${steal_tmp}/process-start" ]]; then
        fail "cannot re-read stolen lock ${LOCK_DIR} holder identity from ${steal_tmp} although both metadata files exist (persistent permission/I/O error): ${meta_detail:-cat failed without stderr}"
      fi
      echo "host-janitor-tick: stolen lock ${LOCK_DIR} holder metadata vanished between inspection (pid ${holder_pid} start ${holder_start}) and steal (${meta_detail:-file absent}) — restoring it and skipping this tick"
      restore_stale_and_skip
    fi
    rm -f "${meta_err}"
    if [[ "${moved_pid}" != "${holder_pid}" || "${moved_start}" != "${holder_start}" ]]; then
      echo "host-janitor-tick: stolen lock ${LOCK_DIR} holder identity changed between inspection (pid ${holder_pid} start ${holder_start}) and steal (now pid ${moved_pid} start ${moved_start}) — restoring it and skipping this tick"
      restore_stale_and_skip
    fi
  fi
  # Identity confirmed: this is the exact stale inode we inspected. Discard it
  # and acquire the slot atomically. If mkdir loses to another tick that grabbed
  # the freed slot first, SKIP (exit 0) — do not fail.
  # steal_tmp is a ``*.lock.steal.$$.N`` path (never a ``*.lock``), and the
  # re-acquire mkdir below targets a DIFFERENT path (${LOCK_DIR}), so a failed
  # delete here leaves only a stray temp dir and does NOT block acquiring the
  # mutex. Surface the delete fault LOUD but PROCEED to re-acquire — aborting over
  # a stray temp dir would needlessly skip an otherwise-healthy tick.
  steal_discard_err="$(mktemp)"
  if ! rm -rf -- "${steal_tmp}" 2>"${steal_discard_err}"; then
    steal_discard_detail="$(tr '\n' ' ' < "${steal_discard_err}")"
    echo "host-janitor-tick: could not delete the confirmed-stale inode ${steal_tmp} (${steal_discard_detail:-rm failed without stderr}) — a stray temp dir remains under the temp root, but it is not a lock and the re-acquire below is unaffected; proceeding to acquire ${LOCK_DIR}" >&2
  fi
  rm -f "${steal_discard_err}"
  reacquire_err="$(mktemp)"
  if ! mkdir "${LOCK_DIR}" 2>"${reacquire_err}"; then
    reacquire_detail="$(tr '\n' ' ' < "${reacquire_err}")"
    rm -f "${reacquire_err}"
    # A fresh directory now present == another tick won the freed slot (benign
    # contention → skip). Anything else (permission, I/O, a symlink squatting
    # the path) is a persistent fault → fail loud, mirroring the top-of-script
    # mkdir handling.
    if [[ -d "${LOCK_DIR}" && ! -L "${LOCK_DIR}" ]]; then
      echo "host-janitor-tick: another tick acquired ${LOCK_DIR} after the stale steal (mkdir: ${reacquire_detail:-no stderr}) — skipping this tick"
      exit 0
    fi
    fail "could not re-acquire lock ${LOCK_DIR} after the stale steal; it is not a directory so this is a persistent permission/I/O error, not lost contention: ${reacquire_detail:-mkdir failed without stderr}"
  fi
  rm -f "${reacquire_err}"
else
  rm -f "${lock_mkdir_err}"
fi
