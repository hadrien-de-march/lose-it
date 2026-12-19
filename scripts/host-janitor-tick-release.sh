# shellcheck shell=bash
# host-janitor-tick.sh, part 3 of 8: the identity-verified atomic release of the tick lock (remove_owned_lock and its steps).
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

remove_owned_lock() {
  # Atomic identity-verified release (round-4, hstack#1432). The former
  # read-check-then-rm removal had a TOCTOU: between reading ${LOCK_DIR}/pid +
  # process-start and the rm/rmdir, a stale stealer could rename ${LOCK_DIR}
  # away and a third tick re-create ${LOCK_DIR} under its OWN identity — the rm
  # then deleted the NEW owner metadata and freed the per-host mutex while that
  # tick still ran (three concurrent cancellation processes, exceeding K+1).
  # Mirror the ACQUIRE steal: rename ${LOCK_DIR} to a process-private path FIRST
  # (rename(2) is atomic; only one racer can move a given inode), THEN verify
  # identity on the moved copy no other process can mutate. OWN_LOCK_PID /
  # OWN_LOCK_START are the pid/start THIS process stamped at acquire time; an
  # unstamped incomplete lock (a crash before stamping) has both unset and no
  # metadata files, so empty == empty still classifies as ours.
  local priv priv_candidate _priv_attempt priv_pid priv_start
  local mv_err mv_detail id_err id_detail
  local unexpected find_err find_detail restore_err restore_detail nested
  local rm_err rm_detail
  local disk_pid disk_start disk_err disk_detail pid_read_failed start_read_failed
  local id_pid_read_failed id_start_read_failed

  # A symlink or non-directory where the lock dir should be is a security
  # anomaly (acquire refuses symlinks) — never mv or delete through it.
  if [[ -L "${LOCK_DIR}" ]]; then
    echo "host-janitor-tick: refusing to release ${LOCK_DIR}: it is a symlink, not our lock directory" >&2
    return 1
  fi
  if [[ -e "${LOCK_DIR}" && ! -d "${LOCK_DIR}" ]]; then
    echo "host-janitor-tick: refusing to release ${LOCK_DIR}: it exists but is not a directory" >&2
    return 1
  fi

  local __r__release_check_identity_in_place=''
  _release_check_identity_in_place
  [[ -z "$__r__release_check_identity_in_place" ]] || return "$__r__release_check_identity_in_place"

  local __r__release_pick_private_path=''
  _release_pick_private_path
  [[ -z "$__r__release_pick_private_path" ]] || return "$__r__release_pick_private_path"
  local __r__release_claim_lock=''
  _release_claim_lock
  [[ -z "$__r__release_claim_lock" ]] || return "$__r__release_claim_lock"

  local __r__release_verify_moved_identity=''
  _release_verify_moved_identity
  [[ -z "$__r__release_verify_moved_identity" ]] || return "$__r__release_verify_moved_identity"

  _release_remove_private_copy
}

# Remove our provably-own private copy after refusing unexpected contents
# Split out of remove_owned_lock for the size cap (#1489) and called in place, so it runs in
# remove_owned_lock's scope.
_release_remove_private_copy() {
  # Provably OURS (identity matched on a copy no other process can mutate).
  # Refuse unexpected contents (round-3 safety) before removing the private copy.
  find_err="$(mktemp)"
  if ! unexpected="$(find "${priv}" -mindepth 1 -maxdepth 1 \
      ! -name pid ! -name process-start -print -quit 2>"${find_err}")"; then
    find_detail="$(tr '\n' ' ' < "${find_err}")"
    rm -f "${find_err}"
    echo "host-janitor-tick: cannot inspect claimed lock ${priv} (was ${LOCK_DIR}) before cleanup: ${find_detail:-find failed without stderr}" >&2
    return 1
  fi
  rm -f "${find_err}"
  if [[ -n "${unexpected}" ]]; then
    echo "host-janitor-tick: claimed lock ${priv} (was ${LOCK_DIR}) contains unexpected entry ${unexpected}; refusing cleanup" >&2
    return 1
  fi
  # Provably-ours removal. ${LOCK_DIR} is already renamed away (the mutex IS
  # released), so a failure here does not un-release the mutex — but it must not
  # be swallowed: a persistent permission/I/O fault deleting our OWN private copy
  # is a real host problem and would strand ${priv} under the temp root. Surface
  # it LOUD and return non-zero so cleanup()/launchd records the unhealthy tick.
  rm_err="$(mktemp)"
  if ! rm -rf -- "${priv}" 2>"${rm_err}"; then
    rm_detail="$(tr '\n' ' ' < "${rm_err}")"
    rm -f "${rm_err}"
    echo "host-janitor-tick: released the mutex (${LOCK_DIR} renamed to ${priv}) but could NOT delete our own private copy ${priv} (${rm_detail:-rm failed without stderr}) — the mutex is free but ${priv} is stranded under the temp root; FAILING this release so the persistent fault is recorded" >&2
    return 1
  fi
  rm -f "${rm_err}"
}


# Verify the moved copy is still ours; unreadable is indeterminate, foreign is restored
# Split out of remove_owned_lock for the size cap (#1489) and called in place, so it runs in
# remove_owned_lock's scope.
_release_verify_moved_identity() {
  # Won the rename. Verify the moved copy is still OURS — race-free now, because
  # ${priv} is a private path no concurrent tick can rename or re-create.
  id_err="$(mktemp)"
  # A read FAILURE on our OWN renamed private copy is an I/O/permission fault, NOT a
  # foreign identity. The old ``|| priv_pid=""`` conflated them: an emptied value
  # mismatched OWN_LOCK_* and took the foreign-restore path below, putting the lock
  # back at ${LOCK_DIR} and returning success — stranding the mutex until the
  # ~15-min stale-steal while ticks skip their sweeps. Match the round-7 in-place
  # gate (above): capture cat's status and split a read failure from a genuine
  # mismatch.
  id_pid_read_failed=0
  id_start_read_failed=0
  if ! priv_pid="$(cat "${priv}/pid" 2>"${id_err}")"; then priv_pid=""; id_pid_read_failed=1; fi
  if ! priv_start="$(cat "${priv}/process-start" 2>>"${id_err}")"; then priv_start=""; id_start_read_failed=1; fi
  _release_refuse_unreadable_identity
  [[ -z "$__r__release_verify_moved_identity" ]] || return 0
  if [[ "${priv_pid}" != "${OWN_LOCK_PID:-}" || "${priv_start}" != "${OWN_LOCK_START:-}" ]]; then
    id_detail="$(tr '\n' ' ' < "${id_err}")"
    rm -f "${id_err}"
    # We claimed a stealer's freshly-recreated lock, not ours. Refuse to delete a
    # foreign lock: restore it to ${LOCK_DIR}. Nesting-safe (round-2): a mv onto
    # an existing dir NESTS (rc 0) instead of failing, so never bury ${priv}
    # inside a concurrently re-created ${LOCK_DIR}.
    echo "host-janitor-tick: lock ${LOCK_DIR} identity changed (pid/start no longer ours: recorded ours pid ${OWN_LOCK_PID:-<unset>} start ${OWN_LOCK_START:-<unset>}; on disk pid ${priv_pid:-<absent>} start ${priv_start:-<absent>}${id_detail:+; read stderr ${id_detail}}) — another tick owns it now; restoring it and refusing cleanup" >&2
    local __r__release_restore_foreign_lock=''
    _release_restore_foreign_lock
    [[ -z "$__r__release_restore_foreign_lock" ]] || { __r__release_verify_moved_identity="$__r__release_restore_foreign_lock"; return 0; }
  fi
  rm -f "${id_err}"
  return 0
}

# A stamped lock whose moved identity cannot be read is indeterminate, never foreign: fail and leave it
# Split out of _release_verify_moved_identity for the size cap (#1489) and called in place, so it runs in
# _release_verify_moved_identity's scope.
_release_refuse_unreadable_identity() {
  # The INDETERMINATE-read handling applies ONLY when we STAMPED an identity
  # (OWN_LOCK_* set): there a read fault we cannot resolve must not be misread as a
  # foreign identity (the bug). On the PRE-STAMP path (OWN_LOCK_* unset — an
  # incomplete lock from a crash between mkdir and stamping, whose round-9 acquire
  # cleanup already rm'd both metadata files) a missing/unreadable file is EXPECTED,
  # so leave priv_pid/priv_start empty and let the empty==empty branch below clean
  # it up — exactly as the round-7 in-place gate is itself gated on OWN_LOCK_*.
  if [[ ( -n "${OWN_LOCK_PID:-}" || -n "${OWN_LOCK_START:-}" ) \
        && ( "${id_pid_read_failed}" -eq 1 || "${id_start_read_failed}" -eq 1 ) ]]; then
    id_detail="$(tr '\n' ' ' < "${id_err}")"
    rm -f "${id_err}"
    # Unreadable own identity is INDETERMINATE, never foreign: refuse to restore it
    # as foreign or delete it. Leave ${priv} for a later stale-steal and FAIL loud
    # so cleanup()/launchd records the unhealthy tick.
    echo "host-janitor-tick: cannot read the moved lock identity at ${priv} (recorded ours pid ${OWN_LOCK_PID:-<unset>} start ${OWN_LOCK_START:-<unset>}; pid/process-start unreadable${id_detail:+; read stderr ${id_detail}}) — cleanup indeterminate; refusing to classify our own unreadable lock as foreign; leaving ${priv} for a later stale-steal and FAILING this release" >&2
    { __r__release_verify_moved_identity=1; return 0; }
  fi
  return 0
}


# Put a claimed foreign lock back at LOCK_DIR without ever nesting it, failing loud when it cannot go back
# Split out of remove_owned_lock for the size cap (#1489) and called in place, so it runs in
# remove_owned_lock's scope.
_release_restore_foreign_lock() {
  if [[ -e "${LOCK_DIR}" || -L "${LOCK_DIR}" ]]; then
    echo "host-janitor-tick: ${LOCK_DIR} already re-created before restore — leaving foreign copy ${priv} in place (a later stale-steal reclaims it); refusing to delete a foreign lock" >&2
    { __r__release_restore_foreign_lock=0; return 0; }
  fi
  restore_err="$(mktemp)"
  if ! mv -- "${priv}" "${LOCK_DIR}" 2>"${restore_err}"; then
    restore_detail="$(tr '\n' ' ' < "${restore_err}")"
    rm -f "${restore_err}"
    # FAIL LOUD: we renamed the foreign owner's lock out of ${LOCK_DIR} and
    # could NOT put it back, so a LIVE foreign owner is now LOCKLESS while
    # ${LOCK_DIR} sits empty — another tick can acquire it and bypass the
    # per-host mutex. Reporting success here (the former ``return 0``) hid
    # exactly this mutex-inconsistency. Surface it and return non-zero so
    # cleanup()/launchd records the unhealthy tick; the displaced copy is left
    # at ${priv} for manual recovery (a later stale-steal reclaims ${LOCK_DIR}).
    echo "host-janitor-tick: could not restore foreign lock to ${LOCK_DIR} (${restore_detail:-mv failed without stderr}) — a foreign owner may now be LOCKLESS and ${LOCK_DIR} is unguarded; the foreign copy is left as ${priv}; refusing to delete a foreign lock and FAILING this release so the inconsistency is recorded" >&2
    { __r__release_restore_foreign_lock=1; return 0; }
  fi
  rm -f "${restore_err}"
  nested="${LOCK_DIR}/$(basename "${priv}")"
  if [[ -e "${nested}" || -L "${nested}" ]]; then
    echo "host-janitor-tick: restore nested foreign lock into a re-created ${LOCK_DIR} at ${nested} — leaving it; refusing to delete a foreign lock" >&2
  fi
  { __r__release_restore_foreign_lock=0; return 0; }
  return 0
}


# Move the lock to the private path; an already-gone lock is benign, an unmovable one is a fault
# Split out of remove_owned_lock for the size cap (#1489) and called in place, so it runs in
# remove_owned_lock's scope.
_release_claim_lock() {
  mv_err="$(mktemp)"
  if ! mv -- "${LOCK_DIR}" "${priv}" 2>"${mv_err}"; then
    mv_detail="$(tr '\n' ' ' < "${mv_err}")"
    rm -f "${mv_err}"
    # ${LOCK_DIR} gone == another tick already stole it: nothing of OURS to
    # remove. A displaced owner legitimately no longer holds the lock (the
    # accepted K+1 residual) — expected, not a fault; do NOT recreate anything.
    if { [[ ! -e "${LOCK_DIR}" && ! -L "${LOCK_DIR}" ]]; } || grep -qi 'no such file' <<<"${mv_detail}"; then
      echo "host-janitor-tick: lock ${LOCK_DIR} was already gone at release (another tick stole it; mv: ${mv_detail:-no stderr}) — nothing of ours to remove"
      { __r__release_claim_lock=0; return 0; }
    fi
    # ${LOCK_DIR} still present but unmovable == a persistent permission/I/O
    # fault, not a benign race.
    echo "host-janitor-tick: cannot claim lock ${LOCK_DIR} for release; it still exists so this is a persistent permission/I/O error: ${mv_detail:-mv failed without stderr}" >&2
    { __r__release_claim_lock=1; return 0; }
  fi
  rm -f "${mv_err}"
  return 0
}


# Draw a provably absent process-private claim path, so the claiming mv can only rename, never nest
# Split out of remove_owned_lock for the size cap (#1489) and called in place, so it runs in
# remove_owned_lock's scope.
_release_pick_private_path() {
  # Atomic claim: move the lock to a process-private path. After this rename no
  # other tick can touch ${priv}. The target MUST be a GUARANTEED-ABSENT path
  # first (hstack#1432 round-14 MEDIUM): ``mv DIR EXISTING_DIR`` NESTS DIR inside
  # EXISTING_DIR (rc 0) instead of renaming it, so a stale ``${LOCK_DIR}.release.
  # $$.<n>`` dir left by an earlier failed cleanup — after PID + ${RANDOM} reuse —
  # would swallow our LIVE lock. The post-move identity read would then see the
  # STALE OUTER metadata, mismatch OWN_LOCK_*, restore that stale dir onto
  # ${LOCK_DIR}, and report success — stranding the mutex and suppressing sweeps
  # until stale recovery. Draw a fresh ${RANDOM}-suffixed candidate until one is
  # provably absent so the rename can only ever rename, never nest. $$ namespaces
  # the path to THIS process, so no concurrent tick can create it between the
  # absence check and the mv; a collision means only a stale dir from an earlier
  # run, and a different draw avoids it.
  priv=""
  for _priv_attempt in 1 2 3 4 5; do
    priv_candidate="${LOCK_DIR}.release.$$.${RANDOM}"
    if [[ ! -e "${priv_candidate}" && ! -L "${priv_candidate}" ]]; then
      priv="${priv_candidate}"
      break
    fi
  done
  if [[ -z "${priv}" ]]; then
    echo "host-janitor-tick: refusing to release ${LOCK_DIR}: could not select an absent process-private claim path after 5 attempts (stale dirs at ${LOCK_DIR}.release.$$.* from earlier failed cleanups collide) — refusing to rename our lock into a pre-existing dir (a nesting mv would strand the mutex); retrying next tick" >&2
    { __r__release_pick_private_path=1; return 0; }
  fi
  return 0
}


# Read the on-disk identity in place before moving anything: gone is benign, unreadable fails, foreign is left
# untouched
# Split out of remove_owned_lock for the size cap (#1489) and called in place, so it runs in
# remove_owned_lock's scope.
_release_check_identity_in_place() {
  # Round-7 in-place identity gate (hstack#1432). The atomic claim below renames
  # WHATEVER currently sits at ${LOCK_DIR} to a private path and only THEN reads
  # whose lock it was. A tick that was itself displaced (a stealer moved its lock
  # away while it still ran) firing this EXIT-trap cleanup would otherwise rename
  # the CURRENT LIVE OWNER's freshly re-created lock out of ${LOCK_DIR} before the
  # post-move check could reject it; between that claim and the restore mv
  # ${LOCK_DIR} is ABSENT, so a fresh tick can mkdir ${LOCK_DIR} and acquire — two
  # concurrent owners, a cascade past the accepted K+2 bound. Read the on-disk
  # identity IN PLACE first (moving nothing): if we stamped an identity at acquire
  # (OWN_LOCK_* set) and it no longer matches on disk — or ${LOCK_DIR} is already
  # gone/unreadable — another tick owns ${LOCK_DIR} now, so refuse without touching
  # it and never open the absence window. Both OWN_LOCK_* unset is the legitimate
  # pre-stamp incomplete lock (a crash between mkdir and stamping); it falls
  # through to the claim body, which still removes only an own-shaped lock.
  if [[ -n "${OWN_LOCK_PID:-}" || -n "${OWN_LOCK_START:-}" ]]; then
    pid_read_failed=0
    start_read_failed=0
    disk_err="$(mktemp)"
    _release_read_disk_identity
    if [[ ! -d "${LOCK_DIR}" ]]; then
      # ${LOCK_DIR} vanished between the OWN_LOCK_* check and the identity read:
      # the lock is gone, so there is nothing of ours to clean — benign (mirrors
      # the already-gone handling at the atomic claim below).
      rm -f "${disk_err}"
      echo "host-janitor-tick: lock ${LOCK_DIR} already gone before the in-place identity read — nothing of ours to clean"
      { __r__release_check_identity_in_place=0; return 0; }
    fi
    _release_refuse_unreadable_in_place
    [[ -z "$__r__release_check_identity_in_place" ]] || return 0
    if [[ "${disk_pid}" != "${OWN_LOCK_PID:-}" || "${disk_start}" != "${OWN_LOCK_START:-}" ]]; then
      disk_detail="$(tr '\n' ' ' < "${disk_err}")"
      rm -f "${disk_err}"
      echo "host-janitor-tick: lock ${LOCK_DIR} identity changed since acquire (recorded ours pid ${OWN_LOCK_PID:-<unset>} start ${OWN_LOCK_START:-<unset>}; on disk pid ${disk_pid:-<absent>} start ${disk_start:-<absent>}${disk_detail:+; read stderr ${disk_detail}}) — another tick owns ${LOCK_DIR} now; refusing cleanup and leaving it untouched" >&2
      { __r__release_check_identity_in_place=0; return 0; }
    fi
    rm -f "${disk_err}"
  fi
  return 0
}

# A present lock whose identity files cannot be read is neither ours nor foreign: fail loud
# Split out of _release_check_identity_in_place for the size cap (#1489) and called in place, so it runs in
# _release_check_identity_in_place's scope.
_release_refuse_unreadable_in_place() {
  if (( pid_read_failed || start_read_failed )); then
    # ${LOCK_DIR} is PRESENT but its identity files could not be read
    # (EACCES/EIO/indeterminate). We cannot prove the lock is ours OR foreign,
    # so we must NOT classify an unreadable own lock as foreign and leave it
    # stale. Fail LOUD and non-zero so the tick reddens and an operator inspects
    # it, rather than silently stranding a stale lock.
    disk_detail="$(tr '\n' ' ' < "${disk_err}")"
    rm -f "${disk_err}"
    echo "host-janitor-tick: cannot read lock identity for ${LOCK_DIR} (recorded ours pid ${OWN_LOCK_PID:-<unset>} start ${OWN_LOCK_START:-<unset>}; the dir is present but pid/process-start were unreadable${disk_detail:+; read stderr ${disk_detail}}) — cleanup indeterminate; refusing to classify an unreadable own lock as foreign and FAILING this release so the fault is recorded" >&2
    { __r__release_check_identity_in_place=1; return 0; }
  fi
  return 0
}


# Read pid and process-start in place, flagging each failed read
# Split out of _release_check_identity_in_place for the size cap (#1489) and called in place, so it runs in
# _release_check_identity_in_place's scope.
_release_read_disk_identity() {
  # Capture cat's exit status EXPLICITLY. A read failure and a genuine
  # foreign-identity mismatch are DIFFERENT: ``|| disk_pid=""`` conflated them,
  # so a transient EACCES/EIO read fault emptied the vars and then mismatched
  # OWN_LOCK_*, making the gate return 0 as if the lock were foreign — silently
  # leaving OUR lock stale for a later tick to skip/fail on.
  if ! disk_pid="$(cat "${LOCK_DIR}/pid" 2>"${disk_err}")"; then
    pid_read_failed=1
  fi
  if ! disk_start="$(cat "${LOCK_DIR}/process-start" 2>>"${disk_err}")"; then
    start_read_failed=1
  fi
  return 0
}
