#!/usr/bin/env bash
# Per-daemon gh-config isolation (hstack#870).
#
# Each repo's own-PR daemon must run with its own ``GH_CONFIG_DIR`` so a
# ``gh auth switch`` performed by a *peer* daemon (a different repo's
# daemon driving PRs under a different GitHub account) can never mutate
# THIS daemon's active account. Without isolation every daemon shares the
# single global ``~/.config/gh/hosts.yml``; two daemons that need
# different accounts thrash the one ``active_user`` and every ``gh`` call
# from the loser fails with ``Could not resolve to a Repository`` until an
# operator intervenes (the 2026-05-23 #868 deadlock).
#
# Given a daemon's repo root, this helper resolves + seeds + pins an
# isolated gh config dir and prints its path on stdout. The daemon then
# exports ``GH_CONFIG_DIR=<that path>`` so every child ``gh`` invocation
# inherits the isolated, correctly-pinned account.
#
# Usage:
#   GH_CONFIG_DIR="$(bash scripts/setup-daemon-gh-config.sh <repo_root>)"
#   export GH_CONFIG_DIR
#
# Policy:
#   1. GH_CONFIG_DIR = ``<PREFIX>_DAEMON_GH_CONFIG_DIR`` (if set), else a
#      marked inherited ``GH_CONFIG_DIR`` from an existing daemon service
#      plist, else ``${HOME}/.config/gh-${prefix_lower}-daemon``.
#      ``PREFIX`` is ``repo.env_var_prefix`` from ``<repo_root>/.hstack.yaml``.
#   2. Seed: when the dir has no ``hosts.yml``, copy the operator's default
#      ``~/.config/gh/{hosts,config}.yml`` so the daemon inherits every
#      logged-in account without re-authing.
#   3. Expected account = ``_daemon_gh_user_map.json[<org>]`` where ``<org>``
#      is the first path segment of ``repo.github``. Missing entry -> exit 6.
#   4. Mark: helper-managed dirs carry ``.hstack-daemon-gh-config`` naming
#      the repo they belong to; an inherited GH_CONFIG_DIR with an existing
#      hosts.yml but no matching marker is marked only when it is already
#      pinned to the expected user, so one shell/launchd env cannot
#      accidentally share a single active_user across repos.
#   5. Pin: under GH_CONFIG_DIR, switch the active account to the expected
#      account when it differs. If the switch fails (account not present in
#      this dir), re-seed ``hosts.yml`` once and retry; a second failure
#      -> exit 7.
#   6. Operator-interactive ``gh`` is UNAFFECTED: it reads the
#      unset-default ``~/.config/gh``, never the daemon's GH_CONFIG_DIR.
#
# Exit codes:
#   0  ready (path on stdout; active account pinned)
#   6  unknown org in repo.github (no ``_daemon_gh_user_map.json`` entry)
#   7  expected account not logged in to either the seed (~/.config/gh) or
#      the daemon dir, even after a re-seed + retry
#   8  gh CLI invocation failed (gh missing, or a gh subcommand errored)
#   9  usage / precondition unmet (bad args, no .hstack.yaml, missing map
#      file, missing jq, empty repo.github)
#
# stderr carries one diagnostic line per major step (map lookup, seed,
# pin) so daemon logs explain what happened. stdout carries ONLY the
# resolved GH_CONFIG_DIR path.

set -euo pipefail

# Resolve this script's real directory by following the scripts/ symlink
# chain, so the org->user map sitting next to it is found whether the
# helper is invoked as ``templates/scripts/setup-daemon-gh-config.sh``,
# through the ``scripts/`` symlink, or as a consumer's rendered copy.
# Mirrors worktree-claim.sh's symlink-resolution idiom.
_self="${BASH_SOURCE[0]}"
while [[ -L "$_self" ]]; do
  _self_dir="$(cd -P "$(dirname "$_self")" >/dev/null 2>&1 && pwd)"
  _self_target="$(readlink "$_self")"
  case "$_self_target" in
    /*) _self="$_self_target" ;;
    *)  _self="${_self_dir}/${_self_target}" ;;
  esac
done
SCRIPT_REAL_DIR="$(cd -P "$(dirname "$_self")" >/dev/null 2>&1 && pwd)"
MAP_FILE="${SCRIPT_REAL_DIR}/_daemon_gh_user_map.json"

_die() {
  local code="$1"
  shift
  printf 'setup-daemon-gh-config: %s\n' "$*" >&2
  exit "$code"
}

_physical_dir_path() {
  local path="$1"
  local parent base
  if [[ -d "$path" ]]; then
    (cd "$path" && pwd -P)
    return
  fi
  parent="$(dirname "$path")"
  base="$(basename "$path")"
  if [[ -d "$parent" ]]; then
    printf '%s/%s\n' "$(cd "$parent" && pwd -P)" "$base"
    return
  fi
  printf '%s\n' "${path%/}"
}

# Extract ``repo.<field>`` from a .hstack.yaml. Same zero-dep awk idiom as
# worktree-claim.sh::repo_*_for_repo — the canonical parser for the
# limited YAML subset .hstack.yaml uses (we deliberately avoid a PyYAML
# dependency in the synced bash layer).
_yaml_repo_field() {
  local field="$1" yaml="$2"
  [[ -f "$yaml" ]] || return 0
  awk -v field="$field" '
    /^repo:[[:space:]]*$/ { in_repo = 1; next }
    in_repo && /^[^[:space:]]/ { exit }
    in_repo {
      pat = "^[[:space:]]+" field ":[[:space:]]*"
      if ($0 ~ pat) {
        line = $0
        sub(pat, "", line)
        gsub(/[[:space:]]+$/, "", line)
        gsub(/^["'"'"']|["'"'"']$/, "", line)
        print line
        exit
      }
    }
  ' "$yaml"
}

# --- Arguments -------------------------------------------------------------
if [[ $# -lt 1 || -z "${1:-}" ]]; then
  _die 9 "usage: $(basename "$0") <repo_root>"
fi
REPO_ROOT="$1"
HSTACK_YAML="${REPO_ROOT}/.hstack.yaml"
[[ -f "$HSTACK_YAML" ]] || _die 9 "no .hstack.yaml at ${HSTACK_YAML}"

# --- Tooling preconditions -------------------------------------------------
command -v gh >/dev/null || _die 8 "gh CLI not found on PATH"
command -v jq >/dev/null || _die 9 "jq not found on PATH (required to read ${MAP_FILE})"
[[ -f "$MAP_FILE" ]] || _die 9 "org->user map missing at ${MAP_FILE}"
SELF_HEAL_HELPER="${SCRIPT_REAL_DIR}/_setup_daemon_gh_config_self_heal.sh"
[[ -f "$SELF_HEAL_HELPER" ]] || _die 9 "self-heal helper missing at ${SELF_HEAL_HELPER}"
# shellcheck source=SCRIPTDIR/_setup_daemon_gh_config_self_heal.sh
source "$SELF_HEAL_HELPER"

# --- env_var_prefix -> GH_CONFIG_DIR ---------------------------------------
PREFIX="$(_yaml_repo_field env_var_prefix "$HSTACK_YAML")"
PREFIX="${PREFIX:-HSTACK}"
PREFIX_LOWER="$(printf '%s' "$PREFIX" | tr '[:upper:]' '[:lower:]')"
OVERRIDE_VAR="${PREFIX}_DAEMON_GH_CONFIG_DIR"
CFG_DIR="${!OVERRIDE_VAR:-}"
CFG_FROM_INHERITED=0
if [[ -z "$CFG_DIR" && -n "${GH_CONFIG_DIR:-}" ]]; then
  CFG_DIR="$GH_CONFIG_DIR"
  CFG_FROM_INHERITED=1
fi
# Default under ${HOME}/.config regardless of XDG_CONFIG_HOME so the
# documented path is stable; operators with a non-standard layout use the
# ``<PREFIX>_DAEMON_GH_CONFIG_DIR`` override or an existing service-level
# ``GH_CONFIG_DIR`` from ``hstack daemon install-service --gh-config-dir``.
if [[ -z "$CFG_DIR" ]]; then
  CFG_DIR="${HOME}/.config/gh-${PREFIX_LOWER}-daemon"
fi

# --- repo.github -> org -> expected gh account -----------------------------
GITHUB_SLUG="$(_yaml_repo_field github "$HSTACK_YAML")"
[[ -n "$GITHUB_SLUG" ]] || _die 9 "repo.github missing/empty in ${HSTACK_YAML}"
ORG="${GITHUB_SLUG%%/*}"
EXPECTED_USER="$(jq -r --arg org "$ORG" '.[$org] // empty' "$MAP_FILE")"
if [[ -z "$EXPECTED_USER" ]]; then
  KNOWN_ORGS="$(jq -r 'keys | join(", ")' "$MAP_FILE")"
  _die 6 "no gh account mapped for org '${ORG}' (from repo.github '${GITHUB_SLUG}') in ${MAP_FILE}; known orgs: ${KNOWN_ORGS}. Add {\"${ORG}\": \"<gh-account>\"} and open an hstack PR."
fi
printf 'setup-daemon-gh-config: org=%s -> expected account=%s; GH_CONFIG_DIR=%s\n' \
  "$ORG" "$EXPECTED_USER" "$CFG_DIR" >&2

# --- Seed from the operator's default config when not yet present ----------
SEED_SRC="${XDG_CONFIG_HOME:-${HOME}/.config}/gh"
MARKER_FILE="${CFG_DIR}/.hstack-daemon-gh-config"
UNMARKED_INHERITED_HOSTS=0
_validate_inherited_cfg_dir() {
  if [[ "$(_physical_dir_path "$CFG_DIR")" == "$(_physical_dir_path "$SEED_SRC")" ]]; then
    _die 9 "resolved GH_CONFIG_DIR=${CFG_DIR} is the operator's default gh config dir. Refusing to repin the global active account; set ${OVERRIDE_VAR} to a repo-specific daemon dir or unset GH_CONFIG_DIR."
  fi
  if [[ -f "$MARKER_FILE" ]]; then
    if grep -qxF "repo.github=${GITHUB_SLUG}" "$MARKER_FILE" \
      && grep -qxF "repo.env_var_prefix=${PREFIX}" "$MARKER_FILE"; then
      return 0
    fi
    _die 9 "resolved GH_CONFIG_DIR=${CFG_DIR} is marked for another repo. Set ${OVERRIDE_VAR} to this repo's daemon gh config dir or unset GH_CONFIG_DIR before starting the daemon."
  fi
  if [[ "$CFG_FROM_INHERITED" != "1" ]]; then
    return 0
  fi
  if [[ -f "${CFG_DIR}/hosts.yml" ]]; then
    UNMARKED_INHERITED_HOSTS=1
  fi
}
_write_marker() {
  mkdir -p "$CFG_DIR"
  {
    printf 'repo.github=%s\n' "$GITHUB_SLUG"
    printf 'repo.env_var_prefix=%s\n' "$PREFIX"
    printf 'expected_user=%s\n' "$EXPECTED_USER"
  } > "$MARKER_FILE"
}
_validate_inherited_cfg_dir
_seed_hosts() {
  # Copy the operator's default hosts.yml (+ config.yml) into the daemon
  # dir so it inherits every logged-in account without re-authing. The
  # copied hosts.yml carries file-based tokens verbatim; keyring-backed
  # accounts (e.g. product-engineer-datasight) resolve through the shared
  # system keyring, which is why ``gh auth switch`` to a keyring account
  # still works under the isolated dir. chmod 600 because gh refuses
  # group/world-readable credential files.
  mkdir -p "$CFG_DIR"
  if [[ ! -f "${SEED_SRC}/hosts.yml" ]]; then
    _die 7 "expected gh account '${EXPECTED_USER}' is not available: no hosts.yml at seed source ${SEED_SRC}. Run: gh auth login, then gh auth switch --user ${EXPECTED_USER}"
  fi
  cp "${SEED_SRC}/hosts.yml" "${CFG_DIR}/hosts.yml"
  chmod 600 "${CFG_DIR}/hosts.yml"
  if [[ -f "${SEED_SRC}/config.yml" ]]; then
    cp "${SEED_SRC}/config.yml" "${CFG_DIR}/config.yml"
  fi
}
if [[ ! -f "${CFG_DIR}/hosts.yml" ]]; then
  printf 'setup-daemon-gh-config: seeding %s from %s\n' "$CFG_DIR" "$SEED_SRC" >&2
  _seed_hosts
fi

# --- Read the current active account under the isolated dir ----------------
# Post-seed a valid hosts.yml is in place. A failure here may simply mean the
# inherited active account has a stale/revoked token; do not fail before trying
# to pin the expected account, which may still be logged in and valid. ``[[ -ne
# ]]`` (not ``(( ))``) because ``(( x != 0 ))`` returns exit 1 when the
# expression is false, which ``set -e`` would treat as a fatal error.
STATUS_OUT=""
STATUS_RC=0
STATUS_OUT="$(GH_CONFIG_DIR="$CFG_DIR" gh auth status --active --hostname github.com 2>&1)" || STATUS_RC=$?
if [[ "$STATUS_RC" -ne 0 ]]; then
  printf 'setup-daemon-gh-config: initial gh auth status failed under GH_CONFIG_DIR=%s (rc=%s); attempting to pin %s before failing: %s\n' \
    "$CFG_DIR" "$STATUS_RC" "$EXPECTED_USER" "$(printf '%s' "$STATUS_OUT" | tr '\n' ' ' | tail -c 200)" >&2
  CURRENT_USER=""
else
  # Here-string, not ``printf | awk``: the awk program ``exit``s at its first
  # match, and a pipeline writer still mid-write when its reader leaves takes
  # SIGPIPE. Under ``set -o pipefail`` that makes the PIPELINE's status 141,
  # and because it sits in a command substitution ``set -e`` then kills the
  # whole script -- so 141 surfaces as a bogus verdict from a helper that was
  # working correctly. Whether the writer finishes first is pure scheduling,
  # which is why it never reproduces on an idle machine and fires under
  # ``pytest -n 8`` (hstack#1848; same family as hstack#1644, hstack#1710).
  # A here-string has no writer process, so there is nothing to signal.
  CURRENT_USER="$(awk '/Logged in to/ { for (i = 1; i <= NF; i++) if ($i == "account") { print $(i + 1); exit } }' \
    <<<"$STATUS_OUT")"
fi
if [[ "$UNMARKED_INHERITED_HOSTS" == "1" ]]; then
  if [[ "$STATUS_RC" -ne 0 || "$CURRENT_USER" != "$EXPECTED_USER" ]]; then
    _die 9 "inherited GH_CONFIG_DIR=${CFG_DIR} contains an unmarked hosts.yml with active account '${CURRENT_USER:-<unreadable>}' but expected '${EXPECTED_USER}'. Refusing to switch an unmarked shared config; set ${OVERRIDE_VAR} to a repo-specific daemon dir or start once with a marker-matching GH_CONFIG_DIR."
  fi
  printf 'setup-daemon-gh-config: migrating unmarked inherited GH_CONFIG_DIR=%s already pinned to %s; marking it for repo.github=%s\n' \
    "$CFG_DIR" "$EXPECTED_USER" "$GITHUB_SLUG" >&2
fi

# --- Pin the active account to the expected one ----------------------------
# ``gh auth switch`` prints "Switched active account ..." to STDOUT; redirect
# it to stderr so the helper's stdout stays the single resolved-path line its
# callers ``$(...)`` capture (a stray line would corrupt GH_CONFIG_DIR).
_switch_to_expected() {
  GH_CONFIG_DIR="$CFG_DIR" gh auth switch --user "$EXPECTED_USER" --hostname github.com >&2
}
_verify_expected_active() {
  local verify_out verify_rc verify_user
  verify_out=""
  verify_rc=0
  verify_out="$(GH_CONFIG_DIR="$CFG_DIR" gh auth status --active --hostname github.com 2>&1)" || verify_rc=$?
  if [[ "$verify_rc" -ne 0 ]]; then
    _die 8 "gh auth status after pin failed (rc=${verify_rc}) under GH_CONFIG_DIR=${CFG_DIR} for expected account ${EXPECTED_USER}: $(printf '%s' "$verify_out" | tr '\n' ' ' | tail -c 200)"
  fi
  # Here-string for the same reason as the read above (hstack#1848).
  verify_user="$(awk '/Logged in to/ { for (i = 1; i <= NF; i++) if ($i == "account") { print $(i + 1); exit } }' \
    <<<"$verify_out")"
  if [[ "$verify_user" != "$EXPECTED_USER" ]]; then
    _die 8 "gh auth status after pin reported active account '${verify_user:-<none>}' under GH_CONFIG_DIR=${CFG_DIR}; expected '${EXPECTED_USER}'"
  fi
}

if [[ "$CURRENT_USER" == "$EXPECTED_USER" ]]; then
  printf 'setup-daemon-gh-config: active account already %s — no switch needed\n' "$EXPECTED_USER" >&2
else
  printf 'setup-daemon-gh-config: active account is %s, switching to %s\n' \
    "${CURRENT_USER:-<none>}" "$EXPECTED_USER" >&2
  if ! _switch_to_expected; then
    # The expected account may not be in this dir's hosts.yml yet (operator
    # logged in AFTER the first seed). Re-seed once and retry.
    printf 'setup-daemon-gh-config: switch failed; re-seeding hosts.yml from %s and retrying\n' "$SEED_SRC" >&2
    _seed_hosts
    if ! _switch_to_expected; then
      _die 7 "expected gh account '${EXPECTED_USER}' is not logged in (neither the daemon dir ${CFG_DIR} nor the seed ${SEED_SRC} after a re-seed). Run: gh auth login, then gh auth switch --user ${EXPECTED_USER}"
    fi
  fi
fi

_verify_expected_active

if ! _verify_repo_resolvable; then
  # MEDIUM #946-1: surface the ``gh repo view`` stderr captured in
  # ``_PROBE_STDERR`` so operators can distinguish a credential
  # issue from a real "repo not visible to this account" outcome.
  printf 'setup-daemon-gh-config: expected user %s cannot resolve %s under GH_CONFIG_DIR=%s (gh repo view: %s); probing other authenticated accounts. hstack#906.\n' \
    "$EXPECTED_USER" "$GITHUB_SLUG" "$CFG_DIR" \
    "$(printf '%s' "${_PROBE_STDERR:-<no stderr captured>}" | tr '\n' ' ' | tail -c 240)" >&2
  if ! _self_heal_to_resolvable_account; then
    AUTH_STATUS_DIAG=""
    if [[ "${_AUTH_STATUS_RC:-0}" -ne 0 ]]; then
      # QTP#2457 MEDIUM #2: include the captured gh auth status
      # rc+stderr in the final die so the operator sees the actual
      # auth failure (corrupt hosts.yml, keyring read error, …)
      # instead of just the generic no-resolve message.
      AUTH_STATUS_DIAG=" gh auth status (during self-heal) exited ${_AUTH_STATUS_RC}: $(printf '%s' "${_AUTH_STATUS_OUT:-<no output>}" | tr '\n' ' ' | tail -c 240)."
    fi
    _die 7 "no authenticated gh account in GH_CONFIG_DIR=${CFG_DIR} can resolve ${GITHUB_SLUG}. Map says ${EXPECTED_USER}; gh repo view said: $(printf '%s' "${_PROBE_STDERR:-<no stderr captured>}" | tr '\n' ' ' | tail -c 240).${AUTH_STATUS_DIAG} Fix: gh auth login (as an account that can see ${GITHUB_SLUG}), then re-run."
  fi
fi

_write_marker
printf 'setup-daemon-gh-config: ready — GH_CONFIG_DIR=%s pinned to %s\n' "$CFG_DIR" "$EXPECTED_USER" >&2
printf '%s\n' "$CFG_DIR"
