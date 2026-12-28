# shellcheck shell=bash
# agent-review-claude-api.sh -- the `claude-api` reviewer rung, sourced by agent-review.sh.
# Founders' decision 2026-12-18 (hstack#6573, c7840258530): the claude CLI review with ANTHROPIC_API_KEY as its
# ONLY credential, always LAST. agent-review.sh moves the key out of the environment at startup; only this rung's
# subshell exports it, where `claude` is a shim replacing the key in the CLI's stdout and stderr before any write.
# Daily cap per repository (AGENT_REVIEW_CLAUDE_API_DAILY_REVIEWS, `review.claude_api.daily_reviews`, default 20)
# over today's verdicts by AGENT_REVIEW_TRUSTED_VERDICT_LOGINS naming `claude-api`, counted under the admission
# lock CLAUDE_API_LOCK_LABEL held until the verdict is posted; anything unreadable fails closed. Staged from
# TRUSTED MAIN. Guard tests: tests/test_agent_review/test_agent_review_claude_api_rung.py, tests/test_agent_review/test_agent_review_claude_api_locks.py

#: The skip line without the secret; the last refusal's "<rung>: <cause>" line (the gate's answer).
CLAUDE_API_KEY_SKIP_LINE='claude-api: no ANTHROPIC_API_KEY secret, skipped'
CLAUDE_RUNG_REFUSAL_LINE=""
#: What replaces the key wherever the CLI or a rung output file would carry it.
CLAUDE_API_REDACTED='[REDACTED: ANTHROPIC_API_KEY]'
#: The label admitting ONE claude-api review at a time; the description this run wrote on it while held.
CLAUDE_API_LOCK_LABEL="hstack-claude-api-lock" CLAUDE_API_LOCK_HELD=""

# claude_api_unavailable_reason -- why the rung cannot run for want of its key; status 1 with the key.
claude_api_unavailable_reason() {
  [[ -z "${_CLAUDE_API_KEY:-}" ]] || return 1
  printf 'no ANTHROPIC_API_KEY secret, skipped'
}

# claude_api_reviews_today -- print today's trusted claude-api verdict comments here; status 1 when unreadable.
claude_api_reviews_today() {
  local since pages repo="${GITHUB_REPOSITORY:-}" trusted="${AGENT_REVIEW_TRUSTED_VERDICT_LOGINS:-}"
  [[ -n "$repo" && -n "$trusted" ]] || return 1
  since="$(date -u +%Y-%m-%dT00:00:00Z)" || return 1
  pages="$("${GH:-gh}" api --paginate "repos/${repo}/issues/comments?since=${since}&per_page=100")" || return 1
  jq -s --arg since "$since" --arg trusted "$trusted" \
    '($trusted | split(",")) as $authors | [.[][] | select(.created_at >= $since)
      | select((.user.login // "") as $login | any($authors[]; . == $login))
      | select((.body // "") | test("\\A\\s*## Agent Review — "))
      | select((.body // "") | test("(?m)^\\*\\*Used reviewer:\\*\\* `claude-api`"))] | length' \
    <<< "$pages"
}

# claude_api_rung_gate <rung> -- 0 unless claude-api lacks its key, the admission lock or room under the cap.
claude_api_rung_gate() {
  local cap="${AGENT_REVIEW_CLAUDE_API_DAILY_REVIEWS:-20}" count
  CLAUDE_RUNG_REFUSAL_LINE=""
  [[ "$1" == claude-api ]] || return 0
  if [[ -z "${_CLAUDE_API_KEY:-}" ]]; then
    CLAUDE_RUNG_REFUSAL_LINE="$CLAUDE_API_KEY_SKIP_LINE"
    return 1
  fi
  if [[ ! "$cap" =~ ^[1-9][0-9]{0,3}$ ]]; then
    CLAUDE_RUNG_REFUSAL_LINE="claude-api: AGENT_REVIEW_CLAUDE_API_DAILY_REVIEWS='$cap' is not a positive integer (at most 4 digits; rendered from review.claude_api.daily_reviews of the base .hstack.yaml); skipped, fail closed"
    printf '::error title=claude-api daily cap malformed::%s\n' "$CLAUDE_RUNG_REFUSAL_LINE"
    return 1
  fi
  [[ -n "$CLAUDE_API_LOCK_HELD" ]] || claude_api_lock_acquire || return 1
  if ! count="$(claude_api_reviews_today)" || [[ ! "$count" =~ ^[0-9]+$ ]]; then
    CLAUDE_RUNG_REFUSAL_LINE="claude-api: today's claude-api reviews in '${GITHUB_REPOSITORY:-<unset>}' could not be counted (the issue comments API read failed, or GITHUB_REPOSITORY or AGENT_REVIEW_TRUSTED_VERDICT_LOGINS is unset); skipped, fail closed"
  elif (( count >= cap )); then
    CLAUDE_RUNG_REFUSAL_LINE="claude-api: daily cap reached (${count} of ${cap} claude-api reviews since 00:00 UTC in ${GITHUB_REPOSITORY}); skipped. More claude-api reviews today need the founders' approval (review.claude_api.daily_reviews, hstack#6573)"
  else
    log "claude-api: ${count} of ${cap} claude-api reviews used since 00:00 UTC in ${GITHUB_REPOSITORY}; the rung may run (billed to the API key)."
    return 0
  fi
  claude_api_lock_release || :  # a failed release already printed its ::warning; the lock then expires
  return 1
}

# _claude_api_write_shim <dir> -- write <dir>/claude: CLAUDE_API_REAL_CLI with the key replaced in its output.
_claude_api_write_shim() {
  local python_bin
  python_bin="$(command -v "${AGENT_REVIEW_PYTHON:-python3}")" && [[ "$python_bin" == /* ]] || return 1
  cat > "$1/claude-api-redact.py" <<'PY' || return 1
import os, signal, subprocess, sys
key = os.environ.get("ANTHROPIC_API_KEY", "").encode()
mark = os.environ.get("CLAUDE_API_REDACTED", "").encode()
if not key or not mark:
    sys.exit("claude-api shim: ANTHROPIC_API_KEY or CLAUDE_API_REDACTED is unset; the CLI is not run")
os.environ["PATH"] = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != os.path.dirname(__file__))  # else the claude wrapper finds this shim again
cli = subprocess.Popen([os.environ["CLAUDE_API_REAL_CLI"], *sys.argv[1:]], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
def stop(signum, _frame):  # forward, then kill a survivor inside _run_with_timeout's 1 s grace before its KILL
    cli.send_signal(signum)
    try: cli.wait(timeout=0.5)
    except subprocess.TimeoutExpired: cli.kill(); cli.wait()
for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(signum, stop)
out, err = cli.communicate()
for stream, data in ((sys.stdout, out), (sys.stderr, err)):
    stream.buffer.write(data.replace(key, mark)); stream.buffer.flush()
sys.exit(cli.returncode if cli.returncode >= 0 else 128 - cli.returncode)
PY
  printf '#!/usr/bin/env bash\nexec %q -I %q "$@"\n' "$python_bin" "$1/claude-api-redact.py" > "$1/claude" \
    && chmod 700 "$1/claude"
}

# claude_api_run <command...> -- run it with the key as the ONLY credential and `claude` as the redacting shim.
claude_api_run() {
  local config_dir shim_dir="" real_cli rc=0
  [[ -n "${_CLAUDE_API_KEY:-}" ]] || return 1
  if ! real_cli="$(command -v claude)" || [[ "$real_cli" != /* ]]; then
    log "claude-api: no claude CLI executable on PATH ('${real_cli:-}'); the rung cannot run."
    return 1
  fi
  config_dir="$(agent_review_mktemp directory claude-api-config)" && [[ -d "$config_dir" ]] || return 1
  if ! shim_dir="$(agent_review_mktemp directory claude-api-shim)" || ! _claude_api_write_shim "$shim_dir"; then
    log "claude-api: the key-redacting claude shim could not be written in '${shim_dir}'; the rung does not run (fail closed)."
    rm -rf -- "$config_dir" ${shim_dir:+"$shim_dir"}
    return 1
  fi
  (
    unset CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN_FALLBACK CLAUDE_CODE_OAUTH_TOKEN_FALLBACK2 \
      CLAUDE_CODE_OAUTH_TOKEN_FALLBACK3 ANTHROPIC_AUTH_TOKEN
    export CLAUDE_CONFIG_DIR="$config_dir" CLAUDE_API_REAL_CLI="$real_cli" CLAUDE_API_REDACTED
    export PATH="$shim_dir:$PATH" ANTHROPIC_API_KEY="$_CLAUDE_API_KEY" HSTACK_AGENT_KEEP_VARIABLES=ANTHROPIC_API_KEY
    "$@"
  ) || rc=$?
  rm -rf -- "$config_dir" "$shim_dir"
  return "$rc"
}

# claude_api_redact <file...> -- replace the key in the existing given files (the key passed by env, never argv).
claude_api_redact() {
  local file
  [[ -n "${_CLAUDE_API_KEY:-}" ]] || return 0
  for file in "$@"; do
    [[ -f "$file" ]] || continue
    CLAUDE_API_REDACT_VALUE="$_CLAUDE_API_KEY" CLAUDE_API_REDACTED="$CLAUDE_API_REDACTED" \
      perl -0777 -pi -e 's/\Q$ENV{CLAUDE_API_REDACT_VALUE}\E/$ENV{CLAUDE_API_REDACTED}/g' -- "$file" || return 1
  done
}

# claude_api_scrub <file...> -- redact the key from the files; when that fails EMPTY them and return 1.
claude_api_scrub() {
  local file
  claude_api_redact "$@" && return 0
  log "claude-api: the key could not be redacted from the rung's files; they are emptied and never published."
  for file in "$@"; do
    [[ ! -f "$file" ]] || : > "$file"
  done
  return 1
}

# ── REPOSITORY LABEL LOCKS (the plan lock and the API admission lock) ───────
# Atomic create holds a lock ("held since <epoch> by run <id> pid <pid> ttl <s>"; stale past its OWNER's ttl).
# Takeover and release run under "<lock>-mutation", re-read the lock, and delete by the node id read. Fail closed.
CLAUDE_LOCK_GUARD_SECONDS=120 CLAUDE_LOCK_DESC="" CLAUDE_LOCK_WHY="" CLAUDE_LABEL_ID="" CLAUDE_LABEL_DESC=""

# _claude_label_read <label> -- set CLAUDE_LABEL_ID and CLAUDE_LABEL_DESC here; 3 absent, 2 unreadable (logged).
_claude_label_read() {
  local out rc=0
  CLAUDE_LABEL_ID="" CLAUDE_LABEL_DESC=""
  out="$("${GH:-gh}" api "repos/${GITHUB_REPOSITORY}/labels/$1" --jq '.node_id + "|" + (.description // "")' 2>&1)" || rc=$?
  if (( rc == 0 )); then
    CLAUDE_LABEL_ID="${out%%|*}" CLAUDE_LABEL_DESC="${out#*|}"
    return 0
  fi
  [[ "$out" == *"Not Found"* || "$out" == *"HTTP 404"* ]] && return 3
  CLAUDE_LOCK_WHY="the label $1 could not be read in ${GITHUB_REPOSITORY}: ${out//$'\n'/ } (fail closed)"
  printf 'claude lock: %s\n' "$CLAUDE_LOCK_WHY" >&2
  return 2
}

# _claude_lock_create <label> <description> -- atomic create: 0 created (node id CLAUDE_LABEL_ID), 1 exists, 2 failed.
_claude_lock_create() {
  local out
  if out="$("${GH:-gh}" api -X POST "repos/${GITHUB_REPOSITORY}/labels" -f name="$1" -f color=ededed \
      -f description="$2" 2>&1)"; then
    CLAUDE_LABEL_ID="$(jq -r '.node_id // ""' <<< "$out")" || CLAUDE_LABEL_ID=""  # jq names its own error
    return 0
  fi
  [[ "$out" == *"already_exists"* ]] && return 1
  out="${out//$'\n'/ }"
  CLAUDE_LOCK_WHY="the label $1 could not be created in ${GITHUB_REPOSITORY}: ${out:-no GitHub diagnostic} (fail closed)"
  printf 'claude lock: %s\n' "$CLAUDE_LOCK_WHY" >&2
  return 2
}

# _claude_label_delete_id <node-id> -- delete that exact label: 0 deleted, 1 already gone, 2 failed.
_claude_label_delete_id() {
  local out
  out="$("${GH:-gh}" api graphql -f query='mutation($id: ID!) { deleteLabel(input: {id: $id}) { clientMutationId } }' \
    -f id="$1" 2>&1)" && return 0
  [[ "$out" == *"Could not resolve to a node"* || "$out" == *"NOT_FOUND"* ]] && return 1
  CLAUDE_LOCK_WHY="the label node '$1' could not be deleted in ${GITHUB_REPOSITORY}: ${out//$'\n'/ } (fail closed)"
  printf 'claude lock: %s\n' "$CLAUDE_LOCK_WHY" >&2
  return 2
}

# _claude_lock_older <label> <epoch> <seconds> -- 0 when older than its own ttl, else <seconds>; 1 not; 2 unreadable.
_claude_lock_older() {
  local since ttl="$3" rc=0
  _claude_label_read "$1" || rc=$?
  (( rc != 3 )) || return 1
  (( rc == 0 )) || return 2
  since="${CLAUDE_LABEL_DESC#held since }" since="${since%% *}"
  [[ ! "$CLAUDE_LABEL_DESC" =~ \ ttl\ ([1-9][0-9]{0,5})$ ]] || ttl="${BASH_REMATCH[1]}"
  [[ "$since" =~ ^[0-9]+$ ]] && (( $2 - since > ttl ))
}

# _claude_lock_guarded <lock> <command...> -- run it holding "<lock>-mutation": its status; 1 busy; 2 failed.
_claude_lock_guarded() {
  local guard="$1-mutation" guard_id now rc orc try
  shift
  for try in 1 2 3 4 5; do
    now="$(date -u +%s)"
    rc=0 orc=0
    _claude_lock_create "$guard" "held since $now by run ${GITHUB_RUN_ID:-unknown} pid $$" || rc=$?
    (( rc == 1 )) || break
    _claude_lock_older "$guard" "$now" "$CLAUDE_LOCK_GUARD_SECONDS" || orc=$?
    (( orc != 2 )) || return 2
    if (( orc == 0 )); then
      log "claude lock: the guard $guard is a crashed run's (over ${CLAUDE_LOCK_GUARD_SECONDS}s old); replacing it."
      _claude_label_delete_id "$CLAUDE_LABEL_ID" || orc=$?
      (( orc != 2 )) || return 2
    else
      sleep "$try"
    fi
  done
  (( rc == 0 )) || return "$rc"
  guard_id="$CLAUDE_LABEL_ID" rc=0
  "$@" || rc=$?
  _claude_label_delete_id "$guard_id" || printf '::warning title=Claude lock guard not released::%s in %s; it is replaced after %ss.\n' \
    "$guard" "${GITHUB_REPOSITORY}" "$CLAUDE_LOCK_GUARD_SECONDS"
  return "$rc"
}

# _claude_lock_ttl -- a lock is a crashed run's past the longer of the cascade and reviewer budgets + 10 min.
_claude_lock_ttl() {
  local reviewer="${AGENT_REVIEW_REVIEWER_TIMEOUT_SECONDS:-900}" total="${AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS:-1050}"
  printf '%s' "$(( (total > reviewer ? total : reviewer) + 600 ))"
}

# _claude_lock_replace_stale <lock> <epoch> <description> -- under the guard, while STILL stale: replace it.
_claude_lock_replace_stale() {
  _claude_lock_older "$1" "$2" "$(_claude_lock_ttl)" || return $?
  _claude_label_delete_id "$CLAUDE_LABEL_ID" || return $?
  _claude_lock_create "$1" "$3"
}

# _claude_lock_delete_owned <lock> <description> -- under the guard: delete it only while it is still ours.
_claude_lock_delete_owned() {
  local rc=0
  _claude_label_read "$1" || rc=$?
  (( rc != 3 )) || return 0
  (( rc == 0 )) || return 2
  if [[ "$CLAUDE_LABEL_DESC" != "$2" ]]; then
    log "claude lock: $1 in ${GITHUB_REPOSITORY} now belongs to another run ('$CLAUDE_LABEL_DESC'); left in place."
    return 0
  fi
  _claude_label_delete_id "$CLAUDE_LABEL_ID" || (( $? == 1 ))
}

# _claude_lock_acquire <lock> <epoch> -- 0 held (CLAUDE_LOCK_DESC), 1 another run's, 2 failed (CLAUDE_LOCK_WHY).
_claude_lock_acquire() {
  local rc=0 orc=0
  CLAUDE_LOCK_DESC="held since $2 by run ${GITHUB_RUN_ID:-unknown} pid $$ ttl $(_claude_lock_ttl)"
  CLAUDE_LOCK_WHY=""
  _claude_lock_create "$1" "$CLAUDE_LOCK_DESC" || rc=$?
  (( rc == 1 )) || return "$rc"
  _claude_lock_older "$1" "$2" "$(_claude_lock_ttl)" || orc=$?
  (( orc == 0 )) || return "$orc"
  log "claude lock: '$1' is older than its owner's review budget plus 10 min (a crashed run); taking it over under its guard."
  rc=0
  _claude_lock_guarded "$1" _claude_lock_replace_stale "$1" "$2" "$CLAUDE_LOCK_DESC" || rc=$?
  return "$rc"
}

# _claude_lock_release <lock> <description> -- delete our lock under its guard; a failure warns, status 1.
_claude_lock_release() {
  _claude_lock_guarded "$1" _claude_lock_delete_owned "$1" "$2" && return 0
  printf '::warning title=Claude review lock not released::%s in %s: %s; it expires after the review budget plus 10 min.\n' \
    "$1" "${GITHUB_REPOSITORY}" "${CLAUDE_LOCK_WHY:-the guard is held by another run}"
  return 1
}

# claude_api_lock_acquire -- take the API admission lock; status 1 with CLAUDE_RUNG_REFUSAL_LINE when not.
claude_api_lock_acquire() {
  local rc=0
  [[ -n "${GITHUB_REPOSITORY:-}" ]] || { CLAUDE_RUNG_REFUSAL_LINE="claude-api: GITHUB_REPOSITORY is unset, so the admission lock cannot be taken; skipped, fail closed"; return 1; }
  _claude_lock_acquire "$CLAUDE_API_LOCK_LABEL" "$(date -u +%s)" || rc=$?
  case "$rc" in
    0) CLAUDE_API_LOCK_HELD="$CLAUDE_LOCK_DESC"; return 0 ;;
    1) CLAUDE_RUNG_REFUSAL_LINE="claude-api: another claude-api review is in flight in ${GITHUB_REPOSITORY} (label $CLAUDE_API_LOCK_LABEL, held until its verdict is published), so the daily cap cannot be counted safely; skipped" ;;
    *) CLAUDE_RUNG_REFUSAL_LINE="claude-api: the admission lock could not be taken: ${CLAUDE_LOCK_WHY}; skipped" ;;
  esac
  return 1
}

# claude_api_lock_release -- release the API admission lock if this run holds it; status 1 on failure.
claude_api_lock_release() {
  [[ -n "$CLAUDE_API_LOCK_HELD" ]] || return 0
  local held="$CLAUDE_API_LOCK_HELD"
  CLAUDE_API_LOCK_HELD=""
  _claude_lock_release "$CLAUDE_API_LOCK_LABEL" "$held"
}

# ── PLAN-LOGIN POLICY (founders' decisions 2026-12-18, hstack#6573) ──────────
# ONE plan Claude rung per review, then claude-api. The plan has a hard cap, to prevent
# bursts: ONE plan-login review in flight per repository (CLAUDE_PLAN_LOCK_LABEL) and AGENT_REVIEW_CLAUDE_PLAN_MIN_
# GAP_MINUTES (`review.claude_plan.min_gap_minutes`, default 10) between starts, the last on CLAUDE_PLAN_LAST_LABEL.
CLAUDE_PLAN_LOCK_LABEL="hstack-claude-plan-lock"
CLAUDE_PLAN_LAST_LABEL="hstack-claude-plan-last"
#: This run's one plan rung; its first plan refusal (it stands for every later plan rung); the description
#: this run wrote on the plan lock while held; why the lock or the gap refused.
CLAUDE_PLAN_RUNG="" CLAUDE_PLAN_REFUSAL=""
CLAUDE_PLAN_LOCK_HELD="" CLAUDE_PLAN_WHY=""

# claude_plan_lock_acquire <epoch> -- status 0 when this run holds the plan lock; 1 with CLAUDE_PLAN_WHY.
claude_plan_lock_acquire() {
  local rc=0
  _claude_lock_acquire "$CLAUDE_PLAN_LOCK_LABEL" "$1" || rc=$?
  case "$rc" in
    0) CLAUDE_PLAN_LOCK_HELD="$CLAUDE_LOCK_DESC"; return 0 ;;
    1) CLAUDE_PLAN_WHY="another plan-login Claude review is in flight in ${GITHUB_REPOSITORY} (label $CLAUDE_PLAN_LOCK_LABEL)" ;;
    *) CLAUDE_PLAN_WHY="the plan lock could not be taken: ${CLAUDE_LOCK_WHY}" ;;
  esac
  return 1
}

# claude_plan_lock_release -- release our plan lock; a failure warns and the lock expires. Always status 0.
claude_plan_lock_release() {
  [[ -n "$CLAUDE_PLAN_LOCK_HELD" ]] || return 0
  local held="$CLAUDE_PLAN_LOCK_HELD"
  CLAUDE_PLAN_LOCK_HELD=""
  _claude_lock_release "$CLAUDE_PLAN_LOCK_LABEL" "$held" || :  # the ::warning is printed inside
}

# _claude_plan_gap_holds <epoch> <minutes> -- 0 when the last plan start is <minutes> old or none; else 1.
_claude_plan_gap_holds() {
  local desc last rc=0
  _claude_label_read "$CLAUDE_PLAN_LAST_LABEL" || rc=$?
  (( rc == 3 )) && return 0
  if (( rc != 0 )); then
    CLAUDE_PLAN_WHY="the last plan-login review time could not be read: ${CLAUDE_LOCK_WHY}"
    return 1
  fi
  desc="$CLAUDE_LABEL_DESC"
  last="${desc#last plan review started }"
  last="${last%% *}"
  if [[ ! "$last" =~ ^[0-9]+$ ]]; then
    CLAUDE_PLAN_WHY="the last plan-login review time ($CLAUDE_PLAN_LAST_LABEL: '$desc') is unreadable (fail closed; deleting that label resets it)"
    return 1
  fi
  (( $1 - last >= $2 * 60 )) && return 0
  CLAUDE_PLAN_WHY="the last plan-login review in ${GITHUB_REPOSITORY} started $(( ($1 - last) / 60 )) min ago, under the ${2} min gap (review.claude_plan.min_gap_minutes)"
  return 1
}

# _claude_plan_mark_start <epoch> -- record this plan review's start; status 1 when it cannot be written.
_claude_plan_mark_start() {
  local description="last plan review started $1 by run ${GITHUB_RUN_ID:-unknown}"
  "${GH:-gh}" api -X PATCH "repos/${GITHUB_REPOSITORY}/labels/$CLAUDE_PLAN_LAST_LABEL" \
    -f description="$description" >&2 && return 0
  "${GH:-gh}" api -X POST "repos/${GITHUB_REPOSITORY}/labels" -f name="$CLAUDE_PLAN_LAST_LABEL" \
    -f color=ededed -f description="$description" >&2
}

# _claude_plan_burst_check -- take the lock, check the gap, record the start; 1 (lock released) otherwise.
_claude_plan_burst_check() {
  local now gap="${AGENT_REVIEW_CLAUDE_PLAN_MIN_GAP_MINUTES:-10}"
  if [[ ! "$gap" =~ ^[1-9][0-9]{0,3}$ ]]; then
    CLAUDE_PLAN_WHY="AGENT_REVIEW_CLAUDE_PLAN_MIN_GAP_MINUTES='$gap' is not a positive integer (review.claude_plan.min_gap_minutes; fail closed)"
    return 1
  fi
  if [[ -z "${GITHUB_REPOSITORY:-}" ]]; then
    CLAUDE_PLAN_WHY="GITHUB_REPOSITORY is unset, so the repository's plan lock cannot be taken (fail closed)"
    return 1
  fi
  now="$(date -u +%s)"
  claude_plan_lock_acquire "$now" || return 1
  if _claude_plan_gap_holds "$now" "$gap" && _claude_plan_mark_start "$now"; then
    return 0
  fi
  [[ -n "$CLAUDE_PLAN_WHY" ]] || CLAUDE_PLAN_WHY="the plan review start could not be recorded on $CLAUDE_PLAN_LAST_LABEL (fail closed)"
  claude_plan_lock_release
  return 1
}

# claude_plan_policy_gate <rung> -- 0 unless a plan rung beyond the review's one, or the anti-burst cap refuses.
claude_plan_policy_gate() {
  local rung="$1"
  reviewer_is_claude_rung "$rung" || return 0
  if [[ -n "$CLAUDE_PLAN_RUNG" ]]; then
    CLAUDE_RUNG_REFUSAL_LINE="$rung: skipped: one plan Claude account per review, and '$CLAUDE_PLAN_RUNG' already had its turn (founders' decision 2026-12-18, hstack#6573); the cascade goes to claude-api"
    return 1
  fi
  if [[ -z "$CLAUDE_PLAN_REFUSAL" ]]; then
    CLAUDE_PLAN_WHY=""
    if _claude_plan_burst_check; then
      CLAUDE_PLAN_RUNG="$rung"
      return 0
    fi
    CLAUDE_PLAN_REFUSAL="skipped by the plan anti-burst cap: ${CLAUDE_PLAN_WHY} (founders' decision 2026-12-18, hstack#6573); the cascade goes to claude-api"
  fi
  CLAUDE_RUNG_REFUSAL_LINE="$rung: $CLAUDE_PLAN_REFUSAL"
  return 1
}

# claude_rung_policy_gate <rung> -- the plan-login gate, then the API gate; 1 with CLAUDE_RUNG_REFUSAL_LINE.
claude_rung_policy_gate() {
  CLAUDE_RUNG_REFUSAL_LINE=""
  claude_plan_policy_gate "$1" && claude_api_rung_gate "$1"
}
