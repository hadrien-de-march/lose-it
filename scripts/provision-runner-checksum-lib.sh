#!/usr/bin/env bash
# provision-runner-checksum-lib.sh -- how this host hashes, and whether it can.
#
# SOURCED, never executed, by `provision-runner-preflight-lib.sh`, so every
# existing consumer keeps reaching `sha256_hex` exactly as before: `env-lib`
# and `provision-runner-host.sh` both call it and neither changes.
#
# Split out because the preflight library passed the fleet 400-line cap and this
# was the part that never belonged there. Preflight REFUSES things; this hashes
# them, and its users are the environment stamp and the archive verifier rather
# than any precondition. The seam is the concern, not the line count.
#
# ONE selection rule for the whole file. Preflight used to choose the tool by
# whether it can HASH while `sha256_hex` chose by whether it RESOLVES, so on a
# host with a broken `shasum` and a working `sha256sum` preflight passed via
# `sha256sum` and provisioning then hashed with `shasum` and aborted -- the
# rehearsal proving a tool the run does not use (agent-review HIGH on
# hstack#1727 r34). Every path below now goes through `_checksum_select`.

# The PATH the runner will get, whenever that is known. The probe and the call
# must agree: probing the caller's PATH while running under the runner's picks
# the wrong branch exactly when the two differ, which is the situation this
# script exists for.
_checksum_path() {
  printf '%s' "${RUNNER_PATH:-$PATH}"
}

# The ONE place that spells how each tool is invoked. `shasum` needs its
# algorithm argument and `sha256sum` must not receive one, and when the probe
# spelled that differently from the call the probe stopped standing for
# anything. Both go through here.
_checksum_run() {
  case "$1" in
    shasum) shasum -a 256 ;;
    sha256sum) sha256sum ;;
    *) return 1 ;;
  esac
}

# The digest of stdin, from the named tool, under the runner's PATH. The
# subshell is what keeps the PATH assignment from leaking into this shell: a
# `VAR=x func` prefix on a FUNCTION persists in the caller, unlike on a command.
_checksum_digest() {
  ( PATH="$(_checksum_path)" && export PATH && _checksum_run "$1" )
}

# PROVED BY HASHING, not by resolving: `command -v` is satisfied by a broken or
# wrong-architecture binary too, so `--dry-run` reported the host ready and the
# applied run downloaded the archive and failed at verification -- the rehearsal
# lying about the run it rehearses (agent-review MEDIUM on hstack#1727 r33). The
# probe hashes the empty string against its known digest: no temp file, and a
# tool that cannot produce THAT cannot verify an archive.
_EMPTY_SHA256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

_checksum_tool_works() {
  local tool="$1" out="" rc=0 nl=$'\n'
  ( PATH="$(_checksum_path)" && export PATH && command -v "$tool" >/dev/null 2>&1 ) \
    || { _CHECKSUM_REFUSALS="${_CHECKSUM_REFUSALS} ${tool}: not found on that PATH."; return 1; }
  # stderr is KEPT and quoted in the refusal: it is the only thing that tells a
  # wrong-architecture or broken binary from a missing one (agent-review MEDIUM
  # on hstack#1727, review of 7b320a6f6).
  out="$(printf '' | _checksum_digest "$tool" 2>&1)" || rc=$?
  # Matched at the start of ANY line, because stderr is merged in: under
  # `bash -x` the trace lines precede the digest, and a prefix match refused a
  # working tool in every traced run. Trace lines begin with `+`, never hex.
  case "$rc:${nl}${out}" in
    "0:"*"${nl}${_EMPTY_SHA256}"*) return 0 ;;
  esac
  _CHECKSUM_REFUSALS="${_CHECKSUM_REFUSALS} ${tool}: exited ${rc} and printed '${out}'."
  return 1
}

# Cached WITH the path it was chosen under. The choice is only valid for one
# PATH, and `sha256_hex` is called by the environment stamp and the archive
# verifier at different points of the run; a cache keyed on nothing would carry
# a stale answer across a change to `RUNNER_PATH`.
_CHECKSUM_TOOL=""
_CHECKSUM_TOOL_PATH=""
_CHECKSUM_REFUSALS=""

_checksum_select() {
  local path="" tool=""
  path="$(_checksum_path)"
  if [ -n "${_CHECKSUM_TOOL:-}" ] && [ "$path" = "${_CHECKSUM_TOOL_PATH:-}" ]; then
    return 0
  fi
  _CHECKSUM_REFUSALS=""
  for tool in shasum sha256sum; do
    if _checksum_tool_works "$tool"; then
      _CHECKSUM_TOOL="$tool"
      _CHECKSUM_TOOL_PATH="$path"
      return 0
    fi
  done
  return 1
}

# The SHA-256 of stdin, using whichever tool this host has. ONE definition:
# three sites had spelled this out, and they had already drifted -- the
# environment stamp hardcoded ``shasum`` while preflight and the archive
# verifier both accept ``sha256sum``, so a host with only the GNU tool passed
# every check and then failed while stamping (round-4 review of hstack#1727).
sha256_hex() {
  local out=""
  _checksum_select || return 1
  out="$(_checksum_digest "$_CHECKSUM_TOOL")" || return 1
  out="${out%% *}"
  [ -n "$out" ] || return 1
  printf '%s\n' "$out"
}

check_checksum_tool() {
  _checksum_select && return 0
  die "neither shasum nor sha256sum can HASH under the PATH this host would give its runners (each was asked for the digest of the empty string and did not produce it:${_CHECKSUM_REFUSALS}), so the runner archive could not be verified before its scripts are executed. Install one (shasum ships with macOS, sha256sum with coreutils), or fix the login-shell PATH, then re-run."
}
