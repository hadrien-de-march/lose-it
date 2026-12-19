# shellcheck shell=bash
# gh-cached, part 2 of 2: the mutation check, the interpreter preflight and the exec of the cache client.
# Sourced by gh-cached at this point (size cap, #1489), so it runs in gh-cached's shell with its "$@";
# not executable on its own.

# Mutation detection (mirrors ``_argv_is_mutation`` in
# gh_cache_proxy.py — kept in sync so the wrapper short-circuits the
# round-trip rather than trusting the daemon to bypass).
#
# Walk argv collecting non-flag positionals into ``v1`` / ``v2``,
# skipping flags (and their values when the next token is a non-flag)
# regardless of whether they appear before, between, or after the
# verb words. ``gh`` accepts global flags anywhere in argv, so a
# parser that only checks the leading position misses
# ``gh pr --repo x/y comment 1`` (#649 round-3 HIGH).
_trim_leading_whitespace_shell() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  printf '%s' "$s"
}

_graphql_body_is_mutation_shell() {
  local body
  body="$(_trim_leading_whitespace_shell "$1")"
  if [[ "$body" == @* ]]; then
    return 0
  fi
  while [[ "$body" == \#* ]]; do
    if [[ "$body" != *$'\n'* ]]; then
      return 1
    fi
    body="${body#*$'\n'}"
    body="$(_trim_leading_whitespace_shell "$body")"
  done
  [[ "$body" =~ ^[Mm][Uu][Tt][Aa][Tt][Ii][Oo][Nn]([^[:alnum:]_]|$) ]]
}

_argv_is_mutation_shell() {
  local v1="" v2=""
  _mutation_verbs_from_argv "$@"
  if [[ -z "$v1" ]]; then
    return 1
  fi
  # ``gh co`` (pr checkout alias) mutates the working tree.
  if [[ "$v1" == "co" ]]; then
    return 0
  fi
  case "$v1" in
    pr|issue|release|repo|workflow|run|auth|label|variable|secret|ruleset)
      _subcommand_verb_mutates "$v2" && return 0 ;;
    api)
      _api_argv_mutates "$@" && return 0 ;;
  esac
  return 1
}

# The first two positional words of the gh argv (flags and their values skipped) into the caller's v1 / v2.
# The verb scan of _argv_is_mutation_shell, split out for the size cap (#1489).
_mutation_verbs_from_argv() {
  local i=1
  # Skip leading "gh" tag (some callers include it explicitly).
  if (( i <= $# )) && [[ "${!i}" == "gh" ]]; then
    ((i++))
  fi
  while (( i <= $# )); do
    local tok="${!i}"
    if [[ "$tok" == --*=* ]]; then
      ((i++)); continue
    fi
    if [[ "$tok" == -* ]]; then
      _skip_flag_and_its_value "$@"
      continue
    fi
    if [[ -z "$v1" ]]; then
      v1="$tok"; ((i++)); continue
    fi
    if [[ -z "$v2" ]]; then
      v2="$tok"; break
    fi
  done
  return 0
}

# A flag at the caller's position i: step i past it, and past its value when it takes one. Split out of
# _mutation_verbs_from_argv for the size cap (#1489).
_skip_flag_and_its_value() {
  local tok="${!i}"
  # Known boolean flags: skip one token (no value). Mirrors
  # ``_GH_BOOLEAN_FLAGS`` in the daemon module — kept in sync so
  # ``gh api --paginate graphql -f query=...`` resolves to
  # ``api graphql`` (round-6 follow-up MEDIUM). Unknown flags
  # fall through to the consume-next-token heuristic below.
  case "$tok" in
    --paginate|--include|-i|--silent|--help|-h|--version|--web| \
    --draft|--exit-status| \
    --paginate-by-cursor|--all|--no-color|--quiet|--verbose)
      ((i++)); return 0 ;;
  esac
  # Bare flag. Peek at next token: if it is another flag or EOA,
  # the flag is boolean (skip 1); otherwise it consumes its value
  # (skip 2). Mirrors ``_argv_head_tuple`` in the daemon.
  local n=$((i+1))
  if (( n <= $# )) && [[ "${!n}" != -* ]]; then
    ((i += 2))
  else
    ((i++))
  fi
  return 0
}

# Succeeds when a pr/issue/release/... SUBCOMMAND verb writes.
_subcommand_verb_mutates() {
  case "$1" in
    comment|create|merge|edit|review|ready|reopen|close|lock|unlock| \
    delete|fork|rename|deploy-key|set-default|enable|disable| \
    rerun|cancel|login|logout|switch|refresh|setup-git| \
    upload|clone|pin|unpin|set| \
    checkout|update-branch|revert| \
    transfer|develop)
      return 0 ;;
  esac
  return 1
}

# ``gh api``: succeeds when any token of the FULL argv makes the call a write. Special-case ``gh api
# graphql``: its HTTP method is always POST but the body's first token (``query``/``mutation``) decides read
# vs write, so it is a mutation only when the body starts with ``mutation`` (#649 follow-up MEDIUM). Body
# flags can appear anywhere, so the already-consumed v1/v2 tokens are not skipped.
_api_argv_mutates() {
  local is_graphql=0 j=1 n
  if [[ "$v2" == "graphql" ]]; then
    is_graphql=1
  fi
  while (( j <= $# )); do
    n=$((j+1))
    _api_token_mutates "${!j}" "${!n:-}" && return 0
    ((j++))
  done
  return 1
}

# TOKEN NEXT_TOKEN: succeeds when this ``gh api`` token makes the call a write (is_graphql from the caller).
_api_token_mutates() {
  local t="$1" v="$2" rhs
  case "$t" in
    -X|--method) _http_method_mutates "$v" ;;
    -XPOST) (( is_graphql != 1 )) ;;
    -XPUT|-XPATCH|-XDELETE) return 0 ;;
    --method=*) _http_method_mutates "${t#--method=}" ;;
    # ``-f key=value`` form: strip up to the first ``=``.
    -f|--field|-F|--raw-field) _api_field_mutates "${v#*=}" ;;
    # ``--input -`` / ``--input path`` reads the body from stdin or a file. For graphql the body cannot be
    # inspected cheaply, so stay conservative: a write.
    --input|--input=*) return 0 ;;
    --field=*|--raw-field=*)
      rhs="${t#*=}"  # ``key=val``
      _api_field_mutates "${rhs#*=}" ;;
    *) return 1 ;;
  esac
}

# Succeeds for a writing HTTP method (any case); POST counts only outside graphql, whose POST is always a POST.
_http_method_mutates() {
  case "$1" in
    [Pp][Oo][Ss][Tt]) (( is_graphql != 1 )) ;;
    [Pp][Uu][Tt]|[Pp][Aa][Tt][Cc][Hh]|[Dd][Ee][Ll][Ee][Tt][Ee]) return 0 ;;
    *) return 1 ;;
  esac
}

# A body field value: outside graphql any body makes a write; in graphql only a ``mutation`` body does, and
# a ``query`` body leaves the call a READ while other tokens are still scanned.
_api_field_mutates() {
  if (( is_graphql == 1 )); then
    _graphql_body_is_mutation_shell "$1"
  else
    return 0
  fi
}

if _argv_is_mutation_shell "$@"; then
  # uncached-by-design: mutations are never cacheable, and the daemon would
  # forward them uncached anyway.
  exec gh "$@"
fi

# ── THE INTERPRETER IS CONFIRMED BEFORE IT IS USED FOR ANYTHING ─────────────
# The two checks below are the whole of the shell remaining responsibility,
# and their ORDER is the point. Nothing above them ran python3, and nothing
# below them runs in bash, so there is no window in which this file asks the
# interpreter to compute something it has not yet established the interpreter
# can compute. An earlier head resolved the socket path first, calling python3
# to read ``.hstack.yaml`` before any preflight existed; on a checkout with a
# ``.hstack.yaml`` and a python3 that aborts, that resolver returned non-zero
# and the wrapper exited at the socket assignment — no diagnostic, and ``gh``
# never ran at all. That is the same defect the preflight exists to prevent,
# reached earlier in the file than the preflight sat.
#
# Absence is checked separately from brokenness because they are separate
# operator remedies (install it, versus repair it) and separate messages.
if ! command -v python3 >/dev/null 2>&1; then
  # uncached-degraded: without python3 the cache client cannot run at all, so
  # this repo can never cache on this host. Never deduped, because deduping is
  # itself part of the client that cannot run: with no interpreter there is no
  # window, no clock and no stamp, so the only honest choice is to say it every
  # time. Noisy is correct here; silent is the bug.
  echo "gh-cached: python3 is not on PATH, so the gh cache client cannot run — every gh call from [${PWD}] is hitting the GitHub API UNCACHED and uncounted against the shared budget. Install python3, or set HSTACK_GH_CACHE_DISABLE=1 to opt out deliberately. The exit status below is the exit status of gh itself: a cache failure never becomes a non-zero status." >&2
  exec gh "$@"
fi

# The preflight is not an inference about the interpreter, it IS an execution
# of it, importing every module the client imports. Its own output is
# deliberately not captured and not swallowed: an interpreter with something to
# say says it verbatim, in its own voice, straight to the caller. Its stdout is
# folded onto stderr so that a banner cannot land in the middle of the ANSWER
# this wrapper is about to produce.
#
# ── ARGV DOES NOT TRAVEL THROUGH HERE ───────────────────────────────────────
# It used to. The preflight printed json.dumps(sys.argv[1:]), the shell
# captured it into _GH_CACHE_ARGV_JSON, and the client parsed it back. That
# made the client argv a value read off an interpreter STDOUT — a channel the
# interpreter shares with anything site.py, sitecustomize or a startup hook
# decides to print. The shape check here was a single byte, so a banner that
# merely began with a bracket passed it, and the json.loads inside the client
# then raised: after the last point where the shell still held "$@", and before
# gh had run. The caller got the interpreter status for a call gh never saw.
#
# The transport is REMOVED rather than hardened, because hardening it means
# guessing which part of a shared channel is the payload. The client is exec-ed
# WITH "$@" and reads the arguments the kernel handed it, so there is no
# encoding left to corrupt and no shape left to check. The env route never
# bought anything either: argv and envp are counted against ONE ARG_MAX, so it
# moved the same bytes into the same limit.
python3 -S -c '
import hashlib
import json
import os
import pathlib
import socket
import stat
import sys
import time
' >&2
_preflight_rc=$?
if (( _preflight_rc != 0 )); then
  # uncached-degraded: python3 is on PATH but could not complete the trivial
  # import step the cache client is built on, so no client can run on this
  # interpreter. Detected here rather than inferred from the client exit
  # status, because a broken interpreter and a transported gh status are the
  # same number and no amount of care makes them different numbers.
  echo "gh-cached: python3 is on PATH but failed the cache client preflight (exit ${_preflight_rc}); its own error text, if it produced any, is on stderr immediately above. The client imports exactly the modules this preflight imports, so it cannot run on this interpreter either, and this call runs UNCACHED against the shared GitHub API budget. The exit status below is the exit status of gh itself: a cache failure never becomes a non-zero status." >&2
  exec gh "$@"
fi

# The client streams the daemon stdout/stderr straight to ours (no $( )
# capture) and this shell is REPLACED by it, so what the client becomes is what
# the caller gets. There is deliberately no code after this line.
#
# ── THERE IS NO STATUS TO TRANSPORT ─────────────────────────────────────────
# Two earlier designs tried to carry "the cache client could not serve this"
# back to bash so that bash could run the call instead. Both leaked, and they
# leaked the same way, because the thing being carried had to share a channel
# with something it could not be told apart from.
#
#   * As exit codes 98 and 99: those are ordinary statuses for a program to
#     return, and the client also TRANSPORTS gh own status, so a cached
#     response carrying rc 98 was read as a client failure and the command was
#     executed a SECOND time.
#   * As a signal file, emptiness meaning success: an empty file means two
#     different things. The client decided nothing failed, or the client died
#     before it could decide anything. A python3 that is present but aborts on
#     startup produced the second and bash read it as the first, so with a
#     stale socket gh was never run, nothing was logged, and the caller got the
#     interpreter abort status back as if gh had produced it.
#
# So the transport is gone rather than sharpened. The client no longer REPORTS
# a condition it cannot serve, it BECOMES gh: one os.execvp, with the
# diagnostic already flushed to stderr. Nothing is left for bash to interpret,
# so bash execs the client and inherits whatever the client turns into. "The
# exit status is always gh own" stops being a property this file has to
# preserve across a channel and becomes true by construction — either the
# client exec-ed gh, or it exited with a status it first validated as a shell
# status carried by a well-formed response.
if [[ ! -f "$_ghc_dir/gh_cached_client.py" || ! -r "$_ghc_dir/gh_cached_client.py" ]]; then
  # uncached-degraded: the cache client is not next to this file, so no client can run.
  echo "gh-cached: the cache client $_ghc_dir/gh_cached_client.py is missing or unreadable, so this call runs UNCACHED against the shared GitHub API budget. The exit status below is the exit status of gh itself: a cache failure never becomes a non-zero status." >&2
  exec gh "$@"
fi
exec python3 -S "$_ghc_dir/gh_cached_client.py" "$@"
