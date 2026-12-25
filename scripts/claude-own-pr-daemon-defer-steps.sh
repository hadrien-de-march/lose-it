# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 17 of 25 (defer-steps). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Post the cross-link comment the merge gate validates
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_post_parent_comment() {
    # Post defer comment on parent (canonical issue-form first line).
    local pr_comment_out="" _pr_comment_rc=0
    local _defer_body
    # hstack#6375: an empty or non-numeric tracker number would post "MEDIUMs deferred to issue #" (inert noise).
    [[ "$issue_number" =~ ^[0-9]+$ ]] || { log_err "orchestrate-defer: PR #$pr — no tracker issue number to cross-link (issue_number='${issue_number}' after the tracker lookup, mode=${mode}); no cross-link posted, defer aborted."; __r__defer_post_parent_comment=1; return 0; }
    _defer_body="${defer_first_line}${issue_number}

  **Source SHA:** \`${parent_head_sha}\`

  Auto-deferred by the hstack daemon. The \`deferred-medium\`-labeled tracking issue #${issue_number} captures the deferred ${severity_uc} findings; they are resolved by a normal follow-up PR (no auto-fixer) that closes the issue.

  ## Source ${severity_uc} findings

  ${findings_block}"
    _defer_body+="$(_hstack_attribution_footer "event=orchestrate-defer mode=${mode} tracking_issue=${issue_number}")"
    pr_comment_out="$(gh pr comment "$pr" --repo "$REPO" --body "${_defer_body}" 2>&1)" || _pr_comment_rc=$?
    if (( _pr_comment_rc != 0 )) || ! printf '%s' "$pr_comment_out" | grep -q github.com; then
      # Abort instead of falling through to pr-finish-deferred-merge.sh: it exits 0/no-action when no current-head
      # defer comment exists, so drive_pr would report success with the parent unmerged. (hstack#772 cycle-1 MEDIUM-1.)
      log_err "orchestrate-defer: PR #$pr — failed to post defer comment (repo=${REPO} rc=${_pr_comment_rc} output=$(_clip_for_log "$pr_comment_out")); aborting defer to avoid silent unmerged-parent. Tracking issue #${issue_number} stays open for a later retry."
      __r__defer_post_parent_comment=1
      return 0
    fi
  return 0
}


# Abort when the head moved since the verdict was classified
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_require_unmoved_head() {
  # Live-head guard: the classified head SHA (the SHA the caller used when
  # parsing the verdict that triggered this defer) MUST still be the live
  # head before we stamp the defer comment. pr-finish-deferred-merge.sh
  # keys on that SHA to refuse merging when the head moved past the
  # deferred findings. A force-push between dispatch and here would
  # otherwise let the recovery script merge the new head while keying off
  # a comment whose findings reference the old head. (hstack#772 cycle-2 HIGH.)
  local live_head_sha
  live_head_sha="$(gh pr view "$pr" --repo "$REPO" --json headRefOid --jq '.headRefOid' 2>/dev/null || echo "")"
  if [[ -z "$live_head_sha" ]]; then
    log_err "orchestrate-defer: PR #$pr — cannot resolve live head SHA to compare against classified SHA ${classified_head_sha}; aborting defer."
    __r__defer_require_unmoved_head=1
    return 0
  fi
  if [[ "$live_head_sha" != "$classified_head_sha" ]]; then
    log_err "orchestrate-defer: PR #$pr — head moved during orchestration (classified=${classified_head_sha} live=${live_head_sha}); aborting defer so the next poll cycle re-classifies the new head."
    __r__defer_require_unmoved_head=1
    return 0
  fi
  return 0
}


# Ensure the deferred-medium label exists (hstack#1480: a codex:fix-era consumer lacks it). Only the benign "already
# exists" failure is tolerated; any other is logged and returned. $1 names the step in the log line.
_defer_provision_label() {
  local _label_out=""
  _label_out="$(gh label create "deferred-medium" --repo "$REPO" --color "BFD4F2" \
    --description "A MEDIUM agent-review finding deferred to a follow-up PR" 2>&1)" && return 0
  printf '%s' "$_label_out" | grep -qi "already exists" && return 0
  log_err "orchestrate-defer: PR #$pr — failed to provision the 'deferred-medium' label${1}: $(_clip_for_log "$_label_out")"
  return 1
}


# theme-medium-trackers PR 4 (QTP DECIDED #18222 c7273961784 + c7273970531): theme base: PR 1's CLI sets issue_number.
_defer_theme_tracker() {
  [[ "$mode" == "medium-only" ]] || return 0
  local _base="" _out="" _err="" _rc=0 _vfile="" _efile=""  # _defer_theme_cli fills all but _base; exit 3: per_parent
  if ! _base="$(gh pr view "$pr" --repo "$REPO" --json baseRefName --jq '.baseRefName' 2>&1)" || [[ -z "$_base" ]]; then
    log_err "orchestrate-defer: PR #$pr — cannot read its baseRefName for review.medium_trackers: $(_clip_for_log "$_base")"
    __r__defer_theme_tracker=1; return 0
  fi
  _defer_theme_cli
  (( _rc == 3 )) && return 0
  issue_number="$(printf '%s' "$_out" | sed -nE 's/.*"number": ([0-9]+).*/\1/p')"
  defer_theme="$(printf '%s' "$_out" | sed -nE 's/.*"theme": "([a-z0-9][a-z0-9-]*)".*/\1/p')"
  if (( _rc != 0 )) || [[ -z "$issue_number" || -z "$defer_theme" ]]; then
    log_err "orchestrate-defer: PR #$pr — theme tracker append failed (rc=${_rc} out=$(_clip_for_log "$_out") stderr=$(_clip_for_log "$_err")); no cross-link posted."
    issue_number=""; defer_theme=""; __r__defer_theme_tracker=1; return 0
  fi
  log "orchestrate-defer: PR #$pr — section on theme '${defer_theme}' tracker #${issue_number} ($(_clip_for_log "$_out"))"
  return 0
}

# PR 1's CLI on the head-matched verdict; a verdict file not written whole never reaches it (hstack#5481: no errexit here).
_defer_theme_cli() {
  _vfile="$(mktemp "${TMPDIR:-/tmp}/_defer_theme_verdict.XXXXXX")" || { _err="mktemp failed for the theme verdict in ${TMPDIR:-/tmp}"; _rc=1; return 0; }
  _efile="$(mktemp "${TMPDIR:-/tmp}/_defer_theme_err.XXXXXX")" || { _err="mktemp failed for the theme CLI stderr in ${TMPDIR:-/tmp}"; rm -f "$_vfile"; _rc=1; return 0; }
  printf '%s' "$verdict_at_head" >"$_vfile" || { _err="could not write the whole verdict to $_vfile; no section posted"; rm -f "$_vfile" "$_efile"; _rc=1; return 0; }
  _out="$( { CDPATH= cd -- "${DRIVE_REPO_PATH:?is unset}" && PYTHONPATH="$SCRIPT_DIR" python3 -m codex_own_pr.deferral_theme_tracker \
    --repo "$REPO" --parent "$pr" --base-ref "$_base" --owner "${owner_slug:-unresolved}" \
    --source-sha "$classified_head_sha" --verdict-file "$_vfile"; } 2>"$_efile")" || _rc=$?
  _err="$(cat "$_efile")"; rm -f "$_vfile" "$_efile"
  return 0
}


# File a fresh deferred-medium tracking issue and read its number back
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_create_tracking_issue() {
  _defer_provision_label "" || { __r__defer_create_tracking_issue=1; return 0; }
  local issue_create_out=""
  if ! issue_create_out="$(gh issue create --repo "$REPO" \
    --title "${issue_title}" \
    --body "${issue_body}" \
    --label "deferred-medium" 2>&1)"; then
    log_err "orchestrate-defer: PR #$pr — failed to create deferred-medium tracking issue '${issue_title}': $(_clip_for_log "$issue_create_out")"
    __r__defer_create_tracking_issue=1
    return 0
  fi
  # ``|| true`` keeps a no-match ``grep`` (exit 1 under ``set -euo pipefail``) from aborting the daemon BEFORE
  # the contextual parse-error branch below logs it loudly (hstack#1104 agent-review MEDIUM).
  issue_number="$(printf '%s' "$issue_create_out" | grep -oE '/issues/[0-9]+' | grep -oE '[0-9]+$' | head -1 || true)"
  if [[ -z "$issue_number" ]]; then
    log_err "orchestrate-defer: PR #$pr — could not parse tracking-issue number from gh output: $(_clip_for_log "$issue_create_out")"
    __r__defer_create_tracking_issue=1
    return 0
  fi
  return 0
}


# Refresh a reused OPEN tracker: provision the label, rewrite the body, migrate the labels
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_refresh_reused_issue() {
  # Rewrite the reused issue's body to the CURRENT findings + migrate its labels
  # (idempotent) so it reflects this deferral, never the stale findings of an
  # earlier different-SHA attempt.
  # Provision the label first: a consumer that never created deferred-medium would fail the edit below.
  _defer_provision_label " before reuse" || { __r__defer_refresh_reused_issue=1; return 0; }
  # Refresh the BODY first (no --add-label/--remove-label here, so this edit
  # emits NO label event).
  local issue_edit_out=""
  if ! issue_edit_out="$(gh issue edit "${issue_number}" --repo "$REPO" --body "${issue_body}" 2>&1)"; then
    log_err "orchestrate-defer: PR #$pr — failed to refresh reused tracking issue #${issue_number} body: $(_clip_for_log "$issue_edit_out")"
    __r__defer_refresh_reused_issue=1
    return 0
  fi
  local __r__defer_migrate_issue_labels=''
  _defer_migrate_issue_labels
  [[ -z "$__r__defer_migrate_issue_labels" ]] || { __r__defer_refresh_reused_issue="$__r__defer_migrate_issue_labels"; return 0; }
  return 0
}


# Move a reused tracker's labels from codex:fix to deferred-medium, refusing a fieldless PATCH
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_migrate_issue_labels() {
  # ONE REST PATCH sets the full label set (current minus codex:fix, plus deferred-medium): gh issue edit's
  # --add-label + --remove-label are two unordered mutations, so an add-first run would emit the labeled event
  # with codex:fix still attached and could re-launch a label-driven fixer. FAIL CLOSED on a lookup failure (a false
  # "no labels" could drop the migration silently).
  local desired_labels_json="" desired_labels_lines=""
  if ! desired_labels_json="$(gh issue view "${issue_number}" --repo "$REPO" --json labels --jq '([.labels[].name] - ["codex:fix"] + ["deferred-medium"]) | unique' 2>&1)"; then
    log_err "orchestrate-defer: PR #$pr — failed to read labels of reused tracking issue #${issue_number} to migrate them: $(_clip_for_log "$desired_labels_json")"
    __r__defer_migrate_issue_labels=1
    return 0
  fi
  # Split with the jq exit status CAPTURED: a ``< <(jq ...)`` process substitution swallows a parse failure
  # and builds a fieldless PATCH that leaves codex:fix attached while reporting success (agent-review MEDIUM).
  if ! desired_labels_lines="$(printf '%s' "$desired_labels_json" | jq -r '.[]' 2>&1)"; then
    log_err "orchestrate-defer: PR #$pr — failed to parse migrated label set for reused tracking issue #${issue_number}: $(_clip_for_log "$desired_labels_lines")"
    __r__defer_migrate_issue_labels=1
    return 0
  fi
  local -a label_patch_args=(api --method PATCH "repos/$REPO/issues/${issue_number}")
  local lbl=""
  while IFS= read -r lbl; do
    [[ -n "$lbl" ]] && label_patch_args+=(-f "labels[]=${lbl}")
  done <<< "$desired_labels_lines"
  # The desired set ALWAYS contains deferred-medium: zero label fields (the 4-element prefix) means the split
  # produced nothing, so fail closed rather than send a no-op PATCH that silently leaves codex:fix in place.
  if [[ "${#label_patch_args[@]}" -le 4 ]]; then
    log_err "orchestrate-defer: PR #$pr — refusing a fieldless label PATCH for reused tracking issue #${issue_number} (empty desired set: $(_clip_for_log "$desired_labels_json"))"
    __r__defer_migrate_issue_labels=1
    return 0
  fi
  local label_patch_out=""
  if ! label_patch_out="$(gh "${label_patch_args[@]}" 2>&1)"; then
    log_err "orchestrate-defer: PR #$pr — failed to migrate labels of reused tracking issue #${issue_number}: $(_clip_for_log "$label_patch_out")"
    __r__defer_migrate_issue_labels=1
    return 0
  fi
  return 0
}


# The tracking issue body: owner, Source SHA, findings and the parent reference
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_issue_body() {
  issue_body="$(cat <<EOF
Auto-filed by the hstack daemon as the tracking issue for the ${severity_uc} findings deferred from #${pr}.

Owner: ${owner_slug}

This OPEN \`deferred-medium\` issue is the tracking artifact for the deferred findings (there is no auto-fixer). Resolve them with a normal follow-up PR at your discretion, closing this issue.

**Source SHA:** \`${classified_head_sha}\`

## Source ${severity_uc} findings

${findings_block}

## Source review

Parent PR: ${_parent_ref}. See the parent${_apostrophe}s latest \`## Agent Review\` comment for full context.
EOF
)"
  return 0
}


# The deferred sections of the verdict, quoted under their headings
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_findings_block() {
  for _sec in "${verdict_sections[@]}"; do
    _sec_block="$(printf '%s\n' "$verdict_body" | awk -v sec="${_sec}" '$0 ~ "^### "sec" \\("{f=1; next} /^### /{f=0} f' | sed '/^$/d' || true)"
    if [[ -n "$_sec_block" ]]; then
      if [[ -n "$findings_block" ]]; then
        findings_block+=$'\n\n### '"${_sec}"$'\n\n'"${_sec_block}"
      else
        findings_block+="### ${_sec}"$'\n\n'"${_sec_block}"
      fi
    fi
  done
  if [[ -z "$findings_block" ]]; then
    findings_block="(verdict text not available; see parent PR's latest agent-review comment)"
  fi
  return 0
}


# The latest Agent Review verdict body, or empty (generic fallback) when it cannot be read
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_fetch_verdict_body() {
  gh pr view "$pr" --repo "$REPO" --json comments \
    >/tmp/_orchestrate_verdict_comments_stdout_$$ 2>/tmp/_orchestrate_verdict_comments_stderr_$$ || _verdict_comments_rc=$?
  _verdict_comments_stderr="$(cat /tmp/_orchestrate_verdict_comments_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_orchestrate_verdict_comments_stderr_$$
  if (( _verdict_comments_rc != 0 )); then
    log_err "orchestrate-defer: PR #$pr — verdict-context comments lookup failed (repo=${REPO} rc=${_verdict_comments_rc} stderr=$(_clip_for_log "$_verdict_comments_stderr")); follow-up body will use the generic findings fallback."
    rm -f /tmp/_orchestrate_verdict_comments_stdout_$$
  else
    verdict_body="$(
      jq -r '[.comments[] | select(.author.login == "github-actions[bot]" or .author.login == "github-actions") | select(.body | startswith("## Agent Review"))] | sort_by(.createdAt) | .[-1].body // ""' \
        /tmp/_orchestrate_verdict_comments_stdout_$$ 2>/tmp/_orchestrate_verdict_jq_stderr_$$
    )" || _verdict_jq_rc=$?
    # A theme section takes ONLY the verdict whose HEADER **SHA:** line (line 2) is the classified head; none: CLI refuses.
    verdict_at_head="$(jq -r --arg head "$classified_head_sha" '[.comments[] | select(.author.login == "github-actions[bot]" or .author.login == "github-actions") | select(.body | startswith("## Agent Review")) | select(.body | split("\n") | (.[1] // "") | test("^\\*\\*SHA:\\*\\*[ \\t]*`" + $head + "`[ \\t\\r]*$"))] | sort_by(.createdAt) | .[-1].body // ""' \
      /tmp/_orchestrate_verdict_comments_stdout_$$ 2>/tmp/_orchestrate_verdict_head_jq_stderr_$$)" || { _head_jq_rc=$?; verdict_at_head=""; log_err "orchestrate-defer: ${REPO}#$pr head=${classified_head_sha} — head-matched verdict lookup failed (rc=${_head_jq_rc} stderr=$(_clip_for_log "$(cat /tmp/_orchestrate_verdict_head_jq_stderr_$$)")); a theme section refuses"; }
    _verdict_jq_stderr="$(cat /tmp/_orchestrate_verdict_jq_stderr_$$ 2>/dev/null || true)"
    rm -f /tmp/_orchestrate_verdict_jq_stderr_$$ /tmp/_orchestrate_verdict_head_jq_stderr_$$ /tmp/_orchestrate_verdict_comments_stdout_$$
    if (( _verdict_jq_rc != 0 )); then
      log_err "orchestrate-defer: PR #$pr — verdict-context jq parse failed (repo=${REPO} rc=${_verdict_jq_rc} stderr=$(_clip_for_log "$_verdict_jq_stderr")); follow-up body will use the generic findings fallback."
      verdict_body=""
    fi
  fi
  return 0
}


# The severity words, first line, issue title and verdict sections of a defer MODE
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_mode_settings() {
  case "$mode" in
    high-ultramerge)
      _defer_set_mode high HIGH "HIGHs deferred (ultramerge) to issue #" "Deferred HIGH findings from #${pr}" HIGH
      ;;
    medium-only)
      _defer_set_mode medium MEDIUM "MEDIUMs deferred to issue #" "Deferred MEDIUM findings from #${pr}" MEDIUM LOW
      ;;
    # Mixed-ultramerge: HIGH≥1 AND (MEDIUM+LOW)≥1 AND ultramerge label.
    # Carry every populated findings section into the tracking issue.
    # Without this mode the HIGH-ultramerge path silently dropped the
    # MEDIUMs at merge time. The section array keeps the bash daemon
    # aligned with the Python codex daemon's mixed issue body.
    # (hstack#776 cycle-14 MEDIUM-2.)
    mixed-ultramerge)
      _defer_set_mode findings findings "findings deferred (ultramerge) to issue #" "Deferred findings from #${pr}" HIGH MEDIUM LOW
      ;;
    *)
      log_err "orchestrate-defer: PR #$pr — unknown mode '${mode}'; expected one of {high-ultramerge, medium-only, mixed-ultramerge}"
      __r__defer_mode_settings=2
      return 0
      ;;
  esac
  return 0
}

# Set the defer settings _daemon_orchestrate_defer reads: SEVERITY_LC SEVERITY_UC FIRST_LINE ISSUE_TITLE SECTION...
# One call per mode of _defer_mode_settings (#1489).
_defer_set_mode() {
  severity_lc="$1"
  severity_uc="$2"
  defer_first_line="$3"
  issue_title="$4"
  shift 4
  verdict_sections=("$@")
}


# Back-compat alias for ``_daemon_orchestrate_ultramerge_defer "$pr"`` call sites: the high-ultramerge mode with
# the live head read here as the classified SHA (this alias classifies nothing itself). Callers that already
# classified a SHA invoke _daemon_orchestrate_defer directly with it so the head-moved guard fires.
_daemon_orchestrate_ultramerge_defer() {
  local _pr="$1"
  local _sha
  _sha="$(gh pr view "$_pr" --repo "$REPO" --json headRefOid --jq '.headRefOid' 2>/dev/null || echo "")"
  if [[ -z "$_sha" ]]; then
    log_err "_daemon_orchestrate_ultramerge_defer: PR #${_pr} — cannot resolve head SHA for back-compat dispatch."
    return 1
  fi
  _daemon_orchestrate_defer "$_pr" "high-ultramerge" "$_sha"
}

# Is PR <pr> a deferral follow-up / real-fix PR? (hstack#1915)
#
# Delegates to ``own_pr_review_state.py --json`` -- the classifier the
# /own-pr prompt and the pre-push medium gate already consult -- and reads
# its ``is_followup`` field. This replaces a hand-listed, plural-only title
# glob that missed ``Follow-up MEDIUM from #N`` (the singular form the
# convention produces for one finding) and every ``LOW`` spelling, so a
# singular follow-up was routed into ``medium-only`` and deferred
# recursively (the hstack#317 -> #319 cascade). One reader, not a fourth
# copy of the shape: whatever the classifier learns to recognise (the
# severity words, the codex:fix branch leaf, and -- hstack#1764 -- the
# deferral tracker the PR closes) this gate recognises with it.
#
# Returns 0 = follow-up, 1 = not a follow-up, 2 = the classifier could not
# answer. Callers MUST treat 2 as a follow-up: an unknown shape routed into
# a defer mode is exactly the recursion this guard exists to stop.
# It runs in the daemon's checkout (DRIVE_REPO_PATH), not the start cwd: the
# classifier reads ``git show origin/<base>:.hstack.yaml`` there and exits 2 on
# an unreadable base (hstack#4298), which would mark every PR a follow-up
# (hstack#4333), and names it to the classifier, which otherwise reads its own
# (hstack#5809), as absolute ``$PWD`` (hstack#5709); a failed ``cd`` is rc 2.
_pr_is_deferral_followup() {
  local pr="$1"
  local classifier="${SCRIPT_DIR}/own_pr_review_state.py"
  local out="" err="" err_file="" rc=0 verdict=""
  if ! err_file="$(mktemp "${TMPDIR:-/tmp}/_followup_classify_err.XXXXXX")"; then
    log_err "_pr_is_deferral_followup: PR #${pr} mktemp failed; cannot classify (repo=${REPO})."
    return 2
  fi
  out="$( { CDPATH= cd -- "${DRIVE_REPO_PATH:?is unset: no checkout to classify in}" && HSTACK_OWN_PR_REVIEW_STATE_REPO_DIR="${PWD}" python3 "$classifier" "$pr" --repo "$REPO" --json; } 2>"$err_file")" || rc=$?
  err="$(cat "$err_file")"
  rm -f "$err_file"
  if (( rc != 0 )); then
    log_err "_pr_is_deferral_followup: PR #${pr} ${classifier} exited ${rc} (repo=${REPO} checkout=${DRIVE_REPO_PATH:-<unset>}) stderr=$(_clip_for_log "$err")"
    return 2
  fi
  # A successful classification can still have taken a fail-closed fallback
  # (e.g. an unreadable base .hstack.yaml), which the classifier reports only
  # on stderr; surface it so the degraded path is visible in the daemon log.
  if [[ -n "$err" ]]; then
    log_err "_pr_is_deferral_followup: PR #${pr} ${classifier} exited 0 with diagnostics (repo=${REPO}) stderr=$(_clip_for_log "$err")"
  fi
  verdict="$(printf '%s\n' "$out" | jq -r 'if (.is_followup | type) == "boolean" then (.is_followup | tostring) else "missing" end' 2>&1)" || rc=$?
  case "$rc:$verdict" in
    0:true) return 0 ;;
    0:false) return 1 ;;
  esac
  log_err "_pr_is_deferral_followup: PR #${pr} ${classifier} output carries no boolean is_followup (jq rc=${rc} read=$(_clip_for_log "$verdict")) (repo=${REPO})."
  return 2
}

_pr_has_ultramerge_label() {
  local pr="$1"
  local stderr_capture rc stdout
  stderr_capture=$(
    gh pr view "$pr" --repo "$REPO" --json labels --jq '.labels[].name' 2>&1 \
      > /tmp/_ultramerge_labels_$$
  )
  rc=$?
  stdout=$(cat /tmp/_ultramerge_labels_$$ 2>/dev/null || true)
  rm -f /tmp/_ultramerge_labels_$$
  if (( rc != 0 )); then
    log_err "_pr_has_ultramerge_label: gh failed for PR #${pr} (rc=${rc}): ${stderr_capture}. Treating as NOT ultramerge — operator can retry by re-applying the label or restart daemon to re-evaluate."
    return 1
  fi
  printf '%s\n' "$stdout" | grep -qx 'ultramerge'
}
