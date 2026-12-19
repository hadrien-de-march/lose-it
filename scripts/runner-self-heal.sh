#!/bin/bash
# runner-self-heal — host-level watchdog that relaunches any GitHub Actions
# runner whose launchd job is loaded but whose Listener process has died, so a
# transient disconnect can never leave a runner permanently offline again.
#
# WHY (incident 2026-07-19): during a GitHub Actions broker-cert outage (the
# ``*.actions.githubusercontent.com`` TLS cert expired for ~4h), three hstack
# runners had their sessions cancelled and their Listener processes EXITED — and
# nothing restarted them. They sat OFFLINE for hours, halving review/CI capacity,
# until a human intervened. The GitHub-Actions "Runner Health Watchdog" only
# DETECTS + makes a scheduled run red; it cannot HEAL (and cannot even run if
# every runner is down). This host-level agent runs on the box regardless of
# GitHub connectivity and relaunches crashed runner services automatically.
# Install it with ``install-runner-self-heal-launchd.sh``.
#
# SCOPE (deliberately conservative — never fights the operator, never kills a
# live job):
#   * Only a runner whose launchd job is LOADED (``launchctl print`` of the
#     plist's INTERNAL Label succeeds) AND whose loaded job's working directory
#     is EXACTLY this runner AND whose loaded job's program is this runner's
#     ``runsvc.sh`` is relaunched. A crashed RunAtLoad service is loaded-but-dead;
#     a deliberately-stopped runner (``svc.sh stop`` -> unloaded) is not loaded
#     and is left alone; a stale ``.service`` that names another loaded service
#     (or a non-runner helper sharing this working directory) is rejected by the
#     working-directory-AND-program ownership check so we never kickstart the
#     wrong job.
#   * A runner with a live Worker (a job in flight) is NEVER touched, with the
#     ONE measured exception below: a runner spinning forever on a cancellation
#     request for a job whose Worker will not die (Listener alive AND Worker
#     alive), whose result can no longer reach GitHub at all. There the STUCK
#     WORKER PROCESS is terminated BY PID — SIGTERM, a bounded wait, SIGKILL —
#     and the LISTENER IS LEFT RUNNING. A Worker exiting is an ordinary event the
#     Listener already handles, so it completes the cancellation it has been
#     asking for and goes back to accepting jobs; a Listener that is itself dead
#     is the OTHER branch and is relaunched there. Nothing is kickstarted on the
#     cancellation-loop path, and ``-k`` is not used anywhere in this script.
#   * THE MUTATION NAMES THE OBJECT THE PROOF ESTABLISHED. Everything this script
#     can prove is about a PID, so the healing command names a PID. ``kickstart
#     -k`` named a SERVICE and killed whatever launchd found inside it at the
#     instant it ran — a different object from the one the checks establish — so
#     check-then-kill stayed two operations, and five rounds of moving the check
#     nearer the mutation each left a smaller window somewhere else (hstack#1574
#     rounds 2-6). Naming the pid ends the class: a replacement Worker the
#     Listener accepted in any window has a DIFFERENT pid and simply is not named
#     by the command, so nothing that happens inside the window can change what
#     the command means.
#     The one thing a pid cannot carry by itself is identity across REUSE, so the
#     pid's START INSTANT (``ps -o lstart=``) is captured when the Worker is
#     first proven stuck and RE-READ immediately before signalling. A mismatch
#     means the kernel handed that pid to somebody else: NOTHING is signalled,
#     the recorded and the live start are both logged, and the tick reports the
#     runner as unhealed rather than healed. A pid that has simply exited is
#     healed-nothing. The residual is a pid recycled onto another process within
#     the same start SECOND — the resolution ``lstart`` reports — which is far
#     tighter than "whatever the service contained". (Stated in full: the capture
#     reads ``ps`` immediately after the ``pgrep`` that proved the Worker, so a
#     reuse landing in THAT sub-millisecond gap would be recorded as the
#     identity and then faithfully re-verified. That is the exposure every
#     pid-based tool has, bounded by pid wraparound rather than by anything this
#     script waits on — unlike the service-level race, which was bounded by the
#     ownership checks and a five-second re-confirmation.)
#   * A process/launchd PROBE ERROR (pgrep rc>1, launchctl error, an unreadable
#     ``_diag``, an unwritable state dir, a ``ps`` that cannot answer) is
#     fail-safe: the runner is skipped, never healed on ambiguous state — and the
#     ambiguity is LOGGED and surfaced in the exit status, never reported as a
#     clean tick. A tick that could not OBSERVE the cancellation loop also CLEARS
#     the recorded observation, because the two consecutive ticks the termination
#     requires must both be OBSERVED and never assumed across a gap nobody could
#     see. The cost is stated rather than hidden: while a probe is failing this
#     runner heals more SLOWLY, needing two fresh observations once the state
#     becomes readable again.
#   * Relaunch of a DEAD Listener is ``launchctl kickstart`` (NO ``-k``) of the
#     exact loaded label — kickstart starts a stopped service but never kills a
#     running one, so even a probe-then-act race cannot cancel a live job. No
#     install/config mutation is performed here.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The pool root is resolved by the ONE shared resolver the whole runner family
# sources, never read locally: a root parameterized in a single member
# split-brains the pool (hstack#1502 review / hstack#1503). Sourcing this file
# defines functions only — it performs no identity resolution and reads no
# .hstack.yaml, so a launchd-started healer with no checkout context is fine.
# shellcheck source=host_ci_config.sh
source "$SCRIPT_DIR/host_ci_config.sh"
if ! resolve_runner_pool_root; then
  echo "runner-self-heal FAILED: cannot resolve the runner-pool root (see host_ci_config diagnostics above)" >&2
  exit 1
fi
UID_NUM="$(id -u)"
# The variable that ACTUALLY supplied the root, so every refusal below names the
# override in play. Saying "HSTACK_RUNNERS_ROOT" on a host whose root came from
# <PREFIX>_RUNNERS_ROOT sends the operator to fix a variable that is not in
# play, and setting the legacy name to a second value is then the split-brain
# `resolve_runner_pool_root` refuses (hstack#1508 review round 17 MEDIUM, the
# same rule already applied to the healer installer's two install-time
# refusals). Bound ONCE because five refusals below need it — the two members
# that refuse in a single place keep the inline `${RUNNER_POOL_ROOT_VAR:-…}`
# form. The fallback matters only if a future caller reaches here without the
# resolver, in which case the legacy name is the historical one.
POOL_ROOT_VAR="${RUNNER_POOL_ROOT_VAR:-HSTACK_RUNNERS_ROOT}"

# The rest of this script lives in sibling parts (size cap, #1489), sourced below in their original order so
# every statement runs exactly as before, in this shell. Every part is checked before any loads: a missing one
# stops the run before anything partial executes. The directory is found without dirname (test harnesses run
# this script under a PATH holding only the tools they stub) and made absolute.
_runner_self_heal_dir="${BASH_SOURCE[0]%/*}"
[[ "$_runner_self_heal_dir" != "${BASH_SOURCE[0]}" ]] || _runner_self_heal_dir=.
[[ "$_runner_self_heal_dir" == /* ]] || _runner_self_heal_dir="$PWD/$_runner_self_heal_dir"
for _runner_self_heal_part in bounds kill loop sweep finish; do
  if [[ ! -f "$_runner_self_heal_dir/runner-self-heal-$_runner_self_heal_part.sh" ]]; then
    printf 'runner-self-heal: required part %s is missing; refusing to run partially\n' "$_runner_self_heal_dir/runner-self-heal-$_runner_self_heal_part.sh" >&2
    exit 1
  fi
done
unset _runner_self_heal_part
# shellcheck source=runner-self-heal-bounds.sh
source "$_runner_self_heal_dir/runner-self-heal-bounds.sh"
# shellcheck source=runner-self-heal-kill.sh
source "$_runner_self_heal_dir/runner-self-heal-kill.sh"
# shellcheck source=runner-self-heal-loop.sh
source "$_runner_self_heal_dir/runner-self-heal-loop.sh"
# shellcheck source=runner-self-heal-sweep.sh
source "$_runner_self_heal_dir/runner-self-heal-sweep.sh"
# shellcheck source=runner-self-heal-finish.sh
source "$_runner_self_heal_dir/runner-self-heal-finish.sh"
