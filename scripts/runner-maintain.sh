#!/bin/bash -p
# runner-maintain.sh — the ONLY sanctioned way to stop/restart/reconfigure a
#
# The interpreter is the trusted absolute /bin/bash (macOS 3.2), NOT
# `/usr/bin/env bash`: `env` would resolve `bash` through the caller's PATH
# before the in-script PATH pin below can take effect, so a `bash` shim could
# run this whole script — including its drain checks — as attacker code. This
# script is kept bash-3.2 compatible for exactly that reason. The `-p`
# (privileged) flag makes bash refuse to inherit shell functions, BASH_ENV/ENV,
# and a caller SHELLOPTS from the environment, so an exported grep/awk/lsof
# function cannot shadow a by-name tool in the drain->mutate decision path
# (hstack#1457). When the script is executed directly (every production caller
# runs it as a program — launchd, ci-heartbeat.sh's $RUNNER_MAINTAIN), the
# kernel honors this shebang and no re-exec is needed; the guarded re-exec below
# only covers a non-privileged `bash runner-maintain.sh` invocation.
# self-hosted Actions runner on this host.
#
# WHY (incident 2026-07-02): a session pkill'ed the ephemeral burst listeners
# to convert them to launchd services WHILE one was mid-job — the job died
# "The operation was canceled", GitHub recorded it as a FAILURE on the PR
# head, and the operator chased a phantom red. Killing a listener with a live
# Runner.Worker ALWAYS does this. The fix is mechanical, not vigilance:
# DRAIN FIRST — wait until the runner has no Worker — then act.
#
# Usage:
#   runner-maintain.sh <runner-dir-name> <stop|start|restart|kickstart|canary-relaunch> [options]
#     runner-dir-name: directory under the resolved runner-pool root
#                      (<PREFIX>_RUNNERS_ROOT, else HSTACK_RUNNERS_ROOT;
#                      default ~/VibeCode/ActionsRunners), e.g. actions-runner-3
#     stop:      drain, quiesce, then unload the service or signal its exact
#                unmanaged Listener PID
#     start:     drain, then svc.sh start; if the launchd service plist is
#                missing for an idle registered runner, install it first
#     restart:   drain, then svc.sh stop+start / launchctl kickstart -k
#     kickstart: drain, then launchctl kickstart -k of the runner's LaunchAgent
#     canary-relaunch: drain, require idle again immediately before a managed
#                SIGTERM, then prove launchd replaces the Listener under the
#                repo-owned KeepAlive policy. Never signals a live Worker.
#   --timeout: max seconds to wait for drain (default 3600 — a full pytest
#              lane; a runner that cannot drain in an hour is wedged and needs
#              a human look, not a blind kill).
#   --verify-timeout: max seconds to prove launchd, Listener, session, and any
#              observed job lease are healthy after a start (default 90).
#
# Never bypass with a raw pkill/bootout. If you believe you must kill a LIVE
# job, that is an operator decision — ask, with the job named.

# hstack#1457: the ENTIRE drain/mutate body runs ONLY under bash privileged mode
# (``-o privileged``), enforced by the reserved-word ``if`` opened here and
# closed at end-of-file. bash imports exported functions from the environment,
# and a function outranks BOTH the PATH-pinned binary below AND the builtin -- so
# an exported grep/awk/lsof shim could forge tool output in the drain->mutate
# decision path and let a stop/restart unload a job that is still running. An
# in-shell purge cannot bootstrap safely (compgen/unset/builtin are themselves
# shadowable), and a re-exec + fail-closed cannot either: ``exec`` and ``exit``
# are BOTH shadowable builtins, so a caller who exports no-op ``exec``/``exit``
# functions defeats them (hstack#1457 review). Reserved words (if/then/else/fi/
# ``[[``) CANNOT be shadowed by a function, so when the shell is not privileged
# the body simply does not execute.
#
# THREAT SCOPE (honest): this protects the PRODUCTION invocation, which runs the
# script AS A PROGRAM so the kernel honors the ``#!/bin/bash -p`` shebang -- ``-p``
# refuses to inherit ANY function, so no shim is live in the body. It also
# protects an honest ``bash runner-maintain.sh`` (the ``else`` recovers it into
# ``-p``). It does NOT fully protect a caller who both exports functions AND
# forces ``SHELLOPTS=privileged`` (which flips ``-o privileged`` on WITHOUT the
# function-scrub a genuine ``-p`` startup performs) while bypassing the shebang:
# ``-o privileged`` is then true with functions live. There is no unshadowable
# way to distinguish that from a genuine ``-p`` (SHELLOPTS content is identical)
# and no non-fakeable re-exec marker, so this residual is bootstrap-unfixable
# in-shell. It requires the attacker to control the script's spawning
# environment -- i.e. host compromise, at which point the runner is already lost
# and ``launchctl bootout``/``pkill`` are directly available. Closing it needs a
# non-shell (compiled) entry wrapper (hstack#1457 review; operator decision).
if [[ -o privileged ]]; then

set -euo pipefail

# Pin PATH to trusted system directories BEFORE any external tool runs. Every
# by-name tool that parses process identity or lease state in the drain->mutate
# decision path -- grep on the lsof match, awk on the renewal journal, plus the
# python3 diagnostic scans, mktemp/find/date/... -- would otherwise resolve
# through a caller-controlled PATH, so a shim could forge "no live Worker" and
# let a stop/restart unload a job that is still running. The absolute-pinned
# KILL_BIN/PGREP_BIN/LSOF_BIN cover the identity binaries; this closes every
# remaining by-name tool in one place. /usr/bin/python3 is the trusted
# interpreter (>=3.9); the inline heredocs are kept 3.9-compatible. The
# unit-test harness swaps this single seam in a generated copy to prepend its
# fake-bin directory.
PATH="/usr/bin:/bin:/usr/sbin:/sbin"
export PATH
readonly PATH

# --- BEGIN hstack#1600 non-shim Python resolver ---
# Resolve the Python interpreter this script execs to a path that is NOT a
# multiply-linked macOS tool shim, once, up front.
#
# On macOS /usr/bin/python3 is one of ~78 HARD LINKS to a single Xcode tool-shim
# binary: /usr/bin/git, /usr/bin/clang and the rest are the SAME inode. The shim
# picks WHICH tool to exec by asking the kernel for the file name behind its own
# path (getattrlist ATTR_CMN_NAME). For a multiply-linked vnode that call
# returns an ARBITRARY sibling name out of the VFS name cache, so a fraction of
# /usr/bin/python3 spawns exec git instead and fail with
#     unknown option: -I
#     usage: git [-v | --version] [-h | --help] [-C <path>] ...
# Measured on the self-hosted CI Mac 2026-08-01: 6/400 misdispatches under an
# empty environment, 11/300 under normal fleet load. It turned CI red on PRs
# whose diff could not possibly have caused it.
#
# A BY-NAME python3 is equally exposed whenever PATH resolves it into /usr/bin,
# which is guaranteed in any script that pins PATH with /usr/bin first.
#
# TRUST SCOPE, stated narrowly and deliberately. In root-owned mode this removes
# the ENVIRONMENT-SELECTED interpreter: the probe runs with the Xcode
# developer-directory overrides unset, so a caller-supplied DEVELOPER_DIR cannot
# choose what the shim hands back, and an interpreter the current user owns or
# can write is refused. That is the whole of the guarantee. It is NOT a defence
# against a same-UID caller in general: such a caller already controls this
# process, its environment and its memory, so every local check here is
# tamper-EVIDENT, never tamper-proof. The any-owner mode makes no ownership
# claim at all -- a user-owned Homebrew interpreter is the normal case on Apple
# Silicon -- and exists purely to keep the shim out of the by-name call sites.
#
# The nlink figure is self-reported by the interpreter under test, so it is a
# CORRECTNESS signal against the misdispatch above, not an integrity signal. The
# ownership and writability checks are the integrity signal, because the shell
# evaluates them against the file system rather than asking the candidate.
_nonshim_python_tag="runner-maintain"
_nonshim_python_marker="hstack-nonshim-python-ok"
_nonshim_python_probe="import os, sys
p = sys.executable or \"\"
if p:
    sys.stdout.write(\"$_nonshim_python_marker %d %s\n\" % (os.stat(p).st_nlink, p))"

# Run the probe with the Xcode tool-selection overrides unset. The unset is
# scoped to this subshell, so it neutralises a caller-supplied developer
# directory for the probe without mutating the environment of the script.
_nonshim_python_probe_run() {
  (
    unset DEVELOPER_DIR TOOLCHAINS XCODE_DEVELOPER_USR_PATH SDKROOT
    # -S skips site for the PROBE only: it needs nothing but os and sys,
    # and site is most of the startup cost of the system interpreter.
    "$1" -I -S -c "$_nonshim_python_probe" 2>&1
  )
}

# The marker line out of the probe output, or empty. Scanning every line rather
# than taking the first keeps a warning on stderr from breaking the parse.
_nonshim_python_marker_line() {
  local line="" hit=""
  while IFS= read -r line; do
    case "$line" in
      "$_nonshim_python_marker "*) hit="$line" ;;
    esac
  done <<< "$1"
  printf '%s' "$hit"
}

# Record a failed attempt AND surface it immediately, then hand the message back
# for the final error. Keeping only the last failure hid every earlier one
# whenever a later retry succeeded -- and the hidden line is exactly the
# evidence that the tool shim is misdispatching on this host, which is what an
# operator needs in order to recognise the hazard rather than a code defect.
_nonshim_python_note_failure() {
  echo "WARNING($_nonshim_python_tag): non-shim Python probe attempt $1 failed: $2" >&2
  printf '%s' "$2"
}

# Describe WHY a probe was not usable, distinguishing a misdispatch (no marker
# at all -- the git-usage signature) from a broken interpreter (marker emitted,
# then a non-zero exit). Both are rejected; only the wording differs, and an
# operator needs that difference to tell a misbehaving shim from a broken
# interpreter.
_nonshim_python_probe_fault() {
  if [[ -z "$2" ]]; then
    printf "exited %s without emitting the marker" "$1"
  else
    printf "emitted the marker but exited %s" "$1"
  fi
}

# Whether the caller can choose what the given path executes: they own it, or
# they can write it. NO EUID exemption -- as root both tests are true of
# essentially every file, and that is the honest answer to this question, since
# a root caller really can replace any candidate.
_nonshim_python_caller_can_write() {
  [[ -O "$1" ]] || [[ -w "$1" ]]
}

# The same question for the reported-path GATE, which needs the opposite
# treatment of root: refusing every root-owned interpreter because root "owns"
# it would fail every review run as root, and the gate is about whether the
# candidate is the SYSTEM interpreter rather than about who could swap it.
#
# The two were ONE function, and the skip decision inherited the exemption --
# which inverts the safety it is asking about. Under EUID 0 every path reported
# "not user controlled", so a caller-writable candidate could emit the marker,
# name /bin/echo, and have the confirming spawn skipped (hstack#1611 review
# round 8 HIGH). For a non-root caller the two predicates agree exactly, so the
# split changes nothing off that path.
_nonshim_python_user_controlled() {
  [[ $EUID -ne 0 ]] && _nonshim_python_caller_can_write "$1"
}

# Validate the interpreter the probe reported. Prints a rejection reason, or
# nothing when the candidate is acceptable.
#
# Each condition carries its OWN diagnostic. Folding them into one message made
# a newly detected failure -- an absolute, executable path that is a DIRECTORY
# -- report itself as "not an absolute executable path", which is the one thing
# it is not, so the log named the wrong cause (hstack#1611 review).
_nonshim_python_reject_reason() {
  local resolved="$1" links="$2" ownership="$3"
  if [[ "$resolved" != /* ]]; then
    printf "reported interpreter %s is not an absolute path" "${resolved:-<empty>}"
    return 0
  fi
  # ``-f`` as well as ``-x``: a directory satisfies ``-x``, so without this a
  # directory was accepted here and left for the confirming spawn to discover.
  if [[ ! -f "$resolved" ]]; then
    printf "reported interpreter %s is not a regular file, so it cannot be an interpreter" "$resolved"
    return 0
  fi
  if [[ ! -x "$resolved" ]]; then
    printf "reported interpreter %s is not executable" "$resolved"
    return 0
  fi
  if [[ "$links" != "1" ]]; then
    printf "reported interpreter %s has %s hard links, so it is itself a tool shim and can misdispatch" "$resolved" "$links"
    return 0
  fi
  if [[ "$ownership" == "root-owned" ]] && _nonshim_python_user_controlled "$resolved"; then
    printf "reported interpreter %s is owned or writable by the current user, so it is not the system interpreter this call site requires" "$resolved"
  fi
}

# Whether the path the probe REPORTS may be believed without re-executing it.
#
# The confirming spawn exists to refuse a candidate that emits the marker and
# then names something which is not really an interpreter. Only the candidate
# can produce that lie, so the spawn is skippable exactly when the candidate is
# outside the caller's control AND the call site demanded the system
# interpreter: a root-owned, non-user-writable candidate cannot be replaced by
# a same-UID caller, the marker is emitted only by a process that executed the
# probe SOURCE (a misdispatched git cannot), and under ``-I`` a real
# interpreter's ``sys.executable`` is its own path. Everything else -- a
# caller-writable candidate in either mode, and any-owner mode, where a
# user-owned Homebrew interpreter is the normal case on Apple Silicon -- is
# still confirmed by re-executing the reported path (hstack#1607, hstack#1611).
_nonshim_python_confirm_can_be_skipped() {
  # Each condition closes one way a same-UID caller can choose what executes.
  # Evaluate this BEFORE the candidate runs -- see the call site.
  #
  # ``-h`` is load-bearing: ``-O``/``-w`` FOLLOW symlinks, so a caller-owned
  # symlink pointing at root's file reported "not user controlled" while its
  # owner remained free to retarget it. That let a stub exec, name /bin/echo,
  # retarget itself at /usr/bin/python3 on the way out, and have confirmation
  # skipped -- returning /bin/echo as the interpreter (review of hstack#1611).
  #
  # The directory test closes the same hole one level up: write access to the
  # containing directory replaces the entry wholesale, no symlink needed.
  [[ "$2" == "root-owned" ]] || return 1
  [[ ! -h "$1" ]] || return 1
  # The exemption-free predicate: see ``_nonshim_python_caller_can_write``.
  ! _nonshim_python_caller_can_write "$1" || return 1

  _nonshim_python_stable_parent "$1" || return $?
  _nonshim_python_ancestors_uncontrolled "$_NONSHIM_PYTHON_PARENT" "$1" || return $?
  return 0
}

# The canonical parent of ``$1`` in ``_NONSHIM_PYTHON_PARENT``, or non-zero.
#
# Exit 1 is the ORDINARY answer -- a traversed link -- and is silent because it
# is what this check exists to produce. Exit 2 is a DEGRADATION: the check
# could not run. They were one status, so a detected failure reached the caller
# looking exactly like a routine "confirmation required" and only ever appeared
# on stderr (review round 7 of hstack#1611).
_NONSHIM_PYTHON_PARENT=""
_nonshim_python_stable_parent() {
  _NONSHIM_PYTHON_PARENT=""
  local candidate="$1" parent_dir canonical_parent

  # CHECKED, not interpolated. A bare "$(dirname ...)" discards its status, so
  # a dirname that failed contributed the EMPTY string -- and an empty path is
  # neither owned nor writable, so it read as "not user controlled" and the
  # skip was granted. That fails OPEN on exactly the input this clause exists
  # to refuse (review round 2 of hstack#1611).
  if ! parent_dir="$(dirname -- "$candidate")" || [[ -z "$parent_dir" ]]; then
    echo "WARN($_nonshim_python_tag): could not take the directory of Python candidate $candidate (dirname failed); confirming the reported interpreter by re-executing it instead of skipping." >&2
    return 2
  fi

  # The WHOLE chain, because -O/-w follow symlinked PARENT components: with
  # /tmp/owned-link/python3 and owned-link -> /usr/bin, the final component is
  # no symlink and both ownership tests resolved to root's file, while the
  # caller stayed free to retarget the link before the probe (review round 3).
  #
  # ``cd``'s stderr is captured on stdout so the diagnostic and the exit status
  # arrive together from ONE probe; on success ``cd`` is silent and the capture
  # holds ``pwd -P`` alone. CDPATH is unset because a match there makes ``cd``
  # PRINT the directory it chose, which would be read as the canonical answer.
  if ! canonical_parent="$(unset CDPATH; cd -P -- "$parent_dir" 2>&1 && pwd -P)"; then
    echo "WARN($_nonshim_python_tag): could not canonicalize parent directory $parent_dir of Python candidate $candidate (${canonical_parent:-cd failed without a diagnostic}); confirming the reported interpreter by re-executing it instead of skipping." >&2
    return 2
  fi
  # An empty result from a SUCCESSFUL probe is a degradation too -- an
  # inherited ``pwd`` function that exits 0 without output produces it.
  if [[ -z "$canonical_parent" ]]; then
    echo "WARN($_nonshim_python_tag): canonicalizing parent directory $parent_dir of Python candidate $candidate succeeded but produced no path; confirming the reported interpreter by re-executing it instead of skipping." >&2
    return 2
  fi
  # Requiring the parent to come back UNCHANGED is what makes this a closed
  # question instead of one more spelling: any traversed link changes the
  # answer, whatever level it sits at. This is the ordinary refusal.
  [[ "$canonical_parent" == "$parent_dir" ]] || return 1
  _NONSHIM_PYTHON_PARENT="$canonical_parent"
  return 0
}

# EVERY ancestor of ``$1``, not just the immediate parent: write access at ANY
# level replaces the entry below it, so one unwritable directory proves nothing
# about the path that reaches it. Same status contract as above.
_nonshim_python_ancestors_uncontrolled() {
  local ancestor="$1" candidate="$2" next
  while : ; do
    ! _nonshim_python_caller_can_write "$ancestor" || return 1
    [[ "$ancestor" != "/" ]] || break
    # The SAME rule as the dirname above, which was fixed alone and left its
    # sibling silent: a dirname that succeeds for the immediate parent can
    # still fail partway up (review of hstack#1611).
    if ! next="$(dirname -- "$ancestor")" || [[ -z "$next" ]]; then
      echo "WARN($_nonshim_python_tag): could not walk above $ancestor while checking the ancestors of Python candidate $candidate (dirname failed); confirming the reported interpreter by re-executing it instead of skipping." >&2
      return 2
    fi
    ancestor="$next"
  done
  return 0
}

# Validate the ownership mode and resolve the starting interpreter path. The
# mode is checked against the closed set BEFORE anything is probed: an
# unrecognised mode must fail loud rather than silently behave like the
# permissive one, because that would disable an integrity gate on a typo.
_nonshim_python_prepare() {
  local candidate="$1" ownership="$2" start=""
  case "$ownership" in
    root-owned|any-owner) ;;
    *)
      echo "ERROR($_nonshim_python_tag): unknown Python ownership mode $ownership; expected root-owned or any-owner. Refusing to probe: an unrecognised mode must not silently behave like the permissive one." >&2
      return 1
      ;;
  esac
  if [[ "$candidate" == */* ]]; then
    start="$candidate"
  elif ! start="$(command -v -- "$candidate")"; then
    start=""
  fi
  if [[ -z "$start" || ! -x "$start" ]]; then
    echo "ERROR($_nonshim_python_tag): Python candidate $candidate does not resolve to an executable; refusing to guess an interpreter." >&2
    return 1
  fi
  printf '%s' "$start"
}

resolve_nonshim_python() {
  local candidate="${1:-/usr/bin/python3}"
  local ownership="${2:-root-owned}"
  local start="" out="" hit="" ok="" links="" resolved="" reason=""
  local attempt="" probe_rc="" last_error="the probe was never reached"

  start="$(_nonshim_python_prepare "$candidate" "$ownership")" || return 1

  # Decided ONCE, here, before a single probe has executed. Asking after the
  # candidate has run reads whatever the candidate left behind: the previous
  # form ran this check after the exec, so a candidate could change what the
  # check would see about itself (review of hstack#1611).
  # Status 2 is a DEGRADATION -- the skip question could not be answered -- and
  # is recorded rather than folded into the ordinary "confirmation required".
  # The resolution itself is NOT failed by it: confirming by re-execution is
  # the STRONGER check, so falling back to it is always a safe answer, and
  # failing here would refuse to resolve an interpreter on a host with an odd
  # `dirname`. What was wrong is that the fact reached no further than stderr,
  # so a caller could not tell a degraded run from a fast one (review round 7
  # of hstack#1611).
  local skip_confirm=1 skip_rc=0 degraded=""
  _nonshim_python_confirm_can_be_skipped "$start" "$ownership" || skip_rc=$?
  if [[ "$skip_rc" -eq 0 ]]; then
    skip_confirm=0
  elif [[ "$skip_rc" -eq 2 ]]; then
    degraded="the skip check could not run (see the WARN above); the reported interpreter was confirmed by re-execution instead"
  fi

  # A misdispatched attempt execs git, which cannot emit the marker, so the
  # validation below rejects it and the next attempt tries again. Ten attempts
  # against a per-spawn misdispatch rate under 5% leave a negligible residual.
  #
  # A probe counts as good only when it BOTH emitted the marker AND exited 0. A
  # candidate that prints the marker and then fails is not a misdispatch, it is
  # a broken interpreter, and accepting it would turn a detected failure into a
  # usable-looking answer whose every later call fails.
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if out="$(_nonshim_python_probe_run "$start")"; then probe_rc=0; else probe_rc=$?; fi
    hit="$(_nonshim_python_marker_line "$out")"
    if [[ -z "$hit" || "$probe_rc" != "0" ]]; then
      last_error="$(_nonshim_python_note_failure "$attempt" "$start $(_nonshim_python_probe_fault "$probe_rc" "$hit"); output: ${out:-<empty>}")"
      continue
    fi
    read -r ok links resolved <<< "$hit"
    reason="$(_nonshim_python_reject_reason "$resolved" "$links" "$ownership")"
    if [[ -n "$reason" ]]; then
      last_error="$(_nonshim_python_note_failure "$attempt" "$reason")"
      continue
    fi
    # Confirm the resolved path is really an interpreter rather than a name the
    # probe merely claimed, using the same neutralised environment. Skipped
    # only where the candidate that produced the name is itself outside the
    # caller's control -- see _nonshim_python_confirm_can_be_skipped, which
    # holds the reasoning and the conditions.
    #
    # The anti-shim guarantee is unaffected either way: it comes from the
    # marker, which a misdispatched git cannot emit, and from st_nlink == 1 on
    # the reported path. Nothing is cached across invocations -- the design
    # hstack#1607 warns against -- so the interpreter is still proven within
    # the invocation that uses it.
    if (( skip_confirm == 0 )); then
      printf '%s\n' "$resolved"
      return 0
    fi
    if out="$(_nonshim_python_probe_run "$resolved")"; then probe_rc=0; else probe_rc=$?; fi
    if [[ "$probe_rc" == "0" && -n "$(_nonshim_python_marker_line "$out")" ]]; then
      # Tied to the ANSWER, not left behind at the point of detection: a WARN
      # emitted mid-check scrolls away, and the caller reads this line beside
      # the interpreter it is about.
      [[ -z "$degraded" ]] || echo "NOTE($_nonshim_python_tag): resolved $resolved, but $degraded" >&2
      printf '%s\n' "$resolved"
      return 0
    fi
    last_error="$(_nonshim_python_note_failure "$attempt" "resolved interpreter $resolved $(_nonshim_python_probe_fault "$probe_rc" "$(_nonshim_python_marker_line "$out")"); output: ${out:-<empty>}")"
  done

  echo "ERROR($_nonshim_python_tag): could not resolve a non-shim Python interpreter from $candidate (mode $ownership). On macOS /usr/bin/python3 is a multiply-linked Xcode tool shim that intermittently execs another tool, so a bad probe is retried; this one never succeeded. Last failure: $last_error${degraded:+ (NOTE: $degraded)}" >&2
  return 1
}
# --- END hstack#1600 non-shim Python resolver ---

if ! RUNNER_MAINTAIN_PYTHON="$(resolve_nonshim_python /usr/bin/python3 root-owned)"; then
  exit 1
fi
readonly RUNNER_MAINTAIN_PYTHON

# Fleet knob: where the self-hosted runner directories live on this host.
# The default is the shared-Mac convention this tooling grew up on; a consumer
# with a different layout overrides via env (never by editing the synced file).
# Normalize the configured root before it reaches any anchored process probe.
# A relative override otherwise misses absolute Runner.Worker argv paths and
# can make a busy runner look idle immediately before a destructive unload.
# The root itself comes from the ONE shared resolver the whole runner family
# sources, never a local read: a root parameterized in a single member
# split-brains the pool (hstack#1502 review / hstack#1503). Sourcing that file
# defines functions only — no identity resolution, no .hstack.yaml read — so a
# launchd-started maintain with no checkout context is fine.
# shellcheck source=host_ci_config.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/host_ci_config.sh"
if ! resolve_runner_pool_root; then
  printf 'runner-maintain: cannot resolve the runner-pool root (see host_ci_config diagnostics above)\n' >&2
  exit 2
fi
raw_runners_root="$RUNNERS_ROOT"
if ! RUNNERS_ROOT="$("$RUNNER_MAINTAIN_PYTHON" -I - "$raw_runners_root" <<'PY'
import os
import sys

print(os.path.realpath(sys.argv[1]))
PY
)" || [[ -z "$RUNNERS_ROOT" ]]; then
  printf 'runner-maintain: failed to resolve the runner-pool root %q to an absolute path\n' \
    "$raw_runners_root" >&2
  exit 2
fi
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PERSISTENCE_TOOL="$SCRIPT_DIR/runner_launchagent.py"
KILL_BIN="/bin/kill"
readonly KILL_BIN
PGREP_BIN="/usr/bin/pgrep"
readonly PGREP_BIN
LSOF_BIN="/usr/sbin/lsof"
readonly LSOF_BIN

# Read one embedded Python program from stdin (a top-level here-document) into
# the named global, then mark it readonly. The longest probes live outside the
# functions that run them, which feed the text back to the interpreter on stdin
# exactly as an inline here-document would. ``read -d ''`` stops at EOF with
# status 1 by design, so success is judged by content: an empty program would
# make python3 run nothing and exit 0, which every caller would read as a
# passed check, so it fails loud instead.
load_embedded_program() {
  local name="$1"
  IFS= read -r -d '' "$name" || [[ -n "${!name}" ]] || {
    printf 'runner-maintain: embedded program %s is empty; refusing to run a no-op check\n' "$name" >&2
    exit 2
  }
  readonly "$name"
}

usage() { grep '^#' "$0" | sed 's/^# \{0,1\}//' | sed -n '3,25p'; exit 2; }

[[ $# -ge 2 ]] || usage
runner_name="$1"
action="$2"
shift 2

# The runner argument identifies ONE direct child of RUNNERS_ROOT.  Without
# this check, ../outside (or an absolute path) escapes the managed fleet and
# gives this privileged maintenance wrapper authority over an arbitrary
# directory.  The resolved-parent proof also rejects a direct-child symlink
# whose target lives outside RUNNERS_ROOT.
case "$runner_name" in
  ''|.|..|*/*)
    printf 'runner-maintain: runner name must identify one direct child of %s, got %q\n' \
      "$RUNNERS_ROOT" "$runner_name" >&2
    exit 2
    ;;
esac
requested_runner_dir="$RUNNERS_ROOT/$runner_name"
if ! runner_dir="$("$RUNNER_MAINTAIN_PYTHON" -I - "$RUNNERS_ROOT" "$requested_runner_dir" <<'PY'
import os
import sys

root = os.path.realpath(sys.argv[1])
runner = os.path.realpath(sys.argv[2])
if os.path.dirname(runner) != root:
    print(
        f"runner-maintain: resolved runner path {runner} escapes managed root {root}",
        file=sys.stderr,
    )
    sys.exit(1)
print(runner)
PY
)"; then
  exit 2
fi
if [[ -d "$runner_dir" ]]; then
  if ! runner_process_roots="$("$RUNNER_MAINTAIN_PYTHON" -I - "$RUNNERS_ROOT" "$runner_dir" <<'PY'
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
runner = Path(sys.argv[2])
roots = {runner}
try:
    entries = list(os.scandir(root))
except OSError as exc:
    print(
        f"runner-maintain: failed to scan {root} for aliases of {runner}: {exc}",
        file=sys.stderr,
    )
    sys.exit(1)
for entry in entries:
    try:
        if not entry.is_dir(follow_symlinks=True):
            continue
        resolved = Path(entry.path).resolve(strict=True)
    except OSError as exc:
        print(
            f"runner-maintain: failed to inspect possible runner alias {entry.path}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    if resolved == runner:
        roots.add(Path(entry.path))

for process_root in sorted(roots):
    rendered = str(process_root)
    if "\n" in rendered:
        print(
            f"runner-maintain: runner process root contains an unsupported newline: {rendered!r}",
            file=sys.stderr,
        )
        sys.exit(1)
    print(rendered)
PY
)"; then
    exit 2
  fi
else
  # Preserve the established unknown-runner diagnostic below; process aliases
  # are irrelevant when the selected canonical directory does not exist.
  runner_process_roots="$runner_dir"
fi

timeout_s=3600
verify_timeout_s=90
while [[ $# -gt 0 ]]; do
  case "$1" in
    --timeout) timeout_s="${2:?--timeout needs a value}"; shift 2 ;;
    --verify-timeout) verify_timeout_s="${2:?--verify-timeout needs a value}"; shift 2 ;;
    *) echo "runner-maintain: unknown arg '$1'" >&2; usage ;;
  esac
done

case "$timeout_s" in
  ''|*[!0-9]*)
    echo "runner-maintain: --timeout must be a non-negative integer" >&2
    exit 2
    ;;
esac
case "$verify_timeout_s" in
  ''|*[!0-9]*)
    echo "runner-maintain: --verify-timeout must be a non-negative integer" >&2
    exit 2
    ;;
esac
# Bash arithmetic treats a leading zero as octal. Normalize validated digit
# strings textually so values such as 010 and 08 mean decimal ten and eight;
# the latter must never disable the timeout through an arithmetic parse error.
timeout_s="$(printf '%s\n' "$timeout_s" | sed 's/^0*//; s/^$/0/')"
verify_timeout_s="$(printf '%s\n' "$verify_timeout_s" | sed 's/^0*//; s/^$/0/')"

if [[ ! -d "$runner_dir" ]]; then
  echo "runner-maintain: no such runner dir: $runner_dir" >&2
  echo "known runners (dirs under $RUNNERS_ROOT with a runner config):" >&2
  # A runner dir is identified by its .runner registration file — no naming
  # convention assumed (fleets name burst/base pools differently). A scan
  # failure (unreadable or missing RUNNERS_ROOT) must name its cause, never
  # present an empty known-runner list as if the fleet were empty.
  known_list="$(mktemp)"
  find_err="$(mktemp)"
  set +e
  find "$RUNNERS_ROOT" -maxdepth 2 -mindepth 2 -name '.runner' >"$known_list" 2>"$find_err"
  find_rc=$?
  set -e
  if [[ "$find_rc" -ne 0 ]]; then
    echo "runner-maintain: failed to scan $RUNNERS_ROOT for known runners (find rc=$find_rc):" >&2
    sed 's/^/find stderr: /' "$find_err" >&2
  fi
  while IFS= read -r _cfg; do basename "$(dirname "$_cfg")"; done <"$known_list" >&2
  rm -f "$known_list" "$find_err"
  exit 1
fi
case "$action" in stop|start|restart|kickstart|canary-relaunch) ;; *) echo "runner-maintain: unknown action '$action'" >&2; usage ;; esac

# Serialize every maintenance operation for this runner.  The safety probes
# and the launchd mutation must be one critical section: otherwise an
# overlapping kickstart can replace a quiesced Listener and acquire a Worker
# after a stop's last probe but before its svc.sh/launchctl mutation.
maintenance_lock_dir="$runner_dir/.hstack-runner-maintain.lock"
maintenance_lock_err="$(mktemp)"
set +e
mkdir "$maintenance_lock_dir" 2>"$maintenance_lock_err"
maintenance_lock_rc=$?
set -e
if [[ "$maintenance_lock_rc" -ne 0 ]]; then
  printf 'runner-maintain: %s REFUSED — failed to acquire maintenance lock %s (mkdir rc=%s). Another maintenance operation may hold it, or the lock may be stale; inspect the filesystem cause before retrying.\n' \
    "$action" "$maintenance_lock_dir" "$maintenance_lock_rc" >&2
  sed 's/^/mkdir stderr: /' "$maintenance_lock_err" >&2
  rm -f "$maintenance_lock_err"
  exit 1
fi
rm -f "$maintenance_lock_err"
release_maintenance_lock() {
  local release_err release_rc
  if [[ -n "${maintenance_lock_dir:-}" && -d "$maintenance_lock_dir" ]]; then
    if ! release_err="$(mktemp)"; then
      printf 'runner-maintain: FAILED to allocate diagnostics while releasing maintenance lock %s; remove it only after proving no maintenance process is active.\n' \
        "$maintenance_lock_dir" >&2
      return 1
    fi
    set +e
    rmdir "$maintenance_lock_dir" 2>"$release_err"
    release_rc=$?
    set -e
    if [[ "$release_rc" -ne 0 ]]; then
      printf 'runner-maintain: FAILED to release maintenance lock %s (rmdir rc=%s); remove it only after proving no maintenance process is active.\n' \
        "$maintenance_lock_dir" "$release_rc" >&2
      sed 's/^/rmdir stderr: /' "$release_err" >&2
      rm -f "$release_err"
      return 1
    fi
    rm -f "$release_err"
  fi
  return 0
}
# Install an immediate cleanup before any later probe can fail.  The richer
# EXIT handler below replaces this after Listener recovery helpers exist.
trap release_maintenance_lock EXIT

# pgrep -f patterns are EREs: a runner dir containing regex metacharacters
# (e.g. "runner[1]") must match itself literally, or the pattern selects a
# SIBLING's processes ("runner1") and the stop path would terminate the wrong
# Listener while reporting the target stopped.
runner_dir_re=""
while IFS= read -r runner_process_root; do
  [[ -n "$runner_process_root" ]] || continue
  escaped_process_root="$(printf '%s' "$runner_process_root" | sed 's/[][\.()*+?{}|^$]/\\&/g')"
  if [[ -z "$runner_dir_re" ]]; then
    runner_dir_re="$escaped_process_root"
  else
    runner_dir_re="$runner_dir_re|$escaped_process_root"
  fi
done <<<"$runner_process_roots"
[[ -n "$runner_dir_re" ]] || {
  printf 'runner-maintain: failed to derive process roots for %s\n' "$runner_dir" >&2
  exit 2
}
runner_dir_re="(${runner_dir_re})"
canonical_runner_dir_re="$(printf '%s' "$runner_dir" | sed 's/[][\.()*+?{}|^$]/\\&/g')"
runners_root_re="$(printf '%s' "$RUNNERS_ROOT" | sed 's/[][\.()*+?{}|^$]/\\&/g')"

# single_matching_pid's helpers run inside its call and share its locals
# (exact_file, out_file, broad_file, lsof_file, candidate_pid, ...) through
# bash's dynamic scoping, so every temp file stays owned by that one call.
single_matching_pid_exact_argv() {
  exact_file="$(mktemp)"
  out_file="$(mktemp)"
  err_file="$(mktemp)"
  set +e
  "$PGREP_BIN" -f "$pattern" >"$exact_file" 2>"$err_file"
  rc=$?
  set -e

  case "$rc" in
    0) ;;
    1)
      # No matching process is an ordinary idle/stopped state.
      : >"$exact_file"
      ;;
    *)
      echo "runner-maintain: failed to inspect ${description} process for $runner_name (pgrep rc=$rc)." >&2
      sed 's/^/pgrep stderr: /' "$err_file" >&2
      rm -f "$exact_file" "$out_file" "$err_file"
      exit 1
      ;;
  esac

  match_count="$(wc -l < "$exact_file" | tr -d '[:space:]')"
  if [[ "$match_count" -gt 1 ]]; then
    printf 'runner-maintain: %s REFUSED — found %s matching %s processes for %s; refusing ambiguous process ownership:\n' \
      "$action" "$match_count" "$description" "$runner_name" >&2
    sed 's/^/matching pid: /' "$exact_file" >&2
    rm -f "$exact_file" "$out_file" "$err_file"
    exit 1
  fi
}

single_matching_pid_pool_argv() {
  broad_file="$(mktemp)"
  broad_err="$(mktemp)"
  process_name_re="$(printf '%s' "$description" | sed 's/[][\.()*+?{}|^$]/\\&/g')"
  set +e
  "$PGREP_BIN" -f "^${runners_root_re}/[^/]+/bin[^/]*/${process_name_re}( |$)" \
    >"$broad_file" 2>"$broad_err"
  broad_rc=$?
  set -e
  case "$broad_rc" in
    0) ;;
    1) : >"$broad_file" ;;
    *)
      printf 'runner-maintain: failed to inspect pool-wide %s processes under %s (pgrep rc=%s).\n' \
        "$description" "$RUNNERS_ROOT" "$broad_rc" >&2
      sed 's/^/pgrep stderr: /' "$broad_err" >&2
      rm -f "$exact_file" "$out_file" "$err_file" "$broad_file" "$broad_err"
      exit 1
      ;;
  esac
}

single_matching_pid_liveness() {
  # ``kill -0`` alone cannot distinguish ESRCH (the pgrep result exited)
  # from EPERM (the process is still live under another uid).  Resolve the
  # errno explicitly: only ESRCH proves that this candidate disappeared.
  # Every other outcome remains a fail-closed ownership ambiguity.
  set +e
  process_probe_output="$("$RUNNER_MAINTAIN_PYTHON" -I - "$candidate_pid" 2>&1 <<'PY'
import os
import sys

pid = int(sys.argv[1])
try:
    os.kill(pid, 0)
except ProcessLookupError:
    raise SystemExit(1)
except PermissionError as exc:
    print(f"process pid {pid} remains live but cannot be signalled (EPERM): {exc}")
    raise SystemExit(2)
except OSError as exc:
    print(f"process pid {pid} liveness probe failed with errno={exc.errno}: {exc}")
    raise SystemExit(3)
raise SystemExit(0)
PY
)"
  process_probe_rc=$?
  set -e
}

single_matching_pid_refuse_candidate() {
  if [[ "$lsof_rc" -eq 1 ]]; then
    if [[ "$process_probe_rc" -eq 0 ]]; then
      process_probe_output="process pid ${candidate_pid} remains live after lsof rc=1"
    elif [[ -z "$process_probe_output" ]]; then
      process_probe_output="process liveness probe exited rc=${process_probe_rc} without diagnostics"
    fi
  fi
  printf 'runner-maintain: failed to authenticate %s pid %s against loaded executable for %s (lsof rc=%s).\n' \
    "$description" "$candidate_pid" "$runner_name" "$lsof_rc" >&2
  sed 's/^/lsof stderr: /' "$lsof_err" >&2
  [[ -z "$process_probe_output" ]] || printf 'process probe: %s\n' "$process_probe_output" >&2
  rm -f "$exact_file" "$out_file" "$err_file" "$broad_file" "$broad_err" "$lsof_file" "$lsof_err"
  exit 1
}

single_matching_pid_authenticate() {
  if [[ ! "$candidate_pid" =~ ^[1-9][0-9]*$ ]]; then
    printf 'runner-maintain: %s process probe returned malformed pid %q; refusing ownership guess.\n' \
      "$description" "$candidate_pid" >&2
    rm -f "$exact_file" "$out_file" "$err_file" "$broad_file" "$broad_err" "$lsof_file" "$lsof_err"
    exit 1
  fi
  : >"$lsof_file"
  : >"$lsof_err"
  process_probe_output=""
  set +e
  "$LSOF_BIN" -a -p "$candidate_pid" -d txt -Fn >"$lsof_file" 2>"$lsof_err"
  lsof_rc=$?
  set -e
  if [[ "$lsof_rc" -eq 0 ]]; then
    if grep -Eq "^n${canonical_runner_dir_re}/bin[^/]*/${process_name_re}$" "$lsof_file"; then
      printf '%s\n' "$candidate_pid" >>"$out_file"
    fi
    return 0
  fi
  if [[ "$lsof_rc" -eq 1 ]]; then
    single_matching_pid_liveness
    if [[ "$process_probe_rc" -eq 1 ]]; then
      # The process exited between pgrep and lsof; it is no longer a
      # mutation target and cannot create a duplicate.
      return 0
    fi
  fi
  single_matching_pid_refuse_candidate
}

single_matching_pid_emit() {
  sort -u "$out_file" -o "$out_file"
  match_count="$(wc -l < "$out_file" | tr -d '[:space:]')"
  if [[ "$match_count" -gt 1 ]]; then
    printf 'runner-maintain: %s REFUSED — found %s matching %s processes for %s; refusing ambiguous process ownership:\n' \
      "$action" "$match_count" "$description" "$runner_name" >&2
    sed 's/^/matching pid: /' "$out_file" >&2
    rm -f "$exact_file" "$out_file" "$err_file" "$broad_file" "$broad_err" "$lsof_file" "$lsof_err"
    exit 1
  fi
  if [[ "$match_count" -eq 1 ]]; then
    sed -n '1p' "$out_file"
  fi
  rm -f "$exact_file" "$out_file" "$err_file" "$broad_file" "$broad_err" "$lsof_file" "$lsof_err"
}

single_matching_pid() {
  local description="$1"
  local pattern="$2"
  local exact_file out_file err_file rc match_count broad_file broad_err broad_rc
  local lsof_file lsof_err lsof_rc candidate_pid process_name_re
  local process_probe_output process_probe_rc

  single_matching_pid_exact_argv

  # argv retains a symlink spelling after that alias is deleted, so the exact
  # roots above cannot enumerate every live process forever. Sweep every
  # direct-child runner argv in the managed pool, then authenticate ownership
  # against the kernel-loaded executable path reported by lsof. The loaded
  # vnode resolves to the canonical runner even when argv names a vanished
  # alias; this catches both a hidden sole process and a duplicate beside the
  # canonical spelling without ever attributing a sibling runner by argv.
  single_matching_pid_pool_argv
  # The exact-argv match is NOT trusted on argv alone: a non-runner process can
  # spoof the runner's Runner.Listener/Worker argv. Fold the exact match into
  # the pool-wide candidate set so it, too, is authenticated against the
  # kernel-loaded executable below; ``out_file`` is built ONLY from pids that
  # pass lsof, so an exact match that fails authentication never survives into
  # the signalled set.
  sort -u "$exact_file" "$broad_file" -o "$broad_file"
  lsof_file="$(mktemp)"
  lsof_err="$(mktemp)"
  while IFS= read -r candidate_pid; do
    [[ -n "$candidate_pid" ]] || continue
    single_matching_pid_authenticate
  done <"$broad_file"
  single_matching_pid_emit
}

# Both patterns are ANCHORED to the process's own invocation: `^` pins the
# runner binary path as argv[0] and `( |$)` closes the token, so a process
# that merely MENTIONS the path in an argument (`tail .../Runner.Listener.log`)
# can never be selected and signalled. Ground truth from the live fleet:
# Listeners run as `<dir>/bin/Runner.Listener run ...` (literal bin/), Workers
# as `<dir>/bin.<version>/Runner.Worker spawnclient ...` (VERSIONED dir after
# a self-update — `bin[^/]*` covers both; a literal bin/ match would read a
# busy self-updated runner as idle).
worker_pid() {
  single_matching_pid "Runner.Worker" "^${runner_dir_re}/bin[^/]*/Runner\\.Worker( |$)"
}

listener_pid() {
  single_matching_pid "Runner.Listener" "^${runner_dir_re}/bin/Runner\\.Listener( |$)"
}

stop_listener_process() {
  local expected_listener remaining

  expected_listener="$quiesced_listener"
  [[ -n "$expected_listener" ]] || {
    echo "runner-maintain: STOP REFUSED — legacy Listener was not quiesced before termination." >&2
    exit 1
  }
  if ! signal_listener TERM "$expected_listener" "legacy STOP"; then
    exit 1
  fi
  # SIGTERM is pending while the Listener is stopped. Resume it so the
  # unmanaged process can consume the termination signal, while launchd is
  # absent and therefore cannot replace it.
  if ! resume_quiesced_listener; then
    exit 1
  fi
  # Graceful SIGTERM handling legitimately takes more than one second; give
  # the process the caller's whole verification budget (a fixed 1s window
  # failed stops that were exiting normally at 2s), with a floor of one
  # probe so --verify-timeout 0 still verifies once.
  legacy_stop_started="$(date +%s)"
  while true; do
    sleep 1
    remaining="$(listener_pid)"
    [[ -z "$remaining" ]] && break
    elapsed=$(( $(date +%s) - legacy_stop_started ))
    if [[ "$elapsed" -ge "$verify_timeout_s" ]]; then
      echo "runner-maintain: legacy STOP signalled Listener pid $expected_listener but $runner_name still has Listener pid $remaining after ${elapsed}s (verify timeout ${verify_timeout_s}s)." >&2
      exit 1
    fi
  done
}

# ── DRAIN: wait until no Runner.Worker is running for this runner ──
start_ts=$(date +%s)
w="$(worker_pid)"
if [[ -n "$w" ]]; then
  job_hint=""
  job_context=""
  diag_dir="$runner_dir/_diag"
  diag_files="$(mktemp)"
  diag_err="$(mktemp)"
  if ! find "$diag_dir" -name 'Worker_*.log' -print0 >"$diag_files" 2>"$diag_err"; then
    diag_detail="$(tr '\n' '; ' <"$diag_err")"
    job_context=", job: unavailable (failed to inspect diagnostics at ${diag_dir}: ${diag_detail:-unknown error})"
  elif [[ ! -s "$diag_files" ]]; then
    job_context=", job: unavailable (no Worker_*.log found under ${diag_dir})"
  else
    set +e
    latest_log="$(xargs -0 ls -t <"$diag_files" 2>>"$diag_err" | sed -n '1p')"
    latest_rc=${PIPESTATUS[0]}
    set -e
    if [[ "$latest_rc" -ne 0 || -z "$latest_log" ]]; then
      diag_detail="$(tr '\n' '; ' <"$diag_err")"
      job_context=", job: unavailable (failed to select latest diagnostic log under ${diag_dir}: ${diag_detail:-unknown error})"
    else
      grep_err="$(mktemp)"
      set +e
      job_hint="$(grep -m1 -o '"jobDisplayName": *"[^"]*"' "$latest_log" 2>"$grep_err" | cut -d'"' -f4)"
      grep_rc=${PIPESTATUS[0]}
      set -e
      if [[ "$grep_rc" -ne 0 && "$grep_rc" -ne 1 ]]; then
        diag_detail="$(tr '\n' '; ' <"$grep_err")"
        job_context=", job: unavailable (failed to read diagnostic log ${latest_log}: ${diag_detail:-unknown error})"
      elif [[ -n "$job_hint" ]]; then
        job_context=", job: $job_hint"
      else
        job_context=", job: unavailable (no jobDisplayName found in ${latest_log})"
      fi
      rm -f "$grep_err"
    fi
  fi
  rm -f "$diag_files" "$diag_err"
  echo "runner-maintain: $runner_name is BUSY (Worker pid $w${job_context}) — draining (timeout ${timeout_s}s)..."
fi
while true; do
  w="$(worker_pid)"
  [[ -z "$w" ]] && break
  elapsed=$(( $(date +%s) - start_ts ))
  if [[ "$elapsed" -ge "$timeout_s" ]]; then
    echo "runner-maintain: DRAIN TIMEOUT after ${elapsed}s — $runner_name still runs Worker pid $w." >&2
    echo "This runner may be wedged. Refusing to kill a live job automatically:" >&2
    echo "investigate the job, or re-run with a larger --timeout, or escalate to the operator to authorize a hard kill." >&2
    exit 1
  fi
  sleep 10
done
echo "runner-maintain: $runner_name is idle — proceeding with '$action'."

# ── ACT ──
svc="$runner_dir/svc.sh"
service_file="$runner_dir/.service"
plist=""
label=""

# Sets the caller's agent_name/agent_rc from <runner_dir>/.runner.
runner_label_candidates_read_agent_name() {
  set +e
  agent_name="$("$RUNNER_MAINTAIN_PYTHON" -I - "$runner_dir/.runner" <<'PY'
import json
import sys

path = sys.argv[1]
try:
    with open(path, encoding="utf-8-sig") as handle:
        agent_name = json.load(handle).get("agentName")
    if not isinstance(agent_name, str) or not agent_name.strip():
        raise ValueError("missing non-empty string agentName")
    print(agent_name)
except Exception as exc:
    print(
        f"runner-maintain: failed to read agentName from {path}: {exc!r}",
        file=sys.stderr,
    )
    sys.exit(1)
PY
)"
  agent_rc=$?
  set -e
}

runner_label_candidates() {
  local runner_base agent_name agent_rc service_agent_name
  runner_base="$(basename "$runner_dir")"
  printf '%s\n' "$runner_base"
  # The AUTHORITATIVE label source is the runner's own registration: svc.sh
  # names the LaunchAgent actions.runner.<org-repo>.<agentName>.plist, and
  # agentName lives in <runner_dir>/.runner (written by config.sh WITH a UTF-8
  # BOM — decode utf-8-sig or the first key fails to parse). This replaces the
  # donor fleet's dir-name→label naming convention with the value GitHub
  # actually registered, so any fleet's naming scheme resolves correctly.
  # Because it is authoritative, a .runner that EXISTS but cannot be read is
  # fatal: silently degrading to basename-only discovery could bind to the
  # wrong LaunchAgent (or none) for a runner whose registered name differs.
  if [[ -f "$runner_dir/.runner" ]]; then
    runner_label_candidates_read_agent_name
    if [[ "$agent_rc" -ne 0 ]]; then
      printf 'runner-maintain: cannot resolve label candidates for %s — registration file %s/.runner is unreadable or invalid; refusing basename-only discovery that could bind the wrong LaunchAgent.\n' \
        "$runner_name" "$runner_dir" >&2
      return 1
    fi
    if [[ -n "$agent_name" ]]; then
      [[ "$agent_name" == "$runner_base" ]] || printf '%s\n' "$agent_name"
      # GitHub's macOS svc.sh normalizes spaces in agentName to underscores
      # when it builds the LaunchAgent filename.  Keep the registered value
      # authoritative, but ALWAYS derive its on-disk service-name form — even
      # when agentName equals the directory basename. A basename with spaces
      # still maps to an underscore plist name.
      service_agent_name="${agent_name// /_}"
      if [[ "$service_agent_name" != "$agent_name" && \
            "$service_agent_name" != "$runner_base" ]]; then
        printf '%s\n' "$service_agent_name"
      fi
    fi
  fi
}

# refresh_service_metadata's helpers share its locals (all_search_results,
# owned_search_results, candidate_plist, ...) through bash's dynamic scoping.
refresh_service_metadata_scan() {
  all_search_results="$(mktemp)"
  # A newly registered account can legitimately have no LaunchAgents
  # directory yet; svc.sh install creates it.  Other filesystem shapes or
  # scan failures remain fatal because they make ownership unknowable.
  if [[ -e "$HOME/Library/LaunchAgents" && ! -d "$HOME/Library/LaunchAgents" ]]; then
    printf 'runner-maintain: failed to inspect LaunchAgents for %s — %s exists but is not a directory.\n' \
      "$runner_name" "$HOME/Library/LaunchAgents" >&2
    rm -f "$all_search_results"
    exit 1
  fi
  if [[ -d "$HOME/Library/LaunchAgents" ]]; then
    search_errors="$(mktemp)"
    set +e
    find "$HOME/Library/LaunchAgents" -maxdepth 1 -name '*.plist' -print \
      >"$all_search_results" 2>"$search_errors"
    find_rc=$?
    set -e
    if [[ "$find_rc" -ne 0 ]]; then
      printf 'runner-maintain: failed to inspect LaunchAgents for %s while resolving its verified WorkingDirectory owner (find rc=%s).\n' \
        "$runner_name" "$find_rc" >&2
      sed 's/^/find stderr: /' "$search_errors" >&2
      rm -f "$search_errors" "$all_search_results"
      exit 1
    fi
    rm -f "$search_errors"
  fi
  sort -u "$all_search_results" -o "$all_search_results"
}

# The two candidate outcomes that end discovery: rc=5 and every unknown rc.
refresh_service_metadata_refuse_candidate() {
  if [[ "$verify_rc" -eq 5 ]]; then
    # 5 = the operator skip list DECLARES this label skippable while the
    # launchd/kernel checks observed the job reaching this runner root. A
    # declaration is an observation-failure fallback, not an override, so
    # neither side is allowed to win silently (hstack#1542). Blocking is the
    # point: skipping the plist here would skip a real owner and let
    # svc.sh install add a duplicate service. The operator resolves it by
    # editing the skip list, so a re-run alone will not clear it.
    printf 'runner-maintain: LaunchAgent %s is declared skippable by the operator skip list, but the declaration no longer holds for %s — it was observed to reach the runner root, its plist is gone, or the file no longer carries the declared label. Refusing to skip a plist that may own this runner; edit the skip list to resolve the contradiction (the verifier names the file, the line, the observed state and the declared state below).\n' \
      "$candidate_plist" "$runner_name" >&2
  else
    printf 'runner-maintain: failed to verify LaunchAgent candidate %s for %s (verify-identity rc=%s; only a proven-foreign rc=3, an inert rc=4 or an out-of-scope rc=6 may be skipped).\n' \
      "$candidate_plist" "$runner_name" "$verify_rc" >&2
  fi
  sed 's/^/verify-identity stderr: /' "$identity_err" >&2
  rm -f "$identity_err" "$all_search_results" "$owned_search_results"
  exit 1
}

refresh_service_metadata_classify() {
  identity_err="$(mktemp)"
  set +e
  "$RUNNER_MAINTAIN_PYTHON" -I "$PERSISTENCE_TOOL" verify-identity \
    --plist "$candidate_plist" --runner-root "$runner_dir" \
    >/dev/null 2>"$identity_err"
  verify_rc=$?
  set -e
  case "$verify_rc" in
    0) printf '%s\n' "$candidate_plist" >>"$owned_search_results" ;;
    # A skip is a policy decision, so it is reported rather than silent: the
    # verifier names WHY the plist was skipped, including the operator skip
    # list and the line that declared it when a declaration is what spared
    # the agent.
    3) sed 's/^/verify-identity skipped: /' "$identity_err" >&2 ;;
    # 6 = OUT OF SCOPE: the plist neither carries an actions.runner.* Label
    # nor mentions a runner root or runsvc.sh anywhere, so it is not a
    # plausible runner service (hstack#1537, operator-decided option 3).
    # That is a scope decision, not a foreignness proof, and it is reported
    # under its own prefix so the two are never confused.
    6) sed 's/^/verify-identity out of scope: /' "$identity_err" >&2 ;;
    # 4 = readable but launchd can never load it (no Label), so it manages
    # nothing and is equally safe to skip; see
    # runner_launchagent.RunnerLaunchAgentInertError (hstack#1536). Unlike a
    # foreign plist this one is a file somebody should FIX, and the skip used
    # to consume its diagnostic and delete it, so the host looked clean while
    # an unloadable agent sat in ~/Library/LaunchAgents. Warn, do not block.
    4)
      printf 'runner-maintain: skipping INERT LaunchAgent %s while scanning for %s — it parses but launchd can never load it, so it manages no runner. Maintenance continues; the file itself is worth fixing or removing.\n' \
        "$candidate_plist" "$runner_name" >&2
      sed 's/^/verify-identity stderr: /' "$identity_err" >&2
      ;;
    *) refresh_service_metadata_refuse_candidate ;;
  esac
  rm -f "$identity_err"
}

refresh_service_metadata_select_owned() {
  match_count="$(wc -l < "$owned_search_results" | tr -d '[:space:]')"
  if [[ "$match_count" -gt 1 ]]; then
    printf 'runner-maintain: verified WorkingDirectory discovery matched multiple LaunchAgents for %s; refusing ambiguous service ownership:\n' \
      "$runner_name" >&2
    sed 's/^/LaunchAgent candidate: /' "$owned_search_results" >&2
    rm -f "$all_search_results" "$owned_search_results"
    exit 1
  fi
  plist="$(sed -n '1p' "$owned_search_results")"
  rm -f "$all_search_results" "$owned_search_results"
}

refresh_service_metadata_discover() {
  # A present .runner remains authoritative registration metadata. Validate
  # it before discovery so an unreadable/malformed registration never
  # silently degrades into filesystem-only ownership selection.
  if ! runner_label_candidates >/dev/null; then
    exit 1
  fi
  refresh_service_metadata_scan
  # Resolve ownership before declaring ambiguity, discarding only the
  # verifier's proven-foreign rc=3 and failing closed on every malformed,
  # unreadable, or unscoped candidate under the approved option-A contract.
  [[ -x "$PERSISTENCE_TOOL" ]] || {
    echo "runner-maintain: persistence helper is missing or not executable: $PERSISTENCE_TOOL" >&2
    rm -f "$all_search_results"
    exit 1
  }
  owned_search_results="$(mktemp)"
  exec 3<"$all_search_results"
  while IFS= read -r candidate_plist <&3; do
    [[ -n "$candidate_plist" ]] || continue
    refresh_service_metadata_classify
  done
  exec 3<&-
  refresh_service_metadata_select_owned
}

refresh_service_metadata_verify_label() {
  [[ -x "$PERSISTENCE_TOOL" ]] || {
    echo "runner-maintain: persistence helper is missing or not executable: $PERSISTENCE_TOOL" >&2
    exit 1
  }
  if ! identity_output="$("$RUNNER_MAINTAIN_PYTHON" -I "$PERSISTENCE_TOOL" verify-identity \
    --plist "$plist" --runner-root "$runner_dir")"; then
    echo "runner-maintain: refusing foreign or malformed LaunchAgent plist for $runner_name: $plist" >&2
    exit 1
  fi
  # The launchd domain is addressed by the plist's INTERNAL Label — the one
  # verify-identity just validated — not by the filename: a renamed plist
  # file would otherwise probe a nonexistent label, read as "unloaded", and
  # route a managed Listener down the legacy signal path.
  label="${identity_output#runner-launchagent: }"
  label="${label%% verified runner identity at *}"
  if [[ -z "$label" || "$label" == "$identity_output" ]]; then
    printf 'runner-maintain: persistence helper returned an invalid verified identity for LaunchAgent plist %s and %s: %s\n' \
      "$plist" "$runner_name" "$identity_output" >&2
    exit 1
  fi
}

refresh_service_metadata() {
  local identity_output service_plist search_errors find_rc match_count
  local all_search_results owned_search_results candidate_plist identity_err verify_rc

  plist=""
  label=""
  if [[ -f "$service_file" ]]; then
    service_plist="$(tr -d '\r\n' < "$service_file")"
    if [[ -n "$service_plist" && -f "$service_plist" ]]; then
      plist="$service_plist"
    fi
  fi
  # Prefer .service above. When it is absent, filenames are not an ownership
  # proof and cannot even be used as a complete candidate filter: GitHub's
  # service generator truncates long names and appends a random suffix. Scan
  # every plist and select only the one whose verified WorkingDirectory owns
  # this exact canonical runner root.
  if [[ -z "$plist" ]]; then
    refresh_service_metadata_discover
  fi
  if [[ -n "$plist" ]]; then
    refresh_service_metadata_verify_label
  fi
  return 0
}

refresh_service_metadata

# The launchctl-snapshot identity verifier run by verify_loaded_launchagent_snapshot.
load_embedded_program SNAPSHOT_IDENTITY_PY <<'PY'
import sys
from pathlib import Path

snapshot = Path(sys.argv[1])
runner_root = Path(sys.argv[2]).resolve(strict=True)
require_keepalive = sys.argv[3] == "1"
allow_unrelated = sys.argv[4] == "1"
managed_root = Path(sys.argv[5]).resolve(strict=True)
keys = ("program", "working directory")
values = {key: [] for key in keys}
properties: list[str] = []

try:
    lines = snapshot.read_text(encoding="utf-8").splitlines()
except (OSError, UnicodeError) as exc:
    raise SystemExit(f"cannot read launchctl service snapshot {snapshot}: {exc}") from exc

for raw_line in lines:
    line = raw_line.strip()
    properties_prefix = "properties ="
    if line == properties_prefix or line.startswith(f"{properties_prefix} "):
        properties.extend(
            item.strip().lower()
            for item in line[len(properties_prefix) :].split("|")
            if item.strip()
        )
    for key in keys:
        prefix = f"{key} ="
        if line == prefix or line.startswith(f"{prefix} "):
            values[key].append(line[len(prefix) :].strip())


def canonical_field(key: str) -> Path:
    observed = values[key]
    if len(observed) != 1 or not observed[0]:
        raise SystemExit(
            f"launchctl snapshot must contain exactly one non-empty {key!r} field; "
            f"observed {observed!r}"
        )
    value = observed[0]
    if value[0] in {'"', "'"}:
        if len(value) < 2 or value[-1] != value[0]:
            raise SystemExit(f"launchctl snapshot has malformed quoted {key}: {value!r}")
        value = value[1:-1]
    path = Path(value)
    if not path.is_absolute():
        raise SystemExit(f"launchctl snapshot has non-absolute {key}: {value!r}")
    try:
        return path.resolve(strict=True)
    except OSError as exc:
        raise SystemExit(
            f"launchctl snapshot {key} cannot be resolved: {value!r}: {exc}"
        ) from exc


def job_arguments(snapshot_lines: list[str]) -> list[str]:
    """Return the entries of the job's `arguments = { ... }` block."""

    collected: list[str] = []
    inside = False
    for raw_line in snapshot_lines:
        line = raw_line.strip()
        if not inside:
            inside = line == "arguments = {"
        elif line == "}":
            return collected
        else:
            collected.append(line)
    return collected


# The user launchd domain contains many non-runner services. For an
# unselected label, skip only a job whose program, arguments and working
# directory neither name nor resolve into the canonical managed pool and that
# is not shaped like a runner service. Ownership is judged from those three
# fields ONLY: a non-runner job (e.g. a CI heartbeat) may keep its stdout/stderr
# logs or environment values under the runner root without running a runner,
# so scanning the whole snapshot refused restarts over a log path. Resolving
# the observed fields catches an out-of-pool symlink alias whose raw spelling
# does not contain the managed root; scanning the arguments also catches a
# custom wrapper whose ProgramArguments name the runner.
if allow_unrelated:
    values["arguments"] = job_arguments(lines)
    snapshot_text = "\n".join(
        value for observed_values in values.values() for value in observed_values
    )

    def snapshot_references_managed_path(text: str, root: Path) -> bool:
        """Match the managed root as a path component, never a prefix."""

        needle = str(root)
        offset = 0
        before_delimiters = " \t\r\n=\"'([{|"
        after_delimiters = "/ \t\r\n\"')]}|,;"
        while True:
            index = text.find(needle, offset)
            if index < 0:
                return False
            end = index + len(needle)
            before_ok = index == 0 or text[index - 1] in before_delimiters
            after_ok = end == len(text) or text[end] in after_delimiters
            if before_ok and after_ok:
                return True
            offset = index + 1

    references_managed_root = snapshot_references_managed_path(
        snapshot_text, managed_root
    )
    runner_shaped = False
    for observed_values in values.values():
        for raw_value in observed_values:
            value = raw_value
            if value and value[0] in {'"', "'"} and len(value) >= 2 and value[-1] == value[0]:
                value = value[1:-1]
            path = Path(value)
            runner_shaped = runner_shaped or path.name == "runsvc.sh"
            if not path.is_absolute():
                continue
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            if resolved == managed_root or managed_root in resolved.parents:
                references_managed_root = True
    if not references_managed_root and not runner_shaped:
        sys.exit(5)


program = canonical_field("program")
working_directory = canonical_field("working directory")
expected_program = (runner_root / "runsvc.sh").resolve(strict=True)
if program != expected_program or working_directory != runner_root:
    if working_directory != runner_root:
        try:
            foreign_program = (working_directory / "runsvc.sh").resolve(strict=True)
        except OSError as exc:
            raise SystemExit(
                "retained launchd service has an unverifiable foreign working directory: "
                f"working_directory={working_directory}: {exc}"
            ) from exc
        if program == foreign_program and program != expected_program:
            print(
                "retained launchd service is proven foreign: "
                f"program={program}, working_directory={working_directory}",
                file=sys.stderr,
            )
            sys.exit(3)
        # program == foreign_program == expected_program means the foreign
        # WorkingDirectory's runsvc.sh symlinks back to THIS runner's executable,
        # so the service actually runs this runner: ambiguous ownership, not
        # proven foreign. Fall through to the exit-2 path below rather than emit
        # the skippable exit-3, matching runner_launchagent.py's _service_identity
        # (hstack#1457): assert_no_other_loaded_runner_owner skips only exit 3, so
        # an exit-3 here would let the missing-metadata install create a duplicate
        # service over a live second owner.
    print(
        "retained launchd service identity is ambiguous for selected runner: "
        f"program={program}, expected_program={expected_program}, "
        f"working_directory={working_directory}, expected_working_directory={runner_root}",
        file=sys.stderr,
    )
    sys.exit(2)
if require_keepalive and "keepalive" not in properties:
    print(
        "retained launchd service is not persistent: "
        f"properties={properties!r}, expected keepalive",
        file=sys.stderr,
    )
    sys.exit(4)
PY

verify_loaded_launchagent_snapshot() {
  local snapshot_file="$1"
  local require_keepalive="${2:-0}"
  local allow_unrelated="${3:-0}"

  "$RUNNER_MAINTAIN_PYTHON" -I - "$snapshot_file" "$runner_dir" "$require_keepalive" "$allow_unrelated" "$RUNNERS_ROOT" <<<"$SNAPSHOT_IDENTITY_PY"
}

# A failed ``launchctl print`` of the selected label is ``unloaded`` ONLY when
# launchd answers that the service is absent; any other failure is fatal.
# Returns 0 (absent) with the caller's output_file/err_file removed.
launchagent_loaded_absent_or_die() {
  # Absent-service answers ONLY. Deliberately NOT a bare 'not found': that
  # would also classify unrelated failures such as 'launchctl: command not
  # found' (rc 127) as an unloaded service and feed a false state into
  # maintenance decisions; those fall through to the loud fatal branch.
  if grep -Eiq 'could not find service|service.*not found|no such process' "$err_file"; then
    rm -f "$output_file" "$err_file"
    return 0
  fi
  printf 'runner-maintain: failed to inspect LaunchAgent %s for %s (launchctl print rc=%s).\n' \
    "$label" "$runner_name" "$rc" >&2
  sed 's/^/launchctl stderr: /' "$err_file" >&2
  rm -f "$output_file" "$err_file"
  exit 1
}

launchagent_loaded() {
  local err_file output_file rc

  if [[ -z "$label" ]]; then
    # A registered runner with missing .service/plist metadata may still have
    # an already-loaded launchd job (notably with KeepAlive=false and no live
    # Listener).  Empty metadata is therefore UNKNOWN, never proof of an
    # unloaded service.  Legacy unmanaged runners remain supported only when
    # no .runner registration exists.
    if [[ -f "$runner_dir/.runner" ]]; then
      printf 'runner-maintain: cannot prove LaunchAgent unloaded for registered runner %s — no trusted service label could be resolved from .service or LaunchAgents.\n' \
        "$runner_name" >&2
      exit 1
    fi
    return 1
  fi
  output_file="$(mktemp)"
  err_file="$(mktemp)"
  set +e
  launchctl print "gui/$(id -u)/$label" >"$output_file" 2>"$err_file"
  rc=$?
  set -e
  if [[ "$rc" -eq 0 ]]; then
    if ! verify_loaded_launchagent_snapshot "$output_file"; then
      printf 'runner-maintain: loaded LaunchAgent identity mismatch for label %s and selected runner %s; refusing lifecycle mutation.\n' \
        "$label" "$runner_dir" >&2
      rm -f "$output_file" "$err_file"
      exit 1
    fi
    rm -f "$output_file" "$err_file"
    return 0
  fi
  launchagent_loaded_absent_or_die
  return 1
}

# Snapshot the selected label into the caller's output_file, or die naming it.
loaded_launchagent_persistence_snapshot() {
  output_file="$(mktemp)"
  err_file="$(mktemp)"
  set +e
  launchctl print "gui/$(id -u)/$label" >"$output_file" 2>"$err_file"
  rc=$?
  set -e
  if [[ "$rc" -ne 0 ]]; then
    printf 'runner-maintain: failed to inspect retained persistence for LaunchAgent %s and %s (launchctl print rc=%s).\n' \
      "$label" "$runner_name" "$rc" >&2
    sed 's/^/launchctl stderr: /' "$err_file" >&2
    rm -f "$output_file" "$err_file"
    exit 1
  fi
  rm -f "$err_file"
}

# Map the snapshot verifier's rc to the caller's answer: 0 persistent,
# 1 non-persistent (reload required), anything else fatal.
loaded_launchagent_persistence_verdict() {
  case "$verify_rc" in
    0)
      rm -f "$verify_err"
      return 0
      ;;
    4)
      printf 'runner-maintain: loaded LaunchAgent %s for %s retained non-persistent state; reload is required.\n' \
        "$label" "$runner_name" >&2
      sed 's/^/retained launchd state: /' "$verify_err" >&2
      rm -f "$verify_err"
      return 1
      ;;
    *)
      printf 'runner-maintain: cannot validate retained persistence for LaunchAgent %s and %s; refusing lifecycle mutation.\n' \
        "$label" "$runner_name" >&2
      sed 's/^/retained launchd state: /' "$verify_err" >&2
      rm -f "$verify_err"
      exit 1
      ;;
  esac
}

loaded_launchagent_persistence_is_valid() {
  local output_file err_file verify_err rc verify_rc

  [[ -n "$label" ]] || return 1
  loaded_launchagent_persistence_snapshot
  verify_err="$(mktemp)"
  set +e
  verify_loaded_launchagent_snapshot "$output_file" 1 2>"$verify_err"
  verify_rc=$?
  set -e
  rm -f "$output_file"
  loaded_launchagent_persistence_verdict
}

# assert_no_other_loaded_runner_owner's helpers share its locals (operation,
# list_contents, loaded_label, snapshot_file, ...) through dynamic scoping.
assert_no_other_loaded_runner_owner_list() {
  list_output="$(mktemp)"
  list_error="$(mktemp)"
  set +e
  launchctl list >"$list_output" 2>"$list_error"
  list_rc=$?
  set -e
  if [[ "$list_rc" -ne 0 ]]; then
    printf 'runner-maintain: %s REFUSED — failed to enumerate retained LaunchAgents for %s (launchctl list rc=%s).\n' \
      "$operation" "$runner_name" "$list_rc" >&2
    sed 's/^/launchctl stderr: /' "$list_error" >&2
    rm -f "$list_output" "$list_error"
    exit 1
  fi
  rm -f "$list_error"
  list_contents="$(<"$list_output")"
  rm -f "$list_output"
}

assert_no_other_loaded_runner_owner_snapshot() {
  snapshot_file="$(mktemp)"
  snapshot_err="$(mktemp)"
  set +e
  launchctl print "gui/$(id -u)/$loaded_label" >"$snapshot_file" 2>"$snapshot_err"
  print_rc=$?
  set -e
  if [[ "$print_rc" -ne 0 ]]; then
    printf 'runner-maintain: %s REFUSED — loaded launchd service %s could not be inspected for retained ownership of %s (launchctl print rc=%s).\n' \
      "$operation" "$loaded_label" "$runner_name" "$print_rc" >&2
    sed 's/^/launchctl stderr: /' "$snapshot_err" >&2
    rm -f "$snapshot_file" "$snapshot_err"
    exit 1
  fi
  rm -f "$snapshot_err"
}

assert_no_other_loaded_runner_owner_classify() {
  assert_no_other_loaded_runner_owner_snapshot
  verify_err="$(mktemp)"
  set +e
  verify_loaded_launchagent_snapshot "$snapshot_file" 0 1 2>"$verify_err"
  verify_rc=$?
  set -e
  rm -f "$snapshot_file"
  case "$verify_rc" in
    0)
      printf 'runner-maintain: %s REFUSED — retained loaded launchd service %s also owns runner %s; unload the duplicate label before mutation.\n' \
        "$operation" "$loaded_label" "$runner_name" >&2
      rm -f "$verify_err"
      exit 1
      ;;
    3)
      rm -f "$verify_err"
      ;;
    5)
      rm -f "$verify_err"
      ;;
    *)
      printf 'runner-maintain: %s REFUSED — retained loaded launchd service %s has unknown ownership while inspecting %s.\n' \
        "$operation" "$loaded_label" "$runner_name" >&2
      sed 's/^/retained launchd state: /' "$verify_err" >&2
      rm -f "$verify_err"
      exit 1
      ;;
  esac
}

assert_no_other_loaded_runner_owner() {
  local operation="${1:-STOP}"
  local list_output list_error list_rc list_contents list_line loaded_label snapshot_file snapshot_err
  # Read into locals now that the header test reads all three fields, so no
  # value survives past this function.
  local _pid _status _rest
  local print_rc verify_err verify_rc

  assert_no_other_loaded_runner_owner_list
  while IFS= read -r list_line; do
    # A blank line carries no job. Anything else MUST yield a label: the
    # whitespace-delimited read below returns an EMPTY one for a job whose
    # label is whitespace-only (launchctl accepts " "), and dropping such a row
    # silently omits a live job from an inventory whose whole purpose is to be
    # complete. That omission is what makes an inert (rc=4) on-disk plist
    # unsafe to skip: launchd retains a job after its plist is rewritten, so
    # the retained " " job would own this runner while nothing reported it
    # (hstack#1538 review round 3 HIGH). Unparseable here means UNKNOWN, and
    # unknown ownership fails closed like every other branch in this function.
    [[ -n "${list_line//[[:space:]]/}" ]] || continue
    read -r _pid _status loaded_label _rest <<<"$list_line"
    # The header is identified by its WHOLE shape, not by its third field.
    # Matching label == "Label" alone also matched a live job actually labelled
    # "Label" — launchd accepts it — so that job was skipped as decoration
    # (hstack#1538 review round 4 HIGH). No job row can wear this shape: the
    # first field is a pid or "-", never the literal PID.
    if [[ "$_pid" == "PID" && "$_status" == "Status" && "$loaded_label" == "Label" ]]; then
      continue
    fi
    if [[ -z "$loaded_label" ]]; then
      printf 'runner-maintain: %s REFUSED — launchctl list row %q names no parseable label while proving %s is singly owned; a whitespace-only label loads as a job this scan cannot identify, so ownership is UNKNOWN. Unload or rename that job before mutating service state.\n' \
        "$operation" "$list_line" "$runner_name" >&2
      exit 1
    fi
    [[ -z "$label" || "$loaded_label" != "$label" ]] || continue
    assert_no_other_loaded_runner_owner_classify
  done <<<"$list_contents"
}

assert_still_idle() {
  local operation="$1"
  local current_worker

  current_worker="$(worker_pid)"
  if [[ -n "$current_worker" ]]; then
    printf 'runner-maintain: %s REFUSED — %s acquired Worker pid %s after drain; refusing to continue.\n' \
      "$operation" "$runner_name" "$current_worker" >&2
    exit 1
  fi
}

assert_unlabeled_registered_service_unloaded() {
  [[ -z "$label" && -z "$plist" ]] || return 0
  if [[ ! -f "$runner_dir/.runner" ]]; then
    printf 'runner-maintain: INSTALL REFUSED — %s has no trusted LaunchAgent metadata and no runner registration; refusing svc.sh install because an already-loaded job cannot be excluded.\n' \
      "$runner_name" >&2
    exit 1
  fi
  if ! runner_label_candidates >/dev/null; then
    exit 1
  fi
  # Labels are operator-controlled and need not use GitHub's conventional
  # actions.runner.* prefix. Authenticate every retained job by its live
  # Program and WorkingDirectory; only a proven-foreign service may be skipped.
  assert_no_other_loaded_runner_owner "INSTALL"
}

install_service_if_missing() {
  local operation="${1:-INSTALL}"
  local candidate_labels

  if [[ -n "$plist" && -f "$plist" ]]; then
    # The selected plist is not proof of sole ownership: a renamed backup can
    # target the same runner root.  Scan before already-started success and
    # before canary/kickstart signals just as we do before a fresh install.
    assert_listener_is_unmanaged "$operation"
    return 0
  fi
  if [[ ! -x "$svc" ]]; then
    echo "runner-maintain: no LaunchAgent plist or executable svc.sh exists for $runner_name; cannot install safely." >&2
    return 1
  fi
  assert_still_idle "INSTALL"
  # A missing .service/expected filename does not prove the runner has no
  # owner: the same plist can be renamed (for example backup.plist). Scan every
  # LaunchAgent before svc.sh install so we never create a second service for
  # an already-owned runner root.
  assert_listener_is_unmanaged "INSTALL"
  # A deleted .service/plist does not unload an already-bootstrapped launchd
  # job. Before svc.sh recreates metadata, prove that no loaded Actions service
  # ends in any authoritative registration candidate for this runner. This is
  # deliberately fail-closed: install is a mutation, and an unknown loaded job
  # could otherwise survive beside the replacement plist.
  assert_unlabeled_registered_service_unloaded
  echo "runner-maintain: no LaunchAgent plist found for $runner_name — installing service."
  candidate_labels="$(runner_label_candidates)"
  candidate_labels="${candidate_labels//$'\n'/,}"
  run_svc_mutation "$operation INSTALL" \
    "verified registration label candidates=${candidate_labels}, plist=missing" install
  refresh_service_metadata
  [[ -n "$plist" && -f "$plist" ]] && return 0
  echo "runner-maintain: svc.sh install completed but no LaunchAgent plist was found for $runner_name." >&2
  return 1
}

require_persistence_helper() {
  [[ -x "$PERSISTENCE_TOOL" ]] || {
    echo "runner-maintain: persistence helper is missing or not executable: $PERSISTENCE_TOOL" >&2
    exit 1
  }
}

apply_persistence() {
  local current_listener

  [[ -x "$PERSISTENCE_TOOL" ]] || {
    echo "runner-maintain: persistence helper is missing or not executable: $PERSISTENCE_TOOL" >&2
    exit 1
  }
  [[ -n "$plist" && -f "$plist" ]] || {
    echo "runner-maintain: cannot configure persistence without a LaunchAgent plist for $runner_name" >&2
    exit 1
  }
  assert_still_idle "RECONFIGURE"
  current_listener="$(listener_pid)"
  if launchagent_loaded || [[ -n "$current_listener" ]]; then
    echo "runner-maintain: RECONFIGURE REFUSED — $runner_name must be unloaded with no Listener before its plist changes." >&2
    exit 1
  fi
  HSTACK_RUNNER_MAINTAIN_DRAINED=1 \
    "$RUNNER_MAINTAIN_PYTHON" -I "$PERSISTENCE_TOOL" apply --plist "$plist" --runner-root "$runner_dir"
  "$RUNNER_MAINTAIN_PYTHON" -I "$PERSISTENCE_TOOL" verify --plist "$plist" --runner-root "$runner_dir"
}

persistence_is_valid() {
  local err_file rc

  [[ -x "$PERSISTENCE_TOOL" && -n "$plist" && -f "$plist" ]] || return 1
  err_file="$(mktemp)"
  set +e
  "$RUNNER_MAINTAIN_PYTHON" -I "$PERSISTENCE_TOOL" verify --plist "$plist" --runner-root "$runner_dir" >/dev/null 2>"$err_file"
  rc=$?
  set -e
  if [[ "$rc" -eq 0 ]]; then
    rm -f "$err_file"
    return 0
  fi
  if grep -Eq "is not persistent: KeepAlive=('<missing>'|False), expected true" "$err_file"; then
    rm -f "$err_file"
    return 1
  fi
  printf 'runner-maintain: persistence verification failed for %s; refusing to stop or reconfigure before inspection succeeds.\n' \
    "$runner_name" >&2
  sed 's/^/persistence stderr: /' "$err_file" >&2
  rm -f "$err_file"
  exit 1
}

# The Runner_*.log selector run by latest_runner_log.
load_embedded_program LATEST_RUNNER_LOG_PY <<'PY'
from __future__ import annotations

import fnmatch
import os
import stat
import sys
from pathlib import Path

diag = Path(sys.argv[1])
# Distinguish an actually absent diagnostics directory from a present path
# whose target cannot be inspected. A shell ``-d`` probe collapses both cases
# (including an ELOOP symlink) into false and hides the filesystem failure.
try:
    os.lstat(diag)
except FileNotFoundError:
    sys.exit(0)
except OSError as exc:
    print(f"runner-maintain: failed to inspect Runner diagnostics path {diag}: {exc}", file=sys.stderr)
    sys.exit(1)
try:
    diag_stat = os.stat(diag)
except OSError as exc:
    print(f"runner-maintain: failed to inspect Runner diagnostics dir {diag}: {exc}", file=sys.stderr)
    sys.exit(1)
if not stat.S_ISDIR(diag_stat.st_mode):
    print(f"runner-maintain: Runner diagnostics path is not a directory: {diag}", file=sys.stderr)
    sys.exit(1)
# List explicitly instead of Path.glob: glob SUPPRESSES scan errors (an
# unreadable _diag reads as "no logs"), which would make post-start
# verification wait to timeout without ever naming the permission failure.
try:
    entries = os.listdir(diag)
except OSError as exc:
    print(f"runner-maintain: failed to scan Runner diagnostics dir {diag}: {exc}", file=sys.stderr)
    sys.exit(1)
latest: tuple[int, str, Path] | None = None
for name in entries:
    if not fnmatch.fnmatch(name, "Runner_*.log"):
        continue
    candidate = diag / name
    try:
        candidate_stat = candidate.stat()
    except FileNotFoundError:
        # Runner diagnostics rotate concurrently; a genuinely vanished file is
        # not fatal. But ``stat()`` FOLLOWS symlinks, so a DANGLING Runner_*.log
        # symlink (its target removed) also raises FileNotFoundError even though
        # the log entry still EXISTS. Treating a broken link as harmless rotation
        # would let the pending-lease guard read stale diagnostics and unload a
        # frozen Listener without proving current lease state (hstack#1457).
        # ``is_symlink()`` uses lstat (no follow), so it is true for the broken
        # link; a symlink LOOP raised ELOOP above (OSError, not ENOENT). Fail
        # loud on a dangling link; only genuine absence continues.
        if candidate.is_symlink():
            print(
                f"runner-maintain: Runner log {candidate} is a dangling symlink "
                "(target removed); refusing to treat broken diagnostics as "
                "harmless rotation while proving pending-lease state.",
                file=sys.stderr,
            )
            sys.exit(1)
        continue
    except OSError as exc:
        print(f"runner-maintain: failed to inspect Runner log {candidate}: {exc}", file=sys.stderr)
        sys.exit(1)
    if not stat.S_ISREG(candidate_stat.st_mode):
        continue
    observed = (candidate_stat.st_mtime_ns, candidate.name, candidate)
    if latest is None or observed[:2] > latest[:2]:
        latest = observed
if latest is not None:
    print(latest[2])
PY

latest_runner_log() {
  "$RUNNER_MAINTAIN_PYTHON" -I - "$runner_dir/_diag" <<<"$LATEST_RUNNER_LOG_PY"
}

print_start_diagnostics() {
  local latest_log="$1"
  echo "runner-maintain: $runner_name failed post-start verification." >&2
  echo "runner-maintain: launchd label: ${label:-<missing>}; latest Runner log: ${latest_log:-<none>}" >&2
  if [[ -n "$latest_log" && -f "$latest_log" ]]; then
    tail -20 "$latest_log" | sed 's/^/Runner log: /' >&2
  fi
}

runner_log_contains() {
  local log_path="$1"
  local needle="$2"
  local err_file rc

  err_file="$(mktemp)"
  set +e
  grep -Fq "$needle" "$log_path" 2>"$err_file"
  rc=$?
  set -e
  case "$rc" in
    0)
      rm -f "$err_file"
      return 0
      ;;
    1)
      rm -f "$err_file"
      return 1
      ;;
    *)
      printf 'runner-maintain: failed to read Runner log %s while searching for %q (grep rc=%s).\n' \
        "$log_path" "$needle" "$rc" >&2
      sed 's/^/grep stderr: /' "$err_file" >&2
      rm -f "$err_file"
      exit 1
      ;;
  esac
}

quiesced_listener=""

signal_listener() {
  local signal="$1"
  local pid="$2"
  local operation="$3"
  local err_file rc

  err_file="$(mktemp)"
  set +e
  "$KILL_BIN" "-$signal" "$pid" >/dev/null 2>"$err_file"
  rc=$?
  set -e
  if [[ "$rc" -eq 0 ]]; then
    rm -f "$err_file"
    return 0
  fi
  printf 'runner-maintain: %s failed to send %s to Listener pid %s for %s (kill rc=%s).\n' \
    "$operation" "$signal" "$pid" "$runner_name" "$rc" >&2
  sed 's/^/kill stderr: /' "$err_file" >&2
  rm -f "$err_file"
  return 1
}

resume_quiesced_listener() {
  local stopped_listener

  if [[ -n "$quiesced_listener" ]]; then
    stopped_listener="$quiesced_listener"
    if ! signal_listener CONT "$stopped_listener" "recovery"; then
      printf 'runner-maintain: recovery FAILED — could not resume quiesced Listener pid %s for %s.\n' \
        "$stopped_listener" "$runner_name" >&2
      return 1
    fi
    quiesced_listener=""
  fi
}

cleanup_canary_listener_on_exit() {
  local exit_status=$? release_status=0

  trap - EXIT
  if ! resume_quiesced_listener; then
    release_maintenance_lock || true
    exit 1
  fi
  release_maintenance_lock || release_status=$?
  if [[ "$exit_status" -eq 0 && "$release_status" -ne 0 ]]; then
    exit "$release_status"
  fi
  return "$exit_status"
}

terminate_after_canary_cleanup() {
  local signal="$1"

  trap - EXIT INT TERM
  if ! resume_quiesced_listener; then
    release_maintenance_lock
    exit 1
  fi
  release_maintenance_lock
  kill -s "$signal" "$$"
  exit 128
}

trap cleanup_canary_listener_on_exit EXIT
trap 'terminate_after_canary_cleanup INT' INT
trap 'terminate_after_canary_cleanup TERM' TERM

# Sets the caller's latest_log to the newest Runner log, or dies: without it a
# pending lease cannot be ruled out.
frozen_listener_latest_log() {
  latest_log_err="$(mktemp)"
  set +e
  latest_log="$(latest_runner_log 2>"$latest_log_err")"
  latest_log_rc=$?
  set -e
  if [[ "$latest_log_rc" -ne 0 || -z "$latest_log" ]]; then
    printf 'runner-maintain: cannot prove %s has no pending job lease — latest Runner diagnostic log is unavailable (scan rc=%s); refusing mutation.\n' \
      "$runner_name" "$latest_log_rc" >&2
    sed 's/^/diagnostic stderr: /' "$latest_log_err" >&2
    rm -f "$latest_log_err"
    exit 1
  fi
  rm -f "$latest_log_err"
}

frozen_listener_has_pending_lease() {
  # The absent-Worker probe alone cannot prove idleness: the Listener renews a
  # job lease BEFORE spawning Runner.Worker, so a stop landing in that window
  # would freeze a pre-spawn Listener, observe no Worker, and kill the
  # already-leased job. The runner's own log is the local ground truth: a
  # lease renewal with NO later Worker spawn and NO later job completion is a
  # pending lease. (During a live job the renew lines trail the spawn but a
  # Worker exists — callers only reach this probe when no Worker was found.)
  local latest_log latest_log_err latest_log_rc lease_state lease_err lease_rc

  frozen_listener_latest_log
  lease_err="$(mktemp)"
  set +e
  lease_state="$(awk '
    /Start renew job request [0-9][0-9]* for job / { last_renew = NR }
    /Process started with process id /             { last_spawn = NR }
    / completed with result/                       { last_done = NR }
    END {
      if (last_renew > 0 && last_renew > last_spawn && last_renew > last_done)
        print "PENDING"
      else
        print "CLEAR"
    }
  ' "$latest_log" 2>"$lease_err")"
  lease_rc=$?
  set -e
  if [[ "$lease_rc" -ne 0 ]]; then
    printf 'runner-maintain: failed to inspect Runner log %s for a pending job lease (awk rc=%s).\n' \
      "$latest_log" "$lease_rc" >&2
    sed 's/^/awk stderr: /' "$lease_err" >&2
    rm -f "$lease_err"
    exit 1
  fi
  rm -f "$lease_err"
  [[ "$lease_state" == "PENDING" ]]
}

# With the Listener frozen, refuse (resuming it first) if its identity changed,
# a Worker appeared, or a lease is pending. Shares the caller's operation,
# expected_listener, current_listener and current_worker.
quiesce_listener_recheck_frozen() {
  current_listener="$(listener_pid)"
  current_worker="$(worker_pid)"
  if [[ "$current_listener" != "$expected_listener" ]]; then
    resume_quiesced_listener
    printf 'runner-maintain: %s REFUSED — Listener changed from pid %s to %s while quiescing; no mutation performed.\n' \
      "$operation" "$expected_listener" "${current_listener:-none}" >&2
    exit 1
  fi
  if [[ -n "$current_worker" ]]; then
    resume_quiesced_listener
    printf 'runner-maintain: %s REFUSED — %s acquired Worker pid %s while Listener pid %s was being quiesced; no mutation performed.\n' \
      "$operation" "$runner_name" "$current_worker" "$expected_listener" >&2
    exit 1
  fi
  if frozen_listener_has_pending_lease; then
    resume_quiesced_listener
    printf 'runner-maintain: %s REFUSED — %s Listener pid %s renewed a job lease with no Worker spawned yet (accept-to-spawn window); resuming it so the leased job can run. Retry once the job completes.\n' \
      "$operation" "$runner_name" "$expected_listener" >&2
    exit 1
  fi
}

quiesce_listener_for_operation() {
  local operation="$1"
  local expected_listener="$2"
  local current_listener current_worker

  [[ -n "$expected_listener" ]] || {
    printf 'runner-maintain: %s REFUSED — %s has no Listener to quiesce before mutation.\n' \
      "$operation" "$runner_name" >&2
    exit 1
  }

  # Record recovery ownership before SIGSTOP so INT/TERM or any later error
  # resumes the Listener before this wrapper exits. Once stopped, it cannot
  # accept a new job while the final Worker probe and mutation run.
  quiesced_listener="$expected_listener"
  if ! signal_listener STOP "$expected_listener" "$operation quiesce"; then
    quiesced_listener=""
    printf 'runner-maintain: %s REFUSED — failed to quiesce Listener pid %s for %s.\n' \
      "$operation" "$expected_listener" "$runner_name" >&2
    exit 1
  fi
  quiesce_listener_recheck_frozen
}

quiesce_listener_for_canary() {
  local expected_listener="$1"
  quiesce_listener_for_operation CANARY "$expected_listener"
}

revalidate_quiesced_listener_after_marker() {
  local operation="$1"
  local expected_listener="$2"
  local marker="$3"
  local current_listener current_worker

  # new_session_marker deliberately sleeps to cross filesystem timestamp
  # granularity. Keep the Listener frozen across that boundary, then repeat
  # the process/lease proof before mutation so the marker cannot precede a
  # final old-incarnation log write or hide work that appeared while waiting.
  current_listener="$(listener_pid)"
  current_worker="$(worker_pid)"
  if [[ "$current_listener" != "$expected_listener" ]]; then
    rm -f "$marker"
    resume_quiesced_listener
    printf 'runner-maintain: %s REFUSED — Listener changed from pid %s to %s while establishing the replacement-session marker; no mutation performed.\n' \
      "$operation" "$expected_listener" "${current_listener:-none}" >&2
    exit 1
  fi
  if [[ -n "$current_worker" ]]; then
    rm -f "$marker"
    resume_quiesced_listener
    printf 'runner-maintain: %s REFUSED — %s acquired Worker pid %s while Listener pid %s was frozen for the replacement-session marker; no mutation performed.\n' \
      "$operation" "$runner_name" "$current_worker" "$expected_listener" >&2
    exit 1
  fi
  if frozen_listener_has_pending_lease; then
    rm -f "$marker"
    resume_quiesced_listener
    printf 'runner-maintain: %s REFUSED — %s Listener pid %s renewed a job lease while the replacement-session marker was established; no mutation performed.\n' \
      "$operation" "$runner_name" "$expected_listener" >&2
    exit 1
  fi
}

terminate_quiesced_listener_for_canary() {
  local expected_listener="$1"

  if ! signal_listener TERM "$expected_listener" "CANARY relaunch"; then
    resume_quiesced_listener
    printf 'runner-maintain: CANARY REFUSED — failed to signal quiesced Listener pid %s for %s.\n' \
      "$expected_listener" "$runner_name" >&2
    exit 1
  fi
  resume_quiesced_listener
}

verify_stopped() {
  local elapsed current_listener current_worker loaded
  # Keep the shell-special global SECONDS clock: declaring SECONDS local turns
  # it into an ordinary integer that never advances on Bash 3.2/5.x.
  local started_at="$SECONDS"
  while true; do
    loaded=0
    launchagent_loaded && loaded=1
    current_listener="$(listener_pid)"
    # Probe the Worker last so an orphan that appears during the launchd or
    # Listener checks cannot be hidden by an earlier stale idle observation.
    current_worker="$(worker_pid)"
    if [[ "$loaded" -eq 0 && -z "$current_listener" && -z "$current_worker" ]]; then
      # launchd can retain a second Actions job after its plist disappears.
      # Prove the stopped state against live launchd labels, not only the
      # selected label and on-disk plist inventory.
      assert_no_other_loaded_runner_owner "STOP VERIFY"
      return 0
    fi
    elapsed=$(( SECONDS - started_at ))
    if [[ "$elapsed" -ge "$verify_timeout_s" ]]; then
      echo "runner-maintain: $runner_name did not remain stopped within ${verify_timeout_s}s "\
        "(LaunchAgent loaded=$(launchagent_loaded && echo yes || echo no), "\
        "Listener pid=${current_listener:-none}, Worker pid=${current_worker:-none})." >&2
      exit 1
    fi
    sleep 1
  done
}

# verify_started's helpers run inside its polling loop and share its locals
# (latest_log, current_listener, current_worker, the *_ready flags, job_id,
# pending_worker_pid, ...) through bash's dynamic scoping.
verify_started_readiness() {
  session_ready=0
  lease_ready=1
  [[ -z "$pending_worker_pid" ]] || lease_ready=0
  fresh_ready=1
  replacement_ready=1
  listener_ready=1

  if [[ -n "$freshness_marker" ]]; then
    if [[ -z "$latest_log" || ! "$latest_log" -nt "$freshness_marker" ]]; then
      fresh_ready=0
    fi
  fi
  if [[ -n "$operation_freshness_marker" ]]; then
    if [[ -z "$latest_log" || ! "$latest_log" -nt "$operation_freshness_marker" ]]; then
      fresh_ready=0
    fi
  fi
  if [[ -n "$expected_previous_pid" && "$current_listener" == "$expected_previous_pid" ]]; then
    replacement_ready=0
  fi
  if [[ -n "$expected_listener_pid" && "$current_listener" != "$expected_listener_pid" ]]; then
    listener_ready=0
  fi
  if [[ -n "$latest_log" ]] &&
     runner_log_contains "$latest_log" 'Successfully created session' &&
     runner_log_contains "$latest_log" 'Listening for Jobs'; then
    session_ready=1
  fi
}

# Bind the lease to the Worker PID we actually observed. Merely taking
# the last historical renewal from a long-lived Runner log can accept
# an old job while a newly-spawned Worker has not renewed anything yet.
verify_started_bound_job_id() {
  job_id_file="$(mktemp)"
  job_id_err="$(mktemp)"
  set +e
  awk -v worker_pid="$current_worker" '
    /Start renew job request [0-9][0-9]* for job [^.][^.]*\./ {
      candidate = $0
      sub(/^.* for job /, "", candidate)
      sub(/\..*$/, "", candidate)
    }
    index($0, "Process started with process id " worker_pid ",") {
      bound_job = candidate
    }
    END { print bound_job }
  ' "$latest_log" >"$job_id_file" 2>"$job_id_err"
  job_id_rc=$?
  set -e
  if [[ "$job_id_rc" -ne 0 ]]; then
    printf 'runner-maintain: failed to parse Worker lease from Runner log %s (awk rc=%s).\n' \
      "$latest_log" "$job_id_rc" >&2
    sed 's/^/awk stderr: /' "$job_id_err" >&2
    rm -f "$job_id_file" "$job_id_err"
    exit 1
  fi
  job_id="$(sed -n '1p' "$job_id_file")"
  rm -f "$job_id_file" "$job_id_err"
}

# A Worker appearing during verification means queue work was accepted.
# Require the matching real GitHub lease renewal before declaring success.
verify_started_worker_lease() {
  if [[ -n "$current_worker" ]]; then
    if [[ -n "$pending_worker_pid" && "$pending_worker_pid" != "$current_worker" ]]; then
      printf 'runner-maintain: Worker pid %s disappeared before a matching lease renewal and was replaced by pid %s; refusing to forget the unverified job.\n' "$pending_worker_pid" "$current_worker" >&2
      exit 1
    fi
    pending_worker_pid="$current_worker"
    lease_ready=0
    if [[ -n "$latest_log" ]]; then
      verify_started_bound_job_id
      if [[ -n "$job_id" ]] && \
         runner_log_contains "$latest_log" "Successfully renew job ${job_id},"; then
        pending_worker_pid=""
        lease_ready=1
      fi
    fi
  fi
}

# Run only as an ``if`` condition, exactly where the original conjunction sat.
verify_started_all_ready() {
  launchagent_loaded && loaded_launchagent_persistence_is_valid &&
    [[ -n "$current_listener" ]] &&
    [[ "$session_ready" -eq 1 && "$lease_ready" -eq 1 && "$fresh_ready" -eq 1 && "$replacement_ready" -eq 1 && "$listener_ready" -eq 1 ]]
}

verify_started_timed_out() {
  print_start_diagnostics "$latest_log"
  echo "runner-maintain: observed loaded=$(launchagent_loaded && echo yes || echo no), "\
    "Listener=${current_listener:-none}, Worker=${current_worker:-none}, "\
    "job=${job_id:-none}, session=$session_ready, lease=$lease_ready, "\
    "fresh=$fresh_ready, replacement=$replacement_ready, listener=$listener_ready." >&2
  exit 1
}

verify_started() {
  local freshness_marker="${1:-}"
  local expected_previous_pid="${2:-}"
  local expected_listener_pid="${3:-}"
  local operation_freshness_marker="${4:-}"
  local elapsed latest_log current_listener current_worker job_id
  local session_ready lease_ready fresh_ready replacement_ready listener_ready pending_worker_pid
  local job_id_file job_id_err job_id_rc
  # Keep the shell-special global SECONDS clock; a local SECONDS variable does
  # not advance and would make any positive verification timeout unbounded.
  local started_at="$SECONDS"

  latest_log=""
  job_id=""
  pending_worker_pid=""
  while true; do
    latest_log="$(latest_runner_log)"
    current_listener="$(listener_pid)"
    current_worker="$(worker_pid)"
    verify_started_readiness
    verify_started_worker_lease

    if verify_started_all_ready; then
      echo "runner-maintain: $runner_name verified LaunchAgent loaded, Listener pid $current_listener, and GitHub session in ${latest_log}."
      [[ -n "$current_worker" ]] && echo "runner-maintain: $runner_name verified active Worker pid $current_worker has a renewed GitHub job lease."
      return 0
    fi

    elapsed=$(( SECONDS - started_at ))
    if [[ "$elapsed" -ge "$verify_timeout_s" ]]; then
      verify_started_timed_out
    fi
    sleep 1
  done
}

reconcile_quiesced_listener_after_mutation() {
  local operation="$1"
  local current_listener

  [[ -n "$quiesced_listener" ]] || return 0
  if ! current_listener="$(listener_pid)"; then
    printf 'runner-maintain: %s post-mutation Listener inspection failed for %s; preserving recovery ownership of pid %s.\n' \
      "$operation" "$runner_name" "$quiesced_listener" >&2
    return 1
  fi
  if [[ "$current_listener" != "$quiesced_listener" ]]; then
    # The sanctioned mutation replaced/removed the exact process we froze;
    # there is no live process left for EXIT cleanup to resume.
    quiesced_listener=""
  fi
}

# assert_listener_is_unmanaged's helpers share its locals (operation,
# candidate_list, candidate_plist, verify_rc, err_file, identity_output)
# through dynamic scoping. Each per-candidate helper either returns (the
# candidate is accounted for, scan the next one) or exits (STOP refused).
assert_listener_is_unmanaged_scan() {
  candidate_list="$(mktemp)"
  scan_err="$(mktemp)"
  set +e
  # Filenames are not launchd identities: a runner service can be renamed to
  # ``backup.plist`` while its internal Label and WorkingDirectory still own
  # this runner. Inspect every plist, then let verify-identity discard only a
  # readable, provably foreign service -- or one that is out of scope because
  # it never mentions a runner at all (hstack#1537).
  find "$launchagents" -maxdepth 1 -name '*.plist' -print \
    >"$candidate_list" 2>"$scan_err"
  scan_rc=$?
  set -e
  if [[ "$scan_rc" -ne 0 ]]; then
    printf 'runner-maintain: %s REFUSED — failed to inspect LaunchAgents for %s (find rc=%s).\n' \
      "$operation" "$runner_name" "$scan_rc" >&2
    sed 's/^/find stderr: /' "$scan_err" >&2
    rm -f "$candidate_list" "$scan_err"
    exit 1
  fi
  rm -f "$scan_err"
}

assert_listener_is_unmanaged_owned() {
  rm -f "$err_file"
  # The exact discovered plist is safe only because its verified internal
  # label is the service stop_service will mutate. Any second plist for the
  # same runner leaves ownership ambiguous and must block every STOP path.
  if [[ -n "$label" && "$candidate_plist" == "$plist" ]]; then
    return 0
  fi
  printf 'runner-maintain: %s REFUSED — LaunchAgent plist %s claims its runner dir for %s in addition to the %s service; repair duplicate or hidden service ownership before mutating service state.\n' \
    "$operation" "$candidate_plist" "$runner_name" "${plist:-undiscovered}" >&2
  rm -f "$candidate_list"
  exit 1
}

assert_listener_is_unmanaged_foreign() {
  if [[ -z "$identity_output" || "$identity_output" == *$'\n'* ]]; then
    printf 'runner-maintain: %s REFUSED — proven-foreign LaunchAgent plist %s returned an invalid internal Label %q; refusing to skip an identity that cannot be compared with selected label %s.\n' \
      "$operation" "$candidate_plist" "$identity_output" "${label:-<missing>}" >&2
    sed 's/^/verify-identity stderr: /' "$err_file" >&2
    rm -f "$err_file" "$candidate_list"
    exit 1
  fi
  if [[ -n "$label" && "$identity_output" == "$label" ]]; then
    printf 'runner-maintain: %s REFUSED — proven-foreign LaunchAgent plist %s reuses selected launchd Label %s; label ownership is ambiguous and mutation could target the foreign runner.\n' \
      "$operation" "$candidate_plist" "$label" >&2
    sed 's/^/verify-identity stderr: /' "$err_file" >&2
    rm -f "$err_file" "$candidate_list"
    exit 1
  fi
  # Same reason as the discovery loop above: a skipped plist says so, with
  # the skip list and declaring line when a declaration is what spared it.
  sed 's/^/verify-identity skipped: /' "$err_file" >&2
  rm -f "$err_file"
}

assert_listener_is_unmanaged_out_of_scope() {
  # OUT OF SCOPE (hstack#1537): no actions.runner.* Label and no mention of
  # a runner root or runsvc.sh anywhere in the plist. The selected label is
  # always actions.runner.* (the verifier refuses to own anything else), so
  # an out-of-scope plist cannot carry it; the comparison stays anyway as
  # a guard on that invariant rather than an assumption of it.
  if [[ -n "$label" && "$identity_output" == "$label" ]]; then
    printf 'runner-maintain: %s REFUSED — out-of-scope LaunchAgent plist %s reuses selected launchd Label %s; label ownership is ambiguous and mutation could target it.\n' \
      "$operation" "$candidate_plist" "$label" >&2
    sed 's/^/verify-identity stderr: /' "$err_file" >&2
    rm -f "$err_file" "$candidate_list"
    exit 1
  fi
  sed 's/^/verify-identity out of scope: /' "$err_file" >&2
  rm -f "$err_file"
}

assert_listener_is_unmanaged_inert() {
  # Readable, but launchd can never load it (no Label), so it manages no
  # runner and cannot collide with the selected label — there is no label to
  # compare. Skipping it is what keeps ONE inert third-party plist from
  # disabling runner maintenance for the whole pool (hstack#1536). The skip
  # is non-blocking but NOT silent: consuming the diagnostic and deleting it
  # left the host looking clean while an unloadable agent sat in
  # ~/Library/LaunchAgents with nothing pointing at it.
  printf 'runner-maintain: %s skipping INERT LaunchAgent plist %s while proving %s is singly owned — it parses but launchd can never load it, so it manages no runner and has no label to compare. The file itself is worth fixing or removing.\n' \
    "$operation" "$candidate_plist" "$runner_name" >&2
  sed 's/^/verify-identity stderr: /' "$err_file" >&2
  rm -f "$err_file"
}

assert_listener_is_unmanaged_refuse() {
  # rc=0, rc=3, rc=4 and rc=6 were handled above. Any other result leaves ownership
  # UNKNOWN and fails closed: rc=2 for unreadable or malformed plists, and
  # rc=5 when the operator skip list declares a label skippable that the
  # launchd/kernel checks observed reaching this runner root (hstack#1542).
  printf 'runner-maintain: %s REFUSED — failed to inspect LaunchAgent plist %s while proving %s is singly owned (verify-identity rc=%s; only a proven-foreign rc=3, an inert rc=4 or an out-of-scope rc=6 may be skipped, and rc=5 means the operator skip list disagrees with what was observed: a live finding that contradicts a declaration, a declared plist that is gone, or a declared label the plist no longer carries).\n' \
    "$operation" "$candidate_plist" "$runner_name" "$verify_rc" >&2
  sed 's/^/verify-identity stderr: /' "$err_file" >&2
  rm -f "$err_file" "$candidate_list"
  exit 1
}

assert_listener_is_unmanaged_classify() {
  err_file="$(mktemp)"
  set +e
  identity_output="$("$RUNNER_MAINTAIN_PYTHON" -I "$PERSISTENCE_TOOL" verify-identity \
    --plist "$candidate_plist" --runner-root "$runner_dir" 2>"$err_file")"
  verify_rc=$?
  set -e
  case "$verify_rc" in
    0) assert_listener_is_unmanaged_owned ;;
    3) assert_listener_is_unmanaged_foreign ;;
    6) assert_listener_is_unmanaged_out_of_scope ;;
    4) assert_listener_is_unmanaged_inert ;;
    *) assert_listener_is_unmanaged_refuse ;;
  esac
}

assert_listener_is_unmanaged() {
  # Every STOP outcome must prove that no undiscovered LaunchAgent also owns
  # this runner. Even a loaded, discovered service can have a second loaded
  # plist that would survive stopping the selected label.
  local operation="${1:-STOP}"
  local launchagents candidate_list scan_err scan_rc
  local candidate_plist verify_rc err_file identity_output

  require_persistence_helper
  launchagents="$HOME/Library/LaunchAgents"
  if [[ ! -e "$launchagents" ]]; then
    # launchd can retain jobs after the entire on-disk directory disappears.
    assert_no_other_loaded_runner_owner "$operation"
    return 0
  fi
  if [[ ! -d "$launchagents" ]]; then
    printf 'runner-maintain: %s REFUSED — failed to inspect LaunchAgents for %s: %s is not a directory.\n' \
      "$operation" "$runner_name" "$launchagents" >&2
    exit 1
  fi

  assert_listener_is_unmanaged_scan
  exec 3<"$candidate_list"
  while IFS= read -r candidate_plist <&3; do
    [[ -n "$candidate_plist" ]] || continue
    assert_listener_is_unmanaged_classify
  done
  exec 3<&-
  rm -f "$candidate_list"
  # On-disk plists are not a complete ownership inventory: launchd retains a
  # loaded job after its plist is deleted or replaced. Classify every other
  # live label by its retained Program and WorkingDirectory. Labels are not a
  # trust boundary: custom names can launch the same Actions runner binary.
  assert_no_other_loaded_runner_owner "$operation"
}

selected_plist_requires_direct_launchctl() {
  # GitHub's generated svc.sh remembers the canonical plist filename. If an
  # operator renames that plist and updates .service, svc.sh still targets the
  # old path. Operate on the exact identity-verified plist in that supported
  # renamed-service case; standard installations keep the svc.sh path.
  [[ -n "$plist" && -n "$label" &&
     "$plist" != "$HOME/Library/LaunchAgents/${label}.plist" ]]
}

run_launchctl_mutation() {
  local operation="$1"
  local identity="$2"
  local stdout_file stderr_file rc command_text
  shift 2

  stdout_file="$(mktemp)"
  stderr_file="$(mktemp)"
  command_text="launchctl $*"
  set +e
  launchctl "$@" >"$stdout_file" 2>"$stderr_file"
  rc=$?
  set -e
  if [[ "$rc" -ne 0 ]]; then
    printf 'runner-maintain: %s failed for runner %s while running %s (%s; rc=%s).\n' \
      "$operation" "$runner_name" "$command_text" "$identity" "$rc" >&2
    sed 's/^/launchctl stdout: /' "$stdout_file" >&2
    sed 's/^/launchctl stderr: /' "$stderr_file" >&2
    rm -f "$stdout_file" "$stderr_file"
    return "$rc"
  fi
  cat "$stdout_file"
  cat "$stderr_file" >&2
  rm -f "$stdout_file" "$stderr_file"
}

run_svc_mutation() {
  local operation="$1"
  local identity="$2"
  local command="$3"
  local stdout_file stderr_file rc command_text

  stdout_file="$(mktemp)"
  stderr_file="$(mktemp)"
  command_text="./svc.sh $command"
  set +e
  (cd "$runner_dir" && ./svc.sh "$command") >"$stdout_file" 2>"$stderr_file"
  rc=$?
  set -e
  if [[ "$rc" -ne 0 ]]; then
    printf 'runner-maintain: %s failed for runner %s while running %s (%s; rc=%s).\n' \
      "$operation" "$runner_name" "$command_text" "$identity" "$rc" >&2
    sed 's/^/svc.sh stdout: /' "$stdout_file" >&2
    sed 's/^/svc.sh stderr: /' "$stderr_file" >&2
    rm -f "$stdout_file" "$stderr_file"
    return "$rc"
  fi
  cat "$stdout_file"
  cat "$stderr_file" >&2
  rm -f "$stdout_file" "$stderr_file"
}

# The exhaustive plist scan can be slow. Re-probe launchd, Listener, and
# Worker after it, with Worker last, so a KeepAlive respawn that accepted a
# job during the scan can never flow into svc.sh stop from a stale idle
# snapshot. A changed Listener identity is refused rather than signalled
# without first quiescing that exact incarnation. Shares stop_service's
# loaded/current_listener/post_scan_* locals.
stop_service_reprobe_after_scan() {
  loaded=0
  launchagent_loaded && loaded=1
  post_scan_listener="$(listener_pid)"
  post_scan_worker="$(worker_pid)"
  if [[ -n "$post_scan_worker" ]]; then
    printf 'runner-maintain: STOP REFUSED — %s acquired Worker pid %s during LaunchAgent ownership scan; no service mutation was attempted.\n' "$runner_name" "$post_scan_worker" >&2
    exit 1
  fi
  if [[ "$post_scan_listener" != "$current_listener" ]]; then
    printf 'runner-maintain: STOP REFUSED — %s Listener changed during LaunchAgent ownership scan (before=%s, after=%s); retry so the current incarnation can be drained and quiesced.\n' "$runner_name" "${current_listener:-none}" "${post_scan_listener:-none}" >&2
    exit 1
  fi
}

stop_service_unload_loaded() {
  # A loaded service with no exact Listener to freeze is an unsafe transient,
  # not an idle mutation opportunity. KeepAlive can respawn the Listener
  # after the last process probe and let it accept a lease before svc.sh
  # unloads the service. Refuse until the current incarnation can be frozen
  # and checked for both a Worker and the pre-spawn lease window.
  if [[ -z "$current_listener" ]]; then
    printf 'runner-maintain: STOP REFUSED — %s LaunchAgent is loaded but has no exact Listener to quiesce; retry when its current Listener is visible or inspect the failed service manually.\n' \
      "$runner_name" >&2
    exit 1
  fi
  if selected_plist_requires_direct_launchctl; then
    run_launchctl_mutation "STOP" "verified LaunchAgent plist=$plist" unload "$plist"
  elif [[ -x "$svc" ]]; then
    run_svc_mutation "STOP" \
      "verified LaunchAgent label=${label:-unknown}, plist=${plist:-missing}" stop
  elif [[ -n "$plist" ]]; then
    run_launchctl_mutation "STOP" "verified LaunchAgent plist=$plist" unload "$plist"
  else
    echo "runner-maintain: $runner_name is loaded but its plist cannot be found; refusing an untracked stop." >&2
    exit 1
  fi
}

stop_service() {
  local loaded current_listener post_scan_listener post_scan_worker

  loaded=0
  launchagent_loaded && loaded=1
  current_listener="$(listener_pid)"
  if [[ -n "$current_listener" ]]; then
    quiesce_listener_for_operation STOP "$current_listener"
  else
    assert_still_idle "STOP"
  fi
  # Prove the selected service is the only LaunchAgent that owns this runner
  # before any unload, signal, or already-stopped report.
  assert_listener_is_unmanaged
  stop_service_reprobe_after_scan
  if [[ "$loaded" -eq 1 ]]; then
    stop_service_unload_loaded
  elif [[ -n "$current_listener" ]]; then
    # Legacy unmanaged/nohup runner. Signal the exact quiesced PID only here,
    # after drain; registered LaunchAgents always take the unload path. The
    # guard proves the "unmanaged" premise first — an exit inside it resumes
    # the quiesced Listener via the EXIT trap.
    stop_listener_process
  else
    echo "runner-maintain: $runner_name is already stopped."
  fi
  reconcile_quiesced_listener_after_mutation "STOP"
  verify_stopped
  # svc.sh/launchd may return before the stopped Listener has actually left
  # the process table.  The first reconciliation deliberately keeps recovery
  # ownership in that case so an interrupted stop can still resume it.  Once
  # the stopped postcondition is proven, reconcile again and clear ownership;
  # otherwise a later successful start reaches the EXIT trap and tries to
  # SIGCONT the already-replaced old PID.
  reconcile_quiesced_listener_after_mutation "STOP"
}

start_service() {
  assert_still_idle "START"
  if launchagent_loaded; then
    return 0
  fi
  if selected_plist_requires_direct_launchctl; then
    run_launchctl_mutation "START" "verified LaunchAgent plist=$plist" load -w "$plist"
  elif [[ -x "$svc" ]]; then
    run_svc_mutation "START" \
      "verified LaunchAgent label=${label:-unknown}, plist=${plist:-missing}" start
  elif [[ -n "$plist" ]]; then
    run_launchctl_mutation "START" "verified LaunchAgent plist=$plist" load -w "$plist"
  else
    echo "runner-maintain: $runner_name has neither svc.sh nor a LaunchAgent — cannot start safely." >&2
    exit 1
  fi
}

prepare_stopped_persistent_service() {
  local current_listener

  # Keep this as a simple command. Calling a Bash function from an OR-list
  # disables errexit throughout that function, which could otherwise turn a
  # failed post-drain process probe into an empty PID and continue into install.
  install_service_if_missing "RECONFIGURE"
  current_listener="$(listener_pid)"
  if launchagent_loaded || [[ -n "$current_listener" ]]; then
    stop_service
  fi
  apply_persistence
}

new_session_marker() {
  local marker marker_rc
  set +e
  marker="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-session.XXXXXX")"
  marker_rc=$?
  set -e
  if [[ "$marker_rc" -ne 0 || -z "$marker" || ! -f "$marker" ]]; then
    [[ "$marker_rc" -ne 0 ]] || marker_rc=1
    printf 'runner-maintain: failed to create replacement-session marker for %s (mktemp rc=%s).\n' \
      "$runner_name" "$marker_rc" >&2
    return "$marker_rc"
  fi
  # Give APFS/HFS timestamp comparisons a deterministic ordering boundary.
  if ! sleep 1; then
    rm -f "$marker"
    printf 'runner-maintain: failed to establish replacement-session marker boundary for %s.\n' \
      "$runner_name" >&2
    return 1
  fi
  echo "$marker"
}

# The Listener start-time stamper run by listener_incarnation_marker.
load_embedded_program LISTENER_START_STAMP_PY <<'PY'
import ctypes
import os
import sys
import time

marker, process_timing = sys.argv[1], sys.argv[2].strip()
pid = int(sys.argv[3])
ps_command = sys.argv[4]
fields = process_timing.split()
if len(fields) != 6:
    print(
        "runner-maintain: expected ps Listener timing as five lstart fields "
        f"plus etime, got {process_timing!r}",
        file=sys.stderr,
    )
    sys.exit(1)
lstart = " ".join(fields[:5])
etime = fields[5]
try:
    started = time.strptime(lstart, "%a %b %d %H:%M:%S %Y")
except ValueError as exc:
    print(
        f"runner-maintain: unparseable Listener start time {lstart!r}: {exc}",
        file=sys.stderr,
    )
    sys.exit(1)

try:
    day_text, clock_text = (etime.split("-", 1) if "-" in etime else ("0", etime))
    clock_fields = clock_text.split(":")
    if len(clock_fields) == 2:
        hour_text = "0"
        minute_text, second_text = clock_fields
    elif len(clock_fields) == 3:
        hour_text, minute_text, second_text = clock_fields
    else:
        raise ValueError("expected [[days-]hours:]minutes:seconds")
    days, hours, minutes, seconds = map(
        int, (day_text, hour_text, minute_text, second_text)
    )
    if min(days, hours, minutes, seconds) < 0 or minutes >= 60 or seconds >= 60:
        raise ValueError("elapsed-time fields are out of range")
    elapsed = (((days * 24) + hours) * 60 + minutes) * 60 + seconds
except ValueError as exc:
    print(
        f"runner-maintain: unparseable Listener elapsed time {etime!r}: {exc}",
        file=sys.stderr,
    )
    sys.exit(1)

# ``ps -o lstart`` omits the UTC offset.  During a local clock rollback the
# same wall time names two distinct instants; datetime.timestamp()/mktime's
# default fold can stamp the post-rollback Listener one hour early.  Ask libc
# for both DST interpretations, retain only candidates that round-trip to the
# reported wall clock, then use the kernel-reported elapsed duration to select
# the actual incarnation.
stamp = None
if sys.platform == "darwin":
    # macOS ps truncates lstart to whole seconds, which cannot distinguish a
    # transient predecessor from a replacement born later in that same
    # second. libproc exposes the kernel's timeval with microsecond precision.
    # Production uses the system ps and therefore REQUIRES this exact proof;
    # only the test harness's injected ps may exercise the portable fallback
    # with synthetic PIDs.
    maxcomlen = 16

    class ProcBsdInfo(ctypes.Structure):
        _fields_ = [
            ("pbi_flags", ctypes.c_uint32),
            ("pbi_status", ctypes.c_uint32),
            ("pbi_xstatus", ctypes.c_uint32),
            ("pbi_pid", ctypes.c_uint32),
            ("pbi_ppid", ctypes.c_uint32),
            ("pbi_uid", ctypes.c_uint32),
            ("pbi_gid", ctypes.c_uint32),
            ("pbi_ruid", ctypes.c_uint32),
            ("pbi_rgid", ctypes.c_uint32),
            ("pbi_svuid", ctypes.c_uint32),
            ("pbi_svgid", ctypes.c_uint32),
            ("rfu_1", ctypes.c_uint32),
            ("pbi_comm", ctypes.c_char * maxcomlen),
            ("pbi_name", ctypes.c_char * (2 * maxcomlen)),
            ("pbi_nfiles", ctypes.c_uint32),
            ("pbi_pgid", ctypes.c_uint32),
            ("pbi_pjobc", ctypes.c_uint32),
            ("e_tdev", ctypes.c_uint32),
            ("e_tpgid", ctypes.c_uint32),
            ("pbi_nice", ctypes.c_int32),
            ("pbi_start_tvsec", ctypes.c_uint64),
            ("pbi_start_tvusec", ctypes.c_uint64),
        ]

    info = ProcBsdInfo()
    proc_pidinfo_rc = 0
    proc_pidinfo_error = ""
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        proc_pidinfo = libproc.proc_pidinfo
        proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        proc_pidinfo.restype = ctypes.c_int
        proc_pidinfo_rc = proc_pidinfo(
            pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)
        )
    except (AttributeError, OSError) as exc:
        proc_pidinfo_error = str(exc)
    if (
        proc_pidinfo_rc == ctypes.sizeof(info)
        and info.pbi_pid == pid
        and info.pbi_start_tvsec > 0
        and info.pbi_start_tvusec < 1_000_000
    ):
        stamp = info.pbi_start_tvsec + info.pbi_start_tvusec / 1_000_000
    elif ps_command in ("/bin/ps", "/usr/bin/ps"):
        detail = proc_pidinfo_error or (
            f"rc={proc_pidinfo_rc}, returned_pid={info.pbi_pid}, "
            f"start={info.pbi_start_tvsec}.{info.pbi_start_tvusec:06d}"
        )
        print(
            "runner-maintain: failed to read exact macOS process start time "
            f"for Listener pid {pid} via proc_pidinfo: {detail}",
            file=sys.stderr,
        )
        sys.exit(1)

if stamp is None:
    wall_clock = started[:6]
    candidates = set()
    for is_dst in (0, 1):
        candidate_fields = list(started)
        candidate_fields[8] = is_dst
        candidate = time.mktime(tuple(candidate_fields))
        if time.localtime(candidate)[:6] == wall_clock:
            candidates.add(candidate)
    if not candidates:
        candidates.add(time.mktime(started))
    expected_start = time.time() - elapsed
    stamp = min(candidates, key=lambda candidate: abs(candidate - expected_start))
# ps reports lstart at one-second resolution. Use that reported boundary
# exactly only in the portable/test fallback. On production macOS, the libproc
# branch retains the kernel's microseconds so a previous incarnation's log
# written earlier in the same wall-clock second remains older than the marker.
os.utime(marker, (stamp, stamp))
PY

# Sets the caller's ps_command/process_timing for Listener pid "$pid".
listener_incarnation_process_timing() {
  # BSD ps localizes lstart (for example ``dim. 19 juil.`` under fr_FR), while
  # the strict parser below intentionally consumes one stable English layout.
  # Pin only this probe to the C locale so caller locale cannot break healthy
  # start/canary verification.
  ps_command="$(command -v ps || true)"
  if [[ -z "$ps_command" ]]; then
    printf 'runner-maintain: failed to locate ps while reading process start time for Listener pid %s of %s.\n' \
      "$pid" "$runner_name" >&2
    exit 1
  fi
  if ! process_timing="$(LC_ALL=C "$ps_command" -p "$pid" -o lstart= -o etime=)" || \
     [[ -z "${process_timing// /}" ]]; then
    printf 'runner-maintain: failed to read process start time for Listener pid %s of %s (ps -o lstart,etime).\n' \
      "$pid" "$runner_name" >&2
    exit 1
  fi
}

listener_incarnation_marker() {
  # Freshness marker for verifying an ALREADY-RUNNING Listener: a file whose
  # mtime is the current Listener's process start. verify_started then only
  # accepts a Runner log created by THIS incarnation — historical session
  # lines from a previous process must never satisfy verification.
  local pid="$1"
  local marker marker_rc process_timing ps_command

  listener_incarnation_process_timing
  set +e
  marker="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-incarnation.XXXXXX")"
  marker_rc=$?
  set -e
  if [[ "$marker_rc" -ne 0 || -z "$marker" || ! -f "$marker" ]]; then
    [[ "$marker_rc" -ne 0 ]] || marker_rc=1
    printf 'runner-maintain: failed to create start-time marker for Listener pid %s of %s (mktemp rc=%s).\n' \
      "$pid" "$runner_name" "$marker_rc" >&2
    return "$marker_rc"
  fi
  if ! LC_ALL=C "$RUNNER_MAINTAIN_PYTHON" -I - \
    "$marker" "$process_timing" "$pid" "$ps_command" <<<"$LISTENER_START_STAMP_PY"
  then
    rm -f "$marker"
    printf 'runner-maintain: failed to stamp start-time marker for Listener pid %s of %s.\n' \
      "$pid" "$runner_name" >&2
    exit 1
  fi
  echo "$marker"
}

verify_replacement_started() {
  local expected_previous_pid="${1:-}"
  local operation_freshness_marker="${2:-}"
  local started_at="$SECONDS"
  local elapsed replacement_listener replacement_marker

  while true; do
    replacement_listener="$(listener_pid)"
    if [[ -n "$replacement_listener" && "$replacement_listener" != "$expected_previous_pid" ]]; then
      # Authenticate the session against this exact Listener incarnation.
      # A transient KeepAlive Listener can write a healthy log after the
      # pre-kickstart marker, exit, and leave a different replacement process
      # behind.  Its log predates this process-start marker and its PID cannot
      # satisfy verify_started's exact-listener gate.
      replacement_marker="$(listener_incarnation_marker "$replacement_listener")"
      # The log must be newer than BOTH the exact process start and the
      # operation marker established after the old Listener was frozen.  The
      # former rejects a transient predecessor; the latter rejects a late log
      # write from the quiesced predecessor when fake/low-resolution process
      # timestamps predate the mutation boundary.
      verify_started "$replacement_marker" "$expected_previous_pid" \
        "$replacement_listener" "$operation_freshness_marker"
      rm -f "$replacement_marker"
      return 0
    fi
    elapsed=$(( SECONDS - started_at ))
    if [[ "$elapsed" -ge "$verify_timeout_s" ]]; then
      printf 'runner-maintain: %s did not expose a replacement Listener within %ss (previous pid=%s, current pid=%s).\n' \
        "$runner_name" "$verify_timeout_s" "${expected_previous_pid:-none}" \
        "${replacement_listener:-none}" >&2
      exit 1
    fi
    sleep 1
  done
}

case "$action" in
  start|restart|kickstart|canary-relaunch)
    # Fail before install/stop/unload if the required verifier/applicator is
    # unavailable; never take healthy capacity down only to discover that the
    # persistence repair cannot run.
    require_persistence_helper
    ;;
esac

case "$action" in
  stop)
    stop_service
    echo "runner-maintain: $runner_name stopped."
    ;;
  start)
    install_service_if_missing "START"
    current_listener="$(listener_pid)"
    if launchagent_loaded && [[ -n "$current_listener" ]] && persistence_is_valid &&
       loaded_launchagent_persistence_is_valid; then
      echo "runner-maintain: $runner_name already started."
      # Bind verification to THIS Listener incarnation: without a freshness
      # floor, session lines in a previous incarnation's log would report a
      # Listener healthy even though the current process never connected.
      marker="$(listener_incarnation_marker "$current_listener")"
      verify_started "$marker" "" "$current_listener"
      rm -f "$marker"
    else
      prepare_stopped_persistent_service
      marker="$(new_session_marker)"
      start_service
      verify_replacement_started "" "$marker"
      rm -f "$marker"
    fi
    echo "runner-maintain: $runner_name started."
    ;;
  restart)
    prepare_stopped_persistent_service
    marker="$(new_session_marker)"
    start_service
    verify_replacement_started "" "$marker"
    rm -f "$marker"
    echo "runner-maintain: $runner_name restarted."
    ;;
  kickstart)
    # A Listener is identified by runner root, not by the selected launchd
    # label. install_service_if_missing also proves this plist is the sole
    # owner before freezing any root-matching Listener or asking launchd to
    # start the selected label.
    install_service_if_missing "KICKSTART"
    if ! persistence_is_valid; then
      prepare_stopped_persistent_service
      marker="$(new_session_marker)"
      start_service
    elif ! launchagent_loaded; then
      current_listener="$(listener_pid)"
      if [[ -n "$current_listener" ]]; then
        printf 'runner-maintain: KICKSTART REFUSED — %s has unloaded LaunchAgent %s but orphan Listener pid %s; refusing to start a duplicate session.\n' \
          "$runner_name" "${label:-<missing>}" "$current_listener" >&2
        exit 1
      fi
      marker="$(new_session_marker)"
      start_service
    else
      [[ -n "$label" ]] || {
        echo "runner-maintain: no LaunchAgent plist found for $runner_name" >&2
        exit 1
      }
      previous_listener="$(listener_pid)"
      if [[ -n "$previous_listener" ]]; then
        quiesce_listener_for_operation KICKSTART "$previous_listener"
        marker="$(new_session_marker)"
        revalidate_quiesced_listener_after_marker KICKSTART "$previous_listener" "$marker"
        run_launchctl_mutation "KICKSTART" \
          "verified LaunchAgent label=$label, plist=$plist" \
          kickstart -k "gui/$(id -u)/$label"
      else
        assert_still_idle "KICKSTART"
        marker="$(new_session_marker)"
        # A loaded KeepAlive job can respawn while new_session_marker crosses
        # the filesystem timestamp boundary. Re-read the Listener after that
        # delay and, if one appeared, freeze it and prove that it owns neither
        # a Worker nor a pending lease before using the killing kickstart.
        previous_listener="$(listener_pid)"
        if [[ -n "$previous_listener" ]]; then
          quiesce_listener_for_operation KICKSTART "$previous_listener"
          revalidate_quiesced_listener_after_marker KICKSTART "$previous_listener" "$marker"
          # The Listener raced in after the first marker and could have written
          # healthy session lines newer than it. Replace the freshness floor
          # while that exact incarnation is frozen, then revalidate before
          # killing it so its log can never authenticate the replacement.
          rm -f "$marker"
          marker="$(new_session_marker)"
          revalidate_quiesced_listener_after_marker KICKSTART "$previous_listener" "$marker"
          run_launchctl_mutation "KICKSTART" \
            "verified LaunchAgent label=$label, plist=$plist" \
            kickstart -k "gui/$(id -u)/$label"
        else
          assert_still_idle "KICKSTART"
          # With no process to replace, omit -k. If launchd races this final
          # probe and starts a Listener, plain kickstart leaves it alive rather
          # than killing it in the accept-to-spawn lease window.
          run_launchctl_mutation "KICKSTART" \
            "verified LaunchAgent label=$label, plist=$plist" \
            kickstart "gui/$(id -u)/$label"
        fi
      fi
    fi
    verify_replacement_started "${previous_listener:-}" "$marker"
    # launchctl may return while the frozen old Listener is still visible.
    # Keep recovery ownership through verification, then clear it only after
    # the replacement Listener is proven live.  Reconciling immediately after
    # launchctl could leave EXIT cleanup to SIGCONT a dead or recycled PID.
    reconcile_quiesced_listener_after_mutation "KICKSTART"
    rm -f "$marker"
    echo "runner-maintain: $runner_name kickstarted ($label)."
    ;;
  canary-relaunch)
    install_service_if_missing "CANARY"
    if ! persistence_is_valid; then
      prepare_stopped_persistent_service
      marker="$(new_session_marker)"
      start_service
      verify_replacement_started "" "$marker"
      rm -f "$marker"
    else
      # Same incarnation-binding as the already-running start path: the
      # pre-canary health proof must come from the CURRENT Listener's log,
      # never historical session lines of a replaced process.
      current_listener="$(listener_pid)"
      [[ -n "$current_listener" ]] || {
        echo "runner-maintain: CANARY REFUSED — $runner_name has no Listener to exercise." >&2
        exit 1
      }
      marker="$(listener_incarnation_marker "$current_listener")"
      verify_started "$marker" "" "$current_listener"
      rm -f "$marker"
    fi
    assert_still_idle "CANARY"
    previous_listener="$(listener_pid)"
    [[ -n "$previous_listener" ]] || {
      echo "runner-maintain: CANARY REFUSED — $runner_name has no Listener to exercise." >&2
      exit 1
    }
    w="$(worker_pid)"
    if [[ -n "$w" ]]; then
      printf 'runner-maintain: CANARY REFUSED — %s acquired Worker pid %s immediately before signal; no process was signalled.\n' \
        "$runner_name" "$w" >&2
      exit 1
    fi
    # Freeze the Listener first, then perform one last Worker probe while it
    # cannot accept a queued job. If a Worker appeared before the freeze landed,
    # resume the Listener and refuse without sending the relaunch signal.
    quiesce_listener_for_canary "$previous_listener"
    marker="$(new_session_marker)"
    revalidate_quiesced_listener_after_marker CANARY "$previous_listener" "$marker"
    terminate_quiesced_listener_for_canary "$previous_listener"
    verify_replacement_started "$previous_listener" "$marker"
    rm -f "$marker"
    echo "runner-maintain: $runner_name KeepAlive canary passed; launchd replaced Listener pid $previous_listener."
    ;;
esac

else
  # Non-privileged: a bare ``bash runner-maintain.sh`` bypassed the
  # ``#!/bin/bash -p`` shebang. Recover into privileged mode via the absolute,
  # unshadowable /bin/bash -p. ``exec`` here may itself be an exported function,
  # but that is harmless: the privileged body above never executed, so no
  # drain/mutate action occurred -- the reserved-word gate, not this branch, is
  # the safety guarantee.
  exec /bin/bash -p "$0" "$@"
  # If ``exec`` was shadowed to a no-op it fell through to here. ``printf`` and
  # ``exit`` are both shadowable builtins, so we must NOT rely on ``exit 78`` for
  # the failure status: with an exported no-op ``exit``, the branch would reach
  # EOF with status 0 and a caller gating on our success could mutate an
  # undrained host (hstack#1457). ``printf`` is a best-effort message (it may be
  # a no-op too), but the branch ENDS with the reserved-word conditional
  # ``[[ -o privileged ]]`` -- a reserved word CANNOT be shadowed, and it queries
  # the real shell option (not any env var an attacker can supply), so in this
  # else branch (reached precisely because privileged is off) it is deterministic
  # non-zero and becomes the script exit status.
  printf 'runner-maintain.sh: refusing to run without bash privileged mode; run the script directly so its #!/bin/bash -p shebang applies\n' >&2
  [[ -o privileged ]]
fi
