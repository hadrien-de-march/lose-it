#!/usr/bin/env bash
# Isolation guard — this repo references no project outside its declared universe.
#
# `peer_visibility: isolated` is enforced at SYNC time, on hstack's side; nothing
# on the CONSUMER side notices when a hand-edit, a vendored file or a local doc
# reintroduces a sibling reference. This is the receiving end of that.
#
# ONE ALLOWLIST scan of env-var-shaped repo tokens. No list of FORBIDDEN names:
# writing one into an isolated consumer would BE the disclosure this prevents.
# `check-isolation.local.sh` runs too and its failure fails the guard — anything
# at that path that cannot be RUN is a block, never a quiet skip.
#
# A stale `PEER_PREFIXES` roster in `.safety-hooks/bin/git` is deliberately NOT
# scanned: it is managed, so a roster that no longer matches the rendered
# universe is drift, which the rendered-hashes manifest and
# `check_managed_drift.sh` answer by byte comparison. Parsing it cost ten rounds,
# each finding another shell-lexing hole. Cost: a consumer that hand-edits the
# roster AND skips the drift gate loses the check. Benefit: no bespoke lexer in
# a security guard.
#
# Usage — the three scopes are NOT interchangeable, because a worktree scan in a
# PUSH hook is defeated by committing the token and restoring a clean worktree:
#   bash scripts/check-isolation.sh                # worktree (local gate)
#   bash scripts/check-isolation.sh --cached       # staged index (pre-commit)
#   bash scripts/check-isolation.sh --rev <commit> # one commit's tree (pre-push)
set -uo pipefail

# git can exit 0 and STILL write to stderr, so `2>&1` would put an xcrun or
# safe.directory warning INSIDE a value read as a path -- the repo root became
# "warning: ... /path" and every run exited 2 at `cd` (round-3). The streams
# are captured separately. The site cap below keeps one stray token from
# burying the report; saying what it hid keeps the report honest.
MAX_REPORTED_SITES=3
CAPTURE_OUT=""
CAPTURE_ERR=""
CAPTURE_RC=0
capture() {
  # Merged so the ALLOCATION cause survives into the refusal, then VALIDATED as
  # a real file so a warning printed beside a successful mktemp is never taken
  # for a path. REFUSAL, not a degraded run: CAPTURE_RC=0 plus a command that
  # SUCCEEDED erased the failure, the guard reported OK and exited zero over a
  # scan already degraded, and the explanation parked in CAPTURE_ERR is emitted
  # only by FAILING callers, so nobody ever read it (agent-review MEDIUM on
  # hstack#1667). The `.safety-hooks/bin/pre-push` sibling refuses likewise.
  local err_file="" alloc_rc=0
  err_file="$(mktemp "${TMPDIR:-/tmp}/hstack-isolation-capture.XXXXXX" 2>&1)" || alloc_rc=$?
  if [ "$alloc_rc" -ne 0 ] || [ ! -f "$err_file" ]; then
    echo "check-isolation: cannot create a capture file in ${TMPDIR:-/tmp} for '$1'" \
         "(mktemp exited ${alloc_rc}: ${err_file:-no output})." >&2
    echo "check-isolation: refusing to report OK for a scan whose streams could not be kept apart." >&2
    exit 2
  fi
  CAPTURE_RC=0
  CAPTURE_OUT="$("$@" 2>"$err_file")" || CAPTURE_RC=$?
  CAPTURE_ERR="$(cat "$err_file")"
  # A command that SUCCEEDS can still say something worth reading (the xcrun
  # notice this helper was written around). Only FAILING callers re-emit
  # CAPTURE_ERR, so the success path captured the text and dropped it -- worse
  # than never redirecting. Passed through once, so the value stays clean.
  if [ "$CAPTURE_RC" -eq 0 ] && [ -n "$CAPTURE_ERR" ]; then
    printf '%s\n' "$CAPTURE_ERR" >&2
  fi
  rm -f "$err_file"
  return 0
}

# Resolved BEFORE the `cd` to the root below: a relative BASH_SOURCE is relative
# to the INVOCATION directory, so `bash ../scripts/check-isolation.sh` from a
# subdirectory looked for its halves in the wrong place (agent-review HIGH on
# hstack#1667).
_ISOLATION_GUARD_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || {
  printf '\nISOLATION GUARD BLOCKED: cannot resolve the directory of this script, so its locating half cannot be found.\n' >&2
  exit 2
}

# Discovery must not fail QUIETLY: falling back to the invocation directory would
# scan a non-repo, find nothing, and report OK for a tree nobody examined.
capture git rev-parse --show-toplevel
root="$CAPTURE_OUT"
root_rc="$CAPTURE_RC"
root_err="$CAPTURE_ERR"
if [ "$root_rc" -ne 0 ] || [ -z "$root" ]; then
  echo "check-isolation: cannot resolve the repository root" \
       "(git rev-parse --show-toplevel exited ${root_rc}: ${root_err:-no output})." >&2
  echo "check-isolation: refusing to report OK for a tree that was never scanned." >&2
  exit 2
fi
cd "$root" || exit 2

SCOPE="${1:-}"
REV=""
case "$SCOPE" in
  "" | --cached) ;;
  --rev)
    REV="${2:-}"
    if [ -z "$REV" ]; then
      echo "check-isolation: --rev requires a commit-ish argument" >&2
      exit 2
    fi
    # Unresolvable revision = exit 2, for the same reason an unreadable root is:
    # nothing was scanned, so nothing may be reported clean.
    rev_rc=0
    rev_resolved="$(git rev-parse --verify --quiet "${REV}^{commit}")" || rev_rc=$?
    if [ "$rev_rc" -ne 0 ] || [ -z "$rev_resolved" ]; then
      echo "check-isolation: cannot resolve --rev '${REV}' to a commit" \
           "(git rev-parse exited ${rev_rc})." >&2
      echo "check-isolation: refusing to report OK for a revision that was never scanned." >&2
      exit 2
    fi
    REV="$rev_resolved"
    ;;
  *)
    echo "check-isolation: unknown argument '$SCOPE'" \
         "(expected --cached, --rev <commit>, or nothing)" >&2
    exit 2
    ;;
esac

PEER_VISIBILITY="fleet"

# The rendered peer universe: HSTACK, this repo, and — on a fleet render — every
# registered sibling. An isolated render collapses it to HSTACK + self, which is
# what makes one scan strict on a standalone box and permissive on a fleet one.
ALLOWED_PREFIXES=( "HSTACK" "LOSEIT" "KLLM" "DS" "QTP" "TVM" "FVM" "LSPOT" "TDVM" "LMEM" "SVM" "DSC" "WVM" "LVM" "LI" "LTRACE" "HTT" )

# THERE IS NO PLACEHOLDER EXEMPTION: an allowlisted generic spelling would exempt
# executable content too, not just prose. Canonical writes `<PEER>_REPO`, where
# the bracket breaks the token (as `${PEER}_REPO`'s braces already do), and
# `TestCanonicalSurfaceIsSelfConsistent` fails CI if that regresses.

# The hstack-managed files that legitimately name other repos. An entry matching
# nothing is skipped: a scripts-only consumer has no `.claude/settings.json`, and
# `git grep` treats an unmatched pathspec as no match rather than an error.
MANAGED_SURFACE=(
  ".safety-hooks"
  "shell"
  "coordination"
  ".claude/settings.json"
  "scripts/activate-safety-hooks.sh"
  "scripts/claude-block-dangerous.sh"
  # The guard's OWN rendered file: its `ALLOWED_PREFIXES` is generated, so what
  # it legitimately carries is allowed by construction, but a hand-added peer
  # token here is exactly the edit this guard exists to catch — and omitting it
  # left the one file that names repos for a living unscanned. Isolated scope is
  # already `.`; this closes the fleet case.
  "scripts/check-isolation.sh"
  # ...and its locating half, for the same reason. Round 2 split the guard and
  # left the new file tracked but OUTSIDE the scanned surface, so a fleet
  # consumer could add a foreign reference to a module that RUNS when sourced
  # and the guard would still exit 0 (agent-review HIGH on hstack#1667
  # round 2). Both halves are code this guard ships; both are scanned.
  "scripts/check-isolation-report.sh"
  # ...and the EXTRACTING half, for the same reason again.
  "scripts/check-isolation-tokens.sh"
)

status=0
emit() { echo "isolation-guard: $*" >&2; }

# git grep over the selected scope; callers append ${REV:+"$REV"} themselves. `--no-color`: under `color.ui=always`
# a listed path carries escape codes, `git show` read it as a pathspec (exit 0, no output) and the file passed clean.
gg() {
  if [ "$SCOPE" = "--cached" ]; then git grep --no-color --cached "$@"; else git grep --no-color "$@"; fi
}

join_alternation() {  # join_alternation <token>... -> "A|B|C"
  local out=""
  for tok in "$@"; do
    if [ -z "$out" ]; then out="$tok"; else out="${out}|${tok}"; fi
  done
  printf '%s' "$out"
}

# Resolved once, not in a helper: bash 3.2 (what macOS ships) has no `mapfile`.
if [ "$PEER_VISIBILITY" = "isolated" ]; then
  SCAN_PATHS=(".")
else
  SCAN_PATHS=("${MANAGED_SURFACE[@]}")
fi


# The locating half lives in a sibling module; see its header for the seam. The
# source is CHECKED. A module that cannot be loaded BLOCKS, exactly as a
# missing invoker and an unrunnable check-isolation.local.sh do: a guard that
# cannot say where a finding is must refuse, never report clean. That is why
# splitting this file adds no silent-skip path.
# Each half must be a REGULAR file, checked BEFORE it is sourced.
#
# A symlink here is not a sync artefact, it is a SUBSTITUTION. Replacing a half
# with a link to an external script that defines `foreign_env_tokens() { :; }`
# leaves this file byte-for-byte intact, sources without error, and makes every
# pushed foreign token produce no findings -- pre-push then reports the commit
# clean, which is the single outcome this guard exists to prevent
# (agent-review HIGH on hstack#1667).
#
# `-f` cannot see it: it FOLLOWS the link and answers yes for a link to any
# regular file. `-L` is the test that sees the link itself, and it has to come
# first, because a broken link fails `-f` for the wrong reason and would be
# reported as a missing half. And it has to run BEFORE the source: afterwards
# the substituted definitions are already installed.
#
# Written as one helper rather than repeated at each source, so a half added
# later cannot be the one that skips the check. The `.` stays at the call site
# so shellcheck can still follow a literal path.
_require_regular_guard_half() {  # <basename> <what this half decides>
  local path="${_ISOLATION_GUARD_DIR}/$1"
  if [ -L "$path" ]; then
    printf '\nISOLATION GUARD BLOCKED: %s is a SYMLINK, not a regular file. This half decides %s, and a link can point at a script that answers differently; refusing rather than sourcing whatever it resolves to.\n' "$path" "$2" >&2
    exit 2
  fi
  if [ ! -f "$path" ]; then
    printf '\nISOLATION GUARD BLOCKED: %s is missing or is not a regular file. This half decides %s. Restore it with a sync; refusing to report on a repository this guard cannot fully inspect.\n' "$path" "$2" >&2
    exit 2
  fi
}

_require_regular_guard_half check-isolation-report.sh "WHERE a token appears"
# shellcheck source=./check-isolation-report.sh
. "${_ISOLATION_GUARD_DIR}/check-isolation-report.sh" || {
  printf '\nISOLATION GUARD BLOCKED: cannot source %s/check-isolation-report.sh, the half that says WHERE a token appears. Restore it with a sync; refusing to report on a repository this guard can only half inspect.\n' "$_ISOLATION_GUARD_DIR" >&2
  exit 2
}

_require_regular_guard_half check-isolation-tokens.sh "WHICH tokens are foreign"
# shellcheck source=./check-isolation-tokens.sh
. "${_ISOLATION_GUARD_DIR}/check-isolation-tokens.sh" || {
  printf '\nISOLATION GUARD BLOCKED: cannot source %s/check-isolation-tokens.sh, the half that decides WHICH tokens are foreign. Restore it with a sync; refusing to report on a repository this guard cannot fully inspect.\n' "$_ISOLATION_GUARD_DIR" >&2
  exit 2
}


# PER FILE: a file that cannot be read refuses on its own, naming itself, where
# a pooled stream would report one blob and lose which file failed. (The
# per-file shape once also scoped a derivation exemption; that exemption is
# gone -- see check-isolation-tokens.sh -- and the boundary stays for the
# refusal alone.) Reached only when `every_token_is_allowed` could not answer
# for the whole scope. The scan's refusal, said once. Both callers
# report the same fact about a different subject, and two spellings of it drift.
scan_refusal() {  # <subject>
  emit "BLOCKED — the env-token scan could not read ${1} (git grep exited ${CAPTURE_RC}):"
  printf '  %s\n' "${CAPTURE_ERR:-no output}" >&2
}

scan_env_token_files() {  # -> paths carrying any repo-shaped token
  gg -laE "$ENV_TOKEN_RE" ${REV:+"$REV"} -- "${SCAN_PATHS[@]}"
}

# --- 1) env-var-shaped repo tokens outside the allowed universe --------------
# ONE tracked file's foreign tokens, printed; rc 2 when it could not be scanned
# and the caller must refuse rather than report clean. Split out along the seam
# already there -- this is about one FILE, the caller about the SET -- when
# `check_env_tokens` reached 37 lines against the 30-line cap (hstack#1667).
_env_tokens_in_file() {  # <git-reported path> <allow-alternation>
  local file="$1" allow="$2" path="" per_file="" rc=0
  # A C-QUOTED name is REFUSED, never skipped. `git grep -l` prints such paths in
  # DISPLAY form, which is not a pathspec, so feeding it back matched nothing and
  # the loop CONTINUED -- a tracked file carrying a foreign token went unscanned
  # and the guard reported clean (round 4). `core.quotePath=false` is not the fix
  # (control characters are quoted regardless), and refusing beats decoding, per
  # this file's bias: a false REPORT is investigated, a missed file is a silent
  # pass.
  case "$file" in
    '"'*)
      emit "BLOCKED — ${file} is reported by git in quoted display form, which cannot be"
      emit "  fed back as a pathspec, so this file cannot be scanned. Refusing to report"
      emit "  clean. Rename it to drop the control characters, quotes or backslashes in"
      emit "  its name, or exclude it from the scanned surface deliberately."
      return 2
      ;;
  esac
  # The `--rev` prefix is a KNOWN string, so stripping it is exact.
  path="${file#${REV:+${REV}:}}"
  capture file_env_token_content "$path"
  # ANY failure is a refusal now. The grep form returned 1 for "this file has
  # no match", a real answer that was rightly skipped; a READ of a file the
  # lister has already matched has no such answer, so a non-zero status here
  # means the file could not be read, and reporting clean would be a guess.
  [ "$CAPTURE_RC" -ne 0 ] && { scan_refusal "$path"; return 2; }
  rc=0
  per_file="$(foreign_env_tokens "$CAPTURE_OUT" "$allow")" || rc=$?
  [ "$rc" -ne 0 ] && { emit "BLOCKED — the env-token extraction failed for ${path} (exit ${rc}); refusing to report clean."; return 2; }
  printf '%s' "$per_file"
}

check_env_tokens() {
  local allow foreign="" rc=0 files file per_file
  allow="$(join_alternation "${ALLOWED_PREFIXES[@]}")"
  # TWO passes: extraction reads CONTENT ONLY; locations are asked per token
  # afterwards and only when there is something to report, because carrying the
  # path is what makes output unsafe to tokenise. `git grep` exits 0 match /
  # 1 no match / >1 ERROR, and collapsing the three reports OK for a scan never
  # run. Locating is best-effort, but a failure is SAID with git's reason.
  capture scan_env_token_files
  [ "$CAPTURE_RC" -gt 1 ] && { scan_refusal "the repository"; return 2; }
  [ "$CAPTURE_RC" -eq 1 ] && return 0
  files="$CAPTURE_OUT"
  every_token_is_allowed "$files" "$allow" && return 0
  # Process substitution: a pipe would run this in a SUBSHELL and discard
  # every token found, and a here-doc operator opens a Jinja expression in
  # this template's delimiters (named, not shown, for that same reason).
  while IFS= read -r file; do
    [ -z "$file" ] && continue
    per_file="$(_env_tokens_in_file "$file" "$allow")" || return 2
    [ -n "$per_file" ] && foreign="${foreign}${per_file}
"
  done < <(printf '%s\n' "$files")
  foreign="$(printf '%s\n' "$foreign" | awk 'NF' | sort -u)" || rc=$?
  [ "$rc" -ne 0 ] && { emit "BLOCKED — the env-token results could not be collated (exit ${rc}); refusing to report clean."; return 2; }
  [ -z "$foreign" ] && return 0
  emit "BLOCKED — repo/env tokens outside this repo's declared universe (${allow//|/, }):"
  report_token_sites "$foreign"
  emit "  Each names a repo this one is not configured to know about. Either it does"
  emit "  not belong here, or the peer belongs in .hstack.yaml / the peer registry."
  return 1
}

# --- 2) consumer-owned extension ---------------------------------------------
# The extension receives the scope arguments VERBATIM, including `--rev <sha>`:
# a scan that ignored the scope would answer about the wrong revision.
run_local_extension() {
  local rc=0 ext="$root/scripts/check-isolation.local.sh"
  # PRESENT-BUT-UNUSABLE IS NOT ABSENT. One `-x` collapsed the two, so an
  # extension whose target was deleted read as "none configured" and the guard
  # reported OK. `-f` follows the link, so a DANGLING symlink fails while `-L`
  # still sees it. Only nothing-at-all skips.
  if [ ! -f "$ext" ] || [ ! -x "$ext" ]; then
    if [ -e "$ext" ] || [ -L "$ext" ]; then
      # Name the link target, and the CAUSE: "not runnable" alone sends the
      # operator hunting through a script they did not write, and a permission
      # or filesystem failure reads exactly like a link with no target unless
      # readlink's own words survive (round-3).
      if [ -L "$ext" ]; then
        capture readlink "$ext"
        if [ "$CAPTURE_RC" -eq 0 ]; then
          emit "NOTE — it is a symlink to '${CAPTURE_OUT}'."
        else
          emit "NOTE — it is a symlink whose target could not be read (readlink exited ${CAPTURE_RC}: ${CAPTURE_ERR:-no output})."
        fi
      fi
      emit "BLOCKED — scripts/check-isolation.local.sh exists but is not a runnable regular file"
      emit "  (dangling symlink, directory, or missing the executable bit). It is configured, so"
      emit "  it is NOT skipped: fix it or remove it, but this guard will not report OK without it."
      # 2, not 1: an extension that cannot RUN has established nothing, and the
      # hook reads 1 as "this commit references a foreign project". The other
      # branch of this function was corrected in round 3 and this one was not
      # (agent-review MEDIUM on hstack#1667 round 3).
      return 2
    fi
    return 0
  fi
  "$ext" ${SCOPE:+"$SCOPE"} ${REV:+"$REV"} || rc=$?
  [ "$rc" -eq 0 ] && return 0
  # Never assume the extension explained itself: one that exits non-zero
  # silently leaves no status, no scope and no cause to diagnose from.
  emit "BLOCKED — scripts/check-isolation.local.sh exited ${rc} (scope=${SCOPE:-worktree}${REV:+ ${REV}})."
  emit "  This is the consumer-owned extension, not a canonical check; its own output"
  emit "  (if any) is above. Re-run it directly to see more:"
  emit "    bash scripts/check-isolation.local.sh ${SCOPE:-}${REV:+ ${REV}}"
  # 1 stays a FINDING; anything else becomes 2, "could not establish". The hook
  # reads 1 as "this commit references a foreign project" and anything greater
  # as a failure to establish anything, so flattening every non-zero result to
  # 1 reported a definite finding for an extension that had merely failed to
  # run (agent-review MEDIUM on hstack#1667 round 2). Mapped rather than
  # propagated: this guard answers 0, 1 or 2 -- the same vocabulary
  # `check_env_tokens` speaks -- and returning a consumer script's arbitrary
  # exit code would make the guard's own contract depend on whatever that
  # script happens to use. The real number is in the diagnostic above.
  [ "$rc" -eq 1 ] && return 1
  return 2
}

# The pre-push hook reads 1 as an ESTABLISHED finding and anything greater as
# an operational failure it renders very differently. Collapsing every non-zero
# result to 1 printed the definite claim for a scan that had FAILED to run
# (round-1 MEDIUM). 1 outranks the rest: a real finding must not be downgraded
# by a later operational failure in a different check.
check_rc=0
check_env_tokens || check_rc=$?
if [ "$check_rc" -eq 1 ]; then
  status=1
elif [ "$check_rc" -ne 0 ]; then
  status="$check_rc"
fi
local_rc=0
run_local_extension || local_rc=$?
if [ "$local_rc" -eq 1 ]; then
  status=1
elif [ "$local_rc" -ne 0 ] && [ "$status" -ne 1 ]; then
  status="$local_rc"
fi

if [ "$status" -eq 0 ]; then
  emit "OK — no repo outside {${ALLOWED_PREFIXES[*]}} referenced (peer_visibility=${PEER_VISIBILITY}, scope=${SCOPE:-worktree}${REV:+ ${REV}})."
fi
exit "$status"
