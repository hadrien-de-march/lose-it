# shellcheck shell=bash
# Part of gc-stale-docker-stacks.sh, which sources it at this point (split for the size cap, #1489). It runs in
# gc-stale-docker-stacks.sh's shell: same variables, options and traps. Not executable on its own.

# ---------- gather inventories up-front (fail loud, never reap on partial data) ----------
# Capture each listing's stdout to a var and its STDERR to a temp file, with
# the rc preserved. On failure the operator gets the actual Docker error text
# (API/permission/daemon cause), not just an rc — and the success path keeps
# benign stderr warnings out of the captured ids. Replaces the old
# ``2>/dev/null`` that discarded the cause (hstack#1121 cycle-5 MEDIUM).
inv_err="$(mktemp 2>/dev/null)" || inv_err=""
[ -n "$inv_err" ] || inv_err="/tmp/.gc_inv_err.$$"

running_ids="$(docker ps -q 2>"$inv_err")" \
  || emit_inventory_error "docker ps -q" "rc=$? $(cat "$inv_err" 2>/dev/null)"

declare -A running_mounts=()
if [[ -n "$running_ids" ]]; then
  # The inspect ENRICHMENT is race-prone: a container can vanish between
  # ``ps -q`` and ``inspect``, making inspect return non-zero while still
  # emitting the survivors. Aborting there would be a false positive (the
  # vanished container's mounts no longer matter), and the staleness gate
  # independently backstops any genuinely-mounted volume. So tolerate a
  # non-zero rc here but log it WITH the stderr — unlike the hard inventories.
  inspect_out="$(
    printf '%s\n' "$running_ids" \
      | xargs docker inspect \
          --format '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}' \
          2>"$inv_err"
  )" || printf 'gc-stale-docker-stacks: docker inspect (running-mount enrichment) rc!=0 (%s) — a container likely vanished mid-scan; staleness gate still backstops mounted volumes\n' "$(cat "$inv_err" 2>/dev/null)" >&2
  while IFS= read -r vname; do
    [[ -n "$vname" ]] && running_mounts["$vname"]=1
  done <<< "$inspect_out"
fi

ps_a_out="$(docker ps -a --format '{{.ID}}\t{{.Names}}\t{{.State}}' 2>"$inv_err")" \
  || emit_inventory_error "docker ps -a" "rc=$? $(cat "$inv_err" 2>/dev/null)"
vol_ls_out="$(docker volume ls --format '{{.Name}}' 2>"$inv_err")" \
  || emit_inventory_error "docker volume ls" "rc=$? $(cat "$inv_err" 2>/dev/null)"

# hstack#1124: label-matched sets, OR'd into is_allowed_container/volume above.
# Best-effort WIDENING only: a failed label-filtered listing leaves the set
# empty and falls back to name-prefix / anonymous matching (safe-narrower), so
# unlike the unfiltered inventories above it does NOT call emit_inventory_error
# (failing the whole GC on a label-query hiccup would be a regression). The
# arrays are declared here, before the reap loops that call is_allowed_*.
declare -A gc_label_containers=()
declare -A gc_label_volumes=()
if label_c_out="$(docker ps -a --filter "label=${gc_reap_label}" --format '{{.Names}}' 2>"$inv_err")"; then
  while IFS= read -r _lname; do
    [[ -n "$_lname" ]] && gc_label_containers["$_lname"]=1
  done <<< "$label_c_out"
else
  printf 'gc-stale-docker-stacks: label-filtered "docker ps -a" rc!=0 (%s) — label-based container reaping skipped this cycle; name-prefix matching still applies\n' "$(cat "$inv_err" 2>/dev/null)" >&2
fi
if label_v_out="$(docker volume ls --filter "label=${gc_reap_label}" --format '{{.Name}}' 2>"$inv_err")"; then
  while IFS= read -r _lname; do
    [[ -n "$_lname" ]] && gc_label_volumes["$_lname"]=1
  done <<< "$label_v_out"
else
  printf 'gc-stale-docker-stacks: label-filtered "docker volume ls" rc!=0 (%s) — label-based volume reaping skipped this cycle; name-prefix / anonymous matching still applies\n' "$(cat "$inv_err" 2>/dev/null)" >&2
fi
rm -f "$inv_err"

# ---------- containers (stopped, allow-listed) ----------
c_examined=0; c_reaped=0; c_kept=0; c_errors=0
while IFS=$'\t' read -r cid cname cstate; do
  [[ -n "$cid" ]] || continue
  c_examined=$((c_examined + 1))
  if is_excluded "$cname" || ! is_allowed_container "$cname"; then
    c_kept=$((c_kept + 1)); continue
  fi
  case "$cstate" in
    # Only DEFINITELY-done states. ``created`` is deliberately excluded: a
    # container sits in ``created`` for a beat between ``docker create`` and
    # ``docker start`` during compose bring-up, so reaping it would race an
    # in-flight own-pr/CI stack into deletion (hstack#1121 cycle-19). ``exited``
    # (ran and stopped) and ``dead`` (un-removable, broken) are safe.
    exited|dead) ;;
    *) c_kept=$((c_kept + 1)); continue ;;  # running/paused/restarting/created: leave alone
  esac
  if (( dry_run )); then
    c_reaped=$((c_reaped + 1)); continue
  fi
  c_rm_rc=0
  c_rm_err="$(docker rm "$cid" 2>&1 >/dev/null)" || c_rm_rc=$?
  if (( c_rm_rc == 0 )); then
    c_reaped=$((c_reaped + 1))
  else
    printf 'gc-stale-docker-stacks: docker rm %s (%s) rc=%d: %s\n' \
      "$cname" "$cid" "$c_rm_rc" "$c_rm_err" >&2
    c_errors=$((c_errors + 1))
  fi
done <<< "$ps_a_out"

# ---------- volume candidate selection ----------
v_examined=0; v_candidates=0; v_reaped=0
v_kept_fresh=0; v_kept_mounted=0; v_kept_filtered=0
v_probe_errors=0; v_errors=0; v_reclaimed_kb=0
candidates=()
while IFS= read -r vname; do
  [[ -n "$vname" ]] || continue
  v_examined=$((v_examined + 1))
  if is_excluded "$vname" || ! is_allowed_volume "$vname"; then
    v_kept_filtered=$((v_kept_filtered + 1)); continue
  fi
  if [[ -n "${running_mounts[$vname]:-}" ]]; then
    v_kept_mounted=$((v_kept_mounted + 1)); continue
  fi
  candidates+=("$vname")
done <<< "$vol_ls_out"
v_candidates=${#candidates[@]}

# ---------- batched mtime + size probe ----------
# Mount up to BATCH candidates read-only into one throwaway alpine and
# emit "<name> <fresh:0|1> <kb>" per volume. Batching keeps a 90-volume
# sweep to a handful of container spawns instead of 90.
declare -A probe_fresh=()
declare -A probe_kb=()
declare -A probe_seen=()
# The in-container probe script, passed verbatim to ``sh -c`` by _probe_launch.
_PROBE_SH='
      errf=/tmp/.gc_probe_find_err
      for d in /probe/*; do
        [ -d "$d" ] || continue
        name=$(basename "$d")
        # Capture find stderr PER VOLUME. ``: > "$errf"`` explicitly truncates
        # before each find so one unreadable volume cannot leave stale content
        # that taints every LATER volume in the batch (hstack#1121 cycle-9
        # MEDIUM). A read/stat error (I/O, unreadable subtree) must NOT be
        # silently read as "no recent file" (which would mark a possibly-in-use
        # volume stale and reap it): fresh=2 => UNKNOWN/keep, and the per-volume
        # cause is emitted on stderr so the daemon log names which volume + why.
        # NO "-type f": the volume ROOT dir itself counts, so a brand-new EMPTY
        # volume (freshly created by compose bring-up, no files yet) reads as
        # fresh via its recent dir mtime instead of falling through as stale and
        # being reaped seconds after creation (hstack#1121 cycle-21 HIGH).
        : > "$errf"
        if [ "${STALE_SECONDS:-0}" -gt 0 ]; then
          cutoff=$(( $(date +%s) - STALE_SECONDS ))
          newest=$(
            find "$d" -exec stat -c "%Y" {} \; 2>"$errf" \
              | sort -nr \
              | head -n 1
          )
          if [ -s "$errf" ]; then
            fresh=2
            printf "probe: find/stat error for volume %s — kept unverified: %s\n" \
              "$name" "$(tr "\n" " " < "$errf")" >&2
          elif [ -n "$newest" ] && [ "$newest" -ge "$cutoff" ]; then
            fresh=1
          else
            fresh=0
          fi
        else
          recent=$(find "$d" -mtime "-${STALE_DAYS}" 2>"$errf")
          if [ -s "$errf" ]; then
            fresh=2
            printf "probe: find error for volume %s — kept unverified: %s\n" \
              "$name" "$(tr "\n" " " < "$errf")" >&2
          elif [ -n "$recent" ]; then
            fresh=1
          else
            fresh=0
          fi
        fi
        kb=$(du -sk "$d" 2>/dev/null | awk "{print \$1}")
        [ -n "$kb" ] || kb=0
        printf "%s\t%s\t%s\n" "$name" "$fresh" "$kb"
      done
    '
probe_batch() {
  local -a names=("$@")
  (( ${#names[@]} == 0 )) && return 0
  _probe_launch "${names[@]}"
  _probe_wait
  local out
  out="$(cat "$_probe_out_file" 2>/dev/null)"
  rm -f "$_probe_out_file"
  if (( _probe_timed_out == 1 )); then
    # Probe hung and the watchdog killed it + removed the container. KEEP the
    # whole batch (never reap on an unverified mtime) and surface the cause.
    printf 'gc-stale-docker-stacks: probe timed out after %ss over %d volume(s) — killed container %s, keeping all (no reap on unverified mtime)\n' \
      "$_PROBE_TIMEOUT_SECONDS" "${#names[@]}" "$_probe_container" >&2
    _probe_keep_batch "${names[@]}"
    return 0
  fi
  if (( _probe_rc != 0 )); then
    # Probe could not run (image absent under --pull never, mount/permission
    # error). KEEP the whole batch — never reap on an unverified mtime — but
    # surface the failing command + rc + stderr so the daemon logs a cause
    # instead of a silent docker_rc=0.
    printf 'gc-stale-docker-stacks: probe "docker run %s" rc=%d over %d volume(s) — keeping all (no reap on unverified mtime); stderr:\n' \
      "$probe_image" "$_probe_rc" "${#names[@]}" >&2
    _probe_keep_batch "${names[@]}"
    return 0
  fi
  _probe_record "$out"
}

# Start the probe container in the background over the named volumes; sets _probe_pid and the
# _probe_out_file / _probe_err_file it writes.
_probe_launch() {
  local -a mount_args=()
  local v
  for v in "$@"; do
    mount_args+=( -v "${v}:/probe/${v}:ro" )
  done
  # ``--network none``: the probe only runs find/du, never needs the network.
  # ``--pull never``: never auto-pull a mutable external tag onto the daemon
  # while candidate volume data is mounted (supply-chain hardening) — the
  # image must already be present (see header). stderr is captured (not
  # discarded) so a pull/mount/permission failure is logged, not silent.
  # Guard mktemp: under ``set -e`` a failed ``$(mktemp)`` would abort the
  # whole GC with no JSON. Fall back to a PID-scoped path instead.
  _probe_err_file="$(mktemp 2>/dev/null)" || _probe_err_file=""
  [ -n "$_probe_err_file" ] || _probe_err_file="/tmp/.gc_probe_err.$$"
  _probe_out_file="$(mktemp 2>/dev/null)" || _probe_out_file=""
  [ -n "$_probe_out_file" ] || _probe_out_file="/tmp/.gc_probe_out.$$"
  # Force-remove any same-name orphan left by a prior hung run before reusing
  # the deterministic name.
  docker rm -f "$_probe_container" >/dev/null 2>&1 || true
  # Run the probe in the background under a named container so a watchdog can
  # force it down on hang (portable: no reliance on `timeout`, absent on macOS).
  docker run --rm --name "$_probe_container" --network none --pull never \
    -e "STALE_DAYS=${stale_days}" -e "STALE_SECONDS=${stale_seconds}" \
    "${mount_args[@]}" "$probe_image" sh -c "$_PROBE_SH" >"$_probe_out_file" 2>"$_probe_err_file" &
  _probe_pid=$!
}

# Wait for the probe or its watchdog timer, whichever ends first; sets _probe_rc and _probe_timed_out.
_probe_wait() {
  local killer first_rc=0 _probe_rm_err
  _probe_rc=0
  _probe_timed_out=0
  # Watchdog timer as a DIRECT background child (not a subshell) so we can kill
  # it cleanly — a subshell's ``sleep`` would orphan and keep the helper's
  # stdout pipe open, hanging the parent. Its fds go to /dev/null for the same
  # reason. ``wait -n`` (Bash 4.3+, guaranteed by the version guard) returns
  # when EITHER the probe or the timer finishes first; ``kill -0`` then tells
  # us which.
  sleep "$_PROBE_TIMEOUT_SECONDS" >/dev/null 2>&1 &
  killer=$!
  # ``wait -n`` returns when EITHER the probe or the timer finishes first and
  # reaps that job, so its status is the finished job's. ``kill -0 "$dpid"``
  # then disambiguates: probe still alive => the timer won (hang).
  wait -n 2>/dev/null || first_rc=$?
  if kill -0 "$_probe_pid" 2>/dev/null; then
    # Timer won; the probe is still running => hang. Force the container down
    # (makes the client exit), kill the client, mark timed out.
    _probe_timed_out=1
    # Capture the cleanup rc/stderr — if Docker refuses to remove the timed-out
    # container, the helper must NOT silently claim it was killed: a
    # mount-holding probe container may still be alive (hstack#1121 cycle-14
    # MEDIUM). The EXIT trap retries removal, and the next cycle's pre-run
    # cleanup is a further backstop.
    if ! _probe_rm_err="$(docker rm -f "$_probe_container" 2>&1)"; then
      printf 'gc-stale-docker-stacks: WARNING could not remove timed-out probe container %s: %s\n' \
        "$_probe_container" "$_probe_rm_err" >&2
    fi
    kill "$_probe_pid" >/dev/null 2>&1 || true
    wait "$_probe_pid" 2>/dev/null || true
  else
    # Probe finished first; ``wait -n`` already reaped it, so its rc is first_rc.
    _probe_rc=$first_rc
    kill "$killer" >/dev/null 2>&1 || true
    wait "$killer" 2>/dev/null || true
  fi
}

# A failed or hung probe: surface its stderr and KEEP the whole batch (never reap on an unverified mtime).
_probe_keep_batch() {
  local v
  cat "$_probe_err_file" >&2 2>/dev/null || true
  rm -f "$_probe_err_file"
  for v in "$@"; do
    probe_fresh["$v"]=1; probe_kb["$v"]=0; probe_seen["$v"]=1
  done
  v_probe_errors=$((v_probe_errors + $#))
}

# A probe that ran: surface its per-volume find errors, then record each "<name>\t<fresh>\t<kb>" row.
_probe_record() {
  # rc==0, but the container may still have written PER-VOLUME find-error notes
  # to its stderr (captured here). Surface them so volumes kept-as-unverified
  # show a named cause in the daemon log, not a silent skip.
  if [ -s "$_probe_err_file" ]; then
    cat "$_probe_err_file" >&2 2>/dev/null || true
  fi
  rm -f "$_probe_err_file"
  while IFS=$'\t' read -r pname pfresh pkb; do
    [[ -n "$pname" ]] || continue
    probe_fresh["$pname"]="$pfresh"; probe_kb["$pname"]="$pkb"; probe_seen["$pname"]=1
  done <<< "$1"
}

batch_size=20
batch=()
for v in "${candidates[@]}"; do
  batch+=("$v")
  if (( ${#batch[@]} >= batch_size )); then
    probe_batch "${batch[@]}"
    batch=()
  fi
done
(( ${#batch[@]} > 0 )) && probe_batch "${batch[@]}"

# ---------- reap stale volumes ----------
for v in "${candidates[@]}"; do
  if [[ -z "${probe_seen[$v]:-}" ]]; then
    # The probe container ran but emitted no row for this volume (e.g.
    # mount silently dropped). Keep it — never reap without a reading.
    v_probe_errors=$((v_probe_errors + 1))
    v_kept_fresh=$((v_kept_fresh + 1))
    continue
  fi
  if [[ "${probe_fresh[$v]}" == "2" ]]; then
    # find hit a read/stat error inside the probe — mtime UNVERIFIED, keep.
    v_probe_errors=$((v_probe_errors + 1))
    v_kept_fresh=$((v_kept_fresh + 1)); continue
  fi
  if [[ "${probe_fresh[$v]}" != "0" ]]; then
    v_kept_fresh=$((v_kept_fresh + 1)); continue
  fi
  if (( dry_run )); then
    v_reaped=$((v_reaped + 1))
    v_reclaimed_kb=$((v_reclaimed_kb + ${probe_kb[$v]:-0}))
    continue
  fi
  rm_rc=0
  rm_err="$(docker volume rm "$v" 2>&1 >/dev/null)" || rm_rc=$?
  if (( rm_rc == 0 )); then
    v_reaped=$((v_reaped + 1))
    v_reclaimed_kb=$((v_reclaimed_kb + ${probe_kb[$v]:-0}))
  else
    printf 'gc-stale-docker-stacks: docker volume rm %s rc=%d: %s\n' "$v" "$rm_rc" "$rm_err" >&2
    v_errors=$((v_errors + 1))
  fi
done
