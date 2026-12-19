# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 3 of 25 (slot-swap-and-startup-claim). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_swap_to_fallback_slot() {
  local pr="$1"
  local current
  current="$(_current_active_slot)"
  if [[ "$current" == "fallback" ]]; then
    printf '%s drive_pr: PR #%s rate-limit on FALLBACK token — both slots exhausted, will let session fail loud (no further auto-swap)\n' \
      "$(date -u +%FT%TZ)" "$pr" >>"$LOGFILE"
    return 1
  fi
  echo "fallback" > "$ACTIVE_TOKEN_FILE"
  printf '%s drive_pr: PR #%s rate-limit on primary token — swapped to fallback slot for next cycle\n' \
    "$(date -u +%FT%TZ)" "$pr" >>"$LOGFILE"
  return 0
}

# Detect the daily-usage-cap signature distinct from the transient
# Anthropic rate-limit covered by ``_session_was_rate_limited``. This
# is the message the claude CLI prints when the OAuth token's
# subscription has hit its rolling daily/weekly cap.
#
# The second argument is a 1-indexed byte offset into ``$pr_log``
# pointing at the first byte the CURRENT session wrote. We grep only
# the tail past that offset because ``$pr_log`` is written with ``>>``
# and never truncated: a stale signature from any earlier session
# would otherwise re-trigger ``_swap_to_fallback_slot`` on every later
# non-zero exit — even after a manual primary-slot reset, even when
# the current session's failure was entirely unrelated to the cap.
# Default offset ``1`` preserves backwards-compatible "scan whole
# file" behavior for callers that don't pass an offset (tests).
_session_hit_usage_cap() {
  local pr_log="${1:-}"
  local start_byte="${2:-1}"
  [[ -s "$pr_log" ]] || return 1
  tail -c "+${start_byte}" "$pr_log" | grep -qiE "you'?ve hit your limit"
}

# Detect the "out of extra usage · resets <token>" cap signature
# the claude CLI prints when the OAuth account exhausted its
# rolling daily/weekly quota. Distinct from ``_session_hit_usage_cap``
# (which matches "you've hit your limit") — the two messages fire
# independently and we want to act on either.
_session_hit_extra_usage_cap() {
  local pr_log="${1:-}"
  local start_byte="${2:-1}"
  [[ -s "$pr_log" ]] || return 1
  tail -c "+${start_byte}" "$pr_log" | grep -qiE "out of extra usage"
}

# Extract the reset-time token (e.g. ``8pm``) from "resets <token>".
# Returns the raw token on stdout, empty if not found.
_extract_resets_at_token() {
  local pr_log="${1:-}"
  local start_byte="${2:-1}"
  [[ -s "$pr_log" ]] || return 1
  tail -c "+${start_byte}" "$pr_log" \
    | grep -oiE "resets [0-9]{1,2}[ap]m" \
    | head -1 \
    | awk '{print $2}'
}

# Extract the parenthesized timezone after the reset-time token,
# e.g. ``Europe/Paris`` from ``resets 8pm (Europe/Paris)``. Empty
# stdout when the log line has no ``(<tz>)`` suffix — callers must
# default safely (``_parse_resets_at_to_epoch`` falls back to
# Europe/Paris for backwards-compatible behavior with that older
# format).
#
# hstack#692 follow-up MEDIUM-2 (parent SHA f3c33c81): the original
# implementation hardcoded ``zoneinfo.ZoneInfo("Europe/Paris")``
# inside ``_parse_resets_at_to_epoch`` and stripped the timezone in
# ``_extract_resets_at_token``. Downstream consumers in any other
# timezone inherit this template verbatim via ``hstack sync`` — for
# a consumer whose claude CLI emits ``(Asia/Tokyo)`` the computed
# pause-end epoch was 8–9 hours wrong, resuming polls mid-cap or
# pausing far past the actual reset. Extracting the TZ from the log
# preserves consumer correctness without per-consumer overrides.
_extract_resets_at_tz() {
  local pr_log="${1:-}"
  local start_byte="${2:-1}"
  [[ -s "$pr_log" ]] || return 1
  tail -c "+${start_byte}" "$pr_log" \
    | grep -oiE "resets [0-9]{1,2}[ap]m \([^)]+\)" \
    | head -1 \
    | sed -E 's/.*\(([^)]+)\).*/\1/'
}

# Resolve a "8pm"/"9am" token to a unix timestamp for the NEXT
# occurrence in the named timezone (defaults to Europe/Paris when
# the second argument is empty — keeps the older log format that
# omits ``(<tz>)`` working unchanged). python3 handles zoneinfo +
# day-rollover correctly; bash ``date`` on macOS doesn't speak
# timezone names natively.
#
# Returns non-zero (with no stdout) when the token is malformed
# OR when the supplied timezone name is not in the local zoneinfo
# database — caller must fall through to "do not pause" rather
# than treat empty stdout as a valid epoch.
_parse_resets_at_to_epoch() {
  local token="${1:-}"
  local tz_name="${2:-}"
  [[ -n "$token" ]] || return 1
  [[ -n "$tz_name" ]] || tz_name="Europe/Paris"
  command -v python3 >/dev/null 2>&1 || return 1
  python3 - "$token" "$tz_name" <<'PYEOF' 2>/dev/null
import re
import sys
import zoneinfo
from datetime import datetime, timedelta

token = sys.argv[1].lower()
tz_name = sys.argv[2]
m = re.match(r"^(\d{1,2})(am|pm)$", token)
if not m:
    sys.exit(1)
hour = int(m.group(1)) % 12
if m.group(2) == "pm":
    hour += 12
try:
    tz = zoneinfo.ZoneInfo(tz_name)
except zoneinfo.ZoneInfoNotFoundError:
    sys.exit(2)
now = datetime.now(tz)
reset = now.replace(hour=hour, minute=0, second=0, microsecond=0)
if reset <= now:
    reset += timedelta(days=1)
print(int(reset.timestamp()))
PYEOF
}

# Persist a "do not poll until X" sentinel. ``cmd_loop`` reads
# this file at the top of each iteration and skips the poll if
# ``now < paused_until``. Idempotent — operator can pre-clear
# with ``rm -f $STATE_DIR/cap_paused_until`` to resume.
_pause_until_epoch() {
  local epoch="${1:-}"
  local pr="${2:-?}"
  [[ -n "$epoch" && "$epoch" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "$epoch" > "${STATE_DIR}/cap_paused_until"
  log "drive_pr: PR #$pr both OAuth slots cap-exhausted; pausing daemon poll loop until $(date -r "$epoch" +%FT%TZ 2>/dev/null || echo "epoch=$epoch")"
  return 0
}

# Resolve which gh executable to use. ``gh-cached`` is the cache-aware
# wrapper shipped by hstack; when present, all reads route through the
# local cache proxy daemon and writes pass through directly. Falls back
# to plain ``gh`` so unsynced consumers keep working unchanged.
# ``HSTACK_GH_CACHE_DISABLE=1`` forces direct ``gh`` (read-after-write
# consistency). Any inherited ``GH_CONFIG_DIR`` also forces direct ``gh``:
# the cache proxy daemon keeps its own environment, not this process's
# isolated gh config.
if [[ "${HSTACK_GH_CACHE_DISABLE:-}" == "1" || -n "${GH_CONFIG_DIR:-}" ]] || ! command -v gh-cached >/dev/null 2>&1; then
  GH="gh"
else
  GH="gh-cached"
fi

mkdir -p "$STATE_DIR" "$ACTIVE_DIR" "$CHILD_CLAUDE_PID_DIR" "$CHILD_CLAUDE_UNACCOUNTED_DIR" "$FOLLOWUP_PARENT_QUARANTINE_DIR"
[[ -f "$WATCHFILE" ]] || : >"$WATCHFILE"

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
log_err() { log "$@" >&2; }

# Per-daemon gh-config isolation (hstack#870). Pin this daemon to its own
# GH_CONFIG_DIR so a peer daemon's ``gh auth switch`` (a different repo's
# daemon driving PRs under a different GitHub account) can never flip THIS
# daemon's active account out from under it — the 2026-05-23 #868 deadlock
# where a Datasight daemon flipped the global active account to
# product-engineer-datasight and every hstack ``gh`` call failed with
# "Could not resolve to a Repository". Exports GH_CONFIG_DIR for every
# child gh invocation. Symmetric with the codex daemon's
# ``PRDaemon._setup_gh_config_dir``. Idempotent: safe to call from BOTH
# cmd_start (pre-fork, before the freshness git ops) and cmd_loop (the
# launchd-direct entry that bypasses cmd_start). The canonical seeding /
# pinning logic lives in ``setup-daemon-gh-config.sh`` (single source of
# truth shared with the codex daemon).
_setup_daemon_gh_config() {
  local helper="${SCRIPT_DIR}/setup-daemon-gh-config.sh"
  local gh_cfg_repo_root="${REPO_ROOT:-}"
  # Degrade (don't block) when prerequisites are absent — mirrors the
  # freshness gate's "skipped" path. A genuine setup FAILURE (unknown
  # org / account not logged in / gh error) still fails loud below.
  if [[ -z "$gh_cfg_repo_root" || ! -f "${gh_cfg_repo_root}/.hstack.yaml" ]]; then
    log_err "gh-config isolation skipped: no .hstack.yaml at REPO_ROOT='${gh_cfg_repo_root}' — using the global gh config (hstack#870)"
    return 0
  fi
  if [[ ! -f "$helper" ]]; then
    log_err "gh-config isolation skipped: helper not found at ${helper} (downgraded — fix the sync) (hstack#870)"
    return 0
  fi
  local _gh_cfg_dir="" _gh_cfg_rc=0
  _gh_cfg_dir="$(bash "$helper" "$gh_cfg_repo_root")" || _gh_cfg_rc=$?
  if [[ $_gh_cfg_rc -ne 0 ]]; then
    log_err "daemon refusing to start: gh-config isolation failed rc=${_gh_cfg_rc} (hstack#870)"
    log_err "  repo_root=${gh_cfg_repo_root}; helper=${helper}"
    log_err "  exit codes: 6=unknown org, 7=account not logged in, 8=gh error, 9=precondition unmet"
    exit "$_gh_cfg_rc"
  fi
  export GH_CONFIG_DIR="$_gh_cfg_dir"
  GH="gh"
  export HSTACK_GH_CACHE_DISABLE=1
  log "gh-config isolation: GH_CONFIG_DIR=${GH_CONFIG_DIR}; disabled gh-cache so reads use the isolated config (hstack#870)"
}

# Build the standard hstack agent-attribution footer (sigil +
# daemon-kind + agent + host + pid + UTC timestamp + optional
# ``extra``). Every PR comment that this daemon posts ITSELF (defer,
# ultramerge-label-add, escalation, …) appends this so a reader can
# tell daemon-posted remarks apart from operator-posted ones — both
# travel under the same operator GitHub PAT, so user.login is
# indistinguishable without this. (hstack PR #790 / KLLM #381 ask.)
# Mirrors ``codex_own_pr/_attribution.py`` for the codex daemon's
# Python sites; the SIGIL must match so dashboard tooling can grep
# both. Stdout = footer text starting with two newlines + ``---``.
_hstack_attribution_footer() {
  local extra="${1:-}"
  local daemon_kind="${HSTACK_DAEMON_KIND:-claude-own-pr-daemon}"
  local agent="${OWN_PR_DAEMON_AGENT:-${CLAUDE_AGENT:-${HSTACK_DAEMON_AGENT:-unknown}}}"
  local host="${HSTACK_DAEMON_HOST:-$(hostname)}"
  local pid="$$"
  local ts
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  local fields="agent=${agent} · host=${host} · pid=${pid} · ${ts}"
  if [[ -n "$extra" ]]; then
    fields="${fields} · ${extra}"
  fi
  printf '\n\n---\n<!-- hstack-attribution -->\n<sub>🤖 %s · %s</sub>\n' \
    "$daemon_kind" "$fields"
}

# Collapse newlines to spaces and clip to the first 200 characters
# for a one-line log message, using Bash parameter expansion only.
# The earlier ``printf '%s' "$x" | tr '\n' ' ' | head -c 200`` shape
# spawns a pipeline whose ``head`` closes the pipe early on long
# input; ``tr``/``printf`` then take SIGPIPE and the pipeline
# returns 141 under ``set -o pipefail``. As an inline string-arg
# substitution that 141 is harmless, but the same text copied into a
# ``local x=$(...)`` assignment would abort the caller under
# ``set -e``. Parameter expansion has no subprocess and cannot
# SIGPIPE, so the failure mode is gone for good. (hstack#776 cycle-5.)
_utf8_safe_cap() {   # $1 = text, $2 = cap in BYTES (default 200)
  # Bound a diagnostic WITHOUT leaving half a character behind, in any locale.
  #
  # The cap is a BYTE bound, taken under a pinned ``LC_ALL=C`` so the indices
  # mean the same thing everywhere: ``${s:0:N}`` counts CHARACTERS only under a
  # UTF-8 ctype, and under ``LC_ALL=C`` -- or macOS bash with the locale
  # variables unset -- it silently counts bytes and cuts inside a character
  # (agent-review HIGH on #1858). Establishing a UTF-8 locale instead would put
  # the promise at the mercy of which locales the host has installed; a byte
  # bound plus the repair below needs none.
  #
  # The repair walks back over at most three continuation bytes (0x80-0xBF) to
  # the lead byte that owns them. The lead says how many bytes the character
  # takes; if the cut left fewer, the whole sequence is dropped, because half a
  # character is exactly what a strict reader refuses. Newlines are collapsed by
  # parameter expansion rather than ``tr``, which exits "Illegal byte sequence"
  # on an incomplete prefix and whose failure the next command hid.
  local LC_ALL=C
  local cap="${2:-200}" s="${1//$'\n'/ }" index value continuations=0 needed
  [[ "${#s}" -le "$cap" ]] || s="${s:0:${cap}}"
  for ((index = ${#s}; index > 0 && continuations < 4; index--)); do
    printf -v value '%d' "'${s:index-1:1}"
    # bash 3.2 -- macOS /bin/bash, which these scripts still run under -- reports
    # the byte as a SIGNED char, so 0x9d arrives as -99 and every test against
    # 128 was silently false there, in every locale.
    [[ "$value" -lt 0 ]] && value=$((value + 256))
    if [[ "$value" -ge 128 && "$value" -lt 192 ]]; then
      continuations=$((continuations + 1))
      continue
    fi
    needed=$(( value < 128 ? 1 : value < 224 ? 2 : value < 240 ? 3 : 4 ))
    [[ "$needed" -eq $((continuations + 1)) ]] || s="${s:0:index-1}"
    break
  done
  printf '%s' "$s"
}

_clip_for_log() {   # $1 = text, $2 = cap in BYTES (default 200)
  _utf8_safe_cap "$1" "${2:-200}"
}

_clip_last_line_for_log() {   # $1 = text, $2 = cap in BYTES (default 200)
  # The LAST line of a tool's output, capped. Equivalent to ``tail -n1`` for the
  # text these callers pass: it comes from a command substitution, which has
  # already stripped the trailing newlines that would make the two differ.
  _utf8_safe_cap "${1##*$'\n'}" "${2:-200}"
}

_finish_output_is_do_not_merge_held() {
  local rc="${1:-0}" output="${2:-}"
  [[ "$rc" -eq "$DO_NOT_MERGE_HELD_RC" ]] && return 0
  printf '%s\n' "$output" | grep -qx 'held=do-not-merge' && return 0
  printf '%s\n' "$output" | grep -q 'held by do-not-merge (operator hold)' && return 0
  printf '%s\n' "$output" | grep -q 'PRE-MERGE HELD: PR #[0-9][0-9]* carries do-not-merge' && return 0
  return 1
}

_repo_env_var_name() {
  local suffix="${1:?suffix required}"
  printf '%s_%s\n' "$ENV_VAR_PREFIX" "$suffix"
}

_startup_claim_slot() {
  local slot_var
  slot_var="$(_repo_env_var_name WORKTREE_SLOT)"
  printf '%s\n' "${!slot_var:-}"
}

_startup_claim_repo_root() {
  local repo_root_var
  repo_root_var="$(_repo_env_var_name CLAIM_REPO_ROOT)"
  printf '%s\n' "${!repo_root_var:-}"
}

_startup_claim_repo_env_assignment() {
  local repo_var claim_repo_root
  repo_var="$(_repo_env_var_name REPO)"
  claim_repo_root="$(_startup_claim_repo_root)"
  [[ -n "$claim_repo_root" ]] || return 1
  printf '%s=%s\n' "$repo_var" "$claim_repo_root"
}

_clear_startup_claim_state() {
  rm -f "$STARTUP_CLAIM_SLOT_FILE" "$STARTUP_CLAIM_REPO_ROOT_FILE"
}

_persist_startup_claim_state() {
  if [[ "${OWN_PR_DAEMON_AUTOCLAIMED:-}" != "1" ]]; then
    _clear_startup_claim_state
    return 0
  fi
  local slot claim_repo_root
  slot="$(_startup_claim_slot)"
  if [[ -z "$slot" ]]; then
    _clear_startup_claim_state
    return 0
  fi
  printf '%s\n' "$slot" >"$STARTUP_CLAIM_SLOT_FILE"
  claim_repo_root="$(_startup_claim_repo_root)"
  if [[ -n "$claim_repo_root" ]]; then
    printf '%s\n' "$claim_repo_root" >"$STARTUP_CLAIM_REPO_ROOT_FILE"
  else
    rm -f "$STARTUP_CLAIM_REPO_ROOT_FILE"
  fi
}

_read_startup_claim_state_file() {
  local path="${1:?path required}" label="${2:?label required}" value=""
  if ! value="$(cat "$path" 2>&1)"; then
    log_err "${label}: could not read ${path}: ${value}"
    return 2
  fi
  printf '%s\n' "$value"
}

_running_daemon_owns_requested_startup_claim() {
  local requested_slot persisted_slot requested_repo_root persisted_repo_root persisted_slot_raw=""
  requested_slot="$(_startup_claim_slot)"
  [[ -n "$requested_slot" ]] || return 1
  [[ -f "$STARTUP_CLAIM_SLOT_FILE" ]] || return 1
  persisted_slot_raw="$(_read_startup_claim_state_file "$STARTUP_CLAIM_SLOT_FILE" "startup-claim slot state")" || return $?
  persisted_slot="$(printf '%s' "$persisted_slot_raw" | tr -d '[:space:]')"
  [[ "$persisted_slot" == "$requested_slot" ]] || return 1
  requested_repo_root="$(_startup_claim_repo_root)"
  if [[ -z "$requested_repo_root" ]]; then
    return 0
  fi
  [[ -f "$STARTUP_CLAIM_REPO_ROOT_FILE" ]] || return 1
  persisted_repo_root="$(_read_startup_claim_state_file "$STARTUP_CLAIM_REPO_ROOT_FILE" "startup-claim repo-root state")" || return $?
  [[ "$persisted_repo_root" == "$requested_repo_root" ]]
}
