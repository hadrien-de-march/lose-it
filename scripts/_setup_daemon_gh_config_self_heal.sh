#!/usr/bin/env bash
# The hstack#906 self-heal half of ``setup-daemon-gh-config.sh``: when the
# account the map pins cannot resolve the daemon's repo, probe the other
# accounts already authenticated in the isolated dir.
#
# Split out of that script to keep each file under the 400-line cap. Sourced,
# not executed -- it defines functions only and relies on the caller for
# ``CFG_DIR``, ``GITHUB_SLUG``, ``EXPECTED_USER`` and ``ORG``; the caller
# refuses to start (exit 9) when this file is missing beside it.

# shellcheck shell=bash

# --- hstack#906 self-heal: if the pinned account can't actually
# resolve the daemon's repo (revoked token, account missing the
# repo's permission, stale map entry, …), probe the OTHER accounts
# already authenticated in this isolated config dir. Only switches
# WITHIN the daemon's GH_CONFIG_DIR (still isolated from peer
# daemons), and only logs login names — never tokens.
#
# Three review MEDIUMs from #946 are addressed in this layer:
#   1. ``gh repo view`` stderr captured + echoed so operators see the
#      real cause (GitHub down, malformed slug, credential read fail)
#      instead of every failure looking like "switch accounts".
#   2. Candidate-switch failures echo the captured stderr so a
#      corrupt hosts.yml / keyring isn't silently skipped.
#   3. The restore-to-original switch on no-candidate-resolves checks
#      its own rc and fails loud if it could not restore — otherwise
#      the isolated dir is left pinned to the LAST probed account
#      while the operator only sees the generic no-resolve message.
_verify_repo_resolvable() {
  # Caller captures stderr via the global ``_PROBE_STDERR`` so we
  # don't have to thread a variable through the helpers. Bash <4.3
  # nameref would be nicer but we avoid that for portability.
  _PROBE_STDERR=""
  local probe_rc=0
  _PROBE_STDERR="$(GH_CONFIG_DIR="$CFG_DIR" gh repo view "$GITHUB_SLUG" \
    --json nameWithOwner 2>&1 >/dev/null)" || probe_rc=$?
  return $probe_rc
}

# Populates globals (NOT to be called inside ``$(...)`` — the captured
# rc/out must survive in the current shell so callers can surface them):
#   _AUTH_STATUS_RC      rc of ``gh auth status`` (0 on success)
#   _AUTH_STATUS_OUT     combined stdout+stderr (raw)
#   _AUTH_STATUS_LOGINS  newline-separated authenticated logins, empty
#                        when gh failed
# Reads ``gh auth status`` rather than parsing hosts.yml so the format
# stays in sync with whatever gh emits.
_collect_authenticated_logins() {
  _AUTH_STATUS_OUT=""
  _AUTH_STATUS_RC=0
  _AUTH_STATUS_LOGINS=""
  _AUTH_STATUS_OUT="$(GH_CONFIG_DIR="$CFG_DIR" gh auth status --hostname github.com 2>&1)" \
    || _AUTH_STATUS_RC=$?
  if [[ "$_AUTH_STATUS_RC" -ne 0 ]]; then
    return 0
  fi
  # This one keeps the pipe on purpose: its awk uses ``break`` (inner loop),
  # never ``exit``, so it reads to EOF and the writer can never take SIGPIPE.
  # Do not copy the shape above without checking that.
  _AUTH_STATUS_LOGINS="$(printf '%s\n' "$_AUTH_STATUS_OUT" | awk '
        /account[[:space:]]+[A-Za-z0-9._-]+/ {
          for (i = 1; i <= NF; i++) {
            if ($i == "account") {
              login = $(i + 1)
              sub(/[(),]$/, "", login)
              if (login != "") print login
              break
            }
          }
        }')"
}

_self_heal_to_resolvable_account() {
  _collect_authenticated_logins
  if [[ "$_AUTH_STATUS_RC" -ne 0 ]]; then
    # QTP#2457 MEDIUM #2: gh auth status itself failed (corrupt
    # hosts.yml, keyring unreadable, gh outage…). The previous form
    # piped the error stream straight into awk and lost the cause —
    # the operator only saw the generic no-account/no-resolve _die 7
    # below. Surface the captured rc + stderr so they can act on the
    # actual failure instead of guessing.
    printf 'setup-daemon-gh-config: gh auth status under GH_CONFIG_DIR=%s exited %d (cannot enumerate candidate accounts for self-heal): %s\n' \
      "$CFG_DIR" "$_AUTH_STATUS_RC" \
      "$(printf '%s' "$_AUTH_STATUS_OUT" | tr '\n' ' ' | tail -c 240)" >&2
    return 1
  fi
  if [[ -z "$_AUTH_STATUS_LOGINS" ]]; then
    return 1
  fi
  _collect_self_heal_candidates
  local candidate
  for candidate in "${_SELF_HEAL_CANDIDATES[@]}"; do
    if _try_self_heal_candidate "$candidate"; then
      EXPECTED_USER="$candidate"
      return 0
    fi
  done
  _restore_expected_account
  return 1
}

# Fills the global ``_SELF_HEAL_CANDIDATES`` array (a global, not ``$(...)``
# output, because bash 3.2 has no ``mapfile``). Preference order: owner-name
# match first (matches the org segment of repo.github), then any other login.
# Skip the already-pinned EXPECTED_USER since we just verified it cannot
# resolve the repo.
_collect_self_heal_candidates() {
  local owner_match=()
  local other=()
  local login
  while IFS= read -r login; do
    [[ -z "$login" ]] && continue
    [[ "$login" == "$EXPECTED_USER" ]] && continue
    if [[ "$login" == "$ORG" ]]; then
      owner_match+=("$login")
    else
      other+=("$login")
    fi
  done <<<"$_AUTH_STATUS_LOGINS"
  _SELF_HEAL_CANDIDATES=("${owner_match[@]}" "${other[@]}")
}

# Switch to candidate "$1" and probe the repo with it; 0 when it resolves.
_try_self_heal_candidate() {
  local candidate="$1" switch_err="" switch_rc=0
  switch_err="$(GH_CONFIG_DIR="$CFG_DIR" \
    gh auth switch --user "$candidate" --hostname github.com 2>&1 >/dev/null)" \
    || switch_rc=$?
  if [[ "$switch_rc" -ne 0 ]]; then
    # MEDIUM #946-2: surface the actionable switch error so a
    # corrupt hosts.yml / keyring stops being silently skipped.
    printf 'setup-daemon-gh-config: skipping candidate %s: gh auth switch exited %d: %s\n' \
      "$candidate" "$switch_rc" "$(printf '%s' "$switch_err" | tr '\n' ' ' | tail -c 200)" >&2
    return 1
  fi
  if _verify_repo_resolvable; then
    printf 'setup-daemon-gh-config: SELF-HEALED: pinned account %s could not resolve %s; switched to %s. hstack#906.\n' \
      "$EXPECTED_USER" "$GITHUB_SLUG" "$candidate" >&2
    return 0
  fi
  return 1
}

# Restore the original expected user so the failure message names
# the operator-configured account, not the last candidate tried.
# MEDIUM #946-3: check the restore rc — if it fails the isolated
# dir is now pinned to the last probed account; loud-log that so
# the operator can re-run / fix manually.
_restore_expected_account() {
  local restore_err restore_rc=0
  restore_err="$(GH_CONFIG_DIR="$CFG_DIR" \
    gh auth switch --user "$EXPECTED_USER" --hostname github.com 2>&1 >/dev/null)" \
    || restore_rc=$?
  if [[ "$restore_rc" -ne 0 ]]; then
    printf 'setup-daemon-gh-config: WARNING: failed to restore active account to %s (exit %d): %s. GH_CONFIG_DIR=%s may be pinned to a different account than the map specifies.\n' \
      "$EXPECTED_USER" "$restore_rc" \
      "$(printf '%s' "$restore_err" | tr '\n' ' ' | tail -c 200)" \
      "$CFG_DIR" >&2
  fi
}
