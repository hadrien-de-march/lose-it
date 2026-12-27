#!/usr/bin/env bash
# Emit the reviewers' Anthropic OAuth tokens in ``KEY=value`` form: each one from
# the host's own secret store when it holds it, else from the operator's ``.env``
# file, as before. The self-hosted GitHub Actions runner LaunchAgent cannot read
# the macOS Keychain (its security session has no keychain access), so without
# this step ``claude`` running inside the CI job falls back to the unreadable
# keychain and exits logged-out. The store asked here is therefore the one of
# files, on macOS too.
#
# Usage in a GitHub Actions step:
#   - run: bash scripts/load-runner-tokens.sh
#
# The helper appends ``KEY=value`` to ``$GITHUB_ENV`` ITSELF (do NOT
# redirect its stdout there). GitHub does NOT auto-mask values placed
# into ``$GITHUB_ENV`` — only values registered via ``::add-mask::`` (or
# repo secrets) are redacted. So before each TOKEN value can surface in
# any log line, the helper emits an ``::add-mask::`` command on stdout; the
# runner then redacts that value in EVERY subsequent log line (later
# steps' ``env:`` group dumps included), and on the ``::add-mask::`` line
# itself, so the token never appears in the transcript. When
# ``$GITHUB_ENV`` is unset (local / test runs) it falls back to writing
# ``KEY=value`` on stdout, preserving the original contract.
#
# The store (hstack#6212): one file per login, named like the variable, in
# ``$HSTACK_SECRETS_DIR`` (default ``~/.config/hstack/secrets``) of the user the
# job runs as. This script only looks whether a file of that name is there.
# ``hstack secret run`` checks and reads it, and starts the few lines below that
# hand the value to the job. No hstack command, one that cannot start (no
# Python), a refused file or no answer in time: a line says which, and the
# ``.env`` file is read as if there were no store.
# How to move a login: docs/reviewer-healthcheck-triage.md, "Where the logins live".
#
# Lookup order of the ``.env`` file (first match wins):
#   1. ``$HSTACK_RUNNER_TOKENS_FILE`` env override
#   2. ``$HSTACK_REPO/.env`` (set when the LaunchAgent plist exports
#      ``HSTACK_REPO``)
#   3. ``$HSTACK_RUNNER_TOKENS_REPOS_BASE/$HSTACK_RUNNER_TOKENS_REPO_GROUP/
#      $HSTACK_RUNNER_TOKENS_REPO_DIR/.env`` (or ``$HSTACK_REPOS_BASE`` with
#      the default ``HStack/hstack_repo`` suffix)
#   4. ``$HOME/Dropbox/Claude/HStack/hstack-repo/.env`` (the canonical
#      operator setup)
#   5. ``$HOME/Library/CloudStorage/Dropbox/Claude/HStack/hstack-repo/.env``
#      (macOS-only iCloud-style Dropbox path)
#
# Every login is accounted for by name on stderr: from the store, from a file,
# or found nowhere. One the store holds and does not hand over, and no file has,
# is a ``::warning`` of the job.
#
# Exit codes:
#   0 — tokens emitted (or file found but empty for those keys; the
#       missing-token case must NOT fail the job because the CLI
#       fallback chain handles it with a clearer message).
#   1 — a token could not be written to ``$GITHUB_ENV``.
#   2 — the store gave nothing and no candidate path resolved to a readable
#       file. Logs to stderr. Caller MAY still proceed (the agent-review
#       healthcheck will surface "claude logged out" downstream).

set -euo pipefail
set +x # an inherited `bash -x` would trace the tokens

# Every OAuth token a reviewer rung dispatches with. MUST cover every variable
# agent-review.sh maps in reviewer_token_variable: a rung whose token this
# list omits is configured in the fleet policy yet fails its credential gate
# on every review of every consumer (the claude3 rung, hstack#1904).
# tests/test_load_runner_tokens.py pins the two lists together. Each value is
# MASKED (``::add-mask::``) before it is written.
# The list may hold MORE than the canonical map: _FALLBACK4 is the fifth claude
# subscription, dispatched by the claude5 rung of a consumer that forks its
# reviewer (operator ruling 2026-11-16 on QuantTradingPoule#18222: the fifth
# claude account is added; hstack#4443). An absent key emits nothing.
_TOKEN_KEYS=(
  CLAUDE_CODE_OAUTH_TOKEN
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK2
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK3
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK4
)

# How long the hstack command may take for one login.
STORE_SECONDS="${HSTACK_LOGIN_STORE_SECONDS:-60}"
STORE_DIR="${HSTACK_SECRETS_DIR:-$HOME/.config/hstack/secrets}"
case "$STORE_DIR" in "~/"*) STORE_DIR="$HOME/${STORE_DIR#"~/"}" ;; esac
NOT_ONE_LINE=65
NOT_WRITTEN=74

# What ``hstack secret run`` starts with the login in its environment: $1 names the variable, $2 the file to append to.
# The value is never an argument. One with a control character would be more than one line of ``$GITHUB_ENV``, and only
# its first line would be masked.
# shellcheck disable=SC2016 # expanded by the shell that receives it
_HAND_OVER='value="${!1}"
[[ "$value" != *[[:cntrl:]]* ]] || exit 65
printf "::add-mask::%s\n" "$value"
printf "%s=%s\n" "$1" "$value" >> "$2" || exit 74'

say() { echo "load-runner-tokens: $1" >&2; }

_strip_quotes() {
  local v="$1"
  if [[ "${#v}" -ge 2 ]]; then
    if [[ "${v:0:1}" == '"' && "${v: -1}" == '"' ]]; then
      v="${v#\"}"
      v="${v%\"}"
    elif [[ "${v:0:1}" == "'" && "${v: -1}" == "'" ]]; then
      v="${v#\'}"
      v="${v%\'}"
    fi
  fi
  printf '%s' "$v"
}

candidates=()
[[ -n "${HSTACK_RUNNER_TOKENS_FILE:-}" ]] && candidates+=("$HSTACK_RUNNER_TOKENS_FILE")
[[ -n "${HSTACK_REPO:-}" ]] && candidates+=("${HSTACK_REPO}/.env")
runner_repos_base="${HSTACK_RUNNER_TOKENS_REPOS_BASE:-${HSTACK_REPOS_BASE:-}}"
if [[ -n "$runner_repos_base" ]]; then
  runner_repo_group="${HSTACK_RUNNER_TOKENS_REPO_GROUP:-HStack}"
  runner_repo_dir="${HSTACK_RUNNER_TOKENS_REPO_DIR:-hstack_repo}"
  candidates+=("${runner_repos_base%/}/${runner_repo_group}/${runner_repo_dir}/.env")
fi
candidates+=(
  "$HOME/Dropbox/Claude/HStack/hstack-repo/.env"
  "$HOME/Library/CloudStorage/Dropbox/Claude/HStack/hstack-repo/.env"
)

source_file=""
for candidate in "${candidates[@]}"; do
  if [[ -s "$candidate" ]]; then
    source_file="$candidate"
    break
  fi
done

# Write ``KEY=value`` to ``$GITHUB_ENV`` directly (GitHub does not mask
# ``$GITHUB_ENV`` values); when unset, fall back to stdout for local/test
# runs. Register ``::add-mask::`` on stdout BEFORE the value can surface so
# the runner redacts it in every later log line — including subsequent
# steps' ``env:`` group dumps, which previously leaked these tokens.
env_out="${GITHUB_ENV:-/dev/stdout}"
from_store=0
from_file=0
refused=" "
absent=""

# Whether the store is worth asking for $1: a file of that name (a link to nothing included), or a folder that cannot be
# looked into, whose reason the hstack command names. Its own checks decide; nothing is opened here.
_store_may_hold() {
  [[ -e "$STORE_DIR/$1" || -L "$STORE_DIR/$1" || "$STORE_DIR" != /* ]] || [[ -d "$STORE_DIR" && ! -x "$STORE_DIR" ]]
}

_hstack_cli() {
  local cli="${HSTACK_CLI:-$HOME/.local/bin/hstack}"
  if [[ -x "$cli" ]]; then printf '%s' "$cli"; else command -v hstack; fi
}

_refuse() { # _refuse <key> <why>
  refused+="$1 "
  say "$1: this host's secret store may hold it and did not hand it over: $2"
}

# Status 0 when the store handed $1 to the job. The hstack command names its own cause on stderr, never a value.
_load_from_store() {
  local key="$1" cli rc=0
  _store_may_hold "$key" || return 1
  if ! cli="$(_hstack_cli)"; then
    _refuse "$key" "no hstack command in ~/.local/bin or on PATH, and HSTACK_CLI names none"
    return 1
  fi
  # perl, because macOS has no `timeout`: the alarm outlives the exec and ends the command with 142.
  perl -e 'alarm shift; exec @ARGV; exit 127' "$STORE_SECONDS" "$cli" secret run --files "$key" -- \
    bash -c "$_HAND_OVER" load-runner-tokens "$key" "$env_out" || rc=$?
  case "$rc" in
    0) from_store=$((from_store + 1)); say "${key}: from this host's secret store" ;;
    "$NOT_WRITTEN") say "${key}: cannot write it to \$GITHUB_ENV"; exit 1 ;;
    "$NOT_ONE_LINE") _refuse "$key" "it is not one plain line of text" ;;
    142) _refuse "$key" "no answer from ${cli} in ${STORE_SECONDS} s" ;;
    *) _refuse "$key" "${cli} secret run ended with exit ${rc} (its own words are above)" ;;
  esac
  return "$rc"
}

# Read ``KEY=`` anchored at line start from the source file, stripping the
# leading ``export`` prefix some operators add via dotenv tooling, and the
# quotes. Prints nothing when the key is absent or empty.
_read_key() {
  local key="$1" value
  value="$(sed -n "s/^[[:space:]]*\(export[[:space:]]*\)\{0,1\}${key}=//p" "$source_file" | head -1)"
  [[ -n "$value" ]] || return 0
  _strip_quotes "$value"
}

# Status 0 when the ``.env`` file held $1 and it was handed to the job.
_load_from_file() {
  local key="$1" value
  [[ -n "$source_file" ]] || return 1
  value="$(_read_key "$key")"
  [[ -n "$value" ]] || return 1
  # add-mask MUST precede any other emission of the value. The runner
  # redacts it even on this line, so it never leaks here either.
  printf '::add-mask::%s\n' "$value"
  printf '%s=%s\n' "$key" "$value" >> "$env_out" || { say "${key}: cannot write it to \$GITHUB_ENV"; exit 1; }
  from_file=$((from_file + 1))
  say "${key}: still lives in a file (${source_file}); this host's secret store did not give it"
}

# What is said of a login that neither gave: a review must not run without it in silence.
_name_the_missing() {
  local key="$1"
  if [[ -n "${!key:-}" ]]; then
    say "${key}: only the job's own environment has it (the runner's .env or its service): it still lives in a file"
  elif [[ "$refused" == *" $key "* ]]; then
    echo "::warning title=Reviewer login not loaded::${key} was not handed over by this host's secret store and is in no .env file, so a reviewer that signs in with it cannot run. The step's log names the cause (docs/reviewer-healthcheck-triage.md)."
  else
    absent+="${absent:+, }${key}"
  fi
}

for key in "${_TOKEN_KEYS[@]}"; do
  _load_from_store "$key" || _load_from_file "$key" || _name_the_missing "$key"
done

[[ -z "$absent" ]] || say "found nowhere, so a reviewer that signs in with one of them cannot run: ${absent}"
[[ "$from_store" -eq 0 ]] || say "loaded ${from_store} token(s) from this host's secret store"
if [[ -n "$source_file" ]]; then
  say "loaded ${from_file} token(s) from ${source_file}"
elif [[ "$from_store" -eq 0 ]]; then
  say "no .env candidate found; tried: ${candidates[*]}"
  exit 2
fi
exit 0
