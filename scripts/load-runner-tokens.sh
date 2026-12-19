#!/usr/bin/env bash
# Emit Anthropic + GitHub OAuth tokens onto stdout in ``KEY=value``
# form, sourcing from the operator's ``.env`` file. The self-hosted
# GitHub Actions runner LaunchAgent cannot read the macOS Keychain
# (its security session has no keychain access), so without this
# step ``claude`` and ``codex`` running inside the CI job fall back
# to the unreadable keychain and exit logged-out. Tokens in the
# operator's ``$HSTACK_REPO/.env`` are the canonical source of
# truth — same file the ``claude-own-pr-daemon`` token rotation
# already reads — so the CI workflow just needs to surface them.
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
# Lookup order (first match wins):
#   1. ``$HSTACK_RUNNER_TOKENS_FILE`` env override
#   2. ``$HSTACK_REPO/.env`` (set when the LaunchAgent plist exports
#      ``HSTACK_REPO``)
#   3. ``$HSTACK_RUNNER_TOKENS_REPOS_BASE/$HSTACK_RUNNER_TOKENS_REPO_GROUP/
#      $HSTACK_RUNNER_TOKENS_REPO_DIR/.env`` (or ``$HSTACK_REPOS_BASE`` with
#      the default ``HStack/hstack_repo`` suffix)
#   4. ``$HOME/Dropbox/Claude/HStack/hstack-repo/.env`` (the canonical
#      operator setup per CLAUDE.md)
#   5. ``$HOME/Library/CloudStorage/Dropbox/Claude/HStack/hstack-repo/.env``
#      (macOS-only iCloud-style Dropbox path)
#
# Exit codes:
#   0 — tokens emitted (or file found but empty for those keys; the
#       missing-token case must NOT fail the job because the CLI
#       fallback chain handles it with a clearer message).
#   2 — no candidate path resolved to a readable file. Logs to stderr.
#       Caller MAY still proceed (the agent-review healthcheck will
#       surface "claude logged out" downstream).

set -euo pipefail

# Every OAuth token a reviewer rung dispatches with. MUST cover every variable
# agent-review.sh maps in reviewer_token_variable: a rung whose token this
# list omits is configured in the fleet policy yet fails its credential gate
# on every review of every consumer (the claude3 rung, hstack#1904).
# tests/test_load_runner_tokens.py pins the two lists together. Each value is
# MASKED (``::add-mask::``) before it is written.
# The list may hold MORE than the canonical map: _FALLBACK4 is the fifth claude
# subscription, dispatched by the claude5 rung of a consumer that forks its
# reviewer (operator ruling 2026-11-16 on lose-it#18222, "add the 5th
# claude account I have"; hstack#4443). An absent key emits nothing.
_TOKEN_KEYS=(
  CLAUDE_CODE_OAUTH_TOKEN
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK2
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK3
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK4
)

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

if [[ -z "$source_file" ]]; then
  echo "load-runner-tokens: no .env candidate found; tried: ${candidates[*]}" >&2
  exit 2
fi

# Write ``KEY=value`` to ``$GITHUB_ENV`` directly (GitHub does not mask
# ``$GITHUB_ENV`` values); when unset, fall back to stdout for local/test
# runs. Register ``::add-mask::`` on stdout BEFORE the value can surface so
# the runner redacts it in every later log line — including subsequent
# steps' ``env:`` group dumps, which previously leaked these tokens.
env_out="${GITHUB_ENV:-/dev/stdout}"
emitted=0
# Read ``KEY=`` anchored at line start from the source file, stripping the
# leading ``export`` prefix some operators add via dotenv tooling, and the
# quotes. Prints nothing when the key is absent or empty.
_read_key() {
  local key="$1" value
  value="$(sed -n "s/^[[:space:]]*\(export[[:space:]]*\)\{0,1\}${key}=//p" "$source_file" | head -1)"
  [[ -n "$value" ]] || return 0
  _strip_quotes "$value"
}

for key in "${_TOKEN_KEYS[@]}"; do
  value="$(_read_key "$key")"
  [[ -n "$value" ]] || continue
  # add-mask MUST precede any other emission of the value. The runner
  # redacts it even on this line, so it never leaks here either.
  printf '::add-mask::%s\n' "$value"
  printf '%s=%s\n' "$key" "$value" >> "$env_out"
  emitted=$((emitted + 1))
done

echo "load-runner-tokens: loaded ${emitted} token(s) from ${source_file}" >&2
exit 0
