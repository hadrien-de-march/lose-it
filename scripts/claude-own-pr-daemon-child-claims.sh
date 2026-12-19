# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 4 of 25 (child-claims). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_resolve_claim_script_for_release() {
  local startup_claim_repo_root preferred
  startup_claim_repo_root="$(_startup_claim_repo_root)"
  if [[ -n "$startup_claim_repo_root" ]]; then
    preferred="${startup_claim_repo_root}/scripts/worktree-claim.sh"
    if [[ -f "$preferred" ]]; then
      printf '%s\n' "$preferred"
      return 0
    fi
  fi
  local primary="${DRIVE_REPO_PATH}/scripts/worktree-claim.sh"
  if [[ -f "$primary" ]]; then
    printf '%s\n' "$primary"
    return 0
  fi
  local shared_repo_var shared_repo fallback
  shared_repo_var="$(_repo_env_var_name REPO)"
  shared_repo="${!shared_repo_var:-}"
  if [[ -n "$shared_repo" ]]; then
    fallback="${shared_repo}/scripts/worktree-claim.sh"
    if [[ -f "$fallback" ]]; then
      printf '%s\n' "$fallback"
      return 0
    fi
  fi
  return 1
}

_release_unused_startup_claim_if_needed_on_already_running() {
  [[ "${OWN_PR_DAEMON_AUTOCLAIMED:-}" == "1" ]] || return 0
  local slot owns_requested_rc=0
  slot="$(_startup_claim_slot)"
  [[ -n "$slot" ]] || return 0
  _running_daemon_owns_requested_startup_claim
  owns_requested_rc=$?
  if (( owns_requested_rc == 0 )); then
    return 0
  fi
  if (( owns_requested_rc == 2 )); then
    log_err "startup-claim state unreadable for already-running daemon; leaving slot ${slot} untouched"
    return 1
  fi
  _release_startup_claim
}

_heartbeat_startup_claim() {
  _run_startup_claim_command heartbeat touch-heartbeat
}

_release_startup_claim() {
  _run_startup_claim_command release release
}

# Run worktree-claim.sh SUBCOMMAND on the startup-claim slot (LABEL names the step in diagnostics). Shared by
# _heartbeat_startup_claim and _release_startup_claim, which carried it verbatim with two words changed (#1489).
_run_startup_claim_command() {
  local label="$1" subcommand="$2"
  [[ "${OWN_PR_DAEMON_AUTOCLAIMED:-}" == "1" ]] || return 0
  local slot
  slot="$(_startup_claim_slot)"
  [[ -n "$slot" ]] || return 0

  local claim_script
  claim_script="$(_resolve_claim_script_for_release || true)"
  if [[ -z "$claim_script" ]]; then
    _log_unresolved_startup_claim_script "$label" "$slot"
    return 1
  fi

  local command_output="" command_rc=0 repo_env_assignment=""
  repo_env_assignment="$(_startup_claim_repo_env_assignment || true)"
  if [[ -n "$repo_env_assignment" ]]; then
    command_output="$(env "$repo_env_assignment" bash "$claim_script" "$subcommand" "$slot" 2>&1)" || command_rc=$?
  else
    command_output="$(bash "$claim_script" "$subcommand" "$slot" 2>&1)" || command_rc=$?
  fi
  if (( command_rc != 0 )); then
    if [[ -n "$repo_env_assignment" ]]; then
      log_err "startup-claim ${label} failed: command='env $repo_env_assignment bash $claim_script $subcommand $slot' exit_code=${command_rc} stdout_stderr=$(_clip_for_log "$command_output" 240)"
    else
      log_err "startup-claim ${label} failed: command='bash $claim_script $subcommand $slot' exit_code=${command_rc} stdout_stderr=$(_clip_for_log "$command_output" 240)"
    fi
    return 1
  fi
  return 0
}

# Name every place worktree-claim.sh was looked for when the startup-claim LABEL step cannot find it (#1489).
_log_unresolved_startup_claim_script() {
  local label="$1" slot="$2"
  local startup_claim_repo_root primary shared_repo_var shared_repo fallback
  startup_claim_repo_root="$(_startup_claim_repo_root)"
  primary="${DRIVE_REPO_PATH}/scripts/worktree-claim.sh"
  shared_repo_var="$(_repo_env_var_name REPO)"
  shared_repo="${!shared_repo_var:-}"
  fallback="<no ${shared_repo_var} env set and no startup-claim repo root>"
  if [[ -n "$startup_claim_repo_root" ]]; then
    fallback="${startup_claim_repo_root}/scripts/worktree-claim.sh"
  elif [[ -n "$shared_repo" ]]; then
    fallback="${shared_repo}/scripts/worktree-claim.sh"
  fi
  if [[ -n "$shared_repo" ]]; then
    fallback="${fallback} | ${shared_repo}/scripts/worktree-claim.sh"
  fi
  log_err "startup-claim ${label}: cannot resolve worktree-claim.sh for slot ${slot} (tried primary=${primary} fallback=${fallback})"
}

# ---------------------------------------------------------------------------
# Per-child worktree isolation (hstack#1330)
#
# The installed LaunchAgent runs the loop with the SHARED Dropbox-synced
# checkout as WorkingDirectory (``hstack daemon _service-run`` exec's
# ``bash $script _loop`` after chdir-ing to ``<PREFIX>_REPO``), so a
# ``/own-pr`` child spawned with ``cd "$DRIVE_REPO_PATH"`` inherits that
# shared checkout. When the child runs ``git checkout <feature-branch>``
# it flips the shared checkout off ``main`` and corrupts every other
# agent's working copy via Dropbox sync (the Dropbox-safety rule).
#
# The fix: before every spawn, claim a dedicated EXTERNAL worktree via
# ``worktree-claim.sh`` and run the child there, and fail closed (refuse
# to spawn) whenever the resolved child cwd is — or resolves to — the
# shared checkout, even if the allocation failed.
# ---------------------------------------------------------------------------

# Canonical absolute path of the SHARED (Dropbox-synced) checkout: the
# root the child must NEVER run in. This is ``DRIVE_REPO_PATH`` WITHOUT the
# ``<PREFIX>_DAEMON_REPO_ROOT`` override, i.e. ``<PREFIX>_REPO`` (or the
# script's own repo root when that env var is unset — the launchd case).
_daemon_shared_checkout_root() {
  local raw="${!_var_repo_path:-$REPO_ROOT}"
  [[ -n "$raw" ]] || return 0
  if [[ -d "$raw" ]]; then
    ( cd "$raw" 2>/dev/null && pwd -P ) || printf '%s\n' "$raw"
  else
    printf '%s\n' "$raw"
  fi
}

# worktree-claim agent slug for the per-child worktree pool. Overridable
# so a host running several claude daemons can segregate pools; the
# default is a fixed, project-neutral slug.
_child_worktree_agent() {
  printf '%s\n' "${CLAUDE_DAEMON_CHILD_WORKTREE_AGENT:-claude-own-pr}"
}

# Resolve the ``worktree-claim.sh`` used to claim/release per-child
# worktrees. The SHARED checkout is preferred (worktrees are registered in
# its ``.git``); ``DRIVE_REPO_PATH`` is the fallback for launches whose
# shared checkout lacks the script. Stdout = script path; rc=1 when none
# is found.
_resolve_child_worktree_claim_script() {
  local shared_root primary
  shared_root="$(_daemon_shared_checkout_root)"
  if [[ -n "$shared_root" ]]; then
    primary="${shared_root}/scripts/worktree-claim.sh"
    if [[ -f "$primary" ]]; then
      printf '%s\n' "$primary"
      return 0
    fi
  fi
  if [[ -n "${DRIVE_REPO_PATH:-}" && -f "${DRIVE_REPO_PATH}/scripts/worktree-claim.sh" ]]; then
    printf '%s\n' "${DRIVE_REPO_PATH}/scripts/worktree-claim.sh"
    return 0
  fi
  return 1
}

# Claim a dedicated EXTERNAL worktree for ONE ``/own-pr`` child. On
# success writes two lines — ``<worktree-path>`` then ``<slot>`` — to the
# caller-supplied ``out_file`` and returns 0; on any failure logs the
# reason and returns non-zero so the caller fails closed rather than
# falling back to the shared checkout.
#
# The claim is run as a DIRECT child of THIS (the long-lived drive_pr
# spawn) process — NOT captured in a ``$(...)`` subshell — for two
# reasons (both hstack#1330 follow-ups):
#
#   * HIGH-3 (live holder pid): ``worktree-claim.sh claim`` records the
#     holder pid into ``.hstack-claim-pid`` as ``${PPID}`` on the
#     assumption the caller runs ``eval "$(claim)"`` from a long-lived
#     shell. A ``$(...)`` capture forks a throwaway subshell whose pid is
#     dead before ``claude`` starts, so the committed-worktree GC
#     (``src/hstack/worktree/gc.py`` DEAD_CLAIM: token + dead pid)
#     reclaims the slot out from under the running session. Running the
#     claim as ``bash … claim … >"$out_file"`` directly, invoked by the
#     caller WITHOUT ``$(...)``, makes ``${PPID}`` the long-lived drive_pr
#     subshell that owns ``claude`` and releases the slot in ``cleanup``.
#
#   * HIGH-1 (fresh claim per child): worktree-claim.sh reuses
#     ``${PREFIX}_CLAIM_TOKEN`` / ``HSTACK_CLAIM_TOKEN`` when set and
#     treats an existing same-token lock as a *reclaim*. The daemon
#     inherits its own startup-claim token/slot env; without scrubbing it
#     two concurrent ``/own-pr`` children would be handed the SAME slot
#     and share one worktree. Unset the inherited claim-token / slot env
#     so each child gets a distinct fresh claim.
_claim_child_worktree() {
  local pr="${1:-}" out_file="${2:-}" claim_script
  local __r__child_claim_script_or_refuse=''
  _child_claim_script_or_refuse
  [[ -z "$__r__child_claim_script_or_refuse" ]] || return "$__r__child_claim_script_or_refuse"
  local agent claim_rc=0
  agent="$(_child_worktree_agent)"
  # HIGH-1: scrub the daemon-inherited claim-token / slot env so the child
  # gets a FRESH claim (a matching token would reclaim a sibling's slot).
  # worktree-claim.sh reads both the generic ``HSTACK_*`` names and the
  # repo-scoped ``${PREFIX}_*`` names; unset both. ``env -u`` execs the
  # claim in place, so the recorded ``${PPID}`` is still THIS process.
  local -a _unset_claim_env=(-u HSTACK_CLAIM_TOKEN -u HSTACK_WORKTREE_SLOT)
  _unset_prefixed_claim_env
  local claim_raw_file="${out_file}.raw"
  rm -f "$claim_raw_file"
  # HIGH-3: run the claim directly (no ``$(...)`` capture) so its ``${PPID}``
  # is the long-lived caller, not a subshell that dies before ``claude``.
  env "${_unset_claim_env[@]}" bash "$claim_script" claim "$agent" >"$claim_raw_file" 2>>"$LOGFILE" || claim_rc=$?
  if (( claim_rc != 0 )); then
    log_err "drive_pr: PR #${pr} worktree claim failed (agent=${agent}, script=${claim_script}, rc=${claim_rc}); pool-exhaustion detail above in the daemon log"
    rm -f "$claim_raw_file"
    return 1
  fi
  local wt_path slot token
  _read_child_claim_exports
  rm -f "$claim_raw_file"
  if [[ -z "$wt_path" ]]; then
    log_err "drive_pr: PR #${pr} worktree claim emitted no WORKTREE_PATH (agent=${agent}); refusing to spawn in the shared checkout"
    return 1
  fi
  printf '%s\n%s\n%s\n' "$wt_path" "$slot" "$token" >"$out_file"
}

# Refuse without an output file or a worktree-claim.sh to claim with
# Split out of _claim_child_worktree for the size cap (#1489) and called in place, so it runs in
# _claim_child_worktree's scope.
_child_claim_script_or_refuse() {
  if [[ -z "$out_file" ]]; then
    log_err "drive_pr: PR #${pr} _claim_child_worktree called without an output file (internal error)"
    __r__child_claim_script_or_refuse=1
    return 0
  fi
  claim_script="$(_resolve_child_worktree_claim_script || true)"
  if [[ -z "$claim_script" ]]; then
    log_err "drive_pr: PR #${pr} cannot claim a child worktree — worktree-claim.sh not found under shared checkout '$(_daemon_shared_checkout_root)' or DRIVE_REPO_PATH '${DRIVE_REPO_PATH:-}'"
    __r__child_claim_script_or_refuse=1
    return 0
  fi
  return 0
}


# Read the worktree path, slot and token from the claim's export lines
# Split out of _claim_child_worktree for the size cap (#1489) and called in place, so it runs in
# _claim_child_worktree's scope.
_read_child_claim_exports() {
  wt_path="$(sed -n 's/^export WORKTREE_PATH="\(.*\)"$/\1/p' "$claim_raw_file" | head -n1)"
  slot="$(sed -n 's/^export HSTACK_WORKTREE_SLOT="\(.*\)"$/\1/p' "$claim_raw_file" | head -n1)"
  # HIGH (round 3): the scrubbed claim above minted a FRESH per-slot session
  # token (env was unset, so worktree-claim generated a new UUID and stored it
  # in the slot lock). Capture the token it emitted so the matching release can
  # present the SAME token; otherwise the release runs with the daemon's startup
  # token, ``cmd_release``'s ``_session_token`` mismatch reports "owned by a
  # different session", the ``|| true`` cleanup swallows it, and every finished
  # child leaks its pool slot until exhaustion fail-closes all spawns.
  token="$(sed -n 's/^export HSTACK_CLAIM_TOKEN="\(.*\)"$/\1/p' "$claim_raw_file" | head -n1)"
  return 0
}


# Also unset the repo-prefixed claim token and slot variables when the prefix is not HSTACK
# Split out of _claim_child_worktree for the size cap (#1489) and called in place, so it runs in
# _claim_child_worktree's scope.
_unset_prefixed_claim_env() {
  local _prefixed_token_var _prefixed_slot_var
  _prefixed_token_var="$(_repo_env_var_name CLAIM_TOKEN)"
  _prefixed_slot_var="$(_repo_env_var_name WORKTREE_SLOT)"
  if [[ "$_prefixed_token_var" != "HSTACK_CLAIM_TOKEN" ]]; then
    _unset_claim_env+=(-u "$_prefixed_token_var")
  fi
  if [[ "$_prefixed_slot_var" != "HSTACK_WORKTREE_SLOT" ]]; then
    _unset_claim_env+=(-u "$_prefixed_slot_var")
  fi
  return 0
}


# Release a per-child worktree slot claimed by ``_claim_child_worktree``.
# No-op on an empty slot; best-effort otherwise (logs but never aborts the
# caller's cleanup path).
_release_child_worktree() {
  local slot="${1:-}" token="${2:-}"
  [[ -n "$slot" ]] || return 0
  local claim_script
  claim_script="$(_resolve_child_worktree_claim_script || true)"
  if [[ -z "$claim_script" ]]; then
    log_err "drive_pr: cannot release child worktree slot '${slot}' — worktree-claim.sh not found"
    return 1
  fi
  # HIGH (round 3): present the SAME session token the scrubbed claim minted for
  # this slot, so ``cmd_release``'s ``_session_token`` matches the slot's stored
  # token and does not refuse as "owned by a different session". Export it under
  # both the generic and repo-scoped names ``worktree-claim`` resolves. When the
  # token is empty (claim did not emit one), fall through to the daemon's
  # inherited env — the pre-round-3 behavior.
  local -a _release_env=()
  if [[ -n "$token" ]]; then
    _release_env=(env "HSTACK_CLAIM_TOKEN=$token")
    local _rel_prefixed_token_var
    _rel_prefixed_token_var="$(_repo_env_var_name CLAIM_TOKEN)"
    if [[ "$_rel_prefixed_token_var" != "HSTACK_CLAIM_TOKEN" ]]; then
      _release_env+=("$_rel_prefixed_token_var=$token")
    fi
  fi
  local release_output release_rc=0
  # ``--quarantine-on-refusal`` (worktree-claim.sh v0.7.5+): a /own-pr child is
  # released from every failure path (lease-heartbeat loss, cmd_stop SIGTERM, a
  # crashed child) — exactly the states where the worktree still holds
  # uncommitted or unpushed work, for which a flag-less ``release`` REFUSES and
  # returns non-zero. The caller's cleanup runs this best-effort (``|| true``),
  # so a bare refusal would permanently LEAK the fixed-size pool slot until the
  # daemon-loop exit GC, exhausting the pool and fail-closing every subsequent
  # PR (hstack#1330). Quarantine-on-refusal moves the worktree aside (preserving
  # its work as an incident) and frees the slot, matching the sibling codex
  # daemon's already-hardened release (codex_own_pr/_child_salvage.py, QTP
  # 2026-04-25 leak incident).
  # ``${arr+"${arr[@]}"}``: the empty-``token`` fall-through documented above
  # leaves ``_release_env`` empty on purpose, and bash 3.2 under ``set -u``
  # treats expanding an empty array as an unbound variable (hstack#1325) — a
  # bare ``"${_release_env[@]}"`` would abort the release and LEAK the pool slot
  # on exactly the path the fall-through exists to serve. Empty expands to zero
  # words, so ``bash`` becomes the command, which is the intended behavior.
  release_output="$(${_release_env+"${_release_env[@]}"} bash "$claim_script" release --quarantine-on-refusal "$slot" 2>&1)" || release_rc=$?
  if (( release_rc != 0 )); then
    log_err "drive_pr: child worktree release failed (slot=${slot}, rc=${release_rc}): $(_clip_for_log "$release_output")"
    return 1
  fi
  return 0
}

# Terminate a live ``/own-pr`` ``claude`` child (and its descendants) and
# WAIT for it to exit (hstack#1330 HIGH-2). Called from the drive_pr
# ``cleanup`` trap BEFORE ``_release_child_worktree`` so the per-child slot
# is NEVER returned to the pool while a ``claude``/``git`` process is still
# running inside its worktree. On a ``cmd_stop`` SIGTERM the trap fires
# while ``wait "$claude_pid"`` is active; the pre-fix ordering released the
# worktree first and only killed ``claude`` on the heartbeat-failure path,
# so a stop/restart handed a still-occupied slot to the next child.
#
# End this drive's claude session on the way out, and SAY whether it worked.
#
# Must be called DIRECTLY (in-process, not via ``$(...)``) so ``wait`` reaps the
# caller's own background child. Args: $1 = this drive's child record
# (cross-checked, never acted on when it names another pid), $2 = the in-scope
# ``$claude_pid`` -- the wrapper this shell launched and has NOT reaped, and the
# ONLY pid this cleanup signals.
#
# SIGTERM to that wrapper, then ``wait``. The wrapper ends the process group of
# ITS own un-reaped child and reaps it under its own bounded cap, so the group
# is gone by the time ``wait`` returns; that is what lets the worktree slot be
# released safely afterwards. Nothing here signals a process group, and nothing
# here SIGKILLs the wrapper: SIGKILL cannot be handled, so it would leave claude
# running with no holder and no lifeline -- the one way to strand a session.
# rc=1 when the wrapper did not exit, and the caller treats that as STRANDED.
# WRITE DOWN that a wrapper exited UNACCOUNTED. Shared by the two places that
# can observe that status, because they were not sharing it: ``drive_pr`` did
# all of this and the cleanup path did none of it, so whichever ran FIRST
# decided whether the verdict was ever recorded (agent-review HIGH on
# hstack#1633 round 39).
#
# The status is a fact only the shell that waited on the wrapper ever sees, and
# a later stop reads the wrapper's ABSENCE as proof its group ended unless this
# mark is there. Always rc=0: what to do about the failure is the caller's
# question, and both callers already answer it by refusing to report a clean
# stop.
_own_pr_persist_unaccounted_verdict() {
  local pr="$1" pid="$2" pid_file="$3" status="$4"
  if _own_pr_mark_record_unaccounted "$pid_file" "wrapper ${pid} exited ${status} (could not account for claude's process group)"; then
    return 0
  fi
  # The mark is what a later stop reads, what the launch gate refuses on, and
  # what the lease keep-alive beats for. Without it all three go blind, so this
  # escalates to the daemon-wide stranded record -- which ``drive_pr`` refuses
  # to launch past -- rather than degrading to a log line (agent-review HIGH on
  # hstack#1633 round 32).
  if _record_stranded_stop "PR #${pr}: claude session wrapper ${pid} exited ${status} (UNACCOUNTED) and that verdict could not be written to ${pid_file}'s mark"; then
    log_err "drive_pr: PR #${pr}: the UNACCOUNTED verdict could NOT be written down, so the daemon-wide stranded record ${STRANDED_FILE} was written instead; no writer will be launched until an operator removes it"
  else
    log_err "drive_pr: PR #${pr}: NEITHER the UNACCOUNTED mark nor the daemon-wide stranded record could be written; a later stop may read this wrapper's absence as proof that claude's process group is gone -- end whatever is still running by hand and inspect ${pid_file}"
  fi
  return 0
}
