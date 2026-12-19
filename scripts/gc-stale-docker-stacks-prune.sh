# shellcheck shell=bash
# Part of gc-stale-docker-stacks.sh, which sources it at this point (split for the size cap, #1489). It runs in
# gc-stale-docker-stacks.sh's shell: same variables, options and traps. Not executable on its own.

# ---------- global prunes (opt-in; docker-gated to "unused" by design) ----------
# Deliberately NO ``docker volume prune`` — see the header. These remove only
# re-creatable config / cache / re-pullable images, never persistent volume
# data. Emits ran|skipped|error on stdout; on failure surfaces the command +
# stderr on fd2 (the parent counts "error" into prune_errors → rc=5, so a
# failed prune is NOT silently reported as a clean run).
prune_status() {
  local enabled="$1"; shift
  if (( enabled != 1 )); then echo "skipped"; return 0; fi
  if (( dry_run )); then echo "skipped"; return 0; fi
  local err_file; err_file="$(mktemp 2>/dev/null)" || err_file=""
  [ -n "$err_file" ] || err_file="/tmp/.gc_prune_err.$$"
  if "$@" >/dev/null 2>"$err_file"; then
    rm -f "$err_file"; echo "ran"
  else
    printf 'gc-stale-docker-stacks: prune failed: %s\n' "$*" >&2
    cat "$err_file" >&2 2>/dev/null || true
    rm -f "$err_file"
    echo "error"
  fi
}

# Network prune is unscoped (no age/label filter) and on a busy runner can
# remove a just-created compose network before its containers attach, breaking
# concurrent jobs (hstack#1121 cycle-12 MEDIUM) — so the daemon leaves it OFF
# by default; it stays available behind the explicit --prune-networks flag for
# operators who know their host is idle. Builder/image prunes are AGE-scoped
# (``until=``). The image prune is DANGLING-ONLY (no ``-a``): ``-a`` removes
# every unused image including this helper's own ``--pull never`` probe image
# (``alpine:3.20``), which would then break the probe on the next cycle and
# leave every stale volume unverified (hstack#1121 cycle-13 MEDIUM). Dangling-
# only never touches a tagged image, so the probe image (and any other tagged
# image) is safe while build-leftover layers are still reclaimed.
prune_networks_status="$(prune_status "$prune_networks" docker network prune -f)"
# ``--prune-images-until-hours`` is the shared AGE window for BOTH the builder
# and image prunes. When it is 0 the age window is disabled, so NEITHER runs —
# the builder prune must never fall back to an UNBOUNDED ``docker builder prune
# -f`` that wipes all cache every cycle (hstack#1121 cycle-15 MEDIUM). Both are
# always age-scoped or skipped, never unbounded.
if (( prune_images_until_hours > 0 )); then
  prune_builder_status="$(prune_status "$prune_builder" docker builder prune -f --filter "until=${prune_images_until_hours}h")"
  prune_images_status="$(prune_status 1 docker image prune -f --filter "until=${prune_images_until_hours}h")"
else
  prune_builder_status="skipped"
  prune_images_status="skipped"
fi

# Count prune failures here (in the parent shell) — prune_status runs inside a
# command substitution subshell, so it cannot mutate this counter directly.
prune_errors=0
for _s in "$prune_networks_status" "$prune_builder_status" "$prune_images_status"; do
  if [ "$_s" = "error" ]; then prune_errors=$((prune_errors + 1)); fi
done

reaped_total=$((c_reaped + v_reaped))

printf '{"docker_available":true,"stale_days":%d,"stale_minutes":%d,"dry_run":%s,"containers":{"examined":%d,"reaped":%d,"kept":%d,"errors":%d},"volumes":{"examined":%d,"candidates":%d,"reaped":%d,"kept_fresh":%d,"kept_mounted":%d,"kept_filtered":%d,"probe_errors":%d,"errors":%d,"reclaimed_kb":%d},"prune":{"networks":"%s","builder":"%s","images":"%s"},"reaped_total":%d}\n' \
  "$stale_days" "$stale_minutes" "$dry_run_json" \
  "$c_examined" "$c_reaped" "$c_kept" "$c_errors" \
  "$v_examined" "$v_candidates" "$v_reaped" "$v_kept_fresh" "$v_kept_mounted" "$v_kept_filtered" "$v_probe_errors" "$v_errors" "$v_reclaimed_kb" \
  "$prune_networks_status" "$prune_builder_status" "$prune_images_status" \
  "$reaped_total"

if (( c_errors > 0 || v_errors > 0 || prune_errors > 0 )); then
  exit 5
fi
