# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 19 of 25 (drive-pr-dispatch). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Reserve a path a child will CREATE to say it is running: make it, then remove
# it, so its later EXISTENCE is the child signal rather than a leftover. Prints
# the path; rc=1 with the reason logged. $1 names the caller for the log.
#
# One definition because both launchers reserve a path and must not drift on
# what "reserved" means -- and inlining it put the lifeline holder over the
# 30-line fleet cap at 32 (agent-review MEDIUM on hstack#1633 round 39).
_own_pr_reserve_readiness_path() {
  local _what="$1" _mk_err="" _path=""
  _mk_err="$(mktemp 2>&1)" || {
    log_err "${_what}: could not create the readiness file (${_mk_err:-no diagnostic}); refusing to report a child this shell cannot confirm"
    return 1
  }
  _path="$_mk_err"
  # The THIRD readiness-path clear, and the one missed when the other two were
  # routed through the shared helper: same family, same swallowed diagnostic,
  # so the refusal named the path and not whether permissions, a read-only
  # filesystem or an I/O error caused it (agent-review MEDIUM on hstack#1633
  # round 46). Enumerated by a test now, so a fourth cannot appear silently.
  if ! _own_pr_clear_readiness_path "$_path"; then
    log_err "${_what}: could not clear the readiness path ${_path} (rm said: ${_OWN_PR_READY_RM_ERR:-<no output>}); its readiness could not be told apart from a stale file"
    return 1
  fi
  printf '%s' "$_path"
}

_own_pr_start_lifeline_holder() {
  local parent=$$ ready=""
  ready="$(_own_pr_reserve_readiness_path "child-claude: lifeline holder")" || return 1
  # Descriptor 9 is INHERITED and simply left open: perl closes nothing above
  # stderr, so holding it needs no code, and it goes when this process goes.
  # ``8<&-`` drops the read end, which the holder has no use for.
  #
  # The holder creates $ready FIRST. ``$!`` is set the moment bash forks and
  # says nothing about whether perl ran, so it cannot be the evidence: a holder
  # that never started left descriptor 9 unheld, every reader at EOF, and the
  # sessions ended while this shell reported a working lifeline (agent-review
  # HIGH on hstack#1633 round 35).
  perl -e '
    my ($parent, $ready) = @ARGV;
    open(my $fh, ">", $ready) or exit 1;
    close($fh) or exit 1;
    $SIG{TERM} = sub { exit 0 };
    while (getppid() == $parent) { select undef, undef, undef, 0.2; }
    exit 0;
  ' "$parent" "$ready" 8<&- >/dev/null 2>>"${LOGFILE:-/dev/stderr}" &
  OWN_PR_LIFELINE_HOLDER_PID=$!
  local _rc=0
  _own_pr_wait_for_ready "$ready" "$OWN_PR_LIFELINE_HOLDER_PID" \
    "child-claude: lifeline holder" || _rc=$?
  # Same helper, so this path reports its cause too rather than being the one
  # place that still swallows it.
  _own_pr_clear_readiness_path "$ready" || \
    log_err "child-claude: could not clear the readiness path ${ready} (rm said: ${_OWN_PR_READY_RM_ERR:-<no output>}); a stale file there would make the next readiness wait succeed without a child."
  if (( _rc != 0 )); then
    log_err "child-claude: the lifeline holder is NOT running; descriptor 9 would be dropped with nothing holding the write end, so every claude session would read EOF at once and end"
    OWN_PR_LIFELINE_HOLDER_PID=""
    return 1
  fi
  return 0
}

# THE CUT, on purpose: end the holder, which is this shell's own un-reaped
# child, and wait for it. Its exit closes the last write end, so every wrapper
# sees EOF and ends the process group of its own child. Idempotent: a second
# call finds no holder and says nothing.
_own_pr_cut_lifeline() {
  [[ -n "${OWN_PR_LIFELINE_HOLDER_PID:-}" ]] || return 0
  kill -TERM "$OWN_PR_LIFELINE_HOLDER_PID" 2>/dev/null || true
  wait "$OWN_PR_LIFELINE_HOLDER_PID" 2>/dev/null || true
  OWN_PR_LIFELINE_HOLDER_PID=""
  return 0
}

# What occupies $1, for a diagnostic: the kind of thing that is there, or
# ``nothing`` when the path is absent.
_own_pr_describe_path_kind() {
  local path="$1"
  [[ -e "$path" || -L "$path" ]] || { printf 'nothing'; return 0; }
  [[ -L "$path" ]] && { printf 'a symlink'; return 0; }
  [[ -d "$path" ]] && { printf 'a directory'; return 0; }
  [[ -p "$path" ]] && { printf 'a FIFO'; return 0; }
  [[ -f "$path" ]] && { printf 'a regular file'; return 0; }
  printf 'a special file'
}

# Belt and braces: drop any inherited copy of the write end. Since round 34 the
# loop does not hold one -- the holder does -- so in the daemon this closes a
# descriptor that is already closed, which is a no-op and not an error. It stays
# because a harness (or a future caller) may hand a shell the write end
# directly, and because it costs nothing to make "this process must not pin the
# lifeline" explicit at the two places that matter.
_own_pr_drop_lifeline_write_end() {
  exec 9>&-
}

drive_pr() {
  local pr="$1" action="$2"
  local marker="$ACTIVE_DIR/$pr"
  local pr_log="$STATE_DIR/pr-$pr.log"
  local __r__drive_pr_refuse_unaccounted='' __r__drive_pr_check_marker='' __r__drive_pr_route_infra='' __r__drive_pr_build_prompt='' __r__drive_pr_try_daemon_defer=''
  _drive_pr_refuse_unaccounted
  [[ -z "$__r__drive_pr_refuse_unaccounted" ]] || return "$__r__drive_pr_refuse_unaccounted"
  local HSTACK_PR_WRITER_LEASE_TOKEN="" HSTACK_PR_WRITER_LEASE_PR="" HSTACK_PR_WRITER_LEASE_REPO="" HSTACK_PR_WRITER_LEASE_PATH="" lease_acquired=0
  _drive_pr_check_marker
  [[ -z "$__r__drive_pr_check_marker" ]] || return "$__r__drive_pr_check_marker"

  local lease_env
  if lease_env="$(acquire_pr_writer_lease "$pr" "drive_pr")"; then
    if [[ -n "$lease_env" ]]; then
      eval "$lease_env"
      lease_acquired=1
    fi
  else
    return 1
  fi

  _drive_pr_route_infra
  [[ -z "$__r__drive_pr_route_infra" ]] || return "$__r__drive_pr_route_infra"

  # Pick the per-PR prompt by action. PASS/FAIL/STALE all go through
  # the canonical /own-pr workflow which already knows how to handle
  # those three end states. CI_FAILED is the new path for pre-Agent-
  # PR-Review failures; the prompt explicitly tells Claude that the
  # CI failure may be a runner-environmental flake and to diagnose
  # before mass-fixing test code.
  local prompt
  _drive_pr_build_prompt
  [[ -z "$__r__drive_pr_build_prompt" ]] || return "$__r__drive_pr_build_prompt"

  _drive_pr_try_daemon_defer
  [[ -z "$__r__drive_pr_try_daemon_defer" ]] || return "$__r__drive_pr_try_daemon_defer"

  _drive_pr_spawn_child
  return 0
}

# Start the background child that runs the claude session and record its PID in the marker
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_spawn_child() {
  log "PR #$pr action=$action — spawning claude session, log=$pr_log, prompt=$prompt"
  # Capture exit status of the claude session so non-zero exits are
  # surfaced loudly in the daemon log instead of silently masked by the
  # previous ``|| true``. The marker is removed regardless so the next
  # poll cycle can re-drive the PR if it still needs work; a recurring
  # non-zero exit on the same PR shows up as a recurring loud log line.
  # ``rc`` is pre-set and ``|| rc=$?`` captures the status: under ``set
  # -euo pipefail`` (inherited by the subshell), a bare claude failure
  # would exit the subshell at that line and skip both the loud log line
  # AND the marker cleanup — leaving a marker with a dead PID until the
  # next poll cycle's dead-PID sweep. hstack#492 cycle-1 MEDIUM,
  # cycle-3 MEDIUM (rc-capture).
  ( _drive_pr_child ) &
  echo $! >"$marker"
  return 0
}


# The session prompt: /own-pr-ci-failed with its retry budget, or /own-pr
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_build_prompt() {
  case "$action" in
    CI_FAILED)
      local __r__drive_pr_ci_failed_prompt=''
      _drive_pr_ci_failed_prompt
      [[ -z "$__r__drive_pr_ci_failed_prompt" ]] || { __r__drive_pr_build_prompt="$__r__drive_pr_ci_failed_prompt"; return 0; }
      ;;
    *)
      _drive_pr_own_pr_prompt
      ;;
  esac
  return 0
}


# On a verdict, let the daemon file the defer and merge the parent itself when the findings allow it
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_try_daemon_defer() {
  # Daemon-orchestrated defer on agent-reviewed heads.
  # When a current-head review exists, the daemon can sometimes
  # complete the mandatory defer workflow itself instead of spawning
  # an LLM session on the parent. That applies to:
  #   * ultramerge HIGH findings, where the parent must merge
  #     immediately after opening the follow-up; and
  #   * HIGH=0 verdicts carrying MEDIUM or LOW findings, regardless
  #     of whether the review label is PASS or FAIL. PASS-with-MEDIUM
  #     and LOW-only PASS still defer under Rule 2/3.
  # Skipping the LLM on the parent closes the recurring failure mode
  # where the model ignored the defer instruction in own-pr.md and
  # pushed more fix commits to the parent instead of opening the
  # follow-up. The LLM is still spawned on the follow-up branch.
  #
  # The dispatch routes to one of two daemon-orchestrated modes:
  #   * high-ultramerge: ultramerge label + HIGH ≥ 1 in current-SHA
  #     verdict. Opens follow-up HIGHs branch, defers, merges parent.
  #   * medium-only: HIGH=0 + (MEDIUM+LOW) ≥ 1 in current-SHA verdict,
  #     regardless of ultramerge label or PASS/FAIL verdict label
  #     (Rule 2/3 ALWAYS-defer for MEDIUMs/LOWs).
  # If neither route fires the caller falls through to the
  # normal LLM-on-parent path.
  [[ "$action" == "FAIL" || "$action" == "PASS" ]] || return 0
  local _dispatch_action="$action"
  local _verdict_body _current_head _verdict_high_count _verdict_medium_count _verdict_low_count _verdict_dc_count
  _drive_pr_dispatch_head
  if [[ -n "$_current_head" ]]; then
    _drive_pr_dispatch_verdict_body
    _verdict_high_count="$(_verdict_section_count "$_verdict_body" HIGH)"
    _verdict_medium_count="$(_verdict_section_count "$_verdict_body" MEDIUM)"
    _verdict_low_count="$(_verdict_section_count "$_verdict_body" LOW)"
    # DESIGN_CONFLICT must escalate (Agent PR Review Rule 11) — NEVER
    # auto-defer. Captured separately so the dispatch below can
    # short-circuit both defer modes when a DESIGN_CONFLICT finding
    # is present in the current-SHA verdict.
      _verdict_dc_count="$(_verdict_section_count "$_verdict_body" DESIGN_CONFLICT)"

    # Recursion guard: ask the shared classifier whether this PR is a
    # deferral follow-up, and fail closed when it cannot answer -- routing
    # an unread follow-up back through either defer mode re-creates the
    # recursive cascade hstack#317->#319 hit on 2026-04-28 (hstack#772
    # cycle-1 HIGH-1 + MEDIUM-2). hstack#1915: no local title glob.
    local _defer_mode=""
    _drive_pr_classify_defer

    _drive_pr_defer_if_allowed
    [[ -z "$__r__drive_pr_try_daemon_defer" ]] || return 0
  fi
  return 0
}

# When a defer mode applies, orchestrate it (or recover an existing one)
# Split out of _drive_pr_try_daemon_defer for the size cap (#1489) and called in place, so it runs in
# _drive_pr_try_daemon_defer's scope.
_drive_pr_defer_if_allowed() {
  if [[ -n "$_defer_mode" ]]; then
    # Existing-defer guard — match any of the canonical first-line
    # shapes so consecutive poll cycles don't double-defer.
    local _existing_defer="" _existing_defer_comments_stderr="" _existing_defer_comments_rc=0
    local __r__drive_pr_defer_unless_already_deferred=''
    _drive_pr_defer_unless_already_deferred
    [[ -z "$__r__drive_pr_defer_unless_already_deferred" ]] || { __r__drive_pr_try_daemon_defer="$__r__drive_pr_defer_unless_already_deferred"; return 0; }
  fi
  return 0
}


# Classify the PR as a deferral follow-up (or not), then pick the defer mode the verdict allows. Runs in
# _drive_pr_try_daemon_defer's scope; the follow-up flags live exactly as long as the choice needs them (#1489).
_drive_pr_classify_defer() {
  local _is_followup=0 _followup_lookup_failed=0 _followup_rc=0
  _pr_is_deferral_followup "$pr" || _followup_rc=$?
  case "$_followup_rc" in
    0) _is_followup=1 ;;
    1) ;;
    *) _is_followup=1; _followup_lookup_failed=1 ;;
  esac

  _drive_pr_pick_defer_mode
}


# Orchestrate the defer unless the head already carries a defer comment (then run the recovery merge)
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_defer_unless_already_deferred() {
  gh pr view "$pr" --repo "$REPO" --json comments \
    >/tmp/_existing_defer_cmts_stdout_$$ 2>/tmp/_existing_defer_cmts_stderr_$$ || _existing_defer_comments_rc=$?
  _existing_defer_comments_stderr="$(cat /tmp/_existing_defer_cmts_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_existing_defer_cmts_stderr_$$
  if (( _existing_defer_comments_rc != 0 )); then
    log_err "drive_pr: PR #$pr action=${_dispatch_action} — existing-defer comments lookup failed (repo=${REPO} rc=${_existing_defer_comments_rc} stderr=$(_clip_for_log "$_existing_defer_comments_stderr")); skipping daemon defer routing, falling through to LLM."
    rm -f /tmp/_existing_defer_cmts_stdout_$$
  else
    _drive_pr_defer_or_recover
    [[ -z "$__r__drive_pr_defer_unless_already_deferred" ]] || return 0
  fi
  return 0
}

# Count the head's defer comments: none means orchestrate the defer, one or more means run the recovery merge
# Split out of _drive_pr_defer_unless_already_deferred for the size cap (#1489) and called in place, so it
# runs in _drive_pr_defer_unless_already_deferred's scope.
_drive_pr_defer_or_recover() {
  local _existing_defer_jq_stderr="" _existing_defer_jq_rc=0
  _existing_defer="$(
    jq -r --arg sha "$_current_head" '
      [.comments[] | select(.body | test("^(MEDIUMs deferred to (issue )?#|HIGHs deferred \\(ultramerge\\) to (issue )?#|findings deferred \\(ultramerge\\) to (issue )?#)")) | select(.body | contains($sha))] | length
    ' /tmp/_existing_defer_cmts_stdout_$$ 2>/tmp/_existing_defer_jq_stderr_$$
  )" || _existing_defer_jq_rc=$?
  _existing_defer_jq_stderr="$(cat /tmp/_existing_defer_jq_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_existing_defer_jq_stderr_$$ /tmp/_existing_defer_cmts_stdout_$$
  if (( _existing_defer_jq_rc != 0 )); then
    log_err "drive_pr: PR #$pr action=${_dispatch_action} — existing-defer jq parse failed (repo=${REPO} rc=${_existing_defer_jq_rc} stderr=$(_clip_for_log "$_existing_defer_jq_stderr")); skipping daemon defer routing, falling through to LLM."
  elif [[ "$_existing_defer" == "0" ]]; then
    log "drive_pr: PR #$pr action=${_dispatch_action} HIGH=${_verdict_high_count} MEDIUM=${_verdict_medium_count} LOW=${_verdict_low_count} — daemon orchestrating defer mode=${_defer_mode} classified_sha=${_current_head} (no LLM session needed on parent)"
    local __r__drive_pr_run_daemon_defer=''
    _drive_pr_run_daemon_defer
    [[ -z "$__r__drive_pr_run_daemon_defer" ]] || { __r__drive_pr_defer_unless_already_deferred="$__r__drive_pr_run_daemon_defer"; return 0; }
  else
    log "drive_pr: PR #$pr already has defer comment for current head — running recovery before any parent fallback session"
    local __r__drive_pr_existing_defer_recovery=''
    _drive_pr_existing_defer_recovery
    [[ -z "$__r__drive_pr_existing_defer_recovery" ]] || { __r__drive_pr_defer_unless_already_deferred="$__r__drive_pr_existing_defer_recovery"; return 0; }
  fi
  return 0
}


# The N of the verdict's "### SECTION (N)" heading (BODY, SECTION), or 0 when it has none (#1489).
_verdict_section_count() {
  printf '%s\n' "$1" | grep -oE "^### $2 \\([0-9]+\\)" | grep -oE '[0-9]+' | head -1 || echo 0
}

# The defer mode the verdict allows: none on DESIGN_CONFLICT or a follow-up, ultramerge modes with HIGHs,
# medium-only otherwise
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_pick_defer_mode() {
  if [[ "$_verdict_dc_count" -gt 0 ]]; then
    log "drive_pr: PR #$pr verdict carries DESIGN_CONFLICT=${_verdict_dc_count} — skipping daemon defer (Rule 11: DESIGN_CONFLICT must escalate, not auto-defer). Falling through to LLM."
  elif [[ "$_is_followup" -eq 1 ]]; then
    if [[ "$_followup_lookup_failed" -eq 1 ]]; then
      log "drive_pr: PR #$pr follow-up classification failed — refusing daemon defer dispatch (fail-closed against recursive deferral, hstack#772/#1915). Falling through to LLM."
    else
      log "drive_pr: PR #$pr is a Follow-up PR (own_pr_review_state is_followup=true) — defer not applicable (no recursive deferral)."
    fi
  elif [[ "$_verdict_high_count" -gt 0 ]] && _pr_has_ultramerge_label "$pr"; then
    # Mixed-mode preference: when both HIGH and MEDIUM/LOW are
    # present AND ultramerge label is set, route to mixed-ultramerge
    # so the MEDIUMs aren't silently dropped at parent-merge time.
    # Mirrors the Python codex daemon (hstack #780).
    if [[ "$_verdict_medium_count" -gt 0 || "$_verdict_low_count" -gt 0 ]]; then
      _defer_mode="mixed-ultramerge"
    else
      _defer_mode="high-ultramerge"
    fi
  elif [[ "$_verdict_high_count" -eq 0 ]] && [[ "$_verdict_medium_count" -gt 0 ]]; then
    # LOW alone is NOT deferrable (operator ruling 2026-09-18). The Python
    # classifiers (own_pr_review_state.classify, the codex daemon's two
    # routers) call the same head clean; this executor has to agree, or the
    # tracker this ruling removes is simply reopened from the other daemon.
    # LOW is still COUNTED above and still reported.
    _defer_mode="medium-only"
  fi
  return 0
}


# The latest Agent Review verdict for the current head, or empty when the comments cannot be read
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_dispatch_verdict_body() {
  # Same rc-in-subshell trap as the head lookup above — capture
  # in the parent shell. (hstack#776 cycle-1 MEDIUM-2.)
  local _comments_stderr="" _comments_rc=0
  gh pr view "$pr" --repo "$REPO" --json comments \
    >/tmp/_cmts_stdout_$$ 2>/tmp/_cmts_stderr_$$ || _comments_rc=$?
  _comments_stderr="$(cat /tmp/_cmts_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_cmts_stderr_$$
  if (( _comments_rc != 0 )); then
    log_err "drive_pr: PR #$pr action=${_dispatch_action} — dispatch comments lookup failed (repo=${REPO} rc=${_comments_rc} stderr=$(_clip_for_log "$_comments_stderr")); skipping daemon defer routing, falling through to LLM."
    rm -f /tmp/_cmts_stdout_$$
    _verdict_body=""
  else
    # Same hidden-failure shape this PR is closing: a jq parser or
    # dependency error here would silently yield an empty verdict
    # body and skip daemon-defer dispatch with no diagnostic.
    # Capture rc + stderr in the parent shell and log on failure.
    # (hstack#776 cycle-2 MEDIUM-2.)
    local _jq_stderr="" _jq_rc=0
    _verdict_body="$(
      jq -r --arg sha "$_current_head" '
          [.comments[] | select(.author.login == "github-actions[bot]" or .author.login == "github-actions") | select(.body | startswith("## Agent Review")) | select(.body | contains($sha))] | sort_by(.createdAt) | .[-1].body // ""
        ' /tmp/_cmts_stdout_$$ 2>/tmp/_jq_stderr_$$
    )" || _jq_rc=$?
    _jq_stderr="$(cat /tmp/_jq_stderr_$$ 2>/dev/null || true)"
    rm -f /tmp/_jq_stderr_$$ /tmp/_cmts_stdout_$$
    if (( _jq_rc != 0 )); then
      log_err "drive_pr: PR #$pr action=${_dispatch_action} — dispatch jq parse of comments JSON failed (repo=${REPO} rc=${_jq_rc} stderr=$(_clip_for_log "$_jq_stderr")); skipping daemon defer routing, falling through to LLM."
      _verdict_body=""
    fi
  fi
  return 0
}
