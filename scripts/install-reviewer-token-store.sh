# shellcheck shell=bash
# install-reviewer-token-store.sh -- the half of install-reviewer-token.sh that puts a login into a host's own
# secret store (hstack#6212). SOURCED by it, never run alone: it uses its KEY, TOKEN, CAUSE and ssh_options.
#
# The store is the folder of files scripts/load-runner-tokens.sh asks first at every review job of a Mac runner. A
# target's host has one when, for the user this runs as there,
#   - it is a Mac: a Linux runner hands its jobs the .env it read when it started, and never asks the store;
#   - the folder exists ($HSTACK_SECRETS_DIR, default ~/.config/hstack/secrets) and there is an hstack command;
#   - the target file, if there is one, is that user's own: another user's jobs look into another folder.
# Otherwise the login goes into the target file, as it always did. One line says which of the two, and why.
#
# The new login is written beside the old one, read back through `hstack secret run`, and only then renamed over it: a
# login no job could read replaces nothing. When that check fails, or no hstack command is there to make it, and the
# store holds an older login of the same name, the target FAILS and its file is left alone, because the store is asked
# first and would hide what the file says.

STORE_NONE=10
STORE_KEEPS_OLD=11

# Run on the target's host, this one included: $1 the variable, $2 the target file, `<KEY>=<token>` on stdin. Every line
# is a whole command, because they are joined by `; ` for ssh. On stdout: the stored file, or why there is no store.
STORE_SCRIPT=""
IFS= read -r -d '' STORE_SCRIPT <<'SH' || [ -n "$STORE_SCRIPT" ]
set -euo pipefail
key="$1"; file="$2"
none() { printf '%s\n' "$1"; exit 10; }
case "$file" in "~/"*) file="$HOME/${file#"~/"}" ;; esac
dir="${HSTACK_SECRETS_DIR:-$HOME/.config/hstack/secrets}"
case "$dir" in "~/"*) dir="$HOME/${dir#"~/"}" ;; esac
[ "$(uname -s)" = Darwin ] || none "no Mac: its runner hands the jobs the file it read when it started"
[ -d "$dir" ] || none "it has no secret store ($dir)"
[ ! -e "$file" ] || [ -O "$file" ] || none "the file is of another user, whose jobs do not read this store"
cli="${HSTACK_CLI:-$HOME/.local/bin/hstack}"
[ -x "$cli" ] || cli="$(command -v hstack)" || cli=""
[ -n "$cli" ] || [ ! -e "$dir/$key" ] || { printf '%s\n' "there is no hstack command to read the new login back with" >&2; exit 11; }
[ -n "$cli" ] || none "it has a secret store and no hstack command to read it"
IFS= read -r line
value="${line#*=}"
new="$(umask 077; mktemp "$dir/$key.new.XXXXXX")"
trap 'rm -f "$new"' EXIT
printf '%s\n' "$value" | cat > "$new"
chmod 400 "$new"
same='IFS= read -r want; [ "$want" = "${!0}" ]'
rc=0; printf '%s\n' "$value" | HSTACK_SECRETS_DIR="$dir" perl -e 'alarm shift; exec @ARGV; exit 127' 60 "$cli" secret run --files "$key=${new##*/}" -- bash -c "$same" "$key" >&2 || rc=$?
[ "$rc" = 0 ] || [ ! -e "$dir/$key" ] || exit 11
[ "$rc" = 0 ] || none "it has a secret store that hstack could not read the login back from (exit $rc)"
mv -f "$new" "$dir/$key"
trap - EXIT
printf '%s\n' "$dir/$key"
SH
STORE_SCRIPT="${STORE_SCRIPT%$'\n'}"
STORE_SCRIPT="${STORE_SCRIPT//$'\n'/; }"

# STORE_SCRIPT on the host of target $1.
store_script_on_host() {
  local path="$1"
  if ! is_remote "$1"; then
    bash -c "$STORE_SCRIPT" hstack-token-store "$KEY" "$path"
    return
  fi
  ssh_options
  path="${1#*:}"
  ssh "${SSH_OPTIONS[@]}" "${1%%:*}" \
    "bash -c $(printf '%q' "$STORE_SCRIPT") hstack-token-store ${KEY} $(printf '%q' "$path")"
}

# Status 0: the login of target $1 is in its host's store. STORE_NONE: that host has none. Else CAUSE says what failed.
install_store() {
  local answer rc=0
  answer="$(printf '%s=%s\n' "$KEY" "$TOKEN" | store_script_on_host "$1")" || rc=$?
  case "$rc" in
    0) echo "${1}: ${KEY} is in the secret store of its host (${answer}); the file was not touched, and what it still holds of ${KEY} is read only by scripts that do not ask the store" ;;
    "$STORE_NONE") echo "${1}: ${KEY} goes into the file, as before: ${answer}" ;;
    "$STORE_KEEPS_OLD") CAUSE="the host's secret store holds an older ${KEY} and could not give the new one back (its reason is above); neither the store nor the file was changed" ;;
    *) CAUSE="ssh or the write to the host's secret store failed (exit ${rc}); the file was not touched" ;;
  esac
  return "$rc"
}

# One target: the store of its host where there is one, else the file. The cause of a failure is in CAUSE.
install_target() {
  local rc=0
  # shellcheck disable=SC2034 # read by install_all
  CAUSE="unknown"
  install_store "$1" || rc=$?
  [ "$rc" = "$STORE_NONE" ] || return "$rc"
  if is_remote "$1"; then install_remote "$1"; else install_local "$1"; fi
}
