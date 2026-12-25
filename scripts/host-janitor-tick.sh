#!/usr/bin/env bash
# host-janitor-tick.sh — one OFF-POOL tick of the CI janitor sweeps (Batch 47).
#
# WHY: ci-janitor.yml runs on the self-hosted `light` runner pool, so under
# pool saturation the janitor QUEUES 15-30+ min behind the very waste it
# exists to remove (priority inversion, measured 2026-07-07: janitor queued
# 25 min while superseded runs burned runner slots). A launchd agent
# (com.<slug>.ci-janitor-fallback, installed by scripts/install-host-janitor.sh)
# runs this tick directly on the CI host every 180s (2026-07-12: tightened from
# 600s so sweep 3 preempts a superseded in-progress Main CI run within ~3 min),
# independent of the
# runner pool. The sweeps are idempotent and race-tolerant, so this layer and
# the workflow layer may run concurrently.
#
# This layer also owns the PROCESS half of the leaked-runner-slot recovery.
# ci-janitor-sweeps.sh sweep 5 detects a runner GitHub reports busy while GitHub
# itself has no job assigned to it, and writes one reclaim request per leaked
# runner; the API layer stops there because no GitHub endpoint frees a slot and
# an Actions token has no authority over a runner process. Running on the CI
# host, this tick maps the request back to its runner directory and restarts the
# listener through runner-maintain.sh, whose drain gate refuses to touch a
# runner with a live Runner.Worker. Neither layer reaches into the other: the
# tick never guesses at API state, and the sweeps never signal a process.
#
# launchd runs with a MINIMAL environment (no user PATH, no shell profile),
# so PATH is set explicitly and the gh token is resolved from the gh keyring
# pinned to --user (multiple gh accounts live on this host and the active
# account flips mid-session — never rely on the ambient account).
#
# Failure policy: a HOST-MAINTENANCE failure is never swallowed — every line
# (including failures) lands in ${HOME}/Library/Logs/<slug>-ci-janitor-fallback.log
# with a timestamped per-tick header, and such a failure exits non-zero so
# launchd records the unhealthy tick. The sweeps distinguish two exit classes
# (see the exit-code contract in ci-janitor-sweeps.sh): exit 1/97 = a real
# host-maintenance failure (a runner slot may be burning) → this tick fails
# LOUD; exit 3 = a benign PR-COVERAGE advisory (a genuinely-runless open PR head
# like a docs-only draft) where all self-healing already ran → surfaced in the
# log but the host tick stays HEALTHY, so one lingering runless PR no longer
# reddens every tick and masks the reds that mean a burning slot.
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Repo identity (slug, owner/name, gh account, launchd label prefix, env-var
# prefix) resolves at runtime from the consuming repo's .hstack.yaml via the
# shared resolver — never hardcoded (canonical templates carry no donor tokens).
# The <PREFIX>_HOST_JANITOR_* env overrides (PREFIX = repo.env_var_prefix,
# e.g. HSTACK for hstack, QTP for lose-it — see HOST_CI_ENV_PREFIX)
# exist ONLY so the exit-code dispatch is drivable in a hermetic test AND so each
# consumer keeps its own override contract on adoption; defaults preserve
# production behaviour exactly. For hstack the derived names are byte-identical
# to the historical HSTACK_HOST_JANITOR_* literals (self-no-op).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=host_ci_config.sh
source "${SCRIPT_DIR}/host_ci_config.sh"
HOST_CI_SCRIPT_DIR="${SCRIPT_DIR}"
if ! resolve_host_ci_config; then
  echo "host-janitor-tick FAILED: cannot resolve repo identity (see host_ci_config diagnostics above)" >&2
  exit 1
fi
# Run from the checkout root, never launchd's default cwd "/": a sweep helper
# that reads git state from its cwd must see THIS repository (hstack#5809).
if ! cd "${HOST_CI_REPO_ROOT}"; then
  echo "host-janitor-tick FAILED: cannot cd to the checkout root ${HOST_CI_REPO_ROOT}" >&2
  exit 1
fi
# Operational override seams, read via bash indirect expansion off the resolved
# consumer prefix (HOST_CI_ENV_PREFIX): in hstack these resolve to the historical
# HSTACK_HOST_JANITOR_* names byte-for-byte; in a consumer they become
# <PREFIX>_HOST_JANITOR_* so the SAME canonical bytes honor that repo's contract.
_ov_sweeps="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_SWEEPS_SCRIPT"
SWEEPS_SCRIPT="${!_ov_sweeps:-${SCRIPT_DIR}/ci-janitor-sweeps.sh}"
_ov_log="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_LOG_FILE"
LOG_FILE="${!_ov_log:-${HOME}/Library/Logs/${HOST_CI_SLUG}-ci-janitor-fallback.log}"
_ov_lock="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_LOCK_DIR"
LOCK_DIR="${!_ov_lock:-${TMPDIR:-/tmp}/${HOST_CI_SLUG}-host-janitor.lock}"
LOCK_STALE_SECONDS=900   # 15 min — after this, verify the recorded holder PID before stealing.
# How long to wait for this tick's own children to finish dying before the lock
# is released. The perl wrapper's own TERM/KILL sequence is 0.2s, so this is
# generous by an order of magnitude; it is a bound on a shutdown path, not a
# budget anything is expected to use.
TICK_CHILD_EXIT_GRACE_SECONDS=5
# Bounds the one process-table read that happens on the way out. Deliberately
# short and independent of PREFLIGHT_MAX_SECONDS: this runs while LOCK_DIR is
# still held, so it must be far under LOCK_STALE_SECONDS.
TICK_CHILD_ENUMERATION_MAX_SECONDS=5
# Temp files holding SECRETS. The gh token is written to a real file so the
# bounded wrapper can redirect into it, and the ordinary path removes it two
# lines later -- but a TERM arriving while ``gh auth token`` hangs runs the trap
# as soon as the wrapper returns, exits before that ``rm``, and leaves a
# reusable credential sitting in $TMPDIR (agent-review HIGH on #1688). Anything
# registered here is removed on EVERY exit path.
# The identity probe answers THREE questions, so it needs three answers: the
# identity (status 0), "ps ran and there is no such process" (this status), and
# "the probe failed" (anything else, with a diagnostic). Encoding the middle one
# as "non-zero with an empty stderr" is what made a silent probe failure
# indistinguishable from a dead holder -- and a dead holder is exactly the proof
# the tick needs before it steals a lock (agent-review HIGH on #1688). 97 is
# outside the range ps, bash or the timeout wrapper produce (0/1, 128+signal,
# 255), so it cannot be minted by accident.
IDENTITY_ABSENT_STATUS=97
_ov_preflight_max_seconds="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_PREFLIGHT_MAX_SECONDS"
PREFLIGHT_MAX_SECONDS="${!_ov_preflight_max_seconds:-60}"
# The tick holds its lock across every pre-sweeps probe. This declaration is
# verified against the actual bounded call sites below so a later probe cannot
# silently make the worst-case lock lifetime exceed its stale threshold. Only
# probes made WHILE the lock is held count: the stale-lock identity probes run
# before this tick owns anything, so bounding them (agent-review HIGH on #1688)
# protects the launchd slot without entering this budget.
PREFLIGHT_MAX_CALLS=5
# How long the bounded-probe wrapper keeps trying to reap a child it has
# already killed before it gives the child up and exits anyway. A child stuck
# in uninterruptible kernel I/O takes the KILL but cannot die until that I/O
# returns; waiting on it without bound kept the wrapper, the tick and the lock
# wedged past the bound (agent-review HIGH on #1688). The wrapper reads it as
# WITH_TIMEOUT_REAP_CAP_SECONDS, and it is part of the lock-lifetime budget
# below: each bounded call can take PREFLIGHT_MAX_SECONDS plus this.
TICK_REAP_CAP_SECONDS=3
# The wall-clock bound on the SWEEPS themselves (ported from the QTP donor's
# tick watchdog). Nothing else bounds them: the stale-lock path refuses to steal
# from a holder whose exact identity is still alive, so one hung gh call inside
# a sweep held the lock, and with it every later tick, for as long as it hung.
# A healthy tick takes tens of seconds; 600s leaves a saturated API room.
_ov_sweeps_max_seconds="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_SWEEPS_MAX_SECONDS"
SWEEPS_MAX_SECONDS="${!_ov_sweeps_max_seconds:-600}"
# The orphaned-CI-stack reaper (gc-orphaned-ci-stacks.sh, rendered from the
# ci_stack_reaper knob) runs once per tick after the sweeps: a compose stack a
# SIGKILLed job leaked is reaped by nothing else on a Mac host (ported from the
# QTP donor, which runs it on every tick). It gets its own wall-clock bound, and
# is told to stop itself REAPER_SELF_STOP_MARGIN_SECONDS before it, so it prints
# its summary (truncated=1, resumed next tick) instead of being killed mid-pass.
_ov_stack_reaper="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_STACK_REAPER"
STACK_REAPER="${!_ov_stack_reaper:-${SCRIPT_DIR}/gc-orphaned-ci-stacks.sh}"
_ov_reaper_max_seconds="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_REAPER_MAX_SECONDS"
REAPER_MAX_SECONDS="${!_ov_reaper_max_seconds:-45}"
REAPER_SELF_STOP_MARGIN_SECONDS=10
# The runner-checkout repack (gc-bloated-ci-checkouts.sh, hstack#3760) runs after
# the sweeps too, at most once per REPACK_EVERY_SECONDS, which the stamp keeps
# across ticks. A healthy pass takes seconds and a 27 GiB checkout took 67 s, so
# 240 s bounds a bad hour without holding later ticks long; a repack killed there
# is safe (--no-prune), and the next tick continues. The ceilings stay the
# script's own defaults unless set.
_ov_checkout_repack="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_CHECKOUT_REPACK"
CHECKOUT_REPACK="${!_ov_checkout_repack:-${SCRIPT_DIR}/gc-bloated-ci-checkouts.sh}"
_ov_repack_max_seconds="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_REPACK_MAX_SECONDS"
REPACK_MAX_SECONDS="${!_ov_repack_max_seconds:-240}"
_ov_repack_every_seconds="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_REPACK_EVERY_SECONDS"
REPACK_EVERY_SECONDS="${!_ov_repack_every_seconds:-3600}"
_ov_repack_ceiling_packs="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_REPACK_CEILING_PACKS"
REPACK_CEILING_PACKS="${!_ov_repack_ceiling_packs:-}"
_ov_repack_ceiling_gb="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_REPACK_CEILING_GB"
REPACK_CEILING_GB="${!_ov_repack_ceiling_gb:-}"
REPACK_STAMP="${TMPDIR:-/tmp}/${HOST_CI_SLUG}-host-janitor-repack.stamp"
# The host compute pool's abandoned admissions (host-compute reclaim-orphans). A queued job recovers one by itself;
# on a host where nothing queues this tick does, so a cancelled run never holds CPUs until the next job. The gate and
# the config are the pool's own two variables and defaults; the path is absolute because launchd's PATH does not hold
# ~/.local/bin. A healthy pass takes about a second; the bound leaves room for a slow completion hook. Like the stack
# reaper, the command is told to stop itself before the bound: a hook runs in a session of its own, so killing the
# command from outside would leave the hook running, one more at every tick.
POOL_CONFIG="${HSTACK_COMPUTE_CONFIG:-${HOME}/.config/hstack/compute-pool.json}"
HOST_COMPUTE_BIN="${HSTACK_COMPUTE_BIN:-${HOME}/.local/bin/host-compute}"
_ov_pool_max_seconds="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_POOL_MAX_SECONDS"
POOL_MAX_SECONDS="${!_ov_pool_max_seconds:-60}"
POOL_SELF_STOP_MARGIN_SECONDS=10
_ov_gh_bin="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_GH_BIN"
GH_QUOTA_DIR="${HOST_CI_REPO_ROOT}/.safety-hooks/gh-only"
GH_BIN="${!_ov_gh_bin:-${GH_QUOTA_DIR}/gh}"
export PATH="${GH_QUOTA_DIR}:${PATH}"
export HSTACK_GH_CLASS="${HSTACK_GH_CLASS:-default}"
# Sweep-5 (leaked runner slots) hand-off. The API layer detects a runner GitHub
# reports busy while GitHub itself has no job assigned to it and writes one
# request file per leaked runner; THIS layer owns the process-level remedy,
# because only it can talk to a runner process. The state dir is pinned
# EXPLICITLY rather than left to the sweeps default so a workflow-layer janitor
# tick running on this same host can never share, clear, or be mistaken for this
# layer own hand-off directory.
# The default lives beside the janitor other durable state (~/.hstack/ci-janitor),
# never under TMPDIR: the macOS temp cleaner deletes files not accessed for days,
# and on 2026-12-08 it took the sweep-5 ownership marker (written once) while the
# busy streak files stayed, so every tick refused its own directory for 3 h. The
# old TMPDIR path is handed to the sweeps as the LEGACY dir, adopted once if it
# holds only sweep-5 shape; an operator override disables that adoption,
# whatever path it names, the default one included.
_ov_slot_state="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_SLOT_STATE_DIR"
SLOT_STATE_DEFAULT_DIR="${HOME:-/tmp}/.hstack/ci-janitor/${HOST_CI_SLUG}-host-janitor-slots"
SLOT_STATE_LEGACY_DIR="${TMPDIR:-/tmp}/${HOST_CI_SLUG}-host-janitor-slots"
SLOT_STATE_DIR="${!_ov_slot_state:-${SLOT_STATE_DEFAULT_DIR}}"
[[ -z "${!_ov_slot_state:-}" ]] || SLOT_STATE_LEGACY_DIR=""
SLOT_RECLAIM_DIR="${SLOT_STATE_DIR}/reclaim"
# The leak sweep is ONE protocol across TWO scripts, so its opt-out is read by
# BOTH halves off the SAME variable name. CI_JANITOR_SLOT_LEAK_DISABLED makes the
# API layer skip sweep 5 entirely and announce that no sweep-5 state was touched;
# an opt-out honoured only there would leave THIS layer still consuming a request
# an EARLIER episode left behind — restarting a listener and deleting the request
# on API evidence the operator was just told had never been gathered. A knob
# honoured on one side of a two-script protocol is worse than no knob, because it
# advertises a state it does not deliver. It is deliberately NOT keyed off the
# consumer prefix: the value reaches the sweeps through the environment this tick
# already passes down, and a second spelling would let the two halves disagree.
SLOT_LEAK_DISABLED="${CI_JANITOR_SLOT_LEAK_DISABLED:-}"
_ov_runner_maintain="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_RUNNER_MAINTAIN"
RUNNER_MAINTAIN="${!_ov_runner_maintain:-${SCRIPT_DIR}/runner-maintain.sh}"
# JANITOR_DRY_RUN is the janitor-wide mutation-free contract: ci-janitor-sweeps.sh
# turns every mutating call into an echo while the read-only probes still run for
# real. This layer performs the LOUDEST mutation in the whole janitor — a real
# listener restart — so it honours the same flag, and it must, because the two
# layers share the hand-off directory: a dry-run sweep deliberately leaves the
# reclaim requests alone (its hand-off lifecycle pass is itself gated on DRY_RUN), so
# a request left behind by an earlier CRASHED real tick is still sitting there
# when the first dry run starts. Ungated, that dry run would kickstart a listener
# and delete the request. Under DRY_RUN the read-only half — pool-root
# resolution, request read, runner-directory ownership lookup — still runs and
# still reports, exactly as the sweeps' probes do.
DRY_RUN="${JANITOR_DRY_RUN:-}"
# The sweeps (and the runner-maintain restart) invoke ``gh`` by name. Preserve
# the minimal launchd PATH and put the directory of the exact operator-selected
# binary in front of it FOR THEM ONLY; this tick's own commands keep resolving
# through the fixed launchd PATH above. Prepending that directory to the tick's
# own PATH meant an operator-supplied (or test-managed) directory could shadow
# cat, date, mktemp, tr -- any tool the tick runs by name -- and a wedged one
# there hung the tick before the first bound existed (agent-review HIGH on
# #1688, after perl and pgrep had been pinned for the same reason).
SWEEPS_PATH="$(dirname "${GH_BIN}"):${PATH}"
# Sweeps exit code that means "PR-coverage advisory, host tick still healthy".
SWEEPS_COVERAGE_ADVISORY_EXIT=3
GH_ACCOUNT="${HOST_CI_GH_USER}"

mkdir -p "$(dirname "${LOG_FILE}")"

# Everything from here on — stdout AND stderr — appends to the log. The
# launchd plist points StandardOut/ErrPath at the same file as belt and
# braces for anything that fails before this exec.
exec >>"${LOG_FILE}" 2>&1

echo "=== ${HOST_CI_SLUG}-host-janitor tick $(date -u +%Y-%m-%dT%H:%M:%SZ) (pid $$) ==="

fail() {
  echo "host-janitor-tick FAILED: $*" >&2
  exit 1
}

# Keep the explicit GH_BIN seam; a default tick must never bypass missing admission.
if [[ "${GH_BIN}" == "${GH_QUOTA_DIR}/gh" ]]; then
  [[ -x "${GH_BIN}" && -f "${GH_QUOTA_DIR}/../bin/gh_quota_floor.py" \
     && -f "${GH_QUOTA_DIR}/../bin/gh_quota_argv.py" ]] || fail "quota shim incomplete at ${GH_QUOTA_DIR}; sync safety hooks before running the janitor"
fi

# The rest of this script lives in sibling parts (size cap, #1489), sourced here at top level in their
# original order, so every statement runs in this shell at the same point of the run as before. Every part
# is checked before any of them runs: a missing one stops the run here, never halfway through. The directory
# is found without dirname (test harnesses run this script under a PATH holding only the tools they stub).
HOST_JANITOR_PARTS_DIR="${BASH_SOURCE[0]%/*}"
[[ "$HOST_JANITOR_PARTS_DIR" != "${BASH_SOURCE[0]}" ]] || HOST_JANITOR_PARTS_DIR=.
[[ "$HOST_JANITOR_PARTS_DIR" == /* ]] || HOST_JANITOR_PARTS_DIR="$PWD/$HOST_JANITOR_PARTS_DIR"
for _host_janitor_tick_part in bounds identity release slots reclaim children acquire sweeps; do
  if [[ ! -f "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-$_host_janitor_tick_part.sh" ]]; then
    printf 'host-janitor-tick: required part %s is missing; refusing to run partially\n' \
      "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-$_host_janitor_tick_part.sh" >&2
    exit 1
  fi
done
unset _host_janitor_tick_part
# shellcheck source=host-janitor-tick-bounds.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-bounds.sh"
# shellcheck source=host-janitor-tick-identity.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-identity.sh"
# shellcheck source=host-janitor-tick-release.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-release.sh"
# shellcheck source=host-janitor-tick-slots.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-slots.sh"
# shellcheck source=host-janitor-tick-reclaim.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-reclaim.sh"
# shellcheck source=host-janitor-tick-children.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-children.sh"
# shellcheck source=host-janitor-tick-acquire.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-acquire.sh"
# shellcheck source=host-janitor-tick-sweeps.sh
source "$HOST_JANITOR_PARTS_DIR/host-janitor-tick-sweeps.sh"
