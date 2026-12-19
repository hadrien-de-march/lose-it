# shellcheck shell=bash
# focus-aware-merge.sh, part 1 of 4 (helpers). Sourced by focus-aware-merge.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Resolve the consuming repo's env-var prefix at runtime from .hstack.yaml —
# the SAME resolver guarded-gh-pr-merge.sh uses to READ the tests-green knobs,
# so the names this wrapper SETS always match the names the gate consumes. No
# hardcoded donor token. (Inlined rather than sourced: the canonical scripts do
# not source one another; this mirrors guarded-gh-pr-merge.sh's own copy.)
resolve_env_var_prefix() {
  local repo_root config_path
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  config_path="$repo_root/.hstack.yaml"

  if [[ ! -f "$config_path" ]]; then
    return 0
  fi

  python3 - "$config_path" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
match = re.search(r"^[ \t]*env_var_prefix:[ \t]*[\"']?([A-Za-z0-9_]+)[\"']?[ \t]*$", text, re.MULTILINE)
print(match.group(1) if match else "")
PY
}

resolve_repository() {
  local repo_root config_path
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  config_path="$repo_root/.hstack.yaml"

  [[ -f "$config_path" ]] || return 0
  python3 - "$config_path" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
match = re.search(r"^[ \t]*github:[ \t]*[\"']?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)[\"']?[ \t]*$", text, re.MULTILINE)
print(match.group(1) if match else "")
PY
}

# ---------------------------------------------------------------------------
# run_capture — the ONE "run this, and on failure say loudly what actually
# happened" shape (ported from QTP #8243/#8258). A helper read through
# `2>/dev/null || printf ''` collapses an auth failure, a 404, a traceback and a
# legitimately empty answer into one empty string; this keeps them apart.
#
#   run_capture "<label>" cmd [args...]
#     * stdout lands in $RUN_OUT (never mixed with stderr, so it stays parseable),
#     * stderr lands in $RUN_ERR, the exit status is the return status,
#     * a NON-ZERO exit prints the label, the status, the argv and the stderr.
#   Set $RUN_STDIN before the call to feed the command; the call consumes it.
# Whether an EMPTY $RUN_OUT is an error is the caller's question, not this one's.
# ---------------------------------------------------------------------------
RUN_OUT=""
RUN_ERR=""
RUN_STDIN=""

run_capture() {
  local label="$1" err_file rc=0 stdin_payload="$RUN_STDIN" line
  shift
  err_file="$(mktemp "${TMPDIR:-/tmp}/focus-aware-merge-stderr.XXXXXX")" \
    || die "could not create a temporary file to capture stderr while running: ${label}"
  RUN_STDIN=""
  RUN_OUT="$(printf '%s' "$stdin_payload" | "$@" 2>"$err_file")" || rc=$?
  RUN_ERR="$(cat "$err_file")"
  rm -f "$err_file"
  if [[ "$rc" -ne 0 ]]; then
    printf 'focus-aware-merge: %s FAILED with exit status %s.\n  command: %s\n' "$label" "$rc" "$*" >&2
    while IFS= read -r line; do
      printf '  stderr: %s\n' "$line" >&2
    done <<< "${RUN_ERR:-<the command printed nothing on stderr>}"
    [[ -z "$RUN_OUT" ]] || printf '  stdout: %s\n' "$RUN_OUT" >&2
  fi
  return "$rc"
}

# The BASE-owned merge_gate.never_waived_checks (see guarded-gh-pr-merge.sh) and
# focus_review.unproven_ledger_path (validated, no longer written), filled by
# resolve_waiver_bookkeeping_knobs.
MERGE_GATE_NEVER_WAIVED=""
UNPROVEN_LEDGER=""

# resolve_waiver_bookkeeping_knobs <config-text> <source-label> — read both
# from the SAME base-owned config as the other focus knobs. Non-zero on a
# malformed value; the caller refuses BEFORE the merge.
resolve_waiver_bookkeeping_knobs() {
  local config_text="$1" source_label="$2"
  RUN_STDIN="$config_text"
  run_capture "merge_gate knob read from ${source_label}" \
    python3 "$MERGE_GATE_KNOBS" resolve --source "$source_label" || return 1
  MERGE_GATE_NEVER_WAIVED="$(sed -n 2p <<< "$RUN_OUT")"
  RUN_STDIN="$config_text"
  run_capture "focus_review.unproven_ledger_path read from ${source_label}" \
    python3 "$FOCUS_MERGE_KNOBS" ledger-path --source "$source_label" || return 1
  UNPROVEN_LEDGER="$RUN_OUT"
}

# never_waived_filter <csv> — <csv> without every name merge_gate.never_waived_checks
# covers (its exact name or "<name> (<shard>)" spelling, the gate's own rule).
# The gate refuses to waive such a row anyway; filtering it HERE keeps this
# wrapper from ever CLAIMING to waive it. A failed filter is fatal: an exempt
# list nobody could filter is not one this wrapper may hand to the gate.
never_waived_filter() {
  local csv="$1"
  if [[ -z "$MERGE_GATE_NEVER_WAIVED" || -z "$csv" ]]; then
    printf '%s' "$csv"
    return 0
  fi
  run_capture "filtering merge_gate.never_waived_checks out of a waiver list" \
    python3 "$MERGE_GATE_KNOBS" strip-never-waived --never "$MERGE_GATE_NEVER_WAIVED" --names "$csv" \
    || die "could not filter the never-waived checks out of a waiver list (cause above)"
  printf '%s' "$RUN_OUT"
}
