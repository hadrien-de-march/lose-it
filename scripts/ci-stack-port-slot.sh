#!/usr/bin/env bash
# ci-stack-port-slot.sh — deterministic, per-stack CI endpoints: a named compose
# stack's host ports and /28, derived from its NAME.
#
# WHY. CI lanes that run several compose stacks at once on ONE docker daemon
# (concurrent shards, concurrent runs, several runner listeners on one host)
# give each stack a unique project name but, unless something assigns them,
# the SAME host ports and the SAME /28. `ci-compose-up.sh`'s retry ladder then
# walks every contender through one identical sequence in lockstep, and a shard
# can exhaust its attempts without running a test — measured on the reference
# consumer as "Pool overlaps with other one on this address space" and "Bind
# for 0.0.0.0:<port> failed: port is already allocated", six attempts each.
#
# So the endpoints are derived from the stack name, which is already unique per
# shard per run per attempt: concurrent stacks are disjoint WITH HIGH
# PROBABILITY, not by construction — it is a hash, so two names share a port
# slot with probability 1/(SLOTS-1) per pair and a /28 with 1/8192. A collision
# is absorbed by ci-compose-up.sh's retry: a /28 overlap advances to the next
# /28, and a port bind failure is retried with backoff until the other stack
# frees the port or the attempts run out (a caller that names
# CI_COMPOSE_RESOLVED_ENV has the port advance by one instead, and reads it from
# that file). The derivation keeps that ladder the
# second line of defence rather than the only one (decided on hstack#2322).
# This script is the PRODUCER of the CI_DB_PORT / CI_REDIS_PORT / CI_SUBNET
# that `ci-compose-up.sh` consumes.
#
# THE BAND (rendered from `.hstack.yaml` `ci_stack:`, see hstack.ci_stack_policy).
# Both ports are arithmetic progressions of an EVEN stride from bases of
# different parity, so a db port can never be a redis port at any slot count —
# a property of the arithmetic, not of an interval a later widening could
# break. The band must clear every other tenant of the host's port space; only
# the consumer knows those, which is why it is a knob.
#
# SLOT 0 IS THE UNNAMED DEFAULT: `base` itself and 198.19.255.240/28. A named
# stack draws from slots [1, SLOTS-1], so it can never land on the endpoints a
# local, unnamed run publishes.
#
# THE SUBNET is derived too, from a SECOND, independent hash of the same name,
# over the 198.18.0.0/15 ring of 8192 /28s that `ci-compose-up.sh` re-picks
# from: an address-pool overlap fails a stack as surely as a port collision.
#
# Usage:
#   ci-stack-port-slot.sh <stack-name>   # prints the resolved endpoints
#   ci-stack-port-slot.sh --bands        # prints the band declaration
#   source ci-stack-port-slot.sh         # then call ci_stack_resolve_endpoints

# ── band declaration: the single source of truth, read by the tests ─────────
CI_STACK_DB_PORT_BASE=35432
CI_STACK_REDIS_PORT_BASE=36379
CI_STACK_PORT_STRIDE=2
CI_STACK_PORT_SLOTS=1811

# The /15 ring `ci-compose-up.sh` shares; index 8191 is 198.19.255.240/28.
CI_STACK_SUBNET_RING_SLOTS=8192
CI_STACK_SUBNET_DEFAULT_INDEX=8191

# FNV-1a/32 over the bytes of a string. Pure bash on purpose: `cksum`, `shasum`
# and `sha256sum` are not all present, nor all identical, on macOS and Linux
# runners, and a hash that differed by host would hand two stacks one slot.
_ci_stack_fnv1a32() {
  local text="$1" i char hash=2166136261
  for (( i = 0; i < ${#text}; i++ )); do
    printf -v char '%d' "'${text:i:1}"
    hash=$(( (hash ^ (char & 255)) & 0xFFFFFFFF ))
    hash=$(( (hash * 16777619) & 0xFFFFFFFF ))
  done
  printf '%s' "$hash"
}

# index in [0, 8192) -> 198.A.B.C/28. Mirrors `_index_to_subnet` in
# ci-compose-up.sh, so the derived value and the retry ladder's re-picks are
# drawn from one ring.
_ci_stack_index_to_subnet() {
  local index=$(( ( $1 % CI_STACK_SUBNET_RING_SLOTS + CI_STACK_SUBNET_RING_SLOTS )
                  % CI_STACK_SUBNET_RING_SLOTS ))
  local remainder=$(( index % 4096 ))
  printf '198.%s.%s.%s/28' \
    "$(( 18 + index / 4096 ))" \
    "$(( remainder / 16 ))" \
    "$(( (remainder % 16) * 16 ))"
}

# Resolve one stack name into CI_STACK_PORT_SLOT / CI_STACK_DB_PORT /
# CI_STACK_REDIS_PORT / CI_STACK_SUBNET. An empty name fails LOUD — never a
# silent fall back onto the slot-0 pair, which is the collision this prevents.
ci_stack_resolve_endpoints() {
  local name="${1-}" port_hash net_hash
  if [[ -z "$name" ]]; then
    echo "ci-stack-port-slot: ERROR: no CI stack name given — cannot derive a port slot." >&2
    echo "  Every named stack resolves its own host ports and /28 from its name; an empty" >&2
    echo "  name would fall back onto the fixed slot-0 pair (${CI_STACK_DB_PORT_BASE}/${CI_STACK_REDIS_PORT_BASE})" >&2
    echo "  that every unnamed stack shares, which is the lockstep collision this script exists to end." >&2
    return 2
  fi
  port_hash="$(_ci_stack_fnv1a32 "port:${name}")"
  net_hash="$(_ci_stack_fnv1a32 "net:${name}")"
  CI_STACK_PORT_SLOT=$(( 1 + port_hash % (CI_STACK_PORT_SLOTS - 1) ))
  CI_STACK_DB_PORT=$(( CI_STACK_DB_PORT_BASE + CI_STACK_PORT_STRIDE * CI_STACK_PORT_SLOT ))
  CI_STACK_REDIS_PORT=$(( CI_STACK_REDIS_PORT_BASE + CI_STACK_PORT_STRIDE * CI_STACK_PORT_SLOT ))
  CI_STACK_SUBNET="$(_ci_stack_index_to_subnet "$net_hash")"
}

# The band, as KEY=VALUE lines, so a reader executes the declaration instead of
# copying it.
ci_stack_print_bands() {
  printf 'CI_STACK_DB_PORT_BASE=%s\n' "$CI_STACK_DB_PORT_BASE"
  printf 'CI_STACK_REDIS_PORT_BASE=%s\n' "$CI_STACK_REDIS_PORT_BASE"
  printf 'CI_STACK_PORT_STRIDE=%s\n' "$CI_STACK_PORT_STRIDE"
  printf 'CI_STACK_PORT_SLOTS=%s\n' "$CI_STACK_PORT_SLOTS"
  printf 'CI_STACK_SUBNET_RING_SLOTS=%s\n' "$CI_STACK_SUBNET_RING_SLOTS"
  printf 'CI_STACK_SUBNET_DEFAULT_INDEX=%s\n' "$CI_STACK_SUBNET_DEFAULT_INDEX"
  printf 'CI_STACK_SUBNET_DEFAULT=%s\n' "$(_ci_stack_index_to_subnet "$CI_STACK_SUBNET_DEFAULT_INDEX")"
}

_ci_stack_main() {
  set -euo pipefail
  if [[ "${1-}" == "--bands" ]]; then
    ci_stack_print_bands
    return 0
  fi
  ci_stack_resolve_endpoints "${1-}"
  printf 'CI_STACK_PORT_SLOT=%s\n' "$CI_STACK_PORT_SLOT"
  printf 'CI_DB_PORT=%s\n' "$CI_STACK_DB_PORT"
  printf 'CI_REDIS_PORT=%s\n' "$CI_STACK_REDIS_PORT"
  printf 'CI_SUBNET=%s\n' "$CI_STACK_SUBNET"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  _ci_stack_main "$@"
fi

