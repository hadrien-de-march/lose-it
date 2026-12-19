#!/usr/bin/env bash
#
# cleanup-ci-docker-state.sh — prune stale CI Docker networks on the
# self-hosted runner pool so a long-lived host doesn't exhaust Docker's
# `default-address-pools` (typically ~30 `/24` subnets) and start
# rejecting `network create` calls with:
#
#   Error response from daemon: all predefined address pools have been
#   fully subnetted
#
# Two-tier behavior:
#
#   Tier 1 (always on): prune networks matching the consumer's CI
#   project prefix(es). Defined by ``CONSUMER_NETWORK_PREFIXES`` in the
#   consumer's `.env` (e.g. `loseit-ci-*,loseit-main-ci-*`). When unset, the
#   tier defaults to a name derived from `repo.env_var_prefix` lower-
#   cased plus `-ci-*` and `-main-ci-*`. Active networks are skipped
#   automatically because `docker network rm` fails while containers
#   are still attached.
#
#   Tier 2 (opt-in): when ``HSTACK_RUNNER_GENERIC_CLEANUP_AGE_MINUTES``
#   is set to a positive integer, ALSO prune networks older than that
#   threshold regardless of name prefix, EXCEPT:
#     * Docker built-ins: `bridge`, `host`, `none`.
#     * Anything listed in `~/actions-runner*/protected-networks.txt`
#       (one entry per line; glob patterns supported).
#     * Networks with at least one attached container (Docker rejects
#       these anyway; the script logs them as "skipped: in use").
#   This tier catches operator/foreign leaks (Codex, OpenClaw, GStack
#   browser, dev compose stacks) that accumulate over time. Default
#   age threshold should be 60+ minutes — short enough to catch leaks,
#   long enough to spare the operator's active work.
#
# Output is one human-readable line per action so the log is greppable.
# Exit code is 0 even if individual `docker network rm` calls fail; an
# exhausted-pool error is the symptom we're trying to PREVENT, not the
# trigger condition.

set -euo pipefail

current_project="${COMPOSE_PROJECT_NAME:-}"
current_run_prefix=""
# Protect ALL networks from the active workflow run, not just the exact
# current project. CI DB shards share a run-scoped prefix like
# ``loseit-ci-25818278375-1-`` and must not race each other by deleting
# sibling shard networks during startup.
if [[ "$current_project" =~ ^(.+-ci-[0-9]+-[0-9]+)- ]]; then
  current_run_prefix="${BASH_REMATCH[1]}"
fi

# ---------------------------------------------------------------------------
# Tier 1: consumer-prefix prune
# ---------------------------------------------------------------------------

if [[ -n "${CONSUMER_NETWORK_PREFIXES:-}" ]]; then
  IFS=',' read -ra _consumer_globs <<<"${CONSUMER_NETWORK_PREFIXES}"
else
  # Default: derive from the env-var prefix in `.hstack.yaml` if visible
  # at script-run time. The renderer at sync time substitutes
  # `<<repo.env_var_prefix>>` into the script, but if a consumer's
  # ``.env`` does not set ``CONSUMER_NETWORK_PREFIXES`` and the
  # template was not rendered (e.g. the file is run as canonical), fall
  # back to two safe well-known consumer prefixes plus a lowercase form
  # of any prefix we can resolve.
  _hstack_yaml="${HSTACK_YAML:-.hstack.yaml}"
  _yaml_prefix=""
  if [[ -f "$_hstack_yaml" ]]; then
    _yaml_prefix="$(awk '/^repo:/{f=1;next} f && /^[^ \t]/{exit} f && /env_var_prefix/{gsub(/[" ]/,"",$2);print tolower($2);exit}' "$_hstack_yaml" 2>/dev/null || true)"
  fi
  _consumer_globs=()
  if [[ -n "$_yaml_prefix" ]]; then
    _consumer_globs+=("${_yaml_prefix}-ci-*" "${_yaml_prefix}-main-ci-*")
  else
    # Last-resort safety: prune nothing rather than risk over-pruning.
    _consumer_globs=()
  fi
fi

if [[ "${#_consumer_globs[@]}" -gt 0 ]]; then
  if ! _tier1_networks="$(docker network ls --format '{{.Name}}')"; then
    echo "tier1: warning: docker network ls failed — skipping tier 1" >&2
  else
    for network_name in $_tier1_networks; do
      matched=0
      for glob in "${_consumer_globs[@]}"; do
        # shellcheck disable=SC2053 # RHS is an operator-configured glob pattern.
        if [[ "$network_name" == $glob ]]; then
          matched=1
          break
        fi
      done
      if [[ "$matched" -eq 0 ]]; then
        continue
      fi
      if [[ -n "$current_project" && "$network_name" == "${current_project}_default" ]]; then
        continue
      fi
      if [[ -n "$current_run_prefix" && "$network_name" == "${current_run_prefix}"-* ]]; then
        continue
      fi
      echo "tier1: removing stale CI network $network_name"
      docker network rm "$network_name" || echo "tier1: warning: docker network rm $network_name failed" >&2
    done
  fi
fi

# Note: explicit `docker network prune` is intentionally NOT run here —
# these self-hosted runners are shared with operator-owned networks
# (Codex, GStack, dev compose stacks). Tier 1 stays tightly scoped to
# the consumer's CI naming.

# ---------------------------------------------------------------------------
# Tier 2: optional generic age-based prune (opt-in)
# ---------------------------------------------------------------------------

_age_minutes="${HSTACK_RUNNER_GENERIC_CLEANUP_AGE_MINUTES:-}"
if [[ -z "$_age_minutes" ]]; then
  exit 0
fi
if [[ ! "$_age_minutes" =~ ^[0-9]+$ ]] || [[ "$_age_minutes" -le 0 ]]; then
  echo "tier2: error: HSTACK_RUNNER_GENERIC_CLEANUP_AGE_MINUTES='${_age_minutes}' is not a positive integer; set to a number like 60 to enable tier 2 cleanup, or leave unset to disable" >&2
  exit 1
fi

# Resolve the protected-networks list from any actions-runner-*/
# protected-networks.txt the operator has placed alongside their
# runners. Multiple files concatenate; duplicate names are fine.
_protected_globs=("bridge" "host" "none")
for _f in "$HOME"/actions-runner*/protected-networks.txt; do
  [[ -f "$_f" ]] || continue
  while IFS= read -r _line; do
    # Skip blank lines and comments.
    [[ -z "$_line" ]] && continue
    [[ "$_line" =~ ^[[:space:]]*# ]] && continue
    _protected_globs+=("$_line")
  done <"$_f"
done

# Compute the cutoff timestamp. ``date`` on macOS doesn't accept
# ``-d "60 minutes ago"``; use seconds-since-epoch arithmetic instead.
_cutoff_epoch="$(($(date +%s) - _age_minutes * 60))"

if ! _tier2_networks="$(docker network ls --format '{{.Name}}')"; then
  echo "tier2: warning: docker network ls failed — skipping tier 2" >&2
  exit 0
fi
for network_name in $_tier2_networks; do
  # Skip protected (built-ins + operator-declared).
  protected=0
  for glob in "${_protected_globs[@]}"; do
    # shellcheck disable=SC2053 # RHS is an operator-configured glob pattern.
    if [[ "$network_name" == $glob ]]; then
      protected=1
      break
    fi
  done
  if [[ "$protected" -eq 1 ]]; then
    continue
  fi

  # Skip the active project (same guard as tier 1).
  if [[ -n "$current_project" && "$network_name" == "${current_project}_default" ]]; then
    continue
  fi
  if [[ -n "$current_run_prefix" && "$network_name" == "${current_run_prefix}"-* ]]; then
    continue
  fi

  # Skip if attached containers exist — `docker network rm` would
  # refuse anyway; surface it as "in use" so the log explains why we
  # didn't act.
  if ! attached_count="$(docker network inspect "$network_name" --format '{{len .Containers}}')"; then
    echo "tier2: skipping $network_name — docker network inspect failed" >&2
    continue
  fi
  if [[ "$attached_count" =~ ^[0-9]+$ ]] && [[ "$attached_count" -gt 0 ]]; then
    continue
  fi

  # Age check. ``Created`` is RFC 3339 UTC (e.g. 2026-04-15T10:00:00.123Z);
  # convert to epoch via python3. Preserve UTC offset so non-UTC runners
  # (e.g. Europe/Paris) compute the correct age — stripping the zone and
  # letting Python default to local time inflates the apparent age by the
  # runner's UTC offset and can prematurely remove recent networks.
  if ! created_at="$(docker network inspect "$network_name" --format '{{.Created}}')"; then
    echo "tier2: skipping $network_name — docker network inspect (Created) failed" >&2
    continue
  fi
  if [[ -z "$created_at" ]]; then
    continue
  fi
  if ! created_epoch="$(python3 -c "import sys,re; from datetime import datetime; raw=sys.argv[1]; raw=(raw[:-1]+'+00:00') if raw.endswith('Z') else raw; raw=re.sub(r'(\.\d{6})\d+',r'\1',raw); print(int(datetime.fromisoformat(raw).timestamp()))" "$created_at")"; then
    echo "tier2: warning: python3 failed to parse created_at='$created_at' for network $network_name; skipping" >&2
    continue
  fi
  if [[ ! "$created_epoch" =~ ^[0-9]+$ ]] || [[ "$created_epoch" -le 0 ]]; then
    continue
  fi
  if [[ "$created_epoch" -ge "$_cutoff_epoch" ]]; then
    continue
  fi

  echo "tier2: removing leaked network $network_name (age=$(( ( $(date +%s) - created_epoch ) / 60 ))min, threshold=${_age_minutes}min)"
  docker network rm "$network_name" || echo "tier2: warning: docker network rm $network_name failed" >&2
done
