#!/usr/bin/env bash
# claude-headless.sh — a drop-in for `claude -p` in scripts and scheduled jobs.
#
# Same arguments, same standard input, same output as `claude`. The run uses the plan login; when that login is at
# its weekly or session limit, the same run goes to the Anthropic API key from the login Keychain by itself (founders'
# decision, 2026-12-23, hstack#6573). One line on stderr names the billing path.
#
# usage: claude-headless.sh -p [claude arguments] [< prompt]
#
# Exit code: claude's own; 75 when neither path is open (stderr says why and until when: try later).
# HSTACK_CLAUDE_SOURCE names the caller in the API spend record (default claude-headless).
# HSTACK_CLI names the hstack CLI (default ~/.local/bin/hstack, then PATH). Its code: `hstack claude-headless`.
set -euo pipefail

cli="${HSTACK_CLI:-}"
if [ -z "${cli}" ]; then
  if [ -x "${HOME}/.local/bin/hstack" ]; then
    cli="${HOME}/.local/bin/hstack"
  elif ! cli="$(command -v hstack)"; then
    echo "claude-headless: no hstack CLI in ~/.local/bin or on PATH; install it or set HSTACK_CLI" >&2
    exit 127
  fi
fi
exec "${cli}" claude-headless run -- "$@"
