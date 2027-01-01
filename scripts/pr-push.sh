#!/usr/bin/env bash
# Push a PR branch AND record that THIS session moved it.
#
# Drop-in prefix for `git push`:  scripts/pr-push.sh origin HEAD
# Every argument is forwarded verbatim to `git push`.
#
# WHY this exists rather than a reader-side inference: the takeover clock in
# CLAUDE.md reads the branch's last-commit date, and that reading cannot say
# WHOSE commit it was — every agent in this fleet commits as the same user, so
# author/committer identity distinguishes nothing. Measured on PR #8704
# (2026-09-09): a session's own subagent pushed, the clock read `8m`, and the
# session reported its own work as "owned by a live session" and stood down.
#
# The record must therefore be written by whatever path actually pushes. A
# record written by the READER is worthless — it would go stale silently and
# could never distinguish anybody from anybody.
#
# THIS SCRIPT DECIDES NOTHING, AND PARSES NOTHING. It does exactly two things
# the recorder cannot do for itself: it snapshots the local refs BEFORE the
# push (the only immutable reading of what each source pointed at — a push can
# move its own source, e.g. `refs/remotes/origin/main` beside `main:main`), and
# it captures git's own `--porcelain` report. Everything else is measured in
# tested Python: the destination from git's `To <url>` lines, and whether the
# push landed from `git ls-remote` against that URL. Ahead of both, it enforces
# the verdict of `pr_push_static_preflight.py` (see the block below): it reads
# that script's answer and its exit status, never git's arguments.
#
# Every earlier version re-derived git's behaviour HERE and was wrong in the
# false-OWN direction three review rounds running (#8768): exit zero read as "I
# pushed it"; the destination resolved by asking `git remote get-url` about the
# first non-option argument; and a dry-run test that missed `-vn`, then
# `--dry`, then `--push-option -- -n`. Enumerating git's argument spellings
# could not converge, so nothing here reads the arguments at all — a dry run
# leaves the remote where it was, which no spelling can change.
#
# A push that FAILS still fails non-zero, unchanged. A push that SUCCEEDS is
# never turned into a script failure by anything downstream of it: a
# consumer that never configured `pr_push.record_dir`, a session with no
# identity to credit the push to (`HSTACK_SESSION_ID` unset, no
# `CLAUDE_CODE_MESSAGING_SOCKET`), and a config that could not be read at
# all (a stale `hstack` install, a malformed `.hstack.yaml`) all print a
# WARNING naming the cause and exit 0 -- the git push already landed by the
# time any of these fire, and an unrecorded push must read as UNKNOWN later,
# never as a failed push right now.
# One setting changes the last part: with `pr_push.record_failure: fail` such a push ends with exit 6, which git
# and every refusal below leave free, and its line says that the push landed and is not to be sent again.

set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "pr-push: usage: scripts/pr-push.sh <git push args...>" >&2
  exit 2
fi

repo_root="$(git rev-parse --show-toplevel)"

# The recorder sits BESIDE this wrapper's REAL file, not beside a symlink to
# it. hstack's own dogfood copy is `scripts/pr-push.sh -> ../templates/scripts/
# pr-push.sh` (only the entry point is symlinked; its sibling `pr_push_*.py`
# modules are not), so `dirname "${BASH_SOURCE[0]}"` on the symlink path
# yields `scripts` — a real directory with none of the Python siblings in it.
# `pwd -P` only resolves symlinks IN THAT DIRNAME's own path, never the
# trailing symlink FILE itself, so it lands on the wrong directory too.
# Resolve the symlink chain by hand instead (a push made
# the way `own-pr.md`/`.hstack.yaml` recommend, through `scripts/pr-push.sh`,
# was refused as "the push recorder is missing").
source_path="${BASH_SOURCE[0]}"
while [ -h "$source_path" ]; do
  link_dir="$(cd -P "$(dirname "$source_path")" && pwd)"
  target="$(readlink "$source_path")"
  case "$target" in
    /*) source_path="$target" ;;
    *) source_path="${link_dir}/${target}" ;;
  esac
done
script_dir="$(cd -P "$(dirname "$source_path")" && pwd)"
recorder="${script_dir}/pr_push_record.py"
if [ ! -f "$recorder" ]; then
  echo "pr-push: BLOCKED - the push recorder is missing at $recorder. Refusing to push unrecordably: an unrecorded push reads as a PEER's forever." >&2
  exit 2
fi

# The cheap static gates CI's `quality` job runs (size caps, fragment shapes,
# registries, generated maps), BEFORE the push: a head that fails one reaches
# CI, fails there, and the repair push voids the review verdicts (#4302; a
# consumer measured 9 of 15 agent PRs in one night). Python decides whether this push
# moves a branch (a dry run, a deletion or a tags-only push skips) and judges
# HEAD, per `pr_push.static_preflight` in `.hstack.yaml`; this wrapper only
# enforces the answer. `PR_PUSH_STATIC_PREFLIGHT=off` skips it for one push,
# loudly; any other non-empty value is refused rather than guessed at.
preflight="${script_dir}/pr_push_static_preflight.py"

# The host-wide push lane (scripts/push_lane.py): the static preflight and the final `git push` (its pre-push hook
# included) each run in one of the host's places, first come first served, across every worktree of every repository:
# one queue, `~/.host/push-lane/`, with the number of places in its `places` file. `pr_push.lane_max` in .hstack.yaml
# is this repository's own limit inside it. A push that sees no place freed for `pr_push.lane_max_wait_seconds` exits
# 75 naming the holders; nothing running is stopped. Donor: lose-it push_lane.py (b2).
lane="${script_dir}/push_lane.py"
if [ ! -f "$lane" ]; then
  echo "pr-push: REFUSED - the push lane is missing at $lane; nothing was pushed. Sync it." >&2
  exit 2
fi
if [ ! -f "${script_dir}/push_lane_settings.py" ]; then
  echo "pr-push: REFUSED - the push lane settings reader is missing at ${script_dir}/push_lane_settings.py; nothing was pushed. Sync it." >&2
  exit 2
fi
# The marker name and the mode come from the repository config (<repo.env_var_prefix>_PUSH_LANE_MEMBER,
# `pr_push.lane`); an unreadable config refuses here (exit 2) unless PR_PUSH_STATIC_PREFLIGHT=off, and
# a value that was read and is invalid (`lane_max: 0`) refuses under either setting.
lane_settings="$(python3 "$lane" settings --repo-root "$repo_root")" || {
  echo "pr-push: REFUSED - invalid preflight, lane or pre-push guard configuration (cause above); nothing was pushed." >&2
  exit 2
}
read -r _ lane_mode guards_mode <<<"$lane_settings"
# No marker is exported here: `push_lane.py run` sets it on the slotted command only (hstack#6393), so a NESTED
# pr-push.sh under a slot takes no second one while the pushes of an unslotted phase still queue.
# Only a push that moves a branch queues; the classifier's `skip` (tags only, a deletion, a dry run) holds no slot.
# The classifier answers whether or not the static preflight is switched off. An unclassifiable push (the classifier
# missing, or failing under the `off` override) reads as a branch push: it queues and its guards run.
lane_kind=run
if [ -f "$preflight" ]; then
  lane_kind="$(python3 "$preflight" classify --repo-root "$repo_root" -- "$@")" || {
    if [ "${PR_PUSH_STATIC_PREFLIGHT:-}" != off ]; then
      echo "pr-push: REFUSED - the push classifier in $preflight failed (cause above); nothing was pushed." >&2
      exit 2
    fi
    echo "pr-push: WARNING: the push classifier in $preflight failed (cause above); reading this as a branch push" >&2
    lane_kind=run
  }
fi
in_lane() {  # <phase> <command...>: the command inside a lane slot, unless the push moves no branch
  local phase="$1"
  shift
  case "$lane_kind" in
    skip\ *) "$@" ;;
    *) if [ "$lane_mode" = off ]; then "$@"; return; fi  # `pr_push.lane: off`: this repository runs its own lane
       python3 "$lane" run --owner "$$" --phase "$phase" --repo-root "$repo_root" -- "$@" ;;
  esac
}
lane_retry_exit() {  # exit 75 naming the lane: no slot came free within its deadline
  echo "pr-push: NOT PUSHED - no push-lane slot came free within its deadline (exit 75; the holders are named above); retry: bash scripts/pr-push.sh$(printf ' %q' "$@")" >&2
  exit 75
}
# A session review (docs/session-review.md) that this branch has started is sent or given up before the push. Without its
# folder on this machine nobody has started one, and nothing runs. Only a review that is open refuses the push.
session_review="${script_dir}/session_review.py"
if [ -f "$session_review" ] && [ -d "${HSTACK_SESSION_REVIEW_DIR:-${HOME:-}/.hstack/session-review}" ]; then
  case "$lane_kind" in
    skip\ *) ;;
    *)
      review_status=0
      (cd "$repo_root" && python3 "$session_review" push-ready) >&2 || review_status=$?
      if [ "$review_status" -eq 4 ]; then
        echo "pr-push: REFUSED - a session review of this branch is open (named above); nothing was pushed." >&2
        exit 4
      fi
      if [ "$review_status" -ne 0 ]; then
        echo "pr-push: WARNING: the open session reviews could not be read (exit $review_status, cause above); the push goes on" >&2
      fi
      ;;
  esac
fi
# The static rules (scripts/prepush_static_rules.py, `pr_push.prepush_static_rules` in .hstack.yaml), FIRST and outside the
# lane: text scans of the changed files, on this host, so a push that breaks one is refused before the preflight and
# the guard set below spend minutes. The git pre-push hook runs them again on the pushed commit, for the pushes that
# do not come through here. No declared rule runs nothing. It gets the push's arguments, so a forwarded branch that is not
# checked out is not judged by the checked-out one. Donor: the reference consumer's prepush_static.py
# (qtp-reference-2026-12/n7).
static_rules="${script_dir}/prepush_static_rules.py"
case "$lane_kind" in
  skip\ *) ;;
  *)
    static_status=0
    if [ -f "$static_rules" ]; then
      python3 "$static_rules" --repo-root "$repo_root" -- "$@" >&2 || static_status=$?
    else
      # The committed list binds, as in the script: an edit nobody committed does not hide it.
      if ! static_config="$(echo HEAD:.hstack.yaml | git -C "$repo_root" cat-file --batch)"; then
        echo "pr-push: REFUSED - $static_rules is missing and git cannot read the committed .hstack.yaml of $repo_root; nothing was pushed." >&2
        exit 2
      fi
      if printf '%s\n' "$static_config" | grep -cE '^[[:space:]]*([^#[:space:]].*)?prepush_static_rules' >/dev/null || [ "$?" -gt 1 ]; then
        echo "pr-push: REFUSED - $static_rules is missing, and the committed .hstack.yaml declares pr_push.prepush_static_rules or cannot be searched; nothing was pushed. Sync the scripts." >&2
        exit 2
      fi
    fi
    if [ "$static_status" -eq 4 ]; then
      echo "pr-push: REFUSED by a static rule (named above); fix it, commit, and push again" >&2
      exit 4
    fi
    if [ "$static_status" -ne 0 ]; then
      echo "pr-push: REFUSED - the static rules exited $static_status (a usage or config error, named above); nothing was pushed." >&2
      exit 2
    fi
    ;;
esac
case "${PR_PUSH_STATIC_PREFLIGHT:-}" in
  off)
    echo "pr-push: WARNING: static preflight skipped by PR_PUSH_STATIC_PREFLIGHT=off; a head that fails a cheap CI check will cost a review round" >&2
    ;;
  "")
    if [ ! -f "$preflight" ]; then
      echo "pr-push: REFUSED - the static preflight is missing at $preflight; it cannot be read, so it does not pass. Sync it, or push with PR_PUSH_STATIC_PREFLIGHT=off." >&2
      exit 2
    fi
    case "$lane_kind" in
      run)
        preflight_status=0
        in_lane preflight python3 "$preflight" run --repo-root "$repo_root" >&2 || preflight_status=$?
        if [ "$preflight_status" -eq 75 ]; then
          lane_retry_exit "$@"
        fi
        # 6, never 75, from the preflight itself: 75 is the lane's, and the two waits have different causes.
        if [ "$preflight_status" -eq 6 ]; then
          echo "pr-push: NOT PUSHED - the PR base could not be read, so the static preflight judged nothing (exit 75; the cause is named above); retry: bash scripts/pr-push.sh$(printf ' %q' "$@")" >&2
          exit 75
        fi
        if [ "$preflight_status" -eq 2 ]; then
          echo "pr-push: REFUSED - invalid preflight, lane or pre-push guard configuration (cause above); nothing was pushed." >&2
          exit 2
        fi
        if [ "$preflight_status" -ne 0 ]; then
          echo "pr-push: REFUSED by the static preflight; fix the check(s) above, commit, and push again (or PR_PUSH_STATIC_PREFLIGHT=off for this one push)" >&2
          exit 3
        fi
        ;;
      skip\ *)
        echo "pr-push: static preflight not run: ${lane_kind#skip }" >&2
        ;;
      *)
        echo "pr-push: REFUSED - the static preflight classifier answered '$lane_kind' (expected 'run' or 'skip <reason>')." >&2
        exit 2
        ;;
    esac
    ;;
  *)
    echo "pr-push: REFUSED - PR_PUSH_STATIC_PREFLIGHT='${PR_PUSH_STATIC_PREFLIGHT}' is not understood; the only value is 'off' (unset it to run the preflight)." >&2
    exit 2
    ;;
esac

# The pre-push guard set (scripts/prepush_guards.py, `pr_push.prepush_guards` in .hstack.yaml): the pytest guards the
# repository declares run on a CI RUNNER through the exact-commit route (gated-pytest.sh --remote), never on this
# host, against the HEAD this push sends. A red guard refuses the push (exit 4) unless the base is red the same way
# (a WARN naming the base run); no runner result exits 75 and pushes nothing. No declared guard runs nothing.
# `<PREFIX>_PREPUSH_GUARDS=skip:<reason>` (`HSTACK_` here; `pr_push.prepush_guards_mode: off` hands the set to a consumer's own) skips only an approved waiver (scripts/prepush_route.py). Donor: the
# reference consumer's prepush_guards.py, prepush_route.py, prepush_inherited_red.py (qtp-reference-2026-12/b1).
guards="${script_dir}/prepush_guards.py"
# `pr_push.prepush_guards_mode: off`: this repository runs its own guard set, so the canonical script is never loaded.
case "$guards_mode:$lane_kind" in
  off:*|canonical:skip\ *) ;;
  *)
    if [ ! -f "$guards" ]; then
      echo "pr-push: REFUSED - the pre-push guard set is missing at $guards; nothing was pushed. Sync it." >&2
      exit 2
    fi
    guards_status=0
    python3 "$guards" --repo-root "$repo_root" -- "$@" >&2 || guards_status=$?
    case "$guards_status" in
      0) ;;
      4)
        echo "pr-push: REFUSED by the pre-push guard set; a guard is red (named above). Fix it, commit, and push again (or <PREFIX>_PREPUSH_GUARDS=skip:<an approved waiver>)" >&2
        exit 4
        ;;
      75)
        echo "pr-push: NOT PUSHED - a CI runner gave the pre-push guard set no result (exit 75); retry: bash scripts/pr-push.sh$(printf ' %q' "$@")" >&2
        exit 75
        ;;
      *)
        echo "pr-push: REFUSED - the pre-push guard set exited $guards_status (a usage or config error, named above); nothing was pushed." >&2
        exit 2
        ;;
    esac
    ;;
esac

porcelain_out="$(mktemp "${TMPDIR:-/tmp}/pr-push-porcelain.XXXXXX")"
refs_before="$(mktemp "${TMPDIR:-/tmp}/pr-push-refs.XXXXXX")"
trap 'rm -f "$porcelain_out" "$refs_before"' EXIT

# BEFORE the push, and only here: once git has run, a source ref this push
# moved no longer points at what it sent.
git -C "$repo_root" for-each-ref --format='%(objectname) %(refname)' > "$refs_before"
# `HEAD` is a legal push source and is not a ref `for-each-ref` lists. An
# unborn HEAD has no object and is simply absent — an explicit case, not a
# swallowed failure: `--verify --quiet` exits 1 with no output for it.
if head_oid="$(git -C "$repo_root" rev-parse --verify --quiet HEAD)"; then
  printf '%s HEAD\n' "$head_oid" >> "$refs_before"
fi

# `--porcelain` changes only the machine-readable stdout; every argument the
# caller passed still applies.
#
# The pipeline's status is read from PIPESTATUS rather than left to
# `pipefail` + `set -e`, because git CAN die of SIGPIPE on its own (exit
# 141, no output at all): on a dry run with `--push-option`, git sends an
# empty command list, receive-pack exits on that flush, and git then writes
# the push options into the closed pipe. Measured on Main CI (9e173b752) and
# locally under load. That exit is git's, so it is forwarded unchanged — but
# never silently: a bare 141 with an empty stderr names nothing.
set +e
in_lane push git push --porcelain "$@" | tee "$porcelain_out"
pipe_status=("${PIPESTATUS[@]}")
set -e
push_rc="${pipe_status[0]}"
if [ "$push_rc" -eq 75 ] && [ ! -s "$porcelain_out" ]; then
  lane_retry_exit "$@"
fi
tee_rc="${pipe_status[1]}"
if [ "$push_rc" -ne 0 ]; then
  if [ "$push_rc" -eq 141 ]; then
    echo "pr-push: git push was killed by SIGPIPE (exit 141): the remote end closed the connection while git was still writing (a known git race on a dry run with --push-option). Nothing is recorded; re-run the push if it was meant to land." >&2
  else
    echo "pr-push: git push failed with exit $push_rc. Nothing is recorded." >&2
  fi
  # git still ends its report with a line that reads "Done": name each ref the remote refused, so nobody reads a success.
  awk -F '\t' '/^!/ { print "pr-push: REJECTED, this ref did not move: " $2 " " $3 }' "$porcelain_out" >&2
  exit "$push_rc"
fi
if [ "$tee_rc" -ne 0 ]; then
  case "$lane_kind" in
    "skip dry run"*)  # nothing landed, so there is no record to miss
      echo "pr-push: WARNING - the porcelain report of this dry run could not be captured to $porcelain_out (tee exit $tee_rc); nothing was pushed." >&2
      exit 0
      ;;
  esac
  # The push already landed; per the contract above it is left unrecorded (UNKNOWN), loudly.
  record_status=0
  python3 "$recorder" not-recorded \
    --reason "its porcelain report could not be captured to $porcelain_out (tee exit $tee_rc)" || record_status=$?
  exit "$record_status"
fi

# Kept and given back at the end: the session's own record below is made whatever this one says.
record_status=0
python3 "$recorder" record-push-result \
  --repo-root "$repo_root" \
  --porcelain-file "$porcelain_out" \
  --refs-before-file "$refs_before" || record_status=$?

# A review lent by another session counts only when GitHub knows which session pushed (docs/session-review.md).
# The push has landed, so a failure here is said and never changes the exit code.
if [ -f "$session_review" ]; then
  (cd "$repo_root" && python3 "$session_review" pushed \
    --porcelain-file "$porcelain_out" --refs-before-file "$refs_before") >&2 \
    || echo "pr-push: WARNING - the push landed but GitHub has no record of its session, so no other session can lend a review of it. The session that pushed runs: python3 scripts/session_review.py pushed" >&2
fi

exit "$record_status"
