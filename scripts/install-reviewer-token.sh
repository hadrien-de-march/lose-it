#!/usr/bin/env bash
# install-reviewer-token.sh -- install ONE reviewer OAuth token for every review runner, from one
# paste, without any agent ever seeing it (hstack#4534): into the secret store of a target's host
# where it has one, else into the target .env (install-reviewer-token-store.sh says when).
#
# OPERATOR-RUN, in a terminal (open-reviewer-token-install.sh opens one for an agent). It:
#   1. prompts with `read -rs` (nothing echoes) and refuses anything that is not a
#      `claude setup-token` token (`sk-ant-oat01-...`, at least MIN_TOKEN_LENGTH characters);
#   2. without a store, replaces or appends the `<KEY>=` line of each LOCAL target, keeping its inode,
#      owner and mode, and never losing its other lines (see "Local write" below);
#   3. pipes the line over ssh to each REMOTE target (`host:path`, StrictHostKeyChecking=yes: an
#      unknown host FAILS), where a temp file takes the target's mode and owner and is renamed over it;
#   4. prints "updated N of M targets" and each failed target with its cause; with --check, PASS or
#      FAIL with `claude -p`'s exit status and a fixed cause class. Never the token, a file's
#      contents or `claude`'s answer;
#   5. clears the clipboard (`pbcopy </dev/null`) on EVERY exit once it has prompted.
#
# The token never reaches an argv (argv is visible in `ps`): it moves through `read`, `printf`
# (both bash builtins), a pipe into ssh, a `read` on the far side and the environment of the one
# `claude` child. It is never written to a log, and a non-interactive bash keeps no history.
#
# Where the targets come from: --key / --target / --known-hosts, else the `review.token_install`
# block (key, targets, known_hosts) of the repository's .hstack.yaml, read here at run time; see
# docs/reviewer-healthcheck-triage.md.
#
# A target is remote when it starts with `<host>:` (letters, digits, `.`, `_`, `@`, `-`); a path
# starting with `/`, `~` or `.` is always local. Linux runners read .env only when they start:
# restart them with scripts/restart-linux-review-runner.sh. Mac runners need nothing more, since
# scripts/load-runner-tokens.sh reads the store and .env at every job.
#
# Local write (hstack#4547): never `>` straight onto the .env (it truncates first). Under a `mkdir` lock:
# snapshot to a sibling backup, build + sync + verify a sibling temp from it, refuse if another writer
# changed the file, then ONE `cat temp > file` (inode kept), restored from the backup on any failure.
#
# Exit: 0 every target updated; 1 a target failed; 2 bad arguments, config or token shape.
set -euo pipefail
set +x # an inherited `bash -x` would trace the token

USAGE="usage: install-reviewer-token.sh [--config <.hstack.yaml>] [--key <VAR>] [--target <path|host:path>]... \
[--known-hosts <file>] [--check]"
TOKEN_PREFIX="sk-ant-oat01-"
MIN_TOKEN_LENGTH=60
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG=""
KEY=""
KNOWN_HOSTS=""
CHECK=0
TARGETS=()
TOKEN=""
PROMPTED=0
CAUSE=""
LOCK_DIR=""
RESTORE_TARGET=""
RESTORE_BAK=""
RESTORE_RESULT=""
KEEP_BAK=""
SCRATCH=()
MADE=""
LOCK_WAIT_S="${HSTACK_TOKEN_INSTALL_LOCK_WAIT_S:-10}"
trap on_exit EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM # so a signal mid-copy restores the target
# shellcheck source=install-reviewer-token-store.sh
. "$SCRIPT_DIR/install-reviewer-token-store.sh"

# Reads review.token_install; prints key=, known_hosts= and one target= line per target.
CONFIG_READER=""
# `read -d ''`, not `$(cat <<...)`: bash 3.2 (macOS) misparses a `)` inside a heredoc in `$(...)`.
IFS= read -r -d '' CONFIG_READER <<'PY' || [ -n "$CONFIG_READER" ]
import sys
try:
    import yaml
except ImportError:
    sys.exit("install-reviewer-token: python3 cannot import yaml (PyYAML); pass --key and --target instead.")
path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    raw = yaml.safe_load(handle) or {}
review = raw.get("review") if isinstance(raw, dict) else None
block = review.get("token_install") if isinstance(review, dict) else None
if block is None:
    sys.exit(f"install-reviewer-token: {path} has no review.token_install block; pass --key and --target, or add it.")
unknown = sorted(set(block) - {"key", "targets", "known_hosts"}) if isinstance(block, dict) else ["<not a mapping>"]
targets = block.get("targets") if isinstance(block, dict) else None
values = [block.get("key", ""), block.get("known_hosts") or ""] if isinstance(block, dict) else []
if unknown or not isinstance(targets, list) or not all(isinstance(t, str) and t for t in targets) \
        or not all(isinstance(v, str) for v in values):
    sys.exit(f"install-reviewer-token: {path}: review.token_install must be a mapping of key (string), "
             f"targets (a list of non-empty strings) and known_hosts (string); unexpected: {unknown or 'value types'}.")
print(f"key={values[0]}")
print(f"known_hosts={values[1]}")
for target in targets:
    print(f"target={target}")
PY

# The script run on a remote host: $1 the .env path, $2 the key name, the new line on stdin.
REMOTE_SCRIPT=""
IFS= read -r -d '' REMOTE_SCRIPT <<'SH' || [ -n "$REMOTE_SCRIPT" ]
set -euo pipefail
f="$1"; key="$2"
case "$f" in "~/"*) f="$HOME/${f#"~/"}" ;; esac
[ -f "$f" ] || { echo "no such file: $f" >&2; exit 3; }
IFS= read -r line
pattern="^[[:space:]]*(export[[:space:]]+)?${key}="
tmp="$(mktemp "$f.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
rc=0; grep -Ev "$pattern" "$f" > "$tmp" || rc=$?
[ "$rc" -le 1 ] || exit 4
printf '%s\n' "$line" | cat >> "$tmp"
case "$(uname -s)" in Linux) chmod --reference="$f" "$tmp"; chown --reference="$f" "$tmp" ;; *) chmod "$(stat -f %Lp "$f")" "$tmp"; chown "$(stat -f %u:%g "$f")" "$tmp" ;; esac
mv -f "$tmp" "$f"
trap - EXIT
rc=0; grep -Ec "$pattern" "$f" || rc=$?
[ "$rc" -le 1 ] || exit 5
SH
# One line, so `printf %q` quotes it with backslashes alone, which every POSIX login shell reads.
REMOTE_SCRIPT="${REMOTE_SCRIPT%$'\n'}"
REMOTE_SCRIPT="${REMOTE_SCRIPT//$'\n'/; }"

die_usage() { printf 'install-reviewer-token: %s\n%s\n' "$1" "$USAGE" >&2; exit 2; }

# No argument is ever echoed back: one could be a token pasted in the wrong place.
refuse_token_arguments() {
  local arg
  for arg in "$@"; do
    case "$arg" in *sk-ant-*) die_usage "REFUSED: an argument looks like a token; it is prompted for, never passed" ;; esac
  done
}

parse_args() {
  refuse_token_arguments "$@"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --check) CHECK=1; shift; continue ;;
      -h|--help) printf '%s\n' "$USAGE"; exit 0 ;;
      --config|--key|--target|--known-hosts) [ "$#" -ge 2 ] || die_usage "an option is missing its value" ;;
      *) die_usage "unknown argument (the token is never an argument: it is prompted for)" ;;
    esac
    set_option "$1" "$2"
    shift 2
  done
}

set_option() {
  case "$1" in
    --config) CONFIG="$2" ;;
    --key) KEY="$2" ;;
    --target) TARGETS+=("$2") ;;
    *) KNOWN_HOSTS="$2" ;;
  esac
}

# Fills KEY, KNOWN_HOSTS and TARGETS from the config for whatever the command line left unset.
load_config() {
  local answer line top
  [ -n "$KEY" ] && [ "${#TARGETS[@]}" -gt 0 ] && return 0
  if [ -z "$CONFIG" ]; then
    top="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel)" || die_usage "not in a git checkout; pass --config"
    CONFIG="$top/.hstack.yaml"
  fi
  [ -r "$CONFIG" ] || die_usage "cannot read $CONFIG"
  answer="$(python3 -c "$CONFIG_READER" "$CONFIG")" || exit 2
  local config_targets=()
  while IFS= read -r line; do
    case "$line" in
      key=*) [ -n "$KEY" ] || KEY="${line#key=}" ;;
      known_hosts=*) [ -n "$KNOWN_HOSTS" ] || KNOWN_HOSTS="${line#known_hosts=}" ;;
      target=*) config_targets+=("${line#target=}") ;;
    esac
  done <<< "$answer"
  [ "${#TARGETS[@]}" -gt 0 ] || TARGETS=("${config_targets[@]}")
}

validate_plan() {
  local target
  [[ "$KEY" =~ ^[A-Z][A-Z0-9_]*$ ]] || die_usage "the key must be an environment variable name, got '${KEY}'"
  [ "${#TARGETS[@]}" -gt 0 ] || die_usage "no target: pass --target or set review.token_install.targets"
  for target in "${TARGETS[@]}"; do
    case "$target" in ''|*[[:space:]]*|*\'*|*\"*|*\\*) die_usage "unusable target '${target}'" ;; esac
  done
}

expand_home() { case "$1" in "~/"*) printf '%s/%s\n' "$HOME" "${1#"~/"}" ;; *) printf '%s\n' "$1" ;; esac; }

is_remote() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._@-]*: ]]; }

# Prompt, strip whitespace, check the shape. Prints nothing of the token, refused or not.
read_token() {
  PROMPTED=1
  printf 'Paste the %s token and press Enter (nothing will show):\n' "$KEY" >&2
  IFS= read -rs TOKEN || true
  printf '\n' >&2
  TOKEN="${TOKEN//[[:space:]]/}"
  if [[ ! "$TOKEN" =~ ^sk-ant-oat01-[A-Za-z0-9_-]+$ ]] || [ "${#TOKEN}" -lt "$MIN_TOKEN_LENGTH" ]; then
    printf 'REFUSED: that is not a claude setup-token token (%s..., at least %s characters). Nothing was written.\n' \
      "$TOKEN_PREFIX" "$MIN_TOKEN_LENGTH" >&2
    TOKEN=""
    exit 2
  fi
}

# Why a local target cannot be written, in CAUSE; status 1 when it cannot. Never reads its contents.
local_target_unusable() {
  if [ ! -e "$1" ]; then CAUSE="missing"
  elif [ ! -f "$1" ]; then CAUSE="not a regular file"
  elif [ ! -w "$1" ]; then CAUSE="not writable"
  else return 1
  fi
}

key_pattern() { printf '^[[:space:]]*(export[[:space:]]+)?%s=' "$KEY"; }

# A `mkdir` lock beside the file (portable: macOS has no flock), waited for LOCK_WAIT_S seconds. Only an
# EXISTING lock is contention: a mkdir that fails with no lock left behind is a directory it cannot write.
local_lock() {
  local lock="$1.hstack-install.lock" waited=0
  while [ -e "$lock" ] || ! mkdir "$lock"; do
    [ -e "$lock" ] || { CAUSE="cannot create the lock ${lock} (directory not writable?); the target was not touched"; return 1; }
    [ "$waited" -lt "$LOCK_WAIT_S" ] || { CAUSE="locked by another install (remove ${lock} if none runs)"; return 1; }
    sleep 1
    waited=$((waited + 1))
  done
  LOCK_DIR="$lock"
}

local_unlock() { if [ -n "$LOCK_DIR" ]; then rmdir "$LOCK_DIR"; LOCK_DIR=""; fi; }

# A mode-600 file beside $1 (same filesystem), named in MADE and listed for cleanup. Called in the
# CURRENT shell, never in `$(...)`, whose subshell would drop the SCRATCH entry.
local_scratch() {
  MADE="$(mktemp "$(dirname "$1")/.$(basename "$1").hstack-$2.XXXXXX")" || return 1
  SCRATCH+=("$MADE")
}

# The new content from the snapshot $1 into $2, flushed, then verified against the snapshot.
local_build() {
  local rc=0 pattern count
  pattern="$(key_pattern)"
  grep -Ev "$pattern" "$1" > "$2" || rc=$?
  [ "$rc" -le 1 ] || { CAUSE="unreadable (grep exit ${rc}); the target was not touched"; return 1; }
  # Through a pipe: when a builtin printf's write to a FILE fails (disk full), bash flushes the unwritten
  # buffer to the terminal later -- the token. A pipe's reader takes the failure instead.
  printf '%s=%s\n' "$KEY" "$TOKEN" | cat >> "$2" || { CAUSE="temp write failed; the target was not touched"; return 1; }
  sync || { CAUSE="sync failed; the target was not touched"; return 1; }
  count="$(grep -Ec "$pattern" "$2")" || count=0
  [ "$count" = 1 ] || { CAUSE="verify mismatch: ${count} ${KEY} line(s) in the new content, expected 1; the target was not touched"; return 1; }
  [ "$(grep -Ev "$pattern" "$1")" = "$(grep -Ev "$pattern" "$2")" ] \
    || { CAUSE="verify mismatch: the other lines differ in the new content; the target was not touched"; return 1; }
}

# Copy the backup back over the target and compare; on failure keep the backup and name it.
local_restore() {
  if cat "$RESTORE_BAK" > "$RESTORE_TARGET" && cmp -s "$RESTORE_BAK" "$RESTORE_TARGET"; then
    RESTORE_RESULT="the original was restored from its backup"
  else
    RESTORE_RESULT="RESTORE FAILED: the original is kept in ${RESTORE_BAK}"
    KEEP_BAK="$RESTORE_BAK"
  fi
  RESTORE_TARGET=""
}

# The ONE in-place write: the verified temp $2 over the target $1, armed for restore from $3.
local_copy() {
  RESTORE_TARGET="$1"
  RESTORE_BAK="$3"
  if cat "$2" > "$1" && cmp -s "$2" "$1"; then RESTORE_TARGET=""; return 0; fi
  local_restore
  CAUSE="write failed; ${RESTORE_RESULT}"
  return 1
}

local_install_locked() {
  local file="$1" bak new
  local_scratch "$file" bak && bak="$MADE" && local_scratch "$file" new && new="$MADE" \
    || { CAUSE="cannot create a temp file beside it (directory not writable?); the target was not touched"; return 1; }
  cat "$file" > "$bak" && cmp -s "$file" "$bak" || { CAUSE="backup failed; the target was not touched"; return 1; }
  local_build "$bak" "$new" || return 1
  cmp -s "$file" "$bak" || { CAUSE="changed by another writer during the install; the target was not touched"; return 1; }
  local_copy "$file" "$new" "$bak"
}

# Replace or append the key line without ever losing the other lines (header: "Local write").
install_local() {
  local file rc=0
  file="$(expand_home "$1")"
  if local_target_unusable "$file"; then return 1; fi
  local_lock "$file" || return 1
  local_install_locked "$file" || rc=1
  local_unlock
  local_cleanup
  return "$rc"
}

# Remove this run's temp files, except a backup a failed restore must keep.
local_cleanup() {
  local made
  for made in "${SCRATCH[@]+"${SCRATCH[@]}"}"; do
    if [ "$made" != "$KEEP_BAK" ] && [ -e "$made" ]; then rm -f "$made"; fi
  done
  SCRATCH=()
}

ssh_options() {
  SSH_OPTIONS=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4)
  [ -z "$KNOWN_HOSTS" ] || SSH_OPTIONS+=(-o "UserKnownHostsFile=$(expand_home "$KNOWN_HOSTS")")
}

install_remote() {
  local host="${1%%:*}" path="${1#*:}" answer command
  ssh_options
  command="bash -c $(printf '%q' "$REMOTE_SCRIPT") hstack-token-install $(printf '%q' "$path") ${KEY}"
  answer="$(printf '%s=%s\n' "$KEY" "$TOKEN" | ssh "${SSH_OPTIONS[@]}" "$host" "$command")" || {
    CAUSE="ssh or the remote write failed (exit $?)"; return 1; }
  case "$answer" in 1) return 0 ;; *[!0-9]*|'') answer="no" ;; esac
  CAUSE="verify mismatch: ${answer} ${KEY} line(s) after the write, expected 1"
  return 1
}

# A fixed, token-free class for a failed `claude -p` answer, or nothing. The answer itself is never
# printed: it could echo the token.
claude_failure_class() {
  case "$1" in
    *401*|*[Ii]nvalid*[Kk]ey*|*[Ii]nvalid*[Tt]oken*|*[Aa]uthenticat*|*/login*|*[Ee]xpired*) printf ', authentication refused' ;;
    *429*|*[Ll]imit*) printf ', usage or rate limit' ;;
    *ENOTFOUND*|*ECONNREFUSED*|*ETIMEDOUT*|*[Nn]etwork*|*[Tt]imed\ out*) printf ', network' ;;
  esac
}

# PASS when `claude -p` answers with the new token alone in its environment; FAIL names its exit status.
check_claude() {
  local answer dir rc=0
  command -v claude >/dev/null || { echo "claude check: SKIPPED (claude is not on PATH)"; return 0; }
  dir="$(mktemp -d)"
  answer="$(cd "$dir" && unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN && CLAUDE_CODE_OAUTH_TOKEN="$TOKEN" \
    HSTACK_AGENT_KEEP_VARIABLES=CLAUDE_CODE_OAUTH_TOKEN claude -p 'Reply with the single word pong' 2>&1)" || rc=$?
  rmdir "$dir"
  if [ "$rc" = 0 ]; then
    case "$answer" in *[Pp][Oo][Nn][Gg]*) echo "claude check: PASS"; return 0 ;; esac
    echo "claude check: FAIL (exit 0, no pong in the answer)"
  else
    echo "claude check: FAIL (exit ${rc}$(claude_failure_class "$answer"))"
  fi
  return 1
}

# Status: pbcopy's own when it fails (returned, so `set -e` cannot abort the EXIT trap midway).
clear_clipboard() {
  if command -v pbcopy >/dev/null; then pbcopy </dev/null || return $?; echo "clipboard cleared"; fi
}

# Every exit, refused paste included: forget the token, and clear the clipboard once a paste was asked
# for. The script's own status is kept (2 stays 2); a failed clear is named on stderr, and turns a
# success into exit 1, since the operator must then clear the clipboard by hand.
on_exit() {
  local status=$? rc=0
  finish_local_writes
  TOKEN=""
  unset TOKEN
  if [ "$PROMPTED" = 1 ]; then clear_clipboard || rc=$?; fi
  if [ "$rc" != 0 ]; then
    printf 'install-reviewer-token: clipboard clear failed (pbcopy exit %s); clear it by hand.\n' "$rc" >&2
    [ "$status" != 0 ] || status=1
  fi
  exit "$status"
}

# An exit (a signal included) in the middle of a copy restores the target before anything else.
finish_local_writes() {
  local target="$RESTORE_TARGET"
  if [ -n "$target" ]; then
    local_restore
    printf 'install-reviewer-token: interrupted while writing %s; %s.\n' "$target" "$RESTORE_RESULT" >&2
  fi
  local_unlock
  local_cleanup
}

install_all() {
  local target updated=0 failed=()
  for target in "${TARGETS[@]}"; do
    install_target "$target" && updated=$((updated + 1)) || failed+=("${target} (${CAUSE})")
  done
  echo "updated ${updated} of ${#TARGETS[@]} targets with ${KEY}"
  for target in "${failed[@]+"${failed[@]}"}"; do echo "FAILED: ${target}"; done
  [ "${#failed[@]}" -eq 0 ]
}

main() {
  local status=0
  parse_args "$@"
  load_config
  validate_plan
  printf '%s goes to %s target(s): %s\n' "$KEY" "${#TARGETS[@]}" "${TARGETS[*]}" >&2
  read_token
  install_all || status=1
  if [ "$CHECK" = 1 ]; then check_claude || status=1; fi
  return "$status"
}

main "$@"
