#!/bin/bash
# ci-ramdisk.sh — maintain a RAM-backed scratch dir for CI/agent temp I/O.
#
# WHY: a self-hosted CI host is often I/O-bound (high load, idle CPU) — many
# concurrent lanes' small-file temp ops (pytest basetemp, build/package temp)
# saturate one SSD. A RAM disk moves the heaviest EPHEMERAL writes off the
# SSD onto memory (orders of magnitude faster than contended random SSD I/O).
#
# REBOOT-SAFE BY DESIGN: exposes a STABLE path ($HOME/ci-scratch, a symlink)
# that ALWAYS resolves — to the RAM disk when available, else to on-disk
# /tmp. A failed RAM-disk creation degrades to slower-but-working on-disk
# temp and can NEVER break CI (that tick exits 3, "degraded" — see the
# fallback block at the end). Idempotent; safe to run repeatedly (a
# LaunchAgent's RunAtLoad + StartInterval self-heals if it disappears).
#
# SIZE IS A CONSUMER KNOB, not a constant: `scratch.ramdisk_mb` in
# `.hstack.yaml` (default 0 — no RAM disk at all, because a RAM disk sized
# wrong on a memory-bound host evicts the page cache the test suite depends
# on). This script never guesses a size for a consumer that has not opted
# in.
#
# Consumers (e.g. a pytest-partition runner) should call `ci-scratch-route.py
# resolve` directly to verify the actual mounted RAM volume/device identity
# instead of trusting this script's symlink's mere existence — the symlink
# this script maintains is a manual/legacy convenience (`cd ~/ci-scratch`)
# whose own health does not gate CI routing.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Rendered from `scratch.ramdisk_mb` at sync time; 0 (unrendered default and
# the config default alike) means "no RAM disk" — see the module docstring.
SIZE_MB="${CI_RAMDISK_MB:-0}"
VOL="CIScratch"
MNT="/Volumes/$VOL"
LINK="$HOME/ci-scratch"
# Overridable for tests only; production installs use the fixed path so
# every consumer's fallback lives at one well-known location.
FALLBACK="${CI_RAMDISK_FALLBACK:-/private/tmp/ci-scratch-fallback}"

log() { echo "$(date +%FT%T) ci-ramdisk: $*"; }

# _apfs_physical_store <mount-point> — print the bare device name (e.g.
# "disk6", no "/dev/" prefix) backing the mounted APFS volume at
# <mount-point>, or fail if it is not mounted, not APFS, or reports no
# physical store. Plain "diskutil info" (not the -plist form) deliberately:
# this file is Jinja-rendered with SHELL delimiters, where a bare double
# angle bracket opens a variable tag — an embedded Python heredoc for plist
# parsing is unparseable here (hstack's own dot-j2-in-shell landmine) — awk
# on the plain key/value line is both simpler and avoids it entirely.
#
# Exit status names WHY there is no store, so the caller's warning can tell
# a failed probe from a volume that is genuinely not RAM scratch: 1 = the
# probe itself failed (diskutil's exit status and stderr are logged here,
# before anything is parsed); 2 = diskutil succeeded but reported no APFS
# Physical Store (unmounted or non-APFS). Diagnostics go to STDERR because
# the caller captures STDOUT as the store name — a log line on stdout would
# be read back as a device name. Under launchd both streams share one log.
# Streams are captured COMBINED, with no temp file to create or remove: on
# failure the whole output is the diagnostic, on success only the one
# "APFS Physical Store" line is read.
_apfs_physical_store() {
  local store out di_rc=0
  out="$(diskutil info "$1" 2>&1)" || di_rc=$?
  if [ "$di_rc" -ne 0 ]; then
    log "::warning:: diskutil info $1 failed (exit ${di_rc}) while verifying RAM-volume identity: ${out//$'\n'/ }" >&2
    return 1
  fi
  store="$(printf '%s\n' "$out" | awk -F': *' '/APFS Physical Store/ {print $2; exit}')"
  if [ -z "$store" ]; then
    log "::warning:: diskutil info $1 succeeded (exit 0) but reported no 'APFS Physical Store' — $1 is unmounted or not an APFS volume" >&2
    return 2
  fi
  printf '%s\n' "$store"
}

# Delete stale basetemps every tick. Hung off THIS agent (RunAtLoad + a
# repeating launchd interval) rather than a second LaunchAgent to install and
# forget. A failed prune never undoes the scratch LINK (a full but linked
# scratch still works), but every call site folds this status into the
# tick's exit code, so the failure is never reported as a clean tick.
prune_scratch() {
  local prune_rc=0
  bash "$SCRIPT_DIR/ci-scratch-prune.sh" "$1" || prune_rc=$?
  if [ "$prune_rc" -ne 0 ]; then
    log "::warning:: ci-scratch-prune.sh exited ${prune_rc} for $1 (its own log lines above name the cause); the scratch link is kept, the tick will exit non-zero"
  fi
  return "$prune_rc"
}

# Point the stable symlink at $1 and guarantee $1/tmp exists (1777, like /tmp).
#
# Routed through ci-scratch-route.py's collision-safe `link` command (exclusive
# symlink creation; an identical existing link is accepted, anything else
# refuses with no change) instead of raw `ln -sfn`. When $LINK is already a
# REAL directory (not a symlink), `ln -sfn "$1" "$LINK"` does not replace it —
# it creates a NESTED "$LINK/$(basename "$1")" link one level down and still
# exits 0, so this function would silently "succeed" while the stable path
# keeps resolving to whatever real directory was already there. The route.py
# helper refuses that collision outright: it never unlinks, renames or
# overwrites the occupied path, and it never creates a nested link.
#
# route.py's `link` also refuses to REPOINT an existing symlink whose target
# differs (by design — it draws no distinction between "a different symlink"
# and "a real directory" and refuses both alike). But this script's own
# contract promises $LINK ALWAYS resolves to whichever root is live, so it
# must be able to move the link between $MNT and $FALLBACK across restarts. A
# pre-existing SYMLINK at $LINK is provably this script's own prior write,
# never foreign data — only a REAL file/directory is foreign and must go
# through route.py's refusal — so a stale symlink is repointed HERE, before
# calling route.py, and the real-collision case still refuses exactly as
# before.
# True (rc 0) when <path> does not exist yet (mkdir -p will create a clean
# real directory there) OR exists and resolves to EXACTLY itself — no
# symlink ANYWHERE in the path, not just as its own last component. A
# narrower check (only "is the leaf itself a symlink") misses the leaf
# being a real directory reached THROUGH a symlinked ANCESTOR (e.g. $1
# itself, not just "$1/tmp") — mkdir -p happily creates the real leaf
# through it, and chmod then mutates whatever the ancestor points at. This
# is the same primitive ci-scratch-route.py's own `directory()` check uses
# (`path.resolve() != path` refuses).
#
# Returns 1 for "a component is a symlink" and 2 for "could not resolve the
# path at all" — the latter logged here with cd's own stderr and exit status,
# so a permission failure is never reported as a symlink.
_no_symlink_components() {
  [ -e "$1" ] || return 0
  local resolved cd_rc=0
  resolved="$(cd "$1" 2>&1 && pwd -P)" || cd_rc=$?
  if [ "$cd_rc" -ne 0 ]; then
    log "::error:: could not resolve $1 to check it for symlinks (cd exit ${cd_rc}): ${resolved:-no stderr}"
    return 2
  fi
  [ "$resolved" = "$1" ]
}

# _refuse_unless_symlink_free <path> <what-chmod-would-hit> — log the
# refusal and fail unless <path> is symlink-free (see above).
_refuse_unless_symlink_free() {
  local rc=0
  _no_symlink_components "$1" || rc=$?
  [ "$rc" -eq 0 ] && return 0
  if [ "$rc" -eq 1 ]; then
    log "::error:: refusing to prepare $1 — it is a symlink (or is reached through one); chmod would silently change permissions on $2 instead of a directory this script owns. Remove or relocate it by hand."
  else
    log "::error:: refusing to prepare $1 — its symlink check could not run (see the error above); the link is left untouched"
  fi
  return 1
}

# $1 and $1/tmp must both be real, symlink-free before this script chmods
# or mkdirs through them — see `_no_symlink_components` for why the WHOLE
# path is checked, not just the final component, and why $1/tmp is
# rechecked AFTER mkdir -p (a pre-existing symlink there makes mkdir -p a
# no-op, so the check before creation cannot see it).
_prepare_scratch_tmp() {
  _refuse_unless_symlink_free "$1" "whatever it resolves to" || return 1
  local prep_err
  if ! prep_err="$(mkdir -p "$1/tmp" 2>&1 1>/dev/null)"; then
    log "::error:: refusing to point $LINK at $1 — could not create $1/tmp: ${prep_err:-command exited non-zero with no stderr} — the link is left untouched"
    return 1
  fi
  _refuse_unless_symlink_free "$1/tmp" "whatever it points at" || return 1
  if ! prep_err="$(chmod 1777 "$1/tmp" 2>&1 1>/dev/null)"; then
    log "::error:: refusing to point $LINK at $1 — could not chmod $1/tmp to 1777: ${prep_err:-command exited non-zero with no stderr} — the link is left untouched"
    return 1
  fi
}

# Decide whether an existing $LINK symlink may be repointed at $1, and do it.
# Sets REMOVED_STALE_LINK=1 when it removed one. Being a symlink does not
# prove OWNERSHIP: an operator's own unrelated `ci-scratch -> somewhere-else`
# link is also a symlink. Only repoint a target this script itself could
# plausibly have written on an earlier tick — $MNT or $FALLBACK — never a
# third, foreign target.
_replace_managed_link() {
  REMOVED_STALE_LINK=0
  [ -L "$LINK" ] || return 0
  local current_target rl_rc=0 rm_err rm_rc=0
  current_target="$(readlink "$LINK" 2>&1)" || rl_rc=$?
  if [ "$rl_rc" -ne 0 ]; then
    log "::error:: refusing to point $LINK at $1 — readlink $LINK failed (exit ${rl_rc}): ${current_target:-no stderr}; the link is left untouched"
    return 1
  fi
  [ "$current_target" = "$1" ] && return 0
  case "$current_target" in
    "$MNT" | "$FALLBACK")
      rm_err="$(rm -f "$LINK" 2>&1)" || rm_rc=$?
      if [ "$rm_rc" -ne 0 ]; then
        log "::error:: refusing to point $LINK at $1 — could not remove its stale symlink to $current_target (rm exit ${rm_rc}): ${rm_err:-no stderr}"
        return 1
      fi
      REMOVED_STALE_LINK=1
      ;;
    *)
      log "::error:: refusing to point $LINK at $1 — it is already a symlink to '$current_target', which is neither the RAM mount ($MNT) nor the fallback ($FALLBACK) this script manages; a foreign or manually-created link is left untouched"
      return 1
      ;;
  esac
}

point_link() {
  _prepare_scratch_tmp "$1" || return 1
  _replace_managed_link "$1" || return 1
  local err
  if ! err="$(python3 "$SCRIPT_DIR/ci-scratch-route.py" link --target "$1" --link "$LINK" 2>&1)"; then
    # If we removed a stale symlink above and route.py THEN refused (e.g. a
    # bad target), $LINK is now MISSING, not merely stale — "leaving $LINK
    # untouched" would be false in that case.
    if [ "$REMOVED_STALE_LINK" -eq 1 ]; then
      log "::error:: refusing to point $LINK at $1 — $err — $LINK is now MISSING (its prior symlink, which this script owns and had already removed to repoint it, could not be replaced); the stable path is BROKEN until this is resolved by hand"
    else
      log "::error:: refusing to point $LINK at $1 — $err — leaving $LINK untouched (no nested link created); the stable path is stale until this is resolved by hand"
    fi
    return 1
  fi
}

if ! [[ "$SIZE_MB" =~ ^[0-9]+$ ]]; then
  log "::error:: CI_RAMDISK_MB='$SIZE_MB' is not a non-negative integer — refusing to guess a size"
  exit 1
fi

if [ "$SIZE_MB" -eq 0 ]; then
  # Opted out (the default): stay on the fallback path, still pruned, never
  # touch hdiutil/diskutil. This is not a degraded state — it is the
  # consumer's declared choice.
  point_link "$FALLBACK"
  link_status=$?
  # A REJECTED root (a symlinked $FALLBACK, or one point_link otherwise
  # refused) must never be pruned either: pruning follows the SAME root
  # point_link just declared untrustworthy, so it would delete through the
  # very symlink/ownership problem point_link exists to catch.
  prune_status=0
  [ "$link_status" -eq 0 ] && { prune_scratch "$FALLBACK" || prune_status=$?; }
  log "RAM disk disabled (scratch.ramdisk_mb=0); scratch is on-disk at $FALLBACK"
  # The link stays usable even when pruning failed (a full-but-linked
  # scratch still works), but the EXIT STATUS must not claim a clean tick.
  if [ "$link_status" -ne 0 ] || [ "$prune_status" -ne 0 ]; then
    exit 1
  fi
  exit 0
fi

# Already mounted + healthy? A mount table entry and a matching directory
# name prove nothing about OWNERSHIP — an ordinary disk an operator happens
# to have named/mounted at $MNT would pass that check and then get pruned as
# private CI storage. ci-scratch-route.py's `resolve` is the canonical
# identity check (diskutil-verified APFS RAM volume, unique backing image);
# only its success (exit 0, never its DEGRADED_EXIT=3 fallback path, which
# would silently accept the SAME unverified mount by another name) counts as
# "already mounted".
_resolve_rc=0
_resolve_err="$(python3 "$SCRIPT_DIR/ci-scratch-route.py" resolve --ram-root "$MNT" 2>&1 >/dev/null)" || _resolve_rc=$?
if [ "$_resolve_rc" -eq 0 ]; then
  point_link "$MNT"
  link_status=$?
  # Same rule everywhere in this script: never prune a root point_link just
  # refused, whatever the reason for the refusal.
  prune_status=0
  [ "$link_status" -eq 0 ] && { prune_scratch "$MNT" || prune_status=$?; }
  if [ "$link_status" -ne 0 ]; then
    log "RAM disk already mounted at $MNT but the stable link is STALE (see error above)"
    exit 1
  fi
  log "RAM disk already mounted at $MNT (link ok)"
  [ "$prune_status" -ne 0 ] && exit 1
  exit 0
fi
# Not verified RAM at $MNT (the normal state on the very first tick, or a
# genuine identity refusal) — captured for diagnosis, then fall through to
# attempt creation below rather than treating this as fatal.
log "$MNT is not a verified RAM volume yet (resolve exit ${_resolve_rc}): ${_resolve_err//$'\n'/ }"

# Create the RAM disk (diskutil auto-mounts at /Volumes/$VOL, no sudo needed).
# Every step's EXIT STATUS gates the next one — never "did it print
# anything" — so a command that fails after emitting partial stdout (a real
# `hdiutil` behavior under low memory) cannot be misread as success, and
# every stderr is captured (never /dev/null) so a genuine failure's cause is
# diagnosable instead of collapsing into a bare "RAM disk creation FAILED".
SECTORS=$(( SIZE_MB * 1024 * 1024 / 512 ))
_hd_rc=0
_hd_out="$(hdiutil attach -nomount "ram://$SECTORS" 2>&1)" || _hd_rc=$?
DEV=""
if [ "$_hd_rc" -eq 0 ]; then
  # Combined streams: take only a line that IS a device node, never noise.
  DEV="$(printf '%s\n' "$_hd_out" | awk '$1 ~ /^\/dev\/disk[0-9]+$/ {print $1; exit}')"
fi
if [ "$_hd_rc" -ne 0 ] || [ -z "$DEV" ]; then
  log "::warning:: hdiutil attach (exit ${_hd_rc}) did not allocate a ${SIZE_MB}MB RAM device: ${_hd_out//$'\n'/ }"
  DEV=""
fi

erase_ok=1
if [ -n "$DEV" ]; then
  _du_rc=0
  _du_out="$(diskutil erasevolume APFS "$VOL" "$DEV" 2>&1)" || _du_rc=$?
  if [ "$_du_rc" -ne 0 ]; then
    erase_ok=0
    log "::warning:: diskutil erasevolume (exit ${_du_rc}) failed to format $DEV as APFS volume $VOL: ${_du_out//$'\n'/ }"
  fi
fi

mnt_verified=0
if [ -n "$DEV" ] && [ "$erase_ok" -eq 1 ]; then
  # Formatting DEV succeeded, but that does not prove $MNT is now THAT
  # volume: diskutil auto-mounts by VOLUME NAME, and if an unrelated volume
  # already occupied $MNT, macOS mounts the new one elsewhere (e.g.
  # "$MNT 1") while leaving the foreign occupant at $MNT untouched — so the
  # very next line would otherwise chmod and advertise the WRONG directory
  # as RAM scratch.
  #
  # NOT the full `ci-scratch-route.py resolve` check here (unlike the
  # already-mounted fast path below): `resolve` requires "$MNT/tmp" to
  # already exist, but a freshly formatted volume has none yet — tmp is
  # what `point_link` is about to CREATE. Requiring it first would make
  # every first-time RAM-disk creation refuse itself (measured: a mocked
  # fresh-volume check against the real resolver returned exit 75). Instead,
  # confirm the mount table's device node for $MNT is EXACTLY the device we
  # allocated moments ago — sufficient proof here because $DEV is known-RAM
  # by construction (we just created it via `hdiutil attach ram://`), so no
  # further probing of what kind of volume it is is needed.
  #
  # The mounted volume's OWN device node is NOT $DEV: `diskutil erasevolume
  # APFS` synthesizes a brand-new APFS container (measured: allocating
  # /dev/disk6 produced a volume mounted from /dev/disk7s1 -- disk6 does not
  # even appear as a substring of disk7's numbering). The relationship that
  # DOES hold is `diskutil info`'s "APFS Physical Store", which names the
  # raw device the container sits on -- exactly $DEV.
  _store_rc=0
  _physical_store="$(_apfs_physical_store "$MNT")" || _store_rc=$?
  if [ "$_store_rc" -eq 0 ] && [ "$_physical_store" = "${DEV#/dev/}" ]; then
    mnt_verified=1
  elif [ "$_store_rc" -eq 1 ]; then
    log "::warning:: formatted $DEV as $VOL but could not verify $MNT's identity — the diskutil identity probe itself FAILED (its exit status and stderr are logged just above); detaching $DEV and falling back rather than touching whatever occupies $MNT"
  elif [ "$_store_rc" -eq 2 ]; then
    log "::warning:: formatted $DEV as $VOL but $MNT is unmounted or not an APFS volume (diskutil reported no APFS Physical Store); detaching $DEV and falling back rather than touching whatever occupies $MNT"
  else
    log "::warning:: formatted $DEV as $VOL but $MNT's APFS physical store ('${_physical_store}') is not $DEV; detaching $DEV and falling back rather than touching whatever occupies $MNT"
  fi
fi

if [ "$mnt_verified" -eq 1 ]; then
  point_link "$MNT"
  link_status=$?
  if [ "$link_status" -ne 0 ]; then
    log "created ${SIZE_MB}MB RAM disk at $MNT but the stable link is STALE (see error above)"
    exit 1
  fi
  log "created ${SIZE_MB}MB RAM disk at $MNT (link $LINK -> $MNT)"
  exit 0
fi

# FAIL-SAFE: RAM-disk creation failed — degrade to on-disk scratch, keep CI
# alive regardless. Cleanup (detach) failing must not block the fallback
# below, but it must be VISIBLE: a leaked, still-attached device is invisible
# disk space and quietly caps how many more RAM devices a later tick can
# allocate.
#
# EXIT STATUS on this path: 1 when the fallback link, its prune, or the
# detach failed; otherwise DEGRADED_EXIT (3, the same value
# ci-scratch-route.py uses for "fallback selected"). The fallback works and
# CI is never blocked, but the RAM disk the consumer configured does not
# exist, and `launchctl list` should show that rather than a clean 0. The
# installed LaunchAgent sets no KeepAlive, so a non-zero exit only records
# the status; it never triggers a respawn loop.
DEGRADED_EXIT=3
detach_status=0
if [ -n "${DEV:-}" ]; then
  detach_err="$(hdiutil detach "$DEV" -force 2>&1 1>/dev/null)" || detach_status=$?
  if [ "$detach_status" -ne 0 ]; then
    log "::warning:: hdiutil detach $DEV failed (exit ${detach_status}) after RAM-disk creation failed upstream — the device is likely still attached and will not be retried this tick: ${detach_err:-command exited non-zero with no stderr}"
  fi
fi
point_link "$FALLBACK"
link_status=$?
# Same rule as the disabled-by-config path above: never prune a root
# point_link just refused.
prune_status=0
[ "$link_status" -eq 0 ] && { prune_scratch "$FALLBACK" || prune_status=$?; }
log "::warning:: RAM disk creation FAILED — falling back to on-disk $FALLBACK (CI keeps working, no RAM speedup). Check free RAM / hdiutil."
if [ "$link_status" -ne 0 ] || [ "$prune_status" -ne 0 ] || [ "$detach_status" -ne 0 ]; then
  exit 1
fi
exit "$DEGRADED_EXIT"
