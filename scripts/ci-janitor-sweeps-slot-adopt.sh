# shellcheck shell=bash
# ci-janitor-sweeps.sh, sweep-5 state directory part: adopting the legacy TMPDIR state and refreshing the marker.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# ADOPTION of a legacy state directory (2026-12-08). The host layer used to keep
# this state under $TMPDIR, whose OS cleaner deletes files not accessed for days:
# it removed the never-touched marker while the busy streak files stayed, and every
# tick then refused its own directory. The tick now pins a durable path and names
# the old one in CI_JANITOR_SLOT_STATE_LEGACY_DIR. When the durable path is ABSENT
# and the old one holds ONLY this sweep shape (streak/ and reclaim/ of plain,
# user-owned, safely named records in the formats this sweep writes, plus at most
# a marker that is ours), it is stamped where it is and then moved over, so a tick
# that stops in between leaves a tree the next tick still adopts. Anything else is
# left untouched and named, and the durable path is claimed fresh by the rules
# below. The two shape checks return 1 for another shape and 2, having named the
# path and the error, when a listing or a read FAILED: that proves no shape, and
# claiming the durable path fresh on it would end the adoption for good.
slot_legacy_records_match() {
  local dir="$1" line_is_valid="$2" listing path first
  [[ ! -L "${dir}" && -d "${dir}" && -O "${dir}" ]] || return 1
  if ! listing="$(find "${dir}" -mindepth 1 -maxdepth 1 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot list its legacy records in %s (find: %s)\n' "${dir}" "$(printf '%s' "${listing}" | tr '\n' ' ')" >&2
    return 2
  fi
  while IFS= read -r path; do
    [[ -n "${path}" ]] || continue
    slot_runner_name_is_safe "${path##*/}" || return 1
    [[ ! -L "${path}" && -f "${path}" && -O "${path}" ]] || return 1
    if ! first="$(head -n 1 "${path}" 2>&1)"; then
      printf 'ci-janitor: sweep-5 cannot read its legacy record %s (head: %s)\n' "${path}" "$(printf '%s' "${first}" | tr '\n' ' ')" >&2
      return 2
    fi
    "${line_is_valid}" "${first}" || return 1
  done <<< "${listing}"
}
slot_legacy_dir_is_janitor_shape() {
  local dir="$1" listing path
  [[ ! -L "${dir}" && -d "${dir}" && -O "${dir}" ]] || return 1
  if ! listing="$(find "${dir}" -mindepth 1 -maxdepth 1 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot list its legacy state directory %s (find: %s)\n' "${dir}" "$(printf '%s' "${listing}" | tr '\n' ' ')" >&2
    return 2
  fi
  while IFS= read -r path; do
    case "${path##*/}" in
      "") ;;
      streak) slot_legacy_records_match "${path}" slot_streak_record_is_valid || return $? ;;
      reclaim) slot_legacy_records_match "${path}" slot_request_first_line_is_valid || return $? ;;
      "${slot_state_marker##*/}") slot_state_marker_is_ours "${path}" "${SLOT_STATE_MARKER_OWNER}" || return $? ;;
      # A marker staged by a tick that stopped before linking it into place: still empty, or ours.
      "${slot_state_marker##*/}".??????)
        [[ ! -L "${path}" && -f "${path}" && -O "${path}" && ! -s "${path}" ]] \
          || slot_state_marker_is_ours "${path}" "${SLOT_STATE_MARKER_OWNER}" || return $? ;;
      *) return 1 ;;
    esac
  done <<< "${listing}"
}
slot_state_adopt_legacy() {
  local legacy="$1" dir="$2" parent err legacy_marker shape=0
  [[ -n "${legacy}" && "${legacy}" != "${dir}" ]] || return 0
  [[ ! -e "${dir}" && ! -L "${dir}" && ( -e "${legacy}" || -L "${legacy}" ) ]] || return 0
  slot_legacy_dir_is_janitor_shape "${legacy}" || shape=$?
  if [[ "${shape}" -eq 2 ]]; then
    echo "ci-janitor: sweep-5 could not read its legacy state directory ${legacy} (named above), so its shape is UNKNOWN: nothing was moved and ${dir} was NOT claimed; the next tick tries again" >&2
    return 1
  elif [[ "${shape}" -ne 0 ]]; then
    echo "ci-janitor: sweep-5 legacy state directory ${legacy} is NOT this sweep own shape, so it was LEFT UNTOUCHED (nothing in it read, moved or deleted); ${dir} is claimed fresh instead" >&2
    return 0
  fi
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY RUN: would adopt the legacy sweep-5 state directory ${legacy} as ${dir}"
    return 0
  fi
  legacy_marker="${legacy}/${slot_state_marker##*/}"
  if [[ ! -e "${legacy_marker}" ]]; then
    slot_state_dir_write_marker "${legacy}" "${legacy_marker}" "${SLOT_STATE_MARKER_OWNER}" "${slot_now}" || return 1
  fi
  parent="${dir%/*}"
  if ! err="$(mkdir -p "${parent:-/}" 2>&1 && mv "${legacy}" "${dir}" 2>&1)"; then
    printf 'ci-janitor: sweep-5 cannot move its legacy state directory %s to %s (%s)\n' "${legacy}" "${dir}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
    return 1
  fi
  echo "ci-janitor: sweep-5 ADOPTED its legacy state directory ${legacy} as ${dir} (marker present, then moved)"
}
# Every tick that proves the directory ours refreshes the marker, so no age-based
# cleaner can ever take the marker while the streak files beside it stay. A
# failed touch is LOUD but not fatal: the marker was proven ours this tick, and
# the next tick touches it again.
slot_state_marker_refresh() {
  local marker="$1" err
  [[ -z "${DRY_RUN}" ]] || return 0
  if ! err="$(touch -c "${marker}" 2>&1)"; then
    printf 'ci-janitor: sweep-5 WARNING: could not refresh its state marker %s (%s); an age-based temp cleaner may remove it and the next tick would then refuse the directory\n' "${marker}" "$(printf '%s' "${err}" | tr '\n' ' ')" >&2
  fi
}
