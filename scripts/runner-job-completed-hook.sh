#!/usr/bin/env bash
# runner-job-completed-hook.sh -- the ACTIONS_RUNNER_HOOK_JOB_COMPLETED of an
# hstack-provisioned self-hosted runner (hstack#4512).
#
# The runner reads action archives from ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE but
# never writes them there, so this hook fills it after each job from the
# runner's own Worker log: the next job on this host copies the archive from
# disk instead of downloading it during ``Set up job``.
#
# Installed by ``runner_action_cache_fill.py prepare`` into
# ``<cache>/.hstack-hooks/`` beside its copy of that script, which is where it
# looks for it.
#
# It EXITS 0 WHATEVER HAPPENS, deliberately. A failing job-completed hook fails
# the job it ran in, and a cache that could not be filled is a slower next job,
# never a reason to turn somebody's green check red. Every failure is still
# printed into the job log ("Complete runner" step), so it is visible, not
# hidden.
set -u

here="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || {
  echo "hstack action cache: could not resolve the hook directory; nothing filled (the job is not affected)"
  exit 0
}
python="$(command -v python3)" || {
  echo "hstack action cache: python3 is not on this runner's PATH; nothing filled (the job is not affected)"
  exit 0
}
rc=0
"$python" -I "${here}/runner_action_cache_fill.py" fill || rc=$?
[ "$rc" -eq 0 ] || echo "hstack action cache: the fill exited ${rc}; the job is not affected (hstack#4512)"
exit 0
