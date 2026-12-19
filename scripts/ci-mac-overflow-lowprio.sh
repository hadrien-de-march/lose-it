#!/usr/bin/env bash
# ci-mac-overflow-lowprio.sh -- run one CI step at background QoS when it lands
# on a macOS overflow runner (hstack#3307).
#
# Operator ruling 2026-10-22: CI runs on permanent VPSs first; the Mac only takes
# what they cannot, and that overflow must yield to research and local work.
# `nice 19` is too weak on macOS under a deep run queue (a nice-20 pytest was
# measured at 684% CPU over nice-0 research). Background QoS (`taskpolicy -b`)
# moves the step to the efficiency cores with throttled I/O, and every child
# inherits it.
#
# Only the step's own process tree is backgrounded, never Runner.Listener or
# Runner.Worker. The QoS-jail detector in ci-heartbeat-host.sh and QTP's
# un-jailer (`taskpolicy -B -p`) are both anchored on the runner executables,
# so neither reports nor re-promotes the step.
#
# Usage: ci-mac-overflow-lowprio.sh -- <command> [args...]
# On a non-macOS host the command runs unchanged.
set -euo pipefail

usage() {
  echo "usage: ci-mac-overflow-lowprio.sh -- <command> [args...]" >&2
  exit 2
}

[ "${1:-}" = "--" ] || usage
shift
[ "$#" -gt 0 ] || usage

# A failed probe must not read as "not macOS": that would run Mac overflow CI at
# normal priority (hstack#3310).
system=$(uname -s) || {
  rc=$?
  echo "ci-mac-overflow-lowprio: \`uname -s\` failed (exit ${rc}); cannot tell whether this is a macOS overflow runner, refusing to run the step" >&2
  exit 70
}
if [ "${system}" != "Darwin" ]; then
  exec "$@"
fi
if ! command -v taskpolicy >/dev/null; then
  echo "ci-mac-overflow-lowprio: taskpolicy not found on PATH (${PATH}); refusing to run Mac overflow CI at normal priority" >&2
  exit 127
fi
exec taskpolicy -b "$@"
