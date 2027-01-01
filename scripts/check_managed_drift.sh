#!/usr/bin/env bash
# hstack-managed-drift-verifier-contract: complete-render-v1
# hstack-managed-drift-verifier-contract: first-adoption-v1
#
# The second marker advertises ONE capability: when no base ref carries a
# rendered-hashes ledger and the PR head introduces one, this script validates
# that complete first render instead of exiting 0. Every release before it —
# including ones carrying `complete-render-v1` — takes the "nothing to check"
# exit for that shape, so a bootstrap that ran them would go green without
# reading a byte. The workflow's bootstrap path therefore requires this marker
# and refuses a verifier that lacks it (hstack#1660).
#
# check_managed_drift.sh — hstack consumer-side hard gate against
# unauthorized edits to managed (hstack-canonical) paths.
#
# Background: managed paths (every entry in `.hstack-rendered-hashes.json`)
# are byte-exact copies of hstack canonical at the version pinned in
# `.hstack.yaml`. They MUST be edited in hstack first, NOT in the
# consumer. The Agent PR Review system already redirects findings on
# such paths to `REDIRECT_TO_HSTACK`, but that is reactive — defects
# get logged, the consumer PR can still merge with arbitrary local
# changes to canonical files. The next `hstack sync` then either
# (a) silently regresses the consumer-side fix, or (b) blocks with a
# conflict the operator has to manually resolve.
#
# This script is the proactive gate. Wire it into the consumer's CI as
# a required check; any PR that edits a managed path WITHOUT being a
# fully verified sync PR or carrying an explicit `Mitigates hstack#<N>`
# reference fails the gate.
#
# Exit codes:
#   0  — clean: PR touches no managed paths, OR PR is a verified sync, OR every
#        managed-path edit is exempted by an `Mitigates hstack#<N>`
#        reference in the PR body.
#   1  — drift: PR edits one or more managed paths in violation of
#        the rules; the script lists every offending path and exits.
#   2  — usage / environment error (missing diff, missing manifest,
#        missing required env vars).
#
# Required environment / args:
#   GITHUB_BASE_SHA  — the merge base sha against which to diff (PR base).
#   GITHUB_HEAD_SHA  — the PR head sha.
#   PR_BODY_FILE     — optional path to a file with the PR body. When
#                      unset, the PR body cannot exempt anything.
#   MANIFEST_PATH    — optional override; defaults to
#                      `.hstack-rendered-hashes.json` at the repo root.
#   HSTACK_YAML      — optional override; defaults to `.hstack.yaml`.
#   HSTACK_CONSUMER_REPO_ROOT — runner-owned absolute consumer checkout path
#                      used only for a first adoption whose merge base has no
#                      `.hstack.yaml` from which to derive `<PREFIX>_REPO`.
#
# Behaviour notes:
#   * A "sync PR" candidate is detected by checking whether `.hstack.yaml`
#     itself is in the diff AND its `hstack_version:` line changed. Before it
#     is exempted, every PR-head ledger entry is matched to its exact Git blob,
#     then the trusted target tag renders the complete enabled/non-excluded
#     plan and target catalogue. Active hashes, preserved disabled-target
#     history, files, executable modes, and the resolved-excludes artifact are
#     checked against that trusted state. A pin bump alone is never proof of a
#     sync.
#   * `Mitigates hstack#<N>` exemption: the consumer is shipping a
#     temporary canonical patch while the proper hstack fix is being
#     filed/landed. The PR body must include `Mitigates hstack#<N>`
#     literally ("Consumer-Surfaced Bugs Go Through
#     hstack Issues", for when downstream patching is necessary anyway).
#     This exempts every managed path in the PR. The exemption
#     intentionally does not require a per-path mapping; the issue
#     is the audit trail.
#
# The regular-PR path stays lightweight: bash + git + python3 only (no
# jq/yq). Pin changes additionally load the exact tagged HStack engine (from
# trusted source or package) so canonical membership is rendered, never
# inferred from PR-controlled ledger bytes.

set -euo pipefail

err() { printf '%s\n' "$*" >&2; }
die() { err "check_managed_drift: $*"; exit "${2:-2}"; }

# Extract the one root hstack_version scalar without importing code from the
# PR checkout or requiring PyYAML on the runner. CI supplies the same trusted
# parser through HSTACK_PIN_PARSER so its bootstrap steps and this exact-target
# verifier cannot drift; the embedded fallback keeps direct script invocation
# equally fail-closed and flow-style aware.
extract_root_hstack_pin() {
  local body="$1"
  if [[ -n "${HSTACK_PIN_PARSER:-}" ]]; then
    printf '%s\n' "$body" | python3 -I -c "$HSTACK_PIN_PARSER"
    return
  fi
  python3 -I - 3<<<"$body" <<'PY'
import json
import sys

body = open(3, encoding="utf-8").read()


def quoted_token(text, start):
    quote = text[start]
    chars = [quote]
    index = start + 1
    while index < len(text):
        char = text[index]
        chars.append(char)
        if quote == '"' and char == "\\":
            index += 1
            if index >= len(text):
                raise ValueError("unterminated escape in quoted scalar")
            chars.append(text[index])
        elif quote == "'" and char == "'" and index + 1 < len(text) and text[index + 1] == "'":
            index += 1
            chars.append(text[index])
        elif char == quote:
            return "".join(chars), index + 1
        index += 1
    raise ValueError("unterminated quoted scalar")


def decode_token(token):
    token = token.strip()
    if token[:1] in {"&", "*", "!"}:
        # A YAML anchor (&x), alias (*x), or tag (!!t / !<...>) node property on
        # the hstack_version VALUE cannot be resolved by this lexer.
        # PyYAML/load_config WOULD resolve it, so returning the literal here lets
        # an aliased/tagged pin bump read as unchanged and skip render
        # validation (hstack#1402). Fail closed so the caller cannot prove the
        # pin unchanged.
        raise ValueError(
            "hstack_version uses a YAML anchor/alias/tag the pin lexer "
            "cannot resolve; refusing to prove the pin unchanged"
        )
    if token.startswith('"'):
        value = json.loads(token)
        if not isinstance(value, str):
            raise ValueError("quoted scalar did not decode to text")
        return value
    if token.startswith("'"):
        if len(token) < 2 or not token.endswith("'"):
            raise ValueError("unterminated single-quoted scalar")
        return token[1:-1].replace("''", "'")
    return token


def without_comment(value):
    chars = []
    index = 0
    while index < len(value):
        char = value[index]
        if char in {'"', "'"}:
            token, index = quoted_token(value, index)
            chars.append(token)
            continue
        if char == "#":
            break
        chars.append(char)
        index += 1
    return "".join(chars).strip()


def first_payload(text):
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip(" ")
        if not stripped.strip() or stripped.startswith("#") or stripped.startswith("%"):
            offset += len(line)
            continue
        if stripped.rstrip("\r\n") in {"---", "..."}:
            offset += len(line)
            continue
        if stripped.startswith("---"):
            remainder = stripped[3:].lstrip(" ")
            if remainder.strip():
                return remainder + text[offset + len(line):]
            offset += len(line)
            continue
        return text[offset + len(line) - len(stripped):]
    return ""


def skip_space_and_comments(text, index):
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        if text[index] == "#":
            newline = text.find("\n", index)
            return len(text) if newline < 0 else skip_space_and_comments(text, newline + 1)
        return index
    return index


def flow_values(text):
    values = []
    index = skip_space_and_comments(text, 1)
    while index < len(text):
        if text[index] == "}":
            return values
        if text[index] in {'"', "'"}:
            raw_key, index = quoted_token(text, index)
            key = decode_token(raw_key)
        elif text[index] in {"!", "&", "*"}:
            # A YAML tag/anchor/alias property on a root key — including a
            # verbatim tag like ``!<tag:yaml.org,2002:str>`` whose internal
            # ':'/',' would also truncate the bare scan below — cannot be
            # faithfully resolved here. PyYAML/load_config WOULD resolve it, so
            # accepting the mis-scanned key lets a tagged duplicate smuggle a
            # real pin bump past the gate (hstack#1394/#1402). Fail closed.
            raise ValueError(
                "hstack_version key carries a YAML anchor/alias/tag property "
                "the pin lexer cannot resolve; refusing to prove the pin "
                "unchanged"
            )
        else:
            key_start = index
            while index < len(text) and text[index] not in ":,}":
                index += 1
            key = text[key_start:index].strip()
        index = skip_space_and_comments(text, index)
        if index >= len(text) or text[index] != ":":
            raise ValueError("root flow mapping entry has no colon")
        index = skip_space_and_comments(text, index + 1)
        value_chars = []
        depth = 0
        delimiter = ""
        while index < len(text):
            char = text[index]
            if char in {'"', "'"}:
                token, index = quoted_token(text, index)
                value_chars.append(token)
                continue
            if char == "#":
                newline = text.find("\n", index)
                index = len(text) if newline < 0 else newline + 1
                value_chars.append(" ")
                continue
            if char in "[{":
                depth += 1
            elif char in "]}":
                if char == "}" and depth == 0:
                    delimiter = "}"
                    break
                depth -= 1
                if depth < 0:
                    raise ValueError("unbalanced flow collection")
            elif char == "," and depth == 0:
                delimiter = ","
                break
            value_chars.append(char)
            index += 1
        if not delimiter:
            raise ValueError("unterminated root flow mapping")
        if key == "hstack_version":
            values.append(decode_token(without_comment("".join(value_chars))))
        index += 1
        if delimiter == "}":
            return values
        index = skip_space_and_comments(text, index)
    raise ValueError("unterminated root flow mapping")


def block_values(text):
    content = []
    for line in text.splitlines():
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#") or stripped in {"---", "..."} or stripped.startswith("%"):
            continue
        content.append((len(line) - len(stripped), stripped))
    if not content:
        return []
    minimum = min(indent for indent, _line in content)
    values = []
    for indent, line in content:
        if indent != minimum:
            continue
        # Fail closed on a YAML node property (tag/anchor/alias) or an
        # explicit-key ``?`` indicator at the start of a root key: this lexer
        # cannot resolve them, and a mis-scanned key would let a
        # tagged/anchored/stacked duplicate (``!!str hstack_version``,
        # ``&a !!str hstack_version``) smuggle a real pin bump past the gate
        # while load_config resolves it (hstack#1394/#1402).
        if line[:1] in {"!", "&", "*", "?"}:
            raise ValueError(
                "hstack_version key carries a YAML anchor/alias/tag or "
                "explicit-key property the pin lexer cannot resolve; "
                "refusing to prove the pin unchanged"
            )
        # DECODE the key exactly as PyYAML/load_config resolves it rather than
        # regex-matching literal spellings: a double-quoted key whose backslash
        # escapes decode to hstack_version (a Unicode-escaped spelling of the
        # key) resolves to the same key, which a literal matcher misses —
        # letting an escaped duplicate key report pin_changed=false and bypass
        # exact-target render validation (hstack#1402). ``decode_token``
        # fails closed on escapes it cannot resolve.
        if line[:1] in {'"', "'"}:
            raw_key, key_end = quoted_token(line, 0)
            key = decode_token(raw_key)
            remainder = line[key_end:].lstrip()
        else:
            colon = line.find(":")
            if colon < 0:
                continue
            key = line[:colon].strip()
            remainder = line[colon:]
        if not remainder.startswith(":"):
            continue
        if key == "hstack_version":
            # decode_token fails closed on an anchor/alias/tag VALUE.
            values.append(decode_token(without_comment(remainder[1:])))
    return values


try:
    payload = first_payload(body)
    pins = flow_values(payload) if payload.startswith("{") else block_values(body)
except (ValueError, json.JSONDecodeError) as exc:
    print(f"managed-drift-guard: cannot parse root hstack_version from configuration: {exc}.", file=sys.stderr)
    raise SystemExit(2)
if len(pins) > 1:
    print(
        f"managed-drift-guard: configuration contains {len(pins)} top-level hstack_version keys; refusing ambiguous YAML duplicate-key semantics.",
        file=sys.stderr,
    )
    raise SystemExit(2)
if pins:
    print(pins[0], end="")
PY
}

# Every scratch path this run allocates lives under ONE root, created before the
# first allocation and removed by the script-level EXIT trap (hstack#1886).
# Per-function cleanups still run first, but they cannot be the only line of
# defence: bash 3.2 skips a subshell's EXIT trap on a fatal signal, and a failed
# cleanup used to keep a ~580 MiB render tree "for recovery" that nothing ever
# collected (6044 trees on one host). The explicit TMPDIR template matters:
# macOS mktemp ignores TMPDIR when given no template.
scratch_root=""

allocate_scratch_root() {
  if ! scratch_root="$(mktemp -d "${TMPDIR:-/tmp}/check_managed_drift.XXXXXXXXXX")"; then
    err "check_managed_drift: failed to allocate the private scratch root under ${TMPDIR:-/tmp}."
    return 2
  fi
  if ! chmod 700 "$scratch_root"; then
    err "check_managed_drift: failed to restrict scratch root permissions: $scratch_root"
    return 2
  fi
}

# A metadata-only PR-head worktree holds no PR bytes and nothing that a rerun
# does not recreate, so when `git worktree remove` fails the directory is deleted
# anyway and the orphaned registration pruned. Returns 2 whenever the normal
# removal failed, so a passing run still reports the infrastructure fault.
# Git's stderr is captured in memory: redirecting it into the scratch tree is
# exactly what failed with ENOSPC on the full host.
remove_consumer_worktree() {
  local tree="$1"
  local git_err
  if git_err="$(git -c core.hooksPath=/dev/null worktree remove --force "$tree" 2>&1 >/dev/null)"; then
    return 0
  fi
  err "check_managed_drift: failed to remove metadata-only PR-head worktree $tree; deleting it and pruning its Git registration instead."
  [[ -z "$git_err" ]] || printf '%s\n' "$git_err" | sed 's/^/[git worktree remove] /' >&2
  if ! rm -rf "$tree"; then
    err "check_managed_drift: failed to delete metadata-only PR-head worktree directory $tree."
    return 2
  fi
  if ! git_err="$(git -c core.hooksPath=/dev/null worktree prune 2>&1 >/dev/null)"; then
    err "check_managed_drift: failed to prune the orphaned worktree registration for $tree."
    [[ -z "$git_err" ]] || printf '%s\n' "$git_err" | sed 's/^/[git worktree prune] /' >&2
  fi
  return 2
}

# EXIT trap for the whole script. A cleanup fault is reported loudly and turns a
# passing run into exit 2, but never replaces a non-zero verdict the run reached.
remove_scratch_root() {
  local run_rc=$?
  local cleanup_rc=0
  local orphaned_tree
  trap - EXIT
  if [[ -n "$scratch_root" && -d "$scratch_root" ]]; then
    for orphaned_tree in "$scratch_root"/*/consumer-head; do
      [[ ! -e "$orphaned_tree" ]] || remove_consumer_worktree "$orphaned_tree" || cleanup_rc=2
    done
    if ! rm -rf "$scratch_root"; then
      err "check_managed_drift: failed to remove scratch root $scratch_root."
      cleanup_rc=2
    fi
  fi
  if [[ "$run_rc" -ne 0 ]]; then
    exit "$run_rc"
  fi
  exit "$cleanup_rc"
}

make_private_temp_file() {
  local purpose="$1"
  local temp_path
  if [[ -z "$scratch_root" ]]; then
    err "check_managed_drift: scratch root not allocated before requesting a temporary file for $purpose."
    return 2
  fi
  if ! temp_path="$(mktemp "$scratch_root/file.XXXXXXXXXX")"; then
    err "check_managed_drift: failed to allocate a private temporary file for $purpose."
    return 2
  fi
  if ! chmod 600 "$temp_path"; then
    err "check_managed_drift: failed to restrict temporary file permissions for $purpose: $temp_path"
    rm -f "$temp_path"
    return 2
  fi
  printf '%s' "$temp_path"
}

make_private_temp_dir() {
  local purpose="$1"
  local temp_path
  if [[ -z "$scratch_root" ]]; then
    err "check_managed_drift: scratch root not allocated before requesting a temporary directory for $purpose."
    return 2
  fi
  if ! temp_path="$(mktemp -d "$scratch_root/dir.XXXXXXXXXX")"; then
    err "check_managed_drift: failed to allocate a private temporary directory for $purpose."
    return 2
  fi
  if ! chmod 700 "$temp_path"; then
    err "check_managed_drift: failed to restrict temporary directory permissions for $purpose: $temp_path"
    rm -rf "$temp_path"
    return 2
  fi
  printf '%s' "$temp_path"
}

read_sync_excludes_artifact() {
  local ref="$1"
  local artifact_path="$2"
  local artifact_body
  local artifact_rc=0
  local artifact_stderr_file
  local parse_stderr_file
  local parsed

  if ! artifact_stderr_file="$(make_private_temp_file "sync-excludes git stderr")"; then
    exit 2
  fi
  artifact_body="$(git show "$ref:$artifact_path" 2>"$artifact_stderr_file")" || artifact_rc=$?
  if [[ "$artifact_rc" -ne 0 ]]; then
    err "check_managed_drift: ``git show $ref:$artifact_path`` failed with exit $artifact_rc after a successful existence probe."
    err "Refusing to silently ignore a trusted sync-excludes artifact load failure."
    if [[ -s "$artifact_stderr_file" ]]; then
      sed 's/^/  /' "$artifact_stderr_file" >&2
    else
      err "  (git emitted no stderr)"
    fi
    rm -f "$artifact_stderr_file"
    exit 2
  fi
  rm -f "$artifact_stderr_file"

  if ! parse_stderr_file="$(make_private_temp_file "sync-excludes parser stderr")"; then
    exit 2
  fi
  if ! parsed="$(
    ARTIFACT_REF="$ref" ARTIFACT_PATH="$artifact_path" ARTIFACT_BODY="$artifact_body" python3 -I - <<'PY' 2>"$parse_stderr_file"
from __future__ import annotations

import json
import os
import sys

ref = os.environ["ARTIFACT_REF"]
path = os.environ["ARTIFACT_PATH"]
body = os.environ["ARTIFACT_BODY"]

try:
    loaded = json.loads(body)
except json.JSONDecodeError as exc:
    print(
        f"check_managed_drift: sync-excludes artifact at {path} in {ref} "
        f"is invalid JSON: {exc}.",
        file=sys.stderr,
    )
    raise SystemExit(2) from exc

if not isinstance(loaded, list):
    print(
        f"check_managed_drift: sync-excludes artifact at {path} in {ref} "
        f"decoded to {type(loaded).__name__}, expected a JSON array of strings.",
        file=sys.stderr,
    )
    raise SystemExit(2)

for entry in loaded:
    if not isinstance(entry, str):
        print(
            f"check_managed_drift: sync-excludes artifact at {path} in {ref} "
            f"contains a non-string entry of type {type(entry).__name__}.",
            file=sys.stderr,
        )
        raise SystemExit(2)

for entry in sorted(set(loaded)):
    if not entry:
        print(
            f"check_managed_drift: sync-excludes artifact at {path} in {ref} "
            "contains an empty path entry.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    print(entry)
PY
  )"; then
    if [[ -s "$parse_stderr_file" ]]; then
      sed 's/^/  /' "$parse_stderr_file" >&2
    else
      err "check_managed_drift: sync-excludes artifact at $artifact_path in $ref failed validation without stderr."
    fi
    rm -f "$parse_stderr_file"
    exit 2
  fi
  rm -f "$parse_stderr_file"
  printf '%s' "$parsed"
}

# Managed BLOCKS (`hstack.managed_blocks`): hstack owns only the span between
# two marker lines inside a consumer file such as CLAUDE.md, and
# `.hstack-managed-blocks.json` maps each host file to the SHA-256 of that
# span's BODY. An edit OUTSIDE the markers is the consumer's own business and is
# never drift; an edit inside them, a damaged marker, or a removed block is.
#
# This guard runs with no hstack installed, so the block parser is carried here.
# It must agree byte for byte with `hstack.managed_blocks.locate_block`;
# tests/test_managed_blocks.py runs both over the same cases.
#
# Modes (argv[1]):
#   regular <merge_base> <base_sha> <head_sha> <ledger_rel> <changed_list_file>
#       stdout: one violating host path per line; reasons on stderr.
#   verify <merge_base> <head_sha> <ledger_rel> <expected_state> <target_version>
#       exit 1 with reasons when the PR head is not the trusted block render.
#   extract <file>
#       stdout: the body's SHA-256, or "none"; exit 1 on a malformed block.
# Exit 2 is an infrastructure failure in every mode.
managed_block_program() {
  cat <<'PY'
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys

BEGIN = "<!-- >>> hstack managed block (do not edit; hstack sync rewrites it) >>> -->"
END = "<!-- <<< hstack managed block <<< -->"
PREFIXES = ("<!-- >>> hstack managed block", "<!-- <<< hstack managed block")


class Malformed(Exception):
    pass


def fail_infra(message: str) -> None:
    print(f"check_managed_drift: {message}", file=sys.stderr)
    raise SystemExit(2)


def block_body(text: str) -> str | None:
    begins: list[tuple[int, int]] = []
    ends: list[tuple[int, int]] = []
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        stripped = line.rstrip("\r\n")
        if stripped == BEGIN:
            begins.append((number, offset + len(line)))
        elif stripped == END:
            ends.append((number, offset))
        elif stripped.strip().startswith(PREFIXES):
            raise Malformed(f"damaged managed-block marker on line {number}")
        offset += len(line)
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0][0] < begins[0][0]:
        raise Malformed(
            f"BEGIN marker on line(s) {[n for n, _ in begins]}, "
            f"END marker on line(s) {[n for n, _ in ends]}"
        )
    return text[begins[0][1] : ends[0][1]]


def git(*args: str) -> bytes:
    result = subprocess.run(["git", *args], check=False, capture_output=True)
    if result.returncode != 0:
        fail_infra(
            f"git {' '.join(args)} failed (rc={result.returncode}): "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


def tree_mode(ref: str, path: str) -> str | None:
    listing = git("ls-tree", "-z", ref, "--", path)
    if not listing:
        return None
    fields = listing.split(b"\t", 1)[0].decode("ascii", errors="replace").split()
    return f"{fields[0]} {fields[1]}" if len(fields) == 3 else "malformed"


def read_ledger(ref: str, ledger_rel: str) -> dict[str, str] | None:
    mode = tree_mode(ref, ledger_rel)
    if mode is None:
        return None
    if mode != "100644 blob":
        fail_infra(f"{ledger_rel} at {ref} must be a regular non-executable file, got {mode}")
    try:
        data = json.loads(git("show", f"{ref}:{ledger_rel}").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail_infra(f"{ledger_rel} at {ref} is not valid JSON: {exc}")
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
        for k, v in data.items()
    ):
        fail_infra(f"{ledger_rel} at {ref} must map host paths to SHA-256 hex digests")
    return data


def head_block_problem(head_sha: str, path: str) -> tuple[str | None, str | None]:
    """(body hash, problem) for the block in ``path`` at ``head_sha``."""
    mode = tree_mode(head_sha, path)
    if mode is None:
        return None, "host file deleted"
    if mode not in {"100644 blob", "100755 blob"}:
        return None, f"host file is not a regular file ({mode})"
    try:
        body = block_body(git("show", f"{head_sha}:{path}").decode("utf-8"))
    except UnicodeDecodeError:
        return None, "host file is not UTF-8"
    except Malformed as exc:
        return None, f"malformed hstack managed block: {exc}"
    if body is None:
        return None, "hstack managed block removed"
    return hashlib.sha256(body.encode("utf-8")).hexdigest(), None


def regular(merge_base: str, base_sha: str, head_sha: str, ledger_rel: str, changed_file: str) -> None:
    ledgers = [read_ledger(ref, ledger_rel) or {} for ref in (merge_base, base_sha)]
    with open(changed_file, encoding="utf-8") as handle:
        changed = {line.rstrip("\n") for line in handle if line.strip()}
    for path in sorted(changed & (set(ledgers[0]) | set(ledgers[1]))):
        allowed = {ledger[path] for ledger in ledgers if path in ledger}
        actual, problem = head_block_problem(head_sha, path)
        if problem == "hstack managed block removed" and path not in ledgers[0]:
            # The branch forked before main adopted the block: it never had one
            # to remove, and its outside-the-markers edit merges cleanly.
            continue
        if problem is None and actual not in allowed:
            problem = "edited between the hstack managed-block markers"
        if problem is not None:
            print(f"check_managed_drift: {path}: {problem}.", file=sys.stderr)
            print(path)


def load_expected_blocks(state_path: str) -> dict[str, str] | None:
    with open(state_path, encoding="utf-8") as handle:
        blocks = json.load(handle).get("blocks")
    if blocks is None:
        return None
    if not isinstance(blocks, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
        for k, v in blocks.items()
    ):
        fail_infra("trusted render managed-block table has an invalid schema")
    return blocks


def verify_errors(merge_base: str, head_sha: str, ledger_rel: str, expected: dict[str, str]) -> list[str]:
    errors: list[str] = []
    base_had_ledger = read_ledger(merge_base, ledger_rel) is not None
    head_ledger = read_ledger(head_sha, ledger_rel)
    if head_ledger is None:
        if expected or base_had_ledger:
            errors.append(f"{ledger_rel} missing at PR head; the trusted render writes it")
    elif git("show", f"{head_sha}:{ledger_rel}") != (json.dumps(expected, indent=2, sort_keys=True) + "\n").encode():
        errors.append(f"{ledger_rel} is not the trusted block ledger: head={head_ledger!r} trusted={expected!r}")
    for path, expected_hash in sorted(expected.items()):
        actual, problem = head_block_problem(head_sha, path)
        if problem is None and actual != expected_hash:
            problem = f"block body is stale: head={actual} trusted={expected_hash}"
        if problem is not None:
            errors.append(f"{path}: {problem}")
    return errors


def verify(merge_base: str, head_sha: str, ledger_rel: str, state_path: str, version: str) -> None:
    expected = load_expected_blocks(state_path)
    if expected is None:
        if tree_mode(head_sha, ledger_rel) is not None:
            print(
                f"check_managed_drift: FAIL — PR head commits {ledger_rel}, but trusted "
                f"hstack v{version} renders no managed blocks, so nothing can vouch for it.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        return
    errors = verify_errors(merge_base, head_sha, ledger_rel, expected)
    if errors:
        print(f"check_managed_drift: FAIL — managed blocks are not the trusted v{version} render:", file=sys.stderr)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
        raise SystemExit(1)
    print(f"check_managed_drift: trusted managed-block validation passed ({len(expected)} block(s)).", file=sys.stderr)


def extract(path: str) -> None:
    with open(path, encoding="utf-8", newline="") as handle:
        text = handle.read()
    try:
        body = block_body(text)
    except Malformed as exc:
        print(f"malformed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print("none" if body is None else hashlib.sha256(body.encode("utf-8")).hexdigest())


MODES = {"regular": (regular, 5), "verify": (verify, 5), "extract": (extract, 1)}
handler, arity = MODES.get(sys.argv[1] if len(sys.argv) > 1 else "", (None, 0))
if handler is None or len(sys.argv) != arity + 2:
    fail_infra(f"managed-block helper: bad invocation {sys.argv[1:]!r}")
handler(*sys.argv[2:])
PY
}

# Keep supervision embedded: CI authenticates this file alone, not PR-owned helpers.
validation_supervisor_program() {
  cat <<'PYTHON'
import os
import signal
import subprocess
import sys
import time


def terminate_stage(child):
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=2)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


def wait_stage(child, label, log, interval, timeout):
    started = time.monotonic()
    while True:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            print(f"check_managed_drift: timeout after {timeout}s waiting for {label} (pid={child.pid})", file=log, flush=True)
            return 124
        try:
            result = child.wait(timeout=min(interval, remaining))
            elapsed = time.monotonic() - started
            print(f"check_managed_drift: finished {label} (pid={child.pid}, {elapsed:.1f}s, exit={result})", file=log, flush=True)
            return result if result >= 0 else 128 - result
        except subprocess.TimeoutExpired:
            print(f"check_managed_drift: waiting for {label} (pid={child.pid}, {time.monotonic() - started:.1f}s elapsed, limit={timeout}s)", file=log, flush=True)


def interrupt_stage(signum, frame):
    raise SystemExit(128 + signum)


def run_stage(command, label, log, interval=15, timeout=180):
    print(f"check_managed_drift: starting {label} (limit={timeout}s)", file=log, flush=True)
    child = subprocess.Popen(command, start_new_session=True)
    previous = {sig: signal.signal(sig, interrupt_stage) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        return wait_stage(child, label, log, interval, timeout)
    finally:
        # A timed-out wrapper can leave grandchildren even if its leader exited.
        terminate_stage(child)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    with os.fdopen(os.dup(3), "w") as log:
        try:
            raise SystemExit(run_stage(sys.argv[2:], sys.argv[1], log))
        except OSError as exc:
            print(f"check_managed_drift: cannot run {sys.argv[1]}: {exc}", file=log, flush=True)
            raise SystemExit(2)
PYTHON
}

run_validation_stage() {
  local label="$1"
  shift
  python3 -I -c "$(validation_supervisor_program)" "$label" "$@"
}

# Recovery reads the runner-owned origin and its credentials, but writes only
# the private checkout. Includes are command-local; hooks/worktree stay private.
fetch_missing_source_tag() {
  local source="$1" target="$2" tag="$3" origin="" config=""
  local -a clean_git=(env -u GIT_DIR -u GIT_WORK_TREE GIT_TERMINAL_PROMPT=0 git)
  origin="$("${clean_git[@]}" -C "$source" remote get-url origin)" || return 2
  config="$("${clean_git[@]}" -C "$source" rev-parse --path-format=absolute --git-path config)" || return 2
  [[ "$origin" == /* || "$origin" == *:* ]] || origin="$source/$origin"
  if ! "${clean_git[@]}" -C "$target" -c include.path="$config" -c core.bare=false \
    -c core.worktree="$target" -c core.hooksPath=/dev/null -c gc.auto=0 \
    fetch --quiet --no-tags --depth=1 "$origin" "refs/tags/$tag:refs/tags/$tag"; then
    err "[git fetch origin tag] trusted source '$source' does not contain exact tag $tag; private fetch failed."
    return 2
  fi
  if ! "${clean_git[@]}" -C "$target" rev-parse --verify "refs/tags/$tag^{commit}"; then
    err "[git tag verification] trusted source '$source' does not contain exact tag $tag naming a commit."
    return 2
  fi
  err "check_managed_drift: fetched missing exact tag $tag into private checkout '$target' from trusted source origin."
}

materialize_local_source() {
  local source="$1" target="$2" tag="$3" commit=""
  local -a clean_git=(env -u GIT_DIR -u GIT_WORK_TREE GIT_TERMINAL_PROMPT=0 git)
  source="$(cd "$source" && pwd -P)" || return 2
  "${clean_git[@]}" init --quiet "$target" || return 2
  if commit="$("${clean_git[@]}" -C "$source" rev-parse --verify --quiet "refs/tags/$tag^{commit}")"; then
    # Transport only this commit's tree, never the shared object store or pack garbage.
    "${clean_git[@]}" -C "$target" -c gc.auto=0 fetch --quiet --no-tags --depth=1 "$source" \
      "$commit:refs/tags/$tag" || return 2
  elif "${clean_git[@]}" -C "$source" show-ref --verify --quiet "refs/tags/$tag"; then
    err "check_managed_drift: existing trusted tag $tag in '$source' is not a commit; refusing origin substitution."
    return 2
  else
    fetch_missing_source_tag "$source" "$target" "$tag" || return 2
  fi
}

# Audit the PR-head ledger against the exact Git tree before a pin bump can
# receive any sync exemption.  This is intentionally independent of the
# trusted target-version render below: a stale or fabricated ledger must fail
# immediately even when canonical source resolution is temporarily broken.
#
# Return codes:
#   0 — every ledger entry names a regular file whose blob hash matches
#   1 — consumer render drift (missing/stale/mismatched file or ledger)
#   2 — malformed input / Git infrastructure failure
audit_head_manifest() (
  set -euo pipefail

  local audit_tmp
  if ! audit_tmp="$(make_private_temp_dir "PR-head ledger audit")"; then
    return 2
  fi
  trap 'rm -rf "$audit_tmp"' EXIT

  require_regular_head_artifact() {
    local path="$1"
    local label="$2"
    local probe_err="$3"
    local tree
    local metadata
    local tree_path
    local mode
    local type
    local object_id
    local extra
    local probe_rc=0

    tree="$(git ls-tree "$head_sha" -- "$path" 2>"$probe_err")" || probe_rc=$?
    if [[ "$probe_rc" -ne 0 ]]; then
      err "check_managed_drift: could not inspect PR-head $label '$path' at $head_sha (git ls-tree rc=$probe_rc)."
      [[ ! -s "$probe_err" ]] || sed 's/^/  /' "$probe_err" >&2
      return 2
    fi
    if [[ -z "$tree" ]]; then
      err "check_managed_drift: FAIL — hstack_version changed, but PR head $head_sha has no $path. A sync must commit the complete $label."
      return 1
    fi
    if [[ "$tree" != *$'\t'* || "$tree" == *$'\n'* ]]; then
      err "check_managed_drift: malformed git ls-tree result for PR-head $label '$path'."
      return 2
    fi
    metadata="${tree%%$'\t'*}"
    tree_path="${tree#*$'\t'}"
    read -r mode type object_id extra <<<"$metadata"
    if [[ -n "${extra:-}" || -z "${object_id:-}" || "$tree_path" != "$path" ]]; then
      err "check_managed_drift: malformed git ls-tree metadata for PR-head $label '$path'."
      return 2
    fi
    if [[ "$mode" != "100644" || "$type" != "blob" ]]; then
      err "check_managed_drift: FAIL — PR-head $label '$path' must be a tracked regular non-executable file (mode 100644 blob), got $mode $type."
      return 1
    fi
  }

  local manifest_probe_err="$audit_tmp/manifest-probe.err"
  local artifact_rc=0
  require_regular_head_artifact "$manifest_path" "render ledger" "$manifest_probe_err" || artifact_rc=$?
  [[ "$artifact_rc" -eq 0 ]] || return "$artifact_rc"

  if ! git show "$head_sha:$manifest_path" >"$audit_tmp/manifest.json" 2>"$audit_tmp/manifest-read.err"; then
    err "check_managed_drift: could not read PR-head manifest '$manifest_path' at $head_sha after a successful existence probe."
    [[ ! -s "$audit_tmp/manifest-read.err" ]] || sed 's/^/  /' "$audit_tmp/manifest-read.err" >&2
    return 2
  fi

  HEAD_SHA="$head_sha" MANIFEST_PATH="$manifest_path" \
    run_with_git_reader "$audit_tmp/manifest.json" <<'PY'

import hashlib
import json
import os
import re
import sys
from pathlib import PurePosixPath

head_sha = os.environ["HEAD_SHA"]
manifest_rel = os.environ["MANIFEST_PATH"]
manifest_file = sys.argv[1]


def fail_infra(message: str) -> None:
    print(f"check_managed_drift: {message}", file=sys.stderr)
    raise SystemExit(2)


def valid_path(value: str) -> bool:
    candidate = PurePosixPath(value)
    return bool(
        value
        and not candidate.is_absolute()
        and candidate.as_posix() == value
        and all(part not in {"", ".", ".."} for part in candidate.parts)
        and "\n" not in value
        and "\r" not in value
        and ":" not in value
    )


try:
    with open(manifest_file, encoding="utf-8") as handle:
        loaded = json.load(handle)
except (OSError, json.JSONDecodeError) as exc:
    fail_infra(
        f"PR-head manifest {manifest_rel} at {head_sha} is unreadable or invalid JSON: "
        f"{type(exc).__name__}: {exc}."
    )
if not isinstance(loaded, dict):
    fail_infra(
        f"PR-head manifest {manifest_rel} at {head_sha} decoded to "
        f"{type(loaded).__name__}, expected a JSON object."
    )

errors: list[str] = []
for path, recorded_hash in sorted(loaded.items(), key=lambda item: str(item[0])):
    if not isinstance(path, str) or not isinstance(recorded_hash, str):
        fail_infra(
            f"PR-head manifest {manifest_rel} must map string paths to string "
            f"SHA-256 values; got {path!r}: {recorded_hash!r}."
        )
    if not valid_path(path):
        fail_infra(
            f"PR-head manifest {manifest_rel} contains unsafe/non-canonical path {path!r}."
        )
    if re.fullmatch(r"[0-9a-f]{64}", recorded_hash) is None:
        fail_infra(
            f"PR-head manifest {manifest_rel} entry {path!r} has invalid SHA-256 "
            f"{recorded_hash!r}; expected 64 lowercase hexadecimal characters."
        )


reader = _ImmutableGitReader(head_sha, loaded)
for path, recorded_hash in sorted(loaded.items()):
    entry = reader.entry(path)
    if entry is None:
        errors.append(f"{path}: missing from PR head (ledger={recorded_hash})")
        continue
    mode, object_type = entry
    if object_type != "blob" or mode not in {"100644", "100755"}:
        errors.append(f"{path}: expected a regular managed file, git mode/type is {mode} {object_type}")
        continue
    actual_hash = hashlib.sha256(reader.blob(path)).hexdigest()
    if actual_hash != recorded_hash:
        errors.append(
            f"{path}: PR-head file hash {actual_hash} does not match ledger {recorded_hash}"
        )

if errors:
    print(
        "check_managed_drift: FAIL — the PR-head rendered ledger is not "
        "self-consistent; a version bump cannot exempt stale managed files:",
        file=sys.stderr,
    )
    for error in errors:
        print(f"  {error}", file=sys.stderr)
    raise SystemExit(1)

print(
    f"check_managed_drift: PR-head ledger audit passed for {len(loaded)} managed file(s).",
    file=sys.stderr,
)
PY

  local sync_excludes_path="${SYNC_EXCLUDES_ARTIFACT_PATH:-.hstack-sync-excludes.json}"
  local excludes_probe_err="$audit_tmp/excludes-probe.err"
  artifact_rc=0
  require_regular_head_artifact "$sync_excludes_path" "resolved-excludes artifact" "$excludes_probe_err" || artifact_rc=$?
  [[ "$artifact_rc" -eq 0 ]] || return "$artifact_rc"

  local config_probe_err="$audit_tmp/config-probe.err"
  artifact_rc=0
  require_regular_head_artifact "$hstack_yaml" "HStack configuration" "$config_probe_err" || artifact_rc=$?
  [[ "$artifact_rc" -eq 0 ]] || return "$artifact_rc"
)

# Resolve the exact trusted target tag, render the complete enabled/non-excluded
# plan against the PR-head config, and compare that state against the exact
# head tree.  The PR manifest is only an object being verified here — never the
# source of canonical membership or expected hashes.
git_reader_program() {
  cat <<'PY'
from __future__ import annotations

import re as _batch_re
import subprocess as _batch_subprocess
import sys as _batch_sys


def _batch_fail(message: str) -> None:
    print(f"check_managed_drift: {message}", file=_batch_sys.stderr)
    raise SystemExit(2)


class _ImmutableGitReader:
    """Read only requested blobs from one immutable tree through PATH-resolved Git."""

    def __init__(self, ref, paths, *, repo=None, env=None):
        self.ref = ref
        self.command = ["git"] + (["-C", str(repo)] if repo is not None else [])
        self.env = env
        self.entries = self._tree()
        self.bodies = self._blobs(paths)

    def _run(self, args, payload=None):
        result = _batch_subprocess.run(
            self.command + args, input=payload, check=False,
            capture_output=True, env=self.env,
        )
        if result.returncode:
            _batch_fail(
                f"git {' '.join(args)} failed at {self.ref} (rc={result.returncode}): "
                f"{result.stderr.decode(errors='replace').strip()}"
            )
        return result.stdout

    def _tree(self):
        raw = self._run(["ls-tree", "-r", "-t", "-z", self.ref])
        if raw and not raw.endswith(b"\0"):
            _batch_fail(f"git ls-tree returned truncated metadata at {self.ref}")
        entries = {}
        for record in raw.split(b"\0")[:-1]:
            metadata, separator, path = record.partition(b"\t")
            fields = metadata.split()
            if (not separator or not path or len(fields) != 3
                    or _batch_re.fullmatch(b"[0-9a-f]{40}|[0-9a-f]{64}", fields[2]) is None
                    or path in entries):
                _batch_fail(f"git ls-tree returned malformed/duplicate metadata at {self.ref}")
            try:
                entries[path] = tuple(field.decode("ascii") for field in fields)
            except UnicodeDecodeError:
                _batch_fail(f"git ls-tree returned undecodable metadata at {self.ref}")
        return entries

    def entry(self, path):
        entry = self.entries.get(path.encode("utf-8"))
        return None if entry is None else entry[:2]

    def _requested(self, paths):
        objects = []
        for path in paths:
            entry = self.entries.get(path.encode("utf-8"))
            if entry is not None and entry[1] == "blob" and entry[2] not in objects:
                objects.append(entry[2])
        return objects

    def _blobs(self, paths):
        objects = self._requested(paths)
        if not objects:
            return {}
        raw = self._run(["cat-file", "--batch"], "".join(f"{oid}\n" for oid in objects).encode())
        bodies, offset = {}, 0
        for oid in objects:
            offset = self._consume(raw, offset, oid, bodies)
        if offset != len(raw):
            _batch_fail(f"git cat-file returned unexpected trailing bytes at {self.ref}")
        return bodies

    def _consume(self, raw, offset, oid, bodies):
        end = raw.find(b"\n", offset)
        fields = raw[offset:end].split() if end >= 0 else []
        if (len(fields) != 3 or fields[0] != oid.encode() or fields[1] != b"blob"
                or _batch_re.fullmatch(b"[0-9]+", fields[2]) is None):
            _batch_fail(f"git cat-file returned missing/malformed object {oid} at {self.ref}")
        start, size = end + 1, int(fields[2])
        stop = start + size
        if stop >= len(raw) or raw[stop:stop + 1] != b"\n":
            _batch_fail(f"git cat-file returned truncated object {oid} at {self.ref}")
        bodies[oid] = raw[start:stop]
        return stop + 1

    def blob(self, path):
        entry = self.entries.get(path.encode("utf-8"))
        if entry is None or entry[1] != "blob" or entry[2] not in self.bodies:
            _batch_fail(f"unreadable requested Git blob {path!r} at {self.ref}")
        return self.bodies[entry[2]]
PY
}

run_with_git_reader() {
  { git_reader_program; cat; } | run_validation_stage "immutable Git validation at $head_sha" python3 -I - "$@"
}

validate_sync_render() (
  set -euo pipefail
  exec 3>&2

  local audit_rc=0
  audit_head_manifest || audit_rc=$?
  [[ "$audit_rc" -eq 0 ]] || return "$audit_rc"

  if [[ ! "$head_pin" =~ ^[0-9]+([.][0-9]+){2}([-.][A-Za-z0-9.]+)?$ ]]; then
    err "check_managed_drift: invalid target hstack_version '$head_pin'; refusing to resolve a non-version tag."
    return 2
  fi

  local verify_tmp
  if ! verify_tmp="$(make_private_temp_dir "trusted render verification")"; then
    return 2
  fi
  local consumer_tree="$verify_tmp/consumer-head"
  local consumer_config="$consumer_tree/.hstack.yaml"
  local base_consumer_config="$verify_tmp/base-.hstack.yaml"
  local trusted_checkout="$verify_tmp/hstack-v${head_pin}"
  local expected_state="$verify_tmp/expected-render.json"
  local consumer_worktree_added=0

  # Invoked indirectly by the EXIT trap below.
  # shellcheck disable=SC2329
  cleanup_sync_validation() {
    local validation_rc=$?
    local cleanup_rc=0
    trap - EXIT
    # -e too: a signal can land between `git worktree add` and the flag below.
    if [[ "$consumer_worktree_added" -eq 1 || -e "$consumer_tree" ]]; then
      remove_consumer_worktree "$consumer_tree" || cleanup_rc=2
    fi
    if ! rm -rf "$verify_tmp"; then
      cleanup_rc=2
      err "check_managed_drift: failed to remove trusted-render temporary directory $verify_tmp."
    fi
    # A cleanup fault must not overwrite the verdict (e.g. drift exit 1) already reached.
    if [[ "$validation_rc" -ne 0 ]]; then
      exit "$validation_rc"
    fi
    exit "$cleanup_rc"
  }
  trap cleanup_sync_validation EXIT

  # Preserve the consumer's canonical repo-root rendering semantics without
  # checking out any PR bytes. ``--no-checkout`` creates only trusted Git
  # metadata, so no PR-authored post-checkout hook or smudge filter can run.
  # The one renderer input is then extracted from its exact, mode-validated
  # Git blob into that metadata-only worktree.
  if ! run_validation_stage "consumer metadata worktree $consumer_tree" git -c core.hooksPath=/dev/null worktree add --no-checkout --detach \
    "$consumer_tree" "$head_sha" >"$verify_tmp/consumer-worktree.out" 2>"$verify_tmp/consumer-worktree.err"; then
    err "check_managed_drift: failed to create metadata-only PR-head worktree for trusted rendering."
    sed 's/^/[git worktree add --no-checkout] /' "$verify_tmp/consumer-worktree.err" >&2
    return 2
  fi
  consumer_worktree_added=1
  if ! git show "$head_sha:$hstack_yaml" >"$consumer_config" 2>"$verify_tmp/consumer-config.err"; then
    err "check_managed_drift: failed to materialize exact PR-head configuration $hstack_yaml at $head_sha."
    sed 's/^/[git show config] /' "$verify_tmp/consumer-config.err" >&2
    return 2
  fi

  # Source selection is a trust boundary. HSTACK_TRUSTED_SOURCE,
  # HSTACK_TRUSTED_WHEEL, and HSTACK_SOURCE_REPO are operator/workflow inputs;
  # none is read from the PR-head config. The exact v<target> tag is verified
  # after every source clone. The workflow may pass the already-authenticated
  # exact-version wheel used to materialize this verifier; its identity and
  # embedded verifier bytes are rechecked below. Cross-org consumers may
  # instead provide HSTACK_PACKAGE_TOKEN and let this script pull that wheel.
  local trusted_source="${HSTACK_TRUSTED_SOURCE:-}"
  local trusted_wheel="${HSTACK_TRUSTED_WHEEL:-}"
  local expected_source_commit="${HSTACK_TRUSTED_SOURCE_COMMIT:-}"
  local expected_wheel_sha256="${HSTACK_TRUSTED_WHEEL_SHA256:-}"
  local source_repo="${HSTACK_SOURCE_REPO:-hadrien-de-march/hstack}"
  local wheel_path=""
  if [[ -n "$trusted_source" && -n "$trusted_wheel" ]]; then
    err "check_managed_drift: both HSTACK_TRUSTED_SOURCE and HSTACK_TRUSTED_WHEEL are set; refusing ambiguous trusted render provenance."
    return 2
  fi
  if [[ -n "$expected_source_commit" && -z "$trusted_source" ]]; then
    err "check_managed_drift: HSTACK_TRUSTED_SOURCE_COMMIT is set without HSTACK_TRUSTED_SOURCE."
    return 2
  fi
  if [[ -n "$expected_wheel_sha256" && -z "$trusted_wheel" ]]; then
    err "check_managed_drift: HSTACK_TRUSTED_WHEEL_SHA256 is set without HSTACK_TRUSTED_WHEEL."
    return 2
  fi
  if [[ -n "$trusted_wheel" ]]; then
    if [[ ! -f "$trusted_wheel" || -L "$trusted_wheel" ]]; then
      err "check_managed_drift: HSTACK_TRUSTED_WHEEL '$trusted_wheel' is not a regular non-symlink file."
      return 2
    fi
    if ! python3 -I - "$trusted_wheel" "$head_pin" "$0" "$expected_wheel_sha256" <<'PY' \
      >"$verify_tmp/prepulled-wheel.out" 2>"$verify_tmp/prepulled-wheel.err"
from __future__ import annotations

import email.parser
import hashlib
import sys
import zipfile
from pathlib import Path

wheel = Path(sys.argv[1])
expected_version = sys.argv[2]
running_verifier = Path(sys.argv[3]).read_bytes()
expected_sha256 = sys.argv[4]
actual_sha256 = hashlib.sha256(wheel.read_bytes()).hexdigest()
if expected_sha256 and actual_sha256 != expected_sha256:
    raise SystemExit(
        f"wheel digest changed after materialization: {actual_sha256}, "
        f"expected {expected_sha256}"
    )
verifier_member = "hstack/resources/templates/scripts/check_managed_drift.sh"
with zipfile.ZipFile(wheel) as archive:
    metadata_members = [
        name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
    ]
    if len(metadata_members) != 1:
        raise SystemExit(
            f"wheel has {len(metadata_members)} METADATA files; expected exactly one"
        )
    metadata = email.parser.Parser().parsestr(
        archive.read(metadata_members[0]).decode("utf-8")
    )
    if metadata.get("Name") != "hstack" or metadata.get("Version") != expected_version:
        raise SystemExit(
            "wheel identity mismatch: "
            f"Name={metadata.get('Name')!r} Version={metadata.get('Version')!r}, "
            f"expected hstack {expected_version}"
        )
    try:
        packaged_verifier = archive.read(verifier_member)
    except KeyError as exc:
        raise SystemExit(f"wheel lacks {verifier_member}") from exc
    if packaged_verifier != running_verifier:
        raise SystemExit(
            "wheel verifier bytes differ from the exact-target verifier being executed"
        )
PY
    then
      err "check_managed_drift: pre-pulled trusted wheel validation failed for v${head_pin}."
      sed 's/^/[trusted wheel] /' "$verify_tmp/prepulled-wheel.err" >&2
      return 2
    fi
    wheel_path="$trusted_wheel"
  elif [[ -z "$trusted_source" && -n "${HSTACK_PACKAGE_TOKEN:-}" ]]; then
    local package_ref="${HSTACK_PACKAGE_REF:-ghcr.io/hadrien-de-march/hstack}"
    local package_user="${HSTACK_PACKAGE_USER:-hadrien-de-march}"
    local oras_config="$verify_tmp/oras-auth.json"
    local wheel_dir="$verify_tmp/hstack-wheel"
    mkdir -p "$wheel_dir"
    if ! command -v oras >/dev/null 2>&1; then
      err "check_managed_drift: HSTACK_PACKAGE_TOKEN is set but oras is unavailable; cannot pull trusted ${package_ref}:v${head_pin}."
      return 2
    fi
    if ! printf '%s' "$HSTACK_PACKAGE_TOKEN" | run_validation_stage "trusted registry login" oras login ghcr.io \
      -u "$package_user" --password-stdin --registry-config "$oras_config" \
      >"$verify_tmp/oras-login.out" 2>"$verify_tmp/oras-login.err"; then
      err "check_managed_drift: oras login failed for trusted HStack wheel provenance."
      sed 's/^/[oras login] /' "$verify_tmp/oras-login.err" >&2
      return 2
    fi
    if ! (cd "$wheel_dir" && run_validation_stage "trusted wheel pull v${head_pin}" oras pull "${package_ref}:v${head_pin}" --registry-config "$oras_config") \
      >"$verify_tmp/oras-pull.out" 2>"$verify_tmp/oras-pull.err"; then
      err "check_managed_drift: failed to pull trusted ${package_ref}:v${head_pin}; refusing an unverifiable pin bump."
      sed 's/^/[oras pull] /' "$verify_tmp/oras-pull.err" >&2
      return 2
    fi
    local wheel_count=0
    local wheel_candidate
    for wheel_candidate in "$wheel_dir"/hstack-*.whl; do
      [[ -e "$wheel_candidate" ]] || continue
      wheel_path="$wheel_candidate"
      wheel_count=$((wheel_count + 1))
    done
    if [[ "$wheel_count" -ne 1 ]]; then
      err "check_managed_drift: trusted package ${package_ref}:v${head_pin} contained $wheel_count hstack wheels; expected exactly one."
      return 2
    fi
  elif [[ -n "$trusted_source" ]]; then
    if [[ ! -d "$trusted_source" ]]; then
      err "check_managed_drift: HSTACK_TRUSTED_SOURCE '$trusted_source' is not a directory."
      return 2
    fi
    if ! env -u GIT_DIR -u GIT_WORK_TREE git -C "$trusted_source" rev-parse --is-inside-work-tree >"$verify_tmp/source-probe.out" 2>"$verify_tmp/source-probe.err"; then
      err "check_managed_drift: HSTACK_TRUSTED_SOURCE '$trusted_source' is not a readable Git checkout."
      sed 's/^/[git rev-parse] /' "$verify_tmp/source-probe.err" >&2
      return 2
    fi
    if ! run_validation_stage "private source fetch from $trusted_source at v${head_pin}" \
      bash -c "$(declare -f err fetch_missing_source_tag materialize_local_source); materialize_local_source \"\$@\"" bash \
      "$trusted_source" "$trusted_checkout" "v${head_pin}" >"$verify_tmp/source-clone.out" 2>"$verify_tmp/source-clone.err"; then
      err "check_managed_drift: failed to materialize exact tag v${head_pin} from trusted source '$trusted_source'."
      sed 's/^/[private source fetch] /' "$verify_tmp/source-clone.err" >&2
      return 2
    fi
    [[ ! -s "$verify_tmp/source-clone.err" ]] || cat "$verify_tmp/source-clone.err" >&2
    if ! run_validation_stage "trusted checkout v${head_pin}" env -u GIT_DIR -u GIT_WORK_TREE git -C "$trusted_checkout" checkout --detach "v${head_pin}" >"$verify_tmp/source-checkout.out" 2>"$verify_tmp/source-checkout.err"; then
      err "check_managed_drift: failed to check out trusted tag v${head_pin} from '$trusted_source'."
      sed 's/^/[git checkout] /' "$verify_tmp/source-checkout.err" >&2
      return 2
    fi
  else
    if ! command -v gh >/dev/null 2>&1; then
      err "check_managed_drift: no HSTACK_TRUSTED_SOURCE was resolved and gh is unavailable; cannot fetch trusted ${source_repo}@v${head_pin}."
      return 2
    fi
    if ! run_validation_stage "trusted remote clone ${source_repo}@v${head_pin}" gh repo clone "$source_repo" "$trusted_checkout" -- --branch "v${head_pin}" --depth 1 >"$verify_tmp/source-clone.out" 2>"$verify_tmp/source-clone.err"; then
      err "check_managed_drift: failed to clone trusted ${source_repo} exact tag v${head_pin}; refusing to trust the PR manifest."
      sed 's/^/[gh repo clone] /' "$verify_tmp/source-clone.err" >&2
      return 2
    fi
  fi

  if [[ -z "$wheel_path" ]]; then
    local tag_commit
    local checkout_commit
    if ! tag_commit="$(env -u GIT_DIR -u GIT_WORK_TREE git -C "$trusted_checkout" rev-parse --verify "refs/tags/v${head_pin}^{commit}" 2>"$verify_tmp/exact-tag.err")"; then
      err "check_managed_drift: cloned trusted source lacks exact refs/tags/v${head_pin}."
      sed 's/^/[exact tag] /' "$verify_tmp/exact-tag.err" >&2
      return 2
    fi
    checkout_commit="$(env -u GIT_DIR -u GIT_WORK_TREE git -C "$trusted_checkout" rev-parse HEAD)"
    if [[ -n "$expected_source_commit" && "$tag_commit" != "$expected_source_commit" ]]; then
      err "check_managed_drift: trusted source tag v${head_pin} moved after materialization: now $tag_commit, expected $expected_source_commit."
      return 2
    fi
    if [[ "$checkout_commit" != "$tag_commit" ]]; then
      err "check_managed_drift: trusted checkout HEAD $checkout_commit is not exact tag v${head_pin} commit $tag_commit."
      return 2
    fi
  fi

  # Without the setting: the first Python that can render by itself (3.12 or later, with PyYAML). With none, python3.12 or
  # python3 as found, whose venv then installs the release.
  local verify_python="${HSTACK_VERIFY_PYTHON:-}" candidate probe_rc probe_said="$verify_tmp/python-choice.log"
  for candidate in python3.12 python3; do
    [[ -z "$verify_python" ]] && command -v "$candidate" >/dev/null 2>&1 || continue
    probe_rc=0
    run_validation_stage "the question whether $candidate can render" "$candidate" -I -c \
      'import sys, yaml; sys.version_info >= (3, 12) or sys.exit("older than 3.12: " + sys.version)' >"$probe_said" 2>&1 || probe_rc=$?
    case "$probe_rc" in
      0) verify_python="$candidate" ;;
      124 | 129 | 130 | 143) # its time was up, or somebody stopped the check
        err "check_managed_drift: $candidate did not say whether it can render (exit $probe_rc). Name a working Python in HSTACK_VERIFY_PYTHON."
        return 2 ;;
      *) err "check_managed_drift: $candidate cannot render by itself (exit $probe_rc): $(tail -n 1 "$probe_said")" ;;
    esac
  done
  [[ -n "$verify_python" ]] || verify_python="$(command -v python3.12 >/dev/null 2>&1 && echo python3.12 || echo python3)"

  # Every Python process below is trust-sensitive: the workflow runs this
  # exact-tag verifier from the untrusted consumer checkout, which may contain
  # ``sitecustomize.py`` or shadow packages named ``hstack``, ``venv``, or
  # ``pip``.  Keep interpreter startup isolated from CWD/user/PYTHONPATH and
  # run from a fresh verifier-owned directory.  Direct-source mode inserts the
  # exact tagged ``src`` path explicitly inside the trusted Python program.
  local safe_python_cwd="$verify_tmp/python-cwd"
  mkdir -m 0700 "$safe_python_cwd"
  local base_shell_export="$verify_tmp/base-shell-hstack.zsh"
  local base_ao_config="$verify_tmp/base-agent-orchestrator.yaml"
  materialize_optional_base_blob() {
    local rel_path="$1"
    local destination="$2"
    local label="$3"
    local tree
    local metadata
    local tree_path
    local mode
    local type
    local object_id
    local extra
    if ! tree="$(git ls-tree "$merge_base" -- "$rel_path" 2>"$verify_tmp/base-artifact-probe.err")"; then
      err "check_managed_drift: cannot inspect optional merge-base $label '$rel_path' at $merge_base."
      [[ ! -s "$verify_tmp/base-artifact-probe.err" ]] || sed 's/^/[git ls-tree] /' "$verify_tmp/base-artifact-probe.err" >&2
      return 2
    fi
    [[ -n "$tree" ]] || return 0
    if [[ "$tree" != *$'\t'* || "$tree" == *$'\n'* ]]; then
      err "check_managed_drift: malformed git ls-tree result for merge-base $label '$rel_path'."
      return 2
    fi
    metadata="${tree%%$'\t'*}"
    tree_path="${tree#*$'\t'}"
    read -r mode type object_id extra <<<"$metadata"
    if [[ -n "${extra:-}" || -z "${object_id:-}" || "$tree_path" != "$rel_path" ]]; then
      err "check_managed_drift: malformed git ls-tree metadata for merge-base $label '$rel_path'."
      return 2
    fi
    if [[ "$mode" != "100644" || "$type" != "blob" ]]; then
      err "check_managed_drift: merge-base $label '$rel_path' must be a regular non-executable file (mode 100644 blob), got $mode $type."
      return 2
    fi
    if ! git show "$merge_base:$rel_path" >"$destination" 2>"$verify_tmp/base-artifact-read.err"; then
      err "check_managed_drift: cannot read merge-base $label '$rel_path' at $merge_base after a successful existence probe."
      [[ ! -s "$verify_tmp/base-artifact-read.err" ]] || sed 's/^/[git show] /' "$verify_tmp/base-artifact-read.err" >&2
      return 2
    fi
  }
  materialize_optional_base_blob "$hstack_yaml" "$base_consumer_config" "HStack configuration"
  materialize_optional_base_blob "shell/hstack.zsh" "$base_shell_export" "shell render"
  materialize_optional_base_blob "agent-orchestrator.yaml" "$base_ao_config" "AO render"

  local render_notices="$verify_tmp/render-notices.txt"
  render_expected_state() {
    local python_bin="$1"
    local templates_dir="$2"
    local source_pythonpath="$3"
    # Truncated per attempt: a failed direct render leaves notices behind that
    # the isolated retry would otherwise report a second time.
    : >"$render_notices"
    (
      cd "$safe_python_cwd"
      run_validation_stage "trusted render v${head_pin}" env -u GIT_DIR -u GIT_WORK_TREE -u PYTHONPATH \
        HSTACK_VERIFY_TEMPLATES="$templates_dir" \
        HSTACK_VERIFY_SOURCE="$trusted_checkout" \
        HSTACK_VERIFY_BASE_CONFIG="$base_consumer_config" \
        HSTACK_VERIFY_BASE_SHELL="$base_shell_export" \
        HSTACK_VERIFY_BASE_AO="$base_ao_config" \
        HSTACK_VERIFY_NOTICE_PATH="$render_notices" \
        "$python_bin" -I - \
          "$consumer_config" "$expected_state" "$head_pin" "$source_pythonpath"
    ) <<'PY'
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path

import yaml

source_pythonpath = sys.argv[4]
if source_pythonpath:
    sys.path.insert(0, source_pythonpath)

import hstack
import hstack.engine as hstack_engine
from hstack.commands.sync import _resolve_sync_plans
from hstack.config import load_config
from hstack.conflict import content_hash
from hstack.engine import TemplateEngine
from hstack.engine_groups import GROUP_DELIMITERS

config_path = Path(sys.argv[1]).resolve()
out_path = Path(sys.argv[2])
expected_version = sys.argv[3]
trusted_source = Path(os.environ["HSTACK_VERIFY_SOURCE"]).resolve()
module_path = Path(hstack.__file__).resolve()
templates_dir_raw = os.environ.get("HSTACK_VERIFY_TEMPLATES", "")
# Direct-source mode must import from the exact tag checkout. In the generic
# consumer fallback, pip installs THAT checkout into an isolated venv, so the
# module correctly lives under site-packages instead.
if templates_dir_raw and trusted_source not in module_path.parents:
    raise SystemExit(
        f"imported hstack from {module_path}, outside trusted tag checkout {trusted_source}"
    )
if hstack.__version__ != expected_version:
    raise SystemExit(
        f"trusted tag v{expected_version} reports package version {hstack.__version__}"
    )
config = load_config(config_path)
if config.hstack_version != expected_version:
    raise SystemExit(
        f"PR-head config pin {config.hstack_version!r} differs from target {expected_version!r}"
    )
templates_dir = (
    Path(templates_dir_raw)
    if templates_dir_raw
    else module_path.parent / "resources" / "templates"
)
if not templates_dir.is_dir():
    raise SystemExit(f"trusted templates directory is missing: {templates_dir}")
engine = TemplateEngine(templates_dir)
plans, excluded_target_rels = _resolve_sync_plans(engine, config)
target_rels = {plan.target_rel for plan in plans}
catalogue_config = replace(
    config,
    templates={group: True for group in GROUP_DELIMITERS},
)
known_target_rels = {
    plan.target_rel for plan in engine.resolve_templates(catalogue_config)
}

# ``shell/hstack.zsh`` and ``agent-orchestrator.yaml`` intentionally carry
# machine-local checkout paths. Re-rendering those fields from an Actions
# checkout would manufacture different bytes from the operator sync. Preserve
# the merge-base's already-trusted substitution values whenever they exist.
# On first activation, use the runner-owned ``<BASE_PREFIX>_REPO`` environment
# value. Never derive a trusted path from PR-head rendered bytes. A checkout
# that moved under the same prefix gets that runner-owned root as a second
# accepted render, never a replacement (``moved_checkout_root``).
base_config_path = Path(os.environ["HSTACK_VERIFY_BASE_CONFIG"])
base_config = load_config(base_config_path) if base_config_path.is_file() else None
notice_raw = os.environ.get("HSTACK_VERIFY_NOTICE_PATH", "")
notice_path = Path(notice_raw) if notice_raw else None


def note_runner_fallback(target: str, reason: str, root_var: str, root: str) -> None:
    # A fallback that succeeds still has to say so. This is the moment a
    # machine-local path stops being attested by an already-reviewed commit and
    # starts being attested by the runner's environment, and a silent pass
    # leaves no way to tell the two apart afterwards. stderr covers the failure
    # path, which the wrapper replays; the file covers the success path, which
    # it does not.
    line = (
        f"check_managed_drift: {target}: {reason}; falling back to runner-owned "
        f"{root_var}={root}."
    )
    print(line, file=sys.stderr)
    if notice_path is not None:
        with notice_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def runner_attested_root(target: str, reason: str) -> str:
    if base_config is None:
        root_var = "HSTACK_CONSUMER_REPO_ROOT"
    else:
        root_var = f"{base_config.repo.env_var_prefix}_REPO"
    root_raw = os.environ.get(root_var, "")
    root_path = Path(root_raw).expanduser()
    if not root_raw or not root_path.is_absolute() or not root_path.is_dir():
        message = (
            f"trusted render needs a machine-local root for {target} ({reason}), "
            f"but runner-owned {root_var} does not name an existing absolute "
            f"directory: {root_raw!r}. Nothing on the PR can supply it: provision "
            "the runner with `provision-runner-host.sh --consumer-root <consumer "
            "checkout> --consumer-prefix <repo.env_var_prefix>`, which writes "
            "HSTACK_CONSUMER_REPO_ROOT and <PREFIX>_REPO into its .env and "
            "restarts it (hstack#2065)."
        )
        print(message, file=sys.stderr)
        raise SystemExit(78)  # Missing runner config cannot be repaired by installing dependencies.
    root = str(root_path.resolve())
    note_runner_fallback(target, reason, root_var, root)
    return root


def trusted_fleet_checkout_base() -> tuple[str | None, str]:
    # hstack#5836, OPERATOR DECIDED on hstack#5837 (option B): the operator
    # checkout base comes from hstack OWN .hstack.yaml in the trusted tag
    # checkout, never from the PR under verification.
    source_config = trusted_source / ".hstack.yaml"
    if not source_config.is_file():
        return None, f"the trusted source has no {source_config.name}"
    raw = yaml.safe_load(source_config.read_text(encoding="utf-8"))
    base = raw.get("fleet_checkout_base") if isinstance(raw, dict) else None
    if not isinstance(base, str) or not base:
        return None, "the trusted hstack .hstack.yaml declares no fleet_checkout_base"
    if not Path(base).is_absolute() or any(char in base for char in UNSAFE_SHELL_ROOT_CHARS):
        return None, f"trusted fleet_checkout_base {base!r} is not a safe absolute path"
    return base, "trusted hstack .hstack.yaml fleet_checkout_base"


def registry_first_enable_root() -> tuple[str | None, str]:
    # The root a fleet-registry consumer first-enables when no runner owns one:
    # the trusted checkout base joined with the registry location of the entry
    # whose repository the RUNNER names in GITHUB_REPOSITORY.
    from hstack.peer_repos import _PEER_REPOS

    prefix = config.repo.env_var_prefix
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    entry = next((peer for peer in _PEER_REPOS if peer["env_var_prefix"] == prefix), None)
    if entry is None or not repository or entry["github"] != repository:
        return None, (
            f"prefix {prefix} is not the fleet registry entry of the runner-owned "
            f"GITHUB_REPOSITORY {repository!r}"
        )
    base, why = trusted_fleet_checkout_base()
    if base is None:
        return None, why
    root = str(Path(base, *entry["relative_parts"]))
    return root, f"registry consumer {repository} at {root} ({why})"


def first_enable_shell_root() -> str:
    # hstack#5836: a consumer served only by throwaway pool boxes has no
    # runner-owned root. A runner that has one keeps precedence.
    reason = "absent from the merge base (first enable)"
    root_var = (
        "HSTACK_CONSUMER_REPO_ROOT"
        if base_config is None
        else f"{base_config.repo.env_var_prefix}_REPO"
    )
    if os.environ.get(root_var, ""):
        return runner_attested_root("shell/hstack.zsh", reason)
    root, why = registry_first_enable_root()
    if root is None:
        print(f"check_managed_drift: shell/hstack.zsh: no registry root: {why}.", file=sys.stderr)
        return runner_attested_root("shell/hstack.zsh", reason)
    line = f"check_managed_drift: shell/hstack.zsh: {reason}; {why}."
    print(line, file=sys.stderr)
    if notice_path is not None:
        with notice_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    return root


def merge_base_ao_root(ao_raw: object, slug: str) -> str:
    try:
        value = ao_raw["projects"][slug]["path"]
    except (KeyError, TypeError) as exc:
        raise SystemExit(
            "merge-base agent-orchestrator.yaml lacks the canonical project path"
        ) from exc
    if not isinstance(value, str) or not (
        value.startswith("~/") or Path(value).is_absolute()
    ):
        raise SystemExit("merge-base AO repo-root is not an absolute or ~/ path")
    if any(char in value for char in ("\x00", "\r", "\n")):
        raise SystemExit("merge-base AO repo-root contains control characters")
    return value


UNSAFE_SHELL_ROOT_CHARS = ("\x00", "\r", "\n", '"', "`", "$", "\\")
# target -> (runner-attested substitution value or None, explanation)
moved_checkout_roots: dict[str, tuple[str | None, str]] = {}


def moved_checkout_root(target: str, base_root: str) -> tuple[str | None, str]:
    # hstack#2009: a checkout that MOVED under an unchanged prefix still finds
    # its OLD path in the merge base, so the merge base alone can never attest
    # the new one. The runner-owned root is offered as a SECOND trusted value,
    # never a replacement: the merge-base render stays accepted, so a runner
    # on another host (where the old path never existed) cannot start
    # rejecting bytes it accepts today. Only the same checkout under a new
    # name qualifies, never a distinct live duplicate (hstack#1666).
    root_var = f"{base_config.repo.env_var_prefix}_REPO"
    root_raw = os.environ.get(root_var, "")
    runner = Path(root_raw).expanduser()
    if not root_raw or not runner.is_absolute() or not (runner / ".hstack.yaml").is_file():
        return None, (
            f"runner-owned {root_var}={root_raw!r} is not an absolute checkout "
            "carrying .hstack.yaml"
        )
    runner_root = str(runner.resolve())
    old = Path(base_root).expanduser()
    if runner_root == str(old):
        return None, f"runner-owned {root_var} equals the merge-base root {base_root}"
    if old.exists() and not (old.is_dir() and old.samefile(runner_root)):
        return None, (
            f"merge-base root {base_root} is still a distinct live path on this "
            f"runner, so runner-owned {root_var}={runner_root} is a second "
            "checkout, not a moved one"
        )
    how = "resolves to the same directory" if old.exists() else "no longer exists"
    return runner_root, (
        f"{target}: merge-base root {base_root} {how} on this runner (moved "
        f"checkout); PR head carries the render for runner-owned "
        f"{root_var}={runner_root}"
    )


def render_moved_checkout(target: str, value: str) -> str:
    patched = (
        "_canonical_repo_root" if target == "shell/hstack.zsh" else "_home_relative_path"
    )
    previous = getattr(hstack_engine, patched)
    setattr(hstack_engine, patched, lambda _path: value)
    try:
        plan = next(plan for plan in plans if plan.target_rel == target)
        return content_hash(engine.render(plan, config).content)
    finally:
        setattr(hstack_engine, patched, previous)


if "shell/hstack.zsh" in target_rels:
    shell_path = Path(os.environ["HSTACK_VERIFY_BASE_SHELL"])
    shell_label = "merge-base shell/hstack.zsh"
    if shell_path.is_file():
        if base_config is None:
            raise SystemExit(
                f"{shell_label} exists but the merge-base .hstack.yaml is missing"
            )
        shell_body = shell_path.read_text(encoding="utf-8")
        base_prefix = base_config.repo.env_var_prefix
        root_pattern = re.compile(
            rf'^export {re.escape(base_prefix)}_REPO="([^"\r\n]+)"$',
            re.MULTILINE,
        )
        root_matches = root_pattern.findall(shell_body)
        if len(root_matches) > 1:
            raise SystemExit(
                f"{shell_label} must contain exactly one canonical "
                f"{base_prefix}_REPO export"
            )
        if root_matches:
            attested_root = root_matches[0]
            moved_root, moved_note = moved_checkout_root(
                "shell/hstack.zsh", attested_root
            )
            if moved_root is not None and any(
                char in moved_root for char in UNSAFE_SHELL_ROOT_CHARS
            ):
                moved_root, moved_note = None, (
                    f"runner-owned root {moved_root!r} is not a safe shell path"
                )
            moved_checkout_roots["shell/hstack.zsh"] = (moved_root, moved_note)
        else:
            # The consumer renamed its own ``env_var_prefix`` in an earlier
            # commit. ``.hstack.yaml`` is not a managed path, so that rename
            # lands without re-rendering anything: the merge base keeps
            # exporting the OLD prefix, and reading it answers a question
            # about a name the PR-head config no longer uses. Nor is the old
            # value a usable stand-in -- an identity rename normally moves
            # the checkout too. The runner-owned root is the only source left
            # that is not PR-head bytes.
            shell_label = "runner-attested renamed shell/hstack.zsh"
            attested_root = runner_attested_root(
                "shell/hstack.zsh",
                f"merge base exports no {base_prefix}_REPO (consumer rename)",
            )
    else:
        shell_label = "first-enabled shell/hstack.zsh"
        attested_root = first_enable_shell_root()
    if not Path(attested_root).is_absolute() or any(
        char in attested_root for char in UNSAFE_SHELL_ROOT_CHARS
    ):
        raise SystemExit(f"{shell_label} repo-root is not a safe absolute path")
    hstack_engine._canonical_repo_root = lambda _path: attested_root

if "agent-orchestrator.yaml" in target_rels:
    ao_path = Path(os.environ["HSTACK_VERIFY_BASE_AO"])
    if ao_path.is_file():
        if base_config is None:
            raise SystemExit(
                "merge-base agent-orchestrator.yaml exists but the merge-base "
                ".hstack.yaml is missing"
            )
        ao_raw = yaml.safe_load(ao_path.read_text(encoding="utf-8"))
        ao_projects = ao_raw.get("projects") if isinstance(ao_raw, dict) else None
        if isinstance(ao_projects, dict) and base_config.repo.slug not in ao_projects:
            # ``repo.slug`` was renamed in an earlier commit, so the merge-base
            # file records this checkout under a name the PR-head config no
            # longer uses -- the same unanswerable lookup as shell/hstack.zsh
            # above, and the same runner-owned answer. A ``projects`` mapping
            # that is absent or malformed still fails hard in
            # ``merge_base_ao_root``: that is a broken merge base, not a
            # renamed one.
            attested_root_tilde = hstack_engine._home_relative_path(
                runner_attested_root(
                    "agent-orchestrator.yaml",
                    f"merge base has no projects[{base_config.repo.slug}] entry "
                    "(consumer rename)",
                )
            )
        else:
            attested_root_tilde = merge_base_ao_root(ao_raw, base_config.repo.slug)
            moved_root, moved_note = moved_checkout_root(
                "agent-orchestrator.yaml", attested_root_tilde
            )
            moved_checkout_roots["agent-orchestrator.yaml"] = (
                hstack_engine._home_relative_path(moved_root) if moved_root else None,
                moved_note,
            )
    else:
        attested_root_tilde = hstack_engine._home_relative_path(
            runner_attested_root(
                "agent-orchestrator.yaml", "absent from the merge base (first enable)"
            )
        )
    hstack_engine._home_relative_path = lambda _path: attested_root_tilde

hashes: dict[str, str] = {}
executables: list[str] = []
for plan in plans:
    rendered = engine.render(plan, config)
    if rendered.target_rel in hashes:
        raise SystemExit(f"trusted render produced duplicate target {rendered.target_rel}")
    hashes[rendered.target_rel] = content_hash(rendered.content)
    if rendered.is_executable:
        executables.append(rendered.target_rel)
moved_checkout: dict[str, dict[str, str | None]] = {
    target: {
        "hash": render_moved_checkout(target, value) if value is not None else None,
        "note": note,
    }
    for target, (value, note) in sorted(moved_checkout_roots.items())
}
# Managed blocks (CLAUDE.md / AGENTS.md) render through the same engine and the
# same plan, so the trusted answer comes from the tag, never from PR bytes. A tag
# older than the feature has no module and renders no blocks: ``None`` tells the
# verifier so, and it then refuses any block ledger the head commits.
try:
    from hstack.managed_blocks import render_managed_blocks
except ModuleNotFoundError as exc:
    if exc.name != "hstack.managed_blocks":
        raise
    blocks: dict[str, str] | None = None
else:
    blocks = {
        rendered.target_rel: content_hash(rendered.content)
        for rendered in render_managed_blocks(engine, config, target_rels, list(excluded_target_rels))
    }
state = {
    "blocks": blocks,
    "executables": sorted(executables),
    "hashes": hashes,
    "known_targets": sorted(known_target_rels),
    "moved_checkout": moved_checkout,
    "sync_excludes": sorted(set(excluded_target_rels)),
}
out_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY
  }

  local direct_render_rc=0
  if [[ -n "$wheel_path" ]]; then
    direct_render_rc=1
    printf '%s\n' "trusted wheel selected; isolated install required" >"$verify_tmp/render-direct.err"
  else
    render_expected_state "$verify_python" "$trusted_checkout/templates" "$trusted_checkout/src" \
      >"$verify_tmp/render-direct.out" 2>"$verify_tmp/render-direct.err" || direct_render_rc=$?
  fi
  if [[ "$direct_render_rc" -eq 124 || "$direct_render_rc" -ge 128 ]]; then
    err "check_managed_drift: trusted render timed out or was interrupted; refusing an install retry."
    return 2
  fi
  if [[ "$direct_render_rc" -eq 78 ]]; then
    # The trusted renderer reached a missing runner-root refusal. Installing
    # the same code cannot supply that host configuration; preserve exit 2.
    err "check_managed_drift: trusted render requires runner provisioning."
    sed 's/^/[direct render] /' "$verify_tmp/render-direct.err" >&2
    return 2
  fi
  if [[ "$direct_render_rc" -ne 0 ]]; then
    # Generic consumers are not required to have the hstack CLI (or its Python
    # dependencies) installed. Fall back to an isolated exact-tag install.
    local verify_venv="$verify_tmp/hstack-verify-venv"
    if ! (cd "$safe_python_cwd" && run_validation_stage "isolated verifier environment" env -u PYTHONPATH "$verify_python" -I -m venv "$verify_venv") >"$verify_tmp/venv.out" 2>"$verify_tmp/venv.err"; then
      err "check_managed_drift: direct trusted render failed and verifier venv creation also failed."
      sed 's/^/[direct render] /' "$verify_tmp/render-direct.err" >&2
      # Both streams: Debian and Ubuntu report a missing ensurepip on STDOUT (hstack#4464).
      sed 's/^/[venv] /' "$verify_tmp/venv.out" "$verify_tmp/venv.err" >&2
      if ! (cd "$safe_python_cwd" && env -u PYTHONPATH "$verify_python" -I -c 'import ensurepip') >"$verify_tmp/ensurepip.out" 2>&1; then
        err "check_managed_drift: \`$verify_python -I -c 'import ensurepip'\` failed too (output below). On Debian and Ubuntu that means the runner image lacks the python3-venv package (python3.X-venv); install it in the image."
        sed 's/^/[ensurepip] /' "$verify_tmp/ensurepip.out" >&2
      fi
      return 2
    fi
    if ! (cd "$safe_python_cwd" && run_validation_stage "isolated verifier install v${head_pin}" env -u PYTHONPATH "$verify_venv/bin/python" -I -m pip install --no-cache-dir --quiet "${wheel_path:-$trusted_checkout}") >"$verify_tmp/pip.out" 2>"$verify_tmp/pip.err"; then
      err "check_managed_drift: could not install trusted hstack v${head_pin} for render verification."
      sed 's/^/[direct render] /' "$verify_tmp/render-direct.err" >&2
      sed 's/^/[pip install] /' "$verify_tmp/pip.out" "$verify_tmp/pip.err" >&2
      return 2
    fi
    if ! render_expected_state "$verify_venv/bin/python" "" "" >"$verify_tmp/render-installed.out" 2>"$verify_tmp/render-installed.err"; then
      err "check_managed_drift: trusted hstack v${head_pin} could not render the PR-head config."
      sed 's/^/[direct render] /' "$verify_tmp/render-direct.err" >&2
      sed 's/^/[installed render] /' "$verify_tmp/render-installed.err" >&2
      return 2
    fi
  fi

  # The render replays its stderr only when it fails, so without this a
  # successful fallback reads exactly like a merge-base-attested run.
  if [[ -s "$render_notices" ]]; then
    local notice_line
    while IFS= read -r notice_line; do
      err "$notice_line"
    done <"$render_notices"
  fi

  local consumer_repo_root
  if ! consumer_repo_root="$(git rev-parse --show-toplevel 2>"$verify_tmp/consumer-root.err")"; then
    err "check_managed_drift: cannot resolve the consumer repository root for exact-blob validation."
    sed 's/^/[git rev-parse] /' "$verify_tmp/consumer-root.err" >&2
    return 2
  fi

  # Captured, not left to `set -e`: this function runs as `validate_sync_render || rc=$?`,
  # where errexit is OFF, so a failing command that is not the LAST one would be
  # swallowed and the block check after it would decide the verdict alone.
  local render_compare_rc=0
  EXPECTED_STATE="$expected_state" \
    MANIFEST_PATH="$manifest_path" \
    SYNC_EXCLUDES_PATH="${SYNC_EXCLUDES_ARTIFACT_PATH:-.hstack-sync-excludes.json}" \
    BLOCKS_LEDGER_PATH="$blocks_ledger_path" \
    run_with_git_reader "$consumer_repo_root" "$head_sha" "$merge_base" "$head_pin" <<'PY' || render_compare_rc=$?

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

repo_root = Path(sys.argv[1]).resolve()
head_sha = sys.argv[2]
merge_base = sys.argv[3]
target_version = sys.argv[4]
manifest_rel = os.environ["MANIFEST_PATH"]
excludes_rel = os.environ["SYNC_EXCLUDES_PATH"]
expected_path = Path(os.environ["EXPECTED_STATE"])
git_env = {k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE"}}


def fail_infra(message: str) -> None:
    print(f"check_managed_drift: {message}", file=sys.stderr)
    raise SystemExit(2)


def run_git(*args: str) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        check=False,
        capture_output=True,
        env=git_env,
    )
    if result.returncode != 0:
        fail_infra(
            f"git {' '.join(args)} failed (rc={result.returncode}): "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    return result


def load_json_bytes(body: bytes, label: str) -> object:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail_infra(
            f"{label} is unreadable or invalid JSON: {type(exc).__name__}: {exc}"
        )


def load_json_path(path: Path, label: str) -> object:
    try:
        body = path.read_bytes()
    except OSError as exc:
        fail_infra(f"{label} is unreadable: {type(exc).__name__}: {exc}")
    return load_json_bytes(body, label)


def read_head_blob(path: str) -> bytes:
    return head_reader.blob(path)


def ref_tree_entry(ref: str, path: str) -> tuple[str, str] | None:
    return (head_reader if ref == head_sha else base_reader).entry(path)


def head_tree_entry(path: str) -> tuple[str, str] | None:
    return ref_tree_entry(head_sha, path)


def safe_rel(value: str) -> bool:
    path = PurePosixPath(value)
    return bool(
        value
        and not path.is_absolute()
        and path.as_posix() == value
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


state = load_json_path(expected_path, "trusted render state")
if not isinstance(state, dict):
    print("check_managed_drift: trusted render state is not an object.", file=sys.stderr)
    raise SystemExit(2)
hashes = state.get("hashes")
executables = state.get("executables")
sync_excludes = state.get("sync_excludes")
known_targets = state.get("known_targets")
if not isinstance(hashes, dict) or not all(
    isinstance(k, str)
    and isinstance(v, str)
    and safe_rel(k)
    and re.fullmatch(r"[0-9a-f]{64}", v)
    for k, v in hashes.items()
):
    print("check_managed_drift: trusted render hashes have an invalid schema.", file=sys.stderr)
    raise SystemExit(2)
if not isinstance(executables, list) or not all(
    isinstance(path, str) and path in hashes for path in executables
):
    print("check_managed_drift: trusted render executable list has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)
if not isinstance(sync_excludes, list) or not all(
    isinstance(path, str) and safe_rel(path) for path in sync_excludes
):
    print("check_managed_drift: trusted render sync-excludes list has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)
if not isinstance(known_targets, list) or not all(
    isinstance(path, str) and safe_rel(path) for path in known_targets
):
    print("check_managed_drift: trusted render target catalogue has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)
moved_checkout = state.get("moved_checkout")
if not isinstance(moved_checkout, dict) or not all(
    path in hashes
    and isinstance(entry, dict)
    and set(entry) == {"hash", "note"}
    and isinstance(entry["note"], str)
    and (entry["hash"] is None or re.fullmatch(r"[0-9a-f]{64}", str(entry["hash"])))
    for path, entry in moved_checkout.items()
):
    print("check_managed_drift: trusted render moved-checkout table has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)
expected_hashes = dict(sorted(hashes.items()))
expected_executables = set(executables)
expected_excludes = sorted(set(sync_excludes))
known_target_set = set(known_targets)

head_reader = _ImmutableGitReader(head_sha, [*hashes, manifest_rel, excludes_rel], repo=repo_root, env=git_env)
base_reader = _ImmutableGitReader(merge_base, [manifest_rel], repo=repo_root, env=git_env)
manifest_blob = read_head_blob(manifest_rel)
manifest = load_json_bytes(manifest_blob, f"PR-head {manifest_rel}")
if not isinstance(manifest, dict) or not all(
    isinstance(k, str) and isinstance(v, str) for k, v in manifest.items()
):
    print(f"check_managed_drift: PR-head {manifest_rel} has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)

# hstack#2009: a moved checkout's runner-attested render is the only other
# value a machine-local target may carry. Selecting it here, before either
# hash comparison, makes the ledger entry AND the committed bytes answer to
# the same trusted render.
for path, entry in sorted(moved_checkout.items()):
    moved_hash = entry["hash"]
    if moved_hash is not None and manifest.get(path) == moved_hash != expected_hashes[path]:
        expected_hashes[path] = moved_hash
        print(
            f"check_managed_drift: {entry['note']}; accepted as the runner-attested "
            "render of the same checkout under a new path (hstack#2009).",
            file=sys.stderr,
        )

errors: list[str] = []
manifest_keys = set(manifest)
expected_keys = set(expected_hashes)
base_manifest_entry = ref_tree_entry(merge_base, manifest_rel)
if base_manifest_entry is None:
    base_manifest: object = {}
else:
    base_manifest_mode, base_manifest_type = base_manifest_entry
    if base_manifest_mode != "100644" or base_manifest_type != "blob":
        fail_infra(
            f"merge-base {manifest_rel} must be a regular non-executable file, "
            f"got {base_manifest_mode} {base_manifest_type}"
        )
    base_manifest = load_json_bytes(
        base_reader.blob(manifest_rel),
        f"merge-base {manifest_rel}",
    )
if not isinstance(base_manifest, dict) or not all(
    isinstance(k, str) and isinstance(v, str) for k, v in base_manifest.items()
):
    print(f"check_managed_drift: merge-base {manifest_rel} has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)


def edits_history(path: str) -> bool:
    """A kept file of a disabled target that holds neither what the merge base has nor what its ledger hash says."""
    head, base = (reader.entries.get(path.encode("utf-8"), ("",)) for reader in (head_reader, base_reader))
    if head[0] not in {"100644", "100755"}:  # deleted, or a link: its text may be what the file held
        return head != base
    if base[0] in {"100644", "100755"} and head[2] == base[2]:
        return False
    head_reader.bodies.update(head_reader._blobs([path]))
    return hashlib.sha256(read_head_blob(path)).hexdigest() != manifest[path]


for path in sorted(expected_keys - manifest_keys):
    errors.append(f"manifest missing trusted managed output: {path}")
for path in sorted(manifest_keys - expected_keys):
    if path in expected_excludes:
        errors.append(f"manifest still declares consumer-owned overlay: {path}")
    elif path not in known_target_set:
        errors.append(f"manifest contains removed/non-canonical output: {path}")
    elif base_manifest.get(path) != manifest[path]:
        errors.append(f"manifest changes disabled-target history instead of preserving the merge-base ledger: {path}")
    elif edits_history(path):
        errors.append(f"disabled-target file changed by hand, sync leaves it alone: {path}")
# The loop above only validates disabled-target history entries that REMAIN in
# the head manifest, so DELETING a merge-base disabled entry while keeping the
# active render exact would corrupt the conflict baseline this PR promises to
# retain (hstack#1394). Require every still-canonical, non-overlay base
# ledger entry outside the active render to survive into the head manifest.
preserved_base_disabled = (
    (set(base_manifest) - expected_keys) & known_target_set
) - set(expected_excludes)


base_reader.bodies.update(base_reader._blobs(preserved_base_disabled - manifest_keys))

def removed_unedited(path: str) -> bool:
    """``hstack sync --remove-departed`` (hstack#2985): the file is gone at head AND its
    merge-base bytes hashed to the merge-base ledger, i.e. it was unedited managed output.
    An edited file, a kept file, or a non-regular one never qualifies."""
    if head_tree_entry(path) is not None:
        return False
    base_entry = ref_tree_entry(merge_base, path)
    if base_entry is None or base_entry[1] != "blob" or base_entry[0] not in {"100644", "100755"}:
        return False
    base_bytes = base_reader.blob(path)
    return hashlib.sha256(base_bytes).hexdigest() == base_manifest[path]


for path in sorted(preserved_base_disabled - manifest_keys):
    if removed_unedited(path):
        print(
            f"check_managed_drift: {path} was removed by `hstack sync --remove-departed`: deleted at "
            "head, ledger entry dropped, merge-base bytes equal the merge-base ledger hash (hstack#2985).",
            file=sys.stderr,
        )
        continue
    errors.append(
        f"manifest drops disabled-target history entry that must be preserved "
        f"from the merge-base ledger: {path} (only `hstack sync --remove-departed` may drop it, and "
        f"only together with deleting a file whose merge-base bytes match the ledger)"
    )
for path in sorted(manifest_keys & expected_keys):
    if manifest[path] != expected_hashes[path]:
        moved_entry = moved_checkout.get(path)
        moved_hint = (
            ""
            if moved_entry is None
            else f" (moved-checkout render: {moved_entry['hash'] or 'not offered'}; "
            f"{moved_entry['note']})"
        )
        errors.append(
            f"manifest hash differs from trusted v{target_version} render for {path}: "
            f"head={manifest[path]} trusted={expected_hashes[path]}{moved_hint}"
        )

canonical_manifest = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
if manifest_blob != canonical_manifest.encode("utf-8"):
    errors.append(f"{manifest_rel} bytes are not the canonical ledger emitted by hstack sync")

excludes_blob = read_head_blob(excludes_rel)
head_excludes = load_json_bytes(excludes_blob, f"PR-head {excludes_rel}")
if not isinstance(head_excludes, list) or not all(
    isinstance(path, str) for path in head_excludes
):
    print(f"check_managed_drift: PR-head {excludes_rel} has an invalid schema.", file=sys.stderr)
    raise SystemExit(2)
if head_excludes != expected_excludes:
    errors.append(
        f"{excludes_rel} differs from trusted resolved overlays: "
        f"head={head_excludes!r} trusted={expected_excludes!r}"
    )
canonical_excludes = json.dumps(expected_excludes, indent=2) + "\n"
if excludes_blob != canonical_excludes.encode("utf-8"):
    errors.append(f"{excludes_rel} bytes are not the canonical resolved-excludes artifact")

for path, expected_hash in expected_hashes.items():
    tree_entry = head_tree_entry(path)
    if tree_entry is None:
        errors.append(f"trusted managed output missing or non-regular at PR head: {path}")
        continue
    mode, object_type = tree_entry
    if object_type != "blob" or mode not in {"100644", "100755"}:
        errors.append(
            f"trusted managed output is not a regular file at PR head: "
            f"{path} ({mode} {object_type})"
        )
        continue
    actual_hash = hashlib.sha256(read_head_blob(path)).hexdigest()
    if actual_hash != expected_hash:
        errors.append(
            f"managed output is stale for trusted v{target_version}: {path} "
            f"head={actual_hash} trusted={expected_hash}"
        )
    expected_mode = "100755" if path in expected_executables else "100644"
    if mode != expected_mode:
        errors.append(
            f"managed output mode differs from trusted render for {path}: "
            f"head={mode} trusted={expected_mode}"
        )

if errors:
    print(
        f"check_managed_drift: FAIL — hstack_version changed to {target_version}, "
        "but PR head is not the complete trusted render:",
        file=sys.stderr,
    )
    for error in errors:
        print(f"  {error}", file=sys.stderr)
    raise SystemExit(1)

print(
    f"check_managed_drift: trusted full render validation passed for hstack "
    f"v{target_version} ({len(expected_hashes)} enabled/non-excluded output(s), "
    f"{len(expected_excludes)} resolved overlay(s)).",
    file=sys.stderr,
)
PY

  # The file ledger above never names a block host, so the blocks and their
  # ledger are verified separately against the same trusted render state. Both
  # checks always run so one log shows every problem; the file verdict wins.
  local blocks_rc=0
  (
    cd "$consumer_repo_root"
    run_validation_stage "managed block comparison at $head_sha" env -u GIT_DIR -u GIT_WORK_TREE python3 -I -c "$(managed_block_program)" verify \
      "$merge_base" "$head_sha" "$blocks_ledger_path" "$expected_state" "$head_pin"
  ) || blocks_rc=$?
  if [[ "$render_compare_rc" -ne 0 ]]; then
    return "$render_compare_rc"
  fi
  return "$blocks_rc"
)

base_sha="${GITHUB_BASE_SHA:-}"
head_sha="${GITHUB_HEAD_SHA:-}"
manifest_path="${MANIFEST_PATH:-.hstack-rendered-hashes.json}"
blocks_ledger_path="${BLOCKS_LEDGER_PATH:-.hstack-managed-blocks.json}"
hstack_yaml="${HSTACK_YAML:-.hstack.yaml}"
pr_body_file="${PR_BODY_FILE:-}"

if [[ -z "$base_sha" ]]; then
  die "GITHUB_BASE_SHA is required"
fi
if [[ -z "$head_sha" ]]; then
  die "GITHUB_HEAD_SHA is required"
fi

# Signals exit through the EXIT trap so a cancelled job still removes the root.
trap remove_scratch_root EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
allocate_scratch_root || exit 2

# Resolve the actual merge-base of the PR branch with the base ref.
#
# Rationale (hstack#460): GitHub Actions resolves
# ``github.event.pull_request.base.sha`` to the CURRENT TIP of the PR's
# base branch at workflow-trigger time, NOT the merge-base where the
# PR branch diverged. If an unrelated PR — say a sync that bumps
# ``hstack_version`` — lands on main between the time this PR opened
# and the time CI runs, the supplied ``$base_sha`` is the post-bump
# tip while the PR head's ``.hstack.yaml`` still carries the old pin.
# The naive ``base_pin != head_pin`` check would then misclassify
# this stale-base PR as a sync PR (because the pins differ across
# the supplied SHAs) and exit 0, bypassing the entire managed-path
# cross-check. Resolving the merge-base ourselves answers the only
# authoritative question: "what was the canonical state when this
# PR was authored", regardless of what landed on main since.
if ! mb_stderr_file="$(make_private_temp_file "merge-base stderr")"; then
  exit 2
fi
mb_rc=0
merge_base="$(git merge-base "$base_sha" "$head_sha" 2>"$mb_stderr_file")" || mb_rc=$?
if [[ "$mb_rc" -ne 0 || -z "$merge_base" ]]; then
  err "check_managed_drift: ``git merge-base $base_sha $head_sha`` failed with exit $mb_rc."
  err "Refusing to fail-open. Stderr from the failing merge-base:"
  if [[ -s "$mb_stderr_file" ]]; then
    sed 's/^/  /' "$mb_stderr_file" >&2
  else
    err "  (git emitted no stderr)"
  fi
  err "Likely causes: shallow checkout (typically actions/checkout"
  err "with fetch-depth=0 missing), one of the SHAs is not in the"
  err "local clone, or the repo is corrupt. The drift guard requires"
  err "both the base and head ancestries to be reachable."
  exit 2
fi
err "check_managed_drift: resolved merge-base ${merge_base} for base=${base_sha} head=${head_sha}."

# DO NOT short-circuit on the PR-checkout manifest's existence. A PR
# can delete `.hstack-rendered-hashes.json` AND edit a managed file
# in the same commit; an early ``[[ ! -f "$manifest_path" ]]`` exit
# would let that bypass through (#456). The
# protected path set is loaded from ``$base_sha`` further down — that
# is the only authoritative answer to "what does main currently
# declare as managed". The base-side load is also where the
# brand-new-consumer case (no manifest at base = nothing managed
# yet, clean exit 0) is handled correctly without giving the PR a
# tamper handle.

# Compute the changed-file list. Fail-loud (NOT fail-open) on any
# diff error — bad/unfetched SHA, corrupt repo, permission denied —
# because a silent empty list would let the hard gate pass exactly
# when it could not inspect the PR. A truly empty diff (rare; ``git
# diff`` returns 0 with no output) is fine and short-circuits below.
#
# ``--no-renames`` is REQUIRED (#456). With rename
# detection on (the default), ``git diff --name-only`` collapses a
# rename into a single line for the DESTINATION path; the deleted
# source path never appears. A PR that renames ``scripts/codex_own_pr/
# cli.py`` (managed) to ``scripts/cli_renamed.py`` (unmanaged) would
# produce only the unmanaged destination in ``changed_files`` and slip
# past the manifest cross-check. ``--no-renames`` reports the rename
# as an explicit ``D`` + ``A`` pair, so the deleted managed source
# lands in the diff and the gate flags it.
if ! diff_stderr_file="$(make_private_temp_file "changed-path diff stderr")"; then
  exit 2
fi
diff_rc=0
changed_files="$(git diff --no-renames --name-only "$merge_base" "$head_sha" -- 2>"$diff_stderr_file")" || diff_rc=$?
if [[ "$diff_rc" -ne 0 ]]; then
  err "check_managed_drift: ``git diff --name-only $merge_base $head_sha`` failed with exit $diff_rc."
  err "Refusing to fail-open. Stderr from the failing diff:"
  if [[ -s "$diff_stderr_file" ]]; then
    sed 's/^/  /' "$diff_stderr_file" >&2
  else
    err "  (git emitted no stderr)"
  fi
  err "Likely causes: base_sha=$base_sha or head_sha=$head_sha is not in"
  err "the local clone (incomplete fetch), the repo is corrupt, or the"
  err "checkout permissions are wrong. Fix the workflow's checkout step"
  err "(typically actions/checkout with fetch-depth=0)."
  exit 2
fi
if [[ -z "$changed_files" ]]; then
  err "check_managed_drift: ``git diff`` succeeded but reported no changed files between $merge_base and $head_sha; nothing to check."
  exit 0
fi

# Sync-PR detection: is ``.hstack.yaml: hstack_version`` different at
# the merge-base vs head, AND does the PR diff actually include
# ``.hstack.yaml`` itself?
#
# Rationale (hstack#460): the version-bump comparison alone is NOT
# sufficient to identify a sync PR. A PR that has not touched
# ``.hstack.yaml`` but is sitting behind a main that itself bumped
# the pin would inherit a "sync exemption" it did not earn. The
# pin-change AND the file-touched conditions must both hold:
#   - file-touched: ``.hstack.yaml`` is in ``changed_files``
#   - pin-change:   the merge-base pin differs from the head pin
# The merge-base read above already pinned the comparison to the
# PR-author's ancestor; if the PR didn't actually edit ``.hstack.yaml``
# in its own diff, treat it as a regular non-sync PR even when the
# pin string happens to differ across the SHAs.
#
# YAML accepts double-quoted, single-quoted, and unquoted scalars — the
# previous awk -F'"' parser only matched the double-quoted form, which
# would silently misclassify a legitimate sync that used the other two
# styles as a forbidden drift PR (#456). This
# bash-only extractor strips the prefix, optional comment, and any
# surrounding quote (single or double) via parameter expansion alone.
extract_pin() {
  extract_root_hstack_pin "$1"
}

hstack_yaml_in_diff=0
while IFS= read -r changed; do
  if [[ "$changed" == "$hstack_yaml" ]]; then
    hstack_yaml_in_diff=1
    break
  fi
done <<<"$changed_files"

# Read the ``.hstack.yaml`` pin string at each of merge-base and head.
#
# Distinguish "no .hstack.yaml at this ref" (legit — brand-new consumer
# OR pre-adoption ref) from "git refused to read it at this ref"
# (corrupt repo, missing object after a shallow fetch, permission
# error). The first is a clean empty-pin continuation; the second
# MUST fail loud — silently treating an unreadable blob as an unset
# pin would let ``base_pin=""`` vs ``head_pin=<extracted>`` look like
# a legitimate sync bump and exit 0 BEFORE the managed-path cross-
# check, on a partial-checkout host.
#
# Same probe pattern as the manifest read below: ``git ls-tree``
# distinguishes "path not present" (empty stdout, rc=0) from "git
# could not inspect the tree" (non-zero exit). The ``git show``
# that follows runs only when the object is known to exist, so any
# non-zero exit from it is a real read failure.
if ! pin_probe_stderr_file="$(make_private_temp_file "pin probe stderr")"; then
  exit 2
fi
read_pin_at_ref() {
  # stdout: extracted pin string (empty if .hstack.yaml not at ref).
  # stderr/exit: fail-loud diagnostic + exit 2 on a real read failure.
  local ref="$1"
  local probe_rc=0
  local ls_tree_out
  ls_tree_out="$(git ls-tree "$ref" -- "$hstack_yaml" 2>"$pin_probe_stderr_file")" || probe_rc=$?
  if [[ "$probe_rc" -ne 0 ]]; then
    err "check_managed_drift: ``git ls-tree $ref -- $hstack_yaml`` failed with exit $probe_rc."
    err "Refusing to fail-open. Stderr from the failing probe:"
    if [[ -s "$pin_probe_stderr_file" ]]; then
      sed 's/^/  /' "$pin_probe_stderr_file" >&2
    else
      err "  (git emitted no stderr)"
    fi
    err "Likely causes: corrupt repo, missing object after a shallow"
    err "fetch, or permission error. The drift guard requires the"
    err "pin string at $merge_base and $head_sha to be readable (or"
    err "to be confirmed missing); a silent skip would let an"
    err "unreadable pin look like a legitimate sync bump and bypass"
    err "the managed-path cross-check."
    exit 2
  fi
  if [[ -z "$ls_tree_out" ]]; then
    # Legit no-yaml case (pre-adoption ref). Empty pin.
    return 0
  fi
  local metadata="${ls_tree_out%%$'\t'*}"
  local mode
  local type
  local object_id
  local extra
  read -r mode type object_id extra <<<"$metadata"
  if [[ -n "${extra:-}" || -z "${object_id:-}" || "$mode" != "100644" || "$type" != "blob" ]]; then
    err "check_managed_drift: $hstack_yaml at $ref must be a tracked regular non-executable file (mode 100644 blob), got ${mode:-<missing>} ${type:-<missing>}."
    return 2
  fi
  local show_rc=0
  local body
  body="$(git show "$ref:$hstack_yaml" 2>"$pin_probe_stderr_file")" || show_rc=$?
  if [[ "$show_rc" -ne 0 ]]; then
    err "check_managed_drift: ``git show $ref:$hstack_yaml`` failed with exit $show_rc after a successful existence probe."
    err "Refusing to fail-open. Stderr from the failing read:"
    if [[ -s "$pin_probe_stderr_file" ]]; then
      sed 's/^/  /' "$pin_probe_stderr_file" >&2
    else
      err "  (git emitted no stderr)"
    fi
    exit 2
  fi
  extract_pin "$body"
}
base_pin="$(read_pin_at_ref "$merge_base")"
head_pin="$(read_pin_at_ref "$head_sha")"
# The current base tip (base_sha) may carry a DIFFERENT pin than the merge base when
# main advanced past this branch's point. The same-version adoption exemption below
# must see that: a v1 branch adopting an excluded path while main sits at v2 would
# otherwise pass the merge-base==head pin check and validate a v1 render, and a later
# merge could combine main's v2 config with the v1-rendered adopted file (#1498).
# Requiring base_sha's pin to match too keeps a pin-stale adoption out of the blanket
# exemption and routes it to the ordinary cross-check.
basesha_pin="$(read_pin_at_ref "$base_sha")"
if [[ "$hstack_yaml_in_diff" -eq 1 && -n "$head_pin" && "$base_pin" != "$head_pin" ]]; then
  err "check_managed_drift: detected hstack_version bump (${base_pin:-<unset>} → ${head_pin}) AND $hstack_yaml in PR diff; validating the complete PR-head render before granting the sync exemption."
  sync_validation_rc=0
  validate_sync_render || sync_validation_rc=$?
  if [[ "$sync_validation_rc" -ne 0 ]]; then
    exit "$sync_validation_rc"
  fi
  err "check_managed_drift: verified sync PR. Pass."
  exit 0
fi
# Same-version canonical ADOPTION (hstack#1495; scope narrowed across #1498 review).
# Un-forking a file (dropping it from sync_exclude) regenerates the two sync ledgers
# at the UNCHANGED pin — no version delta triggers the bump exemption above, and
# `Mitigates hstack#<N>` misdescribes pure adoption. Grant the sync exemption by
# running the IDENTICAL, version-delta-agnostic validate_sync_render, BUT ONLY for a
# GENUINE adoption. Five guards, ALL required, must hold before the blanket exemption:
#   * PIN EQUALITY across merge_base, base_sha AND head. If main advanced the pin past
#     this branch's point (base_sha newer), a stale-pin adoption would validate its own
#     older render while a later merge combines main's newer config with it (#1498);
#     the mismatch routes it to the cross-check instead.
#   * UNCHANGED BASE RENDER INPUTS between merge_base and base_sha. Pin equality alone
#     does NOT make the head render equal to the render of the prospective merge: at one
#     unchanged pin, main can still edit render-affecting config whose targets are all
#     EXCLUDED, so no ledger entry moves and neither the DROP/ADD nor the value check can
#     observe it. A stale PR that un-excludes such a target under the OLD value then
#     validates head-only (self-consistent) while the merge pairs main's NEW input with
#     the OLD-rendered file (#1498). Rather than enumerate which settings
#     are render-affecting — an open-ended judgment call — this requires that main
#     changed NO base render input since the branch point, which closes the whole class.
#     The decline is self-healing: merging origin/main into the branch moves merge_base
#     up to base_sha and restores the exemption.
#   * an ADD (a managed path un-excluded) keeps a metadata-only same-pin `.hstack.yaml`
#     edit — which changes no managed output — out of the expensive trusted render; it
#     falls through to the cross-check, which finds nothing (#1498).
#   * no DROP, measured against the merge_base ∪ base_sha union (exactly the set the
#     ordinary cross-check enforces), stops a same-pin PR that ADDS a path to
#     sync_exclude and edits that now-unmanaged file (#1498) and a stale
#     PR that edits a path `main` made managed after the branch point (#1498).
#     validate_sync_render only re-checks HEAD-managed paths, so a dropped path would
#     otherwise escape verification; head ⊇ the union keeps every base-managed path
#     checked.
#   * no VALUE CHANGE on a path present at both the branch point and head: a differing
#     ledger hash means the same-pin diff re-rendered existing managed output (e.g. a
#     default_agent flip), which is more than a pure adoption and must not ride this
#     exemption (#1498).
# When all four hold, grant the exemption by running the IDENTICAL, version-delta-agnostic
# validate_sync_render (which byte-verifies every managed file, ledger, mode and resolved
# exclude); any failure still FAILs closed.
# The BASE-side render inputs validate_sync_render materializes from the merge base
# (its materialize_optional_base_blob calls) — the complete set of base state that can
# change what a re-render produces at an unchanged pin. Declared once here so the
# staleness guard below and that function cannot drift apart; a test asserts the two
# lists agree, so a new base render input must be added in both places.
_rh_render_base_inputs=("$hstack_yaml" "shell/hstack.zsh" "agent-orchestrator.yaml")
_rh_manifest_body_at() {
  # Print the rendered-hashes ledger committed at $1, capturing git's stderr to the
  # file $2. rc 4 = the manifest is legitimately ABSENT (pre-adoption / brand-new
  # consumer); rc 3 = the read FAILED (corrupt object, permission, partial fetch) and
  # the caller replays $2 and fails loud rather than misread a broken ref as an absent
  # manifest (#1498). $3 optionally names a different ledger (the managed-block ledger);
  # default: the file ledger.
  local ref="$1" mp="${3:-${MANIFEST_PATH:-.hstack-rendered-hashes.json}}" errf="$2" probe probe_rc
  probe="$(git ls-tree "$ref" -- "$mp" 2>"$errf")"; probe_rc=$?
  [[ "$probe_rc" -eq 0 ]] || return 3
  [[ -n "$probe" ]] || return 4
  git show "${ref}:${mp}" 2>"$errf" || return 3
}
_rh_manifest_extract_at() {
  # Emit the sorted ledger entries committed at $1 in mode $3 (`keys` = one path per
  # line, `pairs` = "<path>\t<hash>"), capturing read and parse stderr to $2.
  # rc 0 with empty output = the manifest is legitimately absent; rc 3 = read or parse
  # FAILED and the caller fails loud.
  #
  # The ledger is parsed STRUCTURALLY as JSON. The line-oriented parse this replaced
  # returned an EMPTY set for a valid COMPACT one-line ledger, and an empty set reads
  # downstream as "this ref manages nothing" — silently disabling the DROP/ADD/value
  # guards, so a stale same-pin PR could edit a path a compact main ledger manages, see
  # no drop, and ride the blanket exemption (#1498). A ledger that is not
  # a JSON object of string keys now fails LOUD instead of degrading to an empty set.
  local ref="$1" errf="$2" mode="$3" ledger="${4:-}" body body_rc
  body="$(_rh_manifest_body_at "$ref" "$errf" "$ledger")"; body_rc=$?
  [[ "$body_rc" -ne 4 ]] || return 0
  [[ "$body_rc" -eq 0 ]] || return "$body_rc"
  python3 -I -c '
import json
import sys

mode = sys.argv[1]
try:
    data = json.load(sys.stdin)
except json.JSONDecodeError as exc:
    sys.exit("rendered-hashes ledger is not valid JSON: " + str(exc))
if not isinstance(data, dict):
    sys.exit("rendered-hashes ledger decoded to " + type(data).__name__ + ", expected a JSON object")
lines = []
for key, value in data.items():
    if not isinstance(key, str):
        sys.exit("rendered-hashes ledger contains a non-string key: " + repr(key))
    if mode == "pairs":
        if isinstance(value, str):
            lines.append(key + "\t" + value)
    else:
        lines.append(key)
for line in sorted(set(lines)):
    print(line)
' "$mode" <<<"$body" 2>"$errf" || return 3
}
_rh_manifest_keys_at() {
  # Sorted ledger keys committed at $1; see _rh_manifest_extract_at for rc semantics.
  # $3 optionally names the managed-block ledger instead of the file ledger.
  _rh_manifest_extract_at "$1" "$2" keys "${3:-}"
}
_rh_manifest_pairs_at() {
  # Like _rh_manifest_keys_at but prints "<key>\t<hash>" for each `"path": "sha"` entry
  # (the ledger maps each path to one string hash), so a caller can compare the
  # RENDERED VALUE of a shared path across refs, not just its presence (#1498).
  _rh_manifest_extract_at "$1" "$2" pairs "${3:-}"
}
_rh_blob_state_at() {
  # Echo "<mode> <blob id>" for path $2 committed at $1, or nothing when the path is
  # absent there, capturing git's stderr to $3. rc 3 = the read FAILED — a broken ref
  # must never be conflated with an absent file.
  local ref="$1" path="$2" errf="$3" metadata metadata_rc
  metadata="$(git ls-tree "$ref" -- "$path" 2>"$errf")"; metadata_rc=$?
  [[ "$metadata_rc" -eq 0 ]] || return 3
  printf '%s' "$metadata" | awk '{print $1, $3}'
}
_rh_first_base_input_changed() {
  # Echo the first BASE-side render input whose committed state differs between $1
  # (the merge base) and $2 (the current base tip), or nothing when all of them match.
  # rc 3 = a read failed. Capturing git stderr to $3.
  local from="$1" to="$2" errf="$3" path from_state to_state
  for path in "${_rh_render_base_inputs[@]}"; do
    from_state="$(_rh_blob_state_at "$from" "$path" "$errf")" || return 3
    to_state="$(_rh_blob_state_at "$to" "$path" "$errf")" || return 3
    [[ "$from_state" == "$to_state" ]] || { printf '%s' "$path"; return 0; }
  done
  return 0
}
_rh_first_changed_managed_target() {
  # Echo the first path in $3 (newline-separated ledger keys) whose committed state
  # differs between $1 (the merge base) and $2 (the current base tip), or nothing when
  # every one matches. rc 3 = a read failed. Capturing git stderr to $4.
  #
  # `_rh_first_base_input_changed` above watches the three RENDER INPUTS; this watches
  # the render's OUTPUTS. A first adoption needs both, and only this one sees the case
  # where a target already existed and already matched the first render — so the sync
  # PR leaves it out of its diff entirely — and `main` then edits or deletes it. The
  # head validates, the merge takes main's version beside the new ledger, and the drift
  # is there the moment it lands.
  local from="$1" to="$2" keys="$3" errf="$4" path from_state to_state
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    from_state="$(_rh_blob_state_at "$from" "$path" "$errf")" || return 3
    to_state="$(_rh_blob_state_at "$to" "$path" "$errf")" || return 3
    [[ "$from_state" == "$to_state" ]] || { printf '%s' "$path"; return 0; }
  done <<< "$keys"
  return 0
}
_rh_die_read() {
  # Fail loud on a git read failure while evaluating the adoption exemption, replaying
  # git's captured stderr from $2 so the real cause is in the log — not just a guessed
  # one, exactly as the pin/manifest probes below do (#1498). $1 names what could
  # not be read, e.g. "the rendered-hashes manifest at merge base <sha>".
  err "check_managed_drift: could not read $1 — refusing to misread a broken ref (corrupt object, permission, or partial fetch) as absent state."
  if [[ -s "$2" ]]; then
    err "Stderr from the failing git read:"
    sed 's/^/  /' "$2" >&2
  else
    err "  (git emitted no stderr)"
  fi
  exit 2
}
_rh_first_only_in() {
  # Echo the first line present in $1 but absent from $2 (both newline-lists).
  # rc 3 = the lists were not read whole; the caller fails loud.
  #
  # One awk for both lists: a grep per line was 2,500 processes for a ledger of 1,250 files. The lists come in ONE
  # here-string, NEVER through `printf | awk`: under `set -o pipefail` an early exit of the reader makes such a pipe
  # fail, and a failed probe once read as an absent path (hstack#1783). `//`, which no ledger path is, ends each list:
  # any other count of it means a broken read, not an answer.
  local found awk_rc=0
  found="$(awk '
    $0 == "//" { ended++; next }
    !ended { there[$0]; next }
    $0 != "" && !($0 in there) && !told { print; told = 1 }
    END { exit ended == 2 ? 0 : 3 }' <<< "$2"$'\n//\n'"$1"$'\n//')" || awk_rc=$?
  if [[ "$awk_rc" -ne 0 ]]; then
    err "check_managed_drift: could not compare two rendered-hashes key sets (awk exited $awk_rc; 3: it did not meet the two end marks) -- refusing to read a failed probe as an absent path (hstack#1783)."
    return 3
  fi
  printf '%s' "$found"
}
_rh_first_value_mismatch() {
  # Echo the first key present in BOTH pair-lists ($1 base, $2 head; "<key>\t<hash>"
  # lines) whose hash DIFFERS — an EXISTING rendered value changed, so the diff is more
  # than a pure adoption (#1498). Keys on only one side are ignored (the DROP/ADD
  # checks own those). One awk and its rc 3: see _rh_first_only_in. Compared as text: awk
  # takes 10 and 1e1 for one number.
  local found awk_rc=0
  found="$(awk -F'\t' '
    $0 == "//" { ended++; next }
    !ended { if (!($1 in hash)) hash[$1] = $2; next }
    $1 != "" && hash[$1] != "" && hash[$1] "" != $2 "" && !told { print $1; told = 1 }
    END { exit ended == 2 ? 0 : 3 }' <<< "$2"$'\n//\n'"$1"$'\n//')" || awk_rc=$?
  if [[ "$awk_rc" -ne 0 ]]; then
    err "check_managed_drift: could not compare the hashes of two rendered-hashes ledgers (awk exited $awk_rc; 3: it did not meet the two end marks) -- refusing to read a failed probe as an unchanged file (hstack#1783)."
    return 3
  fi
  printf '%s' "$found"
}
if [[ "$hstack_yaml_in_diff" -eq 1 && -n "$head_pin" && "$base_pin" == "$head_pin" ]]; then
  if ! _rh_read_err="$(make_private_temp_file "rendered-hashes manifest read stderr")"; then
    die "could not allocate a temp file to capture the manifest read stderr" 2
  fi
  if ! _rh_mergebase_keys="$(_rh_manifest_keys_at "$merge_base" "$_rh_read_err")"; then
    _rh_die_read "the rendered-hashes manifest at merge base $merge_base" "$_rh_read_err"
  fi
  if ! _rh_basesha_keys="$(_rh_manifest_keys_at "$base_sha" "$_rh_read_err")"; then
    _rh_die_read "the rendered-hashes manifest at current base $base_sha" "$_rh_read_err"
  fi
  if ! _rh_head_keys="$(_rh_manifest_keys_at "$head_sha" "$_rh_read_err")"; then
    _rh_die_read "the rendered-hashes manifest at head $head_sha" "$_rh_read_err"
  fi
  # Pair-lists (path -> rendered hash) for the branch point and head, so we can prove
  # the diff only ADDED paths and left every existing rendered value untouched (a pure
  # adoption) rather than also re-rendering managed output via another same-pin config
  # change (#1498).
  if ! _rh_mergebase_pairs="$(_rh_manifest_pairs_at "$merge_base" "$_rh_read_err")"; then
    _rh_die_read "the rendered-hashes manifest at merge base $merge_base" "$_rh_read_err"
  fi
  if ! _rh_head_pairs="$(_rh_manifest_pairs_at "$head_sha" "$_rh_read_err")"; then
    _rh_die_read "the rendered-hashes manifest at head $head_sha" "$_rh_read_err"
  fi
  # The managed-block ledger gets the same ADD / DROP / value analysis: enabling
  # `agent_rules` at an unchanged pin adds a block and nothing else.
  if ! _rh_block_mb_pairs="$(_rh_manifest_pairs_at "$merge_base" "$_rh_read_err" "$blocks_ledger_path")"; then
    _rh_die_read "the managed-block ledger at merge base $merge_base" "$_rh_read_err"
  fi
  if ! _rh_block_base_keys="$(_rh_manifest_keys_at "$base_sha" "$_rh_read_err" "$blocks_ledger_path")"; then
    _rh_die_read "the managed-block ledger at current base $base_sha" "$_rh_read_err"
  fi
  if ! _rh_block_head_pairs="$(_rh_manifest_pairs_at "$head_sha" "$_rh_read_err" "$blocks_ledger_path")"; then
    _rh_die_read "the managed-block ledger at head $head_sha" "$_rh_read_err"
  fi
  # Did main touch any base render input since this branch's point? If so the head-only
  # validation below is NOT a validation of the prospective merge (#1498).
  if ! _rh_base_input_changed="$(_rh_first_base_input_changed "$merge_base" "$base_sha" "$_rh_read_err")"; then
    _rh_die_read "a base render input between merge base $merge_base and current base $base_sha" "$_rh_read_err"
  fi
  rm -f "$_rh_read_err"
  # DROP is measured against the merge_base ∪ base_sha union — the SAME protected set
  # the ordinary managed-path cross-check below enforces — so the blanket exemption
  # cannot skip a path that `main` made managed after this branch's point (#1498). ADD
  # stays relative to the merge base: it only flags "this is an adoption, not a
  # metadata-only edit" and is not a security boundary (the pin check, the union DROP
  # check, the value-mismatch check, and validate_sync_render are), and keeping it
  # merge-base-relative preserves the exemption for the rare race where the PR and
  # main adopt the SAME path.
  _rh_union_keys="$(printf '%s\n%s\n' "$_rh_mergebase_keys" "$_rh_basesha_keys" | sed '/^$/d' | sort -u)"
  if ! _rh_dropped="$(_rh_first_only_in "$_rh_union_keys" "$_rh_head_keys")"; then
    die "could not compare the merge-base + current-base managed paths against the PR-head ledger (see above)" 2
  fi
  if ! _rh_added="$(_rh_first_only_in "$_rh_head_keys" "$_rh_mergebase_keys")"; then
    die "could not compare the PR-head managed paths against the merge-base ledger (see above)" 2
  fi
  # A path present at BOTH the branch point and head whose rendered hash CHANGED means
  # the same-pin diff re-rendered existing managed output (e.g. a default_agent flip),
  # which is more than a pure adoption (#1498).
  if ! _rh_value_changed="$(_rh_first_value_mismatch "$_rh_mergebase_pairs" "$_rh_head_pairs")"; then
    die "could not compare the hashes of the merge-base ledger with those of the PR-head ledger (see above)" 2
  fi
  # Blocks: DROP against the same merge-base ∪ current-base union, ADD against the
  # merge base. A block VALUE change rides only on a file adoption, because the
  # block's reference index lists the files the consumer receives — adopting one
  # re-renders it — while a block re-render with no adoption is a config edit.
  _rh_block_mb_keys="$(printf '%s\n' "$_rh_block_mb_pairs" | cut -f1 | sed '/^$/d')"
  _rh_block_head_keys="$(printf '%s\n' "$_rh_block_head_pairs" | cut -f1 | sed '/^$/d')"
  _rh_block_union_keys="$(printf '%s\n%s\n' "$_rh_block_mb_keys" "$_rh_block_base_keys" | sed '/^$/d' | sort -u)"
  if ! _rh_block_dropped="$(_rh_first_only_in "$_rh_block_union_keys" "$_rh_block_head_keys")"; then
    die "could not compare the base managed-block hosts against the PR-head block ledger (see above)" 2
  fi
  if ! _rh_block_added="$(_rh_first_only_in "$_rh_block_head_keys" "$_rh_block_mb_keys")"; then
    die "could not compare the PR-head managed-block hosts against the merge-base block ledger (see above)" 2
  fi
  if ! _rh_block_value_changed="$(_rh_first_value_mismatch "$_rh_block_mb_pairs" "$_rh_block_head_pairs")"; then
    die "could not compare the hashes of the merge-base block ledger with those of the PR-head block ledger (see above)" 2
  fi
  if [[ "$basesha_pin" != "$head_pin" ]]; then
    err "check_managed_drift: same-version adoption NOT granted — current base $base_sha is at pin '${basesha_pin:-<unset>}' while the PR head is at '${head_pin}' (main advanced the pin past this branch's point). A blanket exemption would validate the stale head render while a later merge combines main's newer config with it (#1498 round-5 HIGH); the managed-path cross-check below governs."
  elif [[ -n "$_rh_base_input_changed" ]]; then
    err "check_managed_drift: same-version adoption NOT granted — main changed the base render input '${_rh_base_input_changed}' between the merge base $merge_base and the current base $base_sha. At one unchanged pin such a change can re-render EXCLUDED targets only, so no ledger entry moves and the drop/add/value checks cannot see it; validating the head alone would then bless a file rendered from this branch's older inputs while the merge pairs it with main's newer ones (#1498 round-6 HIGH). Merge origin/main into the branch and re-run to restore the exemption; until then the managed-path cross-check below governs."
  elif [[ -n "$_rh_dropped" ]]; then
    err "check_managed_drift: same-version $hstack_yaml change drops managed path '${_rh_dropped}' (present in the merge-base ∪ current-base union) from the PR-head rendered ledger — NOT a pure adoption (a newly-excluded path, or one main concurrently made managed, could hide an edit); the managed-path cross-check below governs (hstack#1498)."
  elif [[ -n "$_rh_block_dropped" ]]; then
    err "check_managed_drift: same-version $hstack_yaml change drops the managed block in '${_rh_block_dropped}' from the PR-head block ledger — NOT a pure adoption (un-managing a block could hide an edit to it); the managed-path cross-check below governs. Drop a block with an hstack_version bump."
  elif [[ -n "$_rh_value_changed" || -n "$_rh_block_value_changed" || -n "$_rh_added" || -n "$_rh_block_added" ]]; then
    # A same-pin render-affecting config change (hstack#2855) and a same-pin adoption (hstack#1495) are
    # granted on ONE proof: the COMPLETE trusted render of the pinned tag from the PR-head config must equal
    # the PR head byte for byte, every managed file and both ledgers. A hand edit anywhere in the managed
    # set, an omitted re-render, a render failure or an unresolvable tag fails validate_sync_render, so the
    # #1498 protection holds by construction: only the config change and its exact render can land.
    # Nothing may be DROPPED (handled above): un-managing a path could still hide an edit to it.
    if [[ -n "$_rh_value_changed" ]]; then
      _rh_adopted_what="re-rendered existing managed path '${_rh_value_changed}' (its ledger hash differs between the merge base and the PR head)"
    elif [[ -n "$_rh_block_value_changed" && -z "$_rh_added" ]]; then
      _rh_adopted_what="re-rendered the managed block in '${_rh_block_value_changed}'"
    elif [[ -n "$_rh_added" ]]; then
      _rh_adopted_what="managed path '${_rh_added}' un-excluded"
      # A group can add files and a block at once (agent_rules: its manuals beside the block): name both.
      [[ -z "$_rh_block_added" ]] || _rh_adopted_what+=" and managed block added to '${_rh_block_added}'"
    else
      _rh_adopted_what="managed block added to '${_rh_block_added}'"
    fi
    err "check_managed_drift: same-version $hstack_yaml change at pin ${head_pin} ${_rh_adopted_what}; validating that every changed managed file is the exact trusted render of v${head_pin} from the PR-head config before granting it (hstack#1495, hstack#2855)."
    sync_validation_rc=0
    validate_sync_render || sync_validation_rc=$?
    if [[ "$sync_validation_rc" -ne 0 ]]; then
      exit "$sync_validation_rc"
    fi
    err "check_managed_drift: verified same-version adoption re-render. Pass."
    exit 0
  fi
  # No managed path added AND none dropped → a config-only edit touching no managed
  # output; fall through to the ordinary managed-path cross-check (finds nothing),
  # exactly as before this feature.
fi
if [[ -n "$head_pin" && "$base_pin" != "$head_pin" && "$hstack_yaml_in_diff" -eq 0 ]]; then
  err "check_managed_drift: pin string differs across SHAs (${base_pin:-<unset>} → ${head_pin}) but $hstack_yaml is NOT in the PR diff. Treating as a stale-base PR (main moved past this PR's branch point), NOT as a sync. The managed-path cross-check below applies."
fi

# `Mitigates hstack#<N>` exemption ("Consumer-Surfaced Bugs
# Go Through hstack Issues", for when downstream patching is necessary
# anyway).
mitigates_token_present=0
if [[ -n "$pr_body_file" && -f "$pr_body_file" ]]; then
  if grep -qE 'Mitigates[[:space:]]+hstack#[0-9]+' "$pr_body_file"; then
    mitigates_token_present=1
  fi
fi

# Build the protected path set as the UNION of paths declared at
# the merge-base AND at the current base tip (NOT the PR checkout).
#
# Critical security boundary (#456): never read
# the manifest from the PR's working tree — a PR could edit a managed
# file AND remove that path's key from the manifest in the same
# commit, slipping past the cross-check.
#
# UNION rationale (hstack#463, option A):
# - merge-base-only would let a stale PR retroactively edit a file
#   that was added to the canonical manifest AFTER the PR's branch
#   point; at the merge-base that file is not yet managed, so the
#   gate would not flag the edit even though it would land drift on
#   current main.
# - current-base-only would re-open the #460 stale-base bypass: a
#   PR sitting behind main after a sync landed would compare its
#   pre-sync content against the post-sync manifest and falsely look
#   like a sync PR.
# Union of both manifests gives full coverage. The pin-string and
# sync-PR detection still anchor on the merge-base (the PR-author's
# branch point is the only authoritative answer to ``did THIS PR
# bump the pin?``); the protected path set is the broader of what
# either side declares to be managed.
#
# Edge case: a PR that ALSO edits the manifest (adds/removes/changes
# a tracked path) without bumping ``hstack_version`` is itself a
# managed-path edit; the cross-check loop below treats
# ``$manifest_path`` as an unconditional protected path (#456).
# Distinguish "no manifest at this ref" (legit — brand-new consumer
# OR pre-adoption ref) from "git refused to read the manifest at this
# ref" (corrupt repo, missing object, partial checkout, permission
# error). The first is a clean ``manifest_seen=0`` continuation; the
# second MUST fail loud — silently degrading to merge-base-only when
# the current-base manifest is unreadable would re-open the Shape B
# bypass on a partial-checkout host.
#
# Use ``git ls-tree`` as the existence probe: empty stdout means the
# path is not present at the ref (legit), non-zero exit means git
# could not inspect the tree (genuine I/O failure → fail loud). The
# ``git show`` that follows runs only when the object is known to
# exist, so any non-zero exit from it is a real read failure.
manifest_paths=""
tip_manifest_paths=""
manifest_seen=0
if ! manifest_probe_stderr_file="$(make_private_temp_file "manifest probe stderr")"; then
  exit 2
fi
for ref in "$merge_base" "$base_sha"; do
  probe_rc=0
  ls_tree_out="$(git ls-tree "$ref" -- "$manifest_path" 2>"$manifest_probe_stderr_file")" || probe_rc=$?
  if [[ "$probe_rc" -ne 0 ]]; then
    err "check_managed_drift: ``git ls-tree $ref -- $manifest_path`` failed with exit $probe_rc."
    err "Refusing to fail-open. Stderr from the failing probe:"
    if [[ -s "$manifest_probe_stderr_file" ]]; then
      sed 's/^/  /' "$manifest_probe_stderr_file" >&2
    else
      err "  (git emitted no stderr)"
    fi
    err "Likely causes: corrupt repo, missing object after a shallow"
    err "fetch, or permission error. The drift guard requires the"
    err "manifest at both $merge_base and $base_sha to be readable"
    err "(or to be confirmed missing); a silent skip would let the"
    err "current-base entry slip out of the protected union and"
    err "miss edits to newly-managed files."
    exit 2
  fi
  if [[ -z "$ls_tree_out" ]]; then
    # Path simply does not exist at this ref — legit no-manifest case
    # (brand-new consumer at base, or pre-adoption merge-base).
    # Continue to the next ref.
    continue
  fi
  show_rc=0
  body="$(git show "$ref:$manifest_path" 2>"$manifest_probe_stderr_file")" || show_rc=$?
  if [[ "$show_rc" -ne 0 ]]; then
    err "check_managed_drift: ``git show $ref:$manifest_path`` failed with exit $show_rc after a successful existence probe."
    if [[ -s "$manifest_probe_stderr_file" ]]; then
      sed 's/^/  /' "$manifest_probe_stderr_file" >&2
    fi
    exit 2
  fi
  if [[ -z "$body" ]]; then
    err "check_managed_drift: manifest at $manifest_path in $ref is empty — refuse to proceed (would be a no-op gate)."
    exit 2
  fi
  manifest_seen=1
  # Portable awk/sed extraction (no jq) — the canonical manifest is
  # a flat ``{"path": "hash", ...}`` JSON; lift the keys.
  ref_paths="$(printf '%s' "$body" | sed -n 's/^[[:space:]]*"\([^"]*\)"[[:space:]]*:.*$/\1/p')"
  if [[ -z "$ref_paths" ]]; then
    err "check_managed_drift: manifest at $manifest_path in $ref parsed to no entries — refuse to proceed (would be a no-op gate)."
    exit 2
  fi
  [[ "$ref" != "$base_sha" ]] || tip_manifest_paths="$ref_paths"
  if [[ -z "$manifest_paths" ]]; then
    manifest_paths="$ref_paths"
  else
    manifest_paths="$(printf '%s\n%s\n' "$manifest_paths" "$ref_paths" | sort -u)"
  fi
done
if [[ "$manifest_seen" -eq 0 ]]; then
  # hstack#1660. No ledger on either base ref means one of two very different
  # things, and they must not share an exit code:
  #
  #   * The head introduces none either — genuinely nothing managed here. This
  #     is hstack itself and any pre-adoption consumer. Nothing to check.
  #   * The head DOES introduce one — this is the consumer's FIRST sync, the
  #     render that establishes every managed path there will ever be. Exiting
  #     0 would pass it without looking at a single byte.
  #
  # The second case used to be unreachable: the workflow refused to hand a
  # first-adoption PR any verifier at all, so it never got here. #1663 opens
  # that door deliberately, which makes validating behind it mandatory — an
  # open door onto an empty room is worse than the closed one, because the
  # green check now asserts something.
  #
  # NOT covered by the same-version adoption exemption above: that one is
  # gated on `.hstack.yaml` being in the PR diff, and a greenfield first sync
  # does not touch it — `hstack init` seeds the pin on main before the sync PR
  # is opened.
  if ! _fa_read_err="$(make_private_temp_file "first-adoption manifest read stderr")"; then
    die "could not allocate a temp file to capture the manifest read stderr" 2
  fi
  # Ask whether the head COMMITS a ledger, not whether it yields keys. An
  # absent ledger and a committed `{}` both parse to zero keys, so keying off
  # the key list would hand straight back the bypass this branch exists to
  # close: commit an empty ledger beside arbitrary rendered bytes and the
  # guard waves the whole first render through. `_rh_manifest_body_at`
  # separates the three outcomes — rc 4 absent, rc 0 present, rc 3 read
  # failure — which is exactly the distinction needed here.
  _fa_head_rc=0
  _rh_manifest_body_at "$head_sha" "$_fa_read_err" > /dev/null || _fa_head_rc=$?
  if [[ "$_fa_head_rc" -ne 0 && "$_fa_head_rc" -ne 4 ]]; then
    _rh_die_read "the rendered-hashes manifest at head $head_sha" "$_fa_read_err"
  fi
  if [[ "$_fa_head_rc" -eq 0 ]]; then
    if ! _fa_head_keys="$(_rh_manifest_keys_at "$head_sha" "$_fa_read_err")"; then
      _rh_die_read "the rendered-hashes manifest at head $head_sha" "$_fa_read_err"
    fi
    rm -f "$_fa_read_err"
    if [[ -z "$_fa_head_keys" ]]; then
      # Same rule the base-side loop applies to an empty ledger, and for the
      # same reason: a gate that protects nothing is not a gate.
      err "check_managed_drift: the PR head commits $manifest_path but it parses to no entries — refuse to proceed (a first adoption with an empty ledger would be a no-op gate)."
      exit 2
    fi
    # `validate_sync_render` proves the head render matches the head config —
    # but the thing that actually lands is the MERGE of this head with the
    # current base. If `main` moved a render input after this branch diverged,
    # a head validated in isolation is not a validation of that merge, and the
    # drift lands the moment it merges. The same-version adoption path guards
    # exactly this (#1498); a first adoption needs both guards
    # for the same reason, and has strictly less to fall back on.
    #
    # Where that path can decline the exemption and let the ordinary
    # managed-path cross-check govern, this branch CANNOT: there is no base
    # ledger, so that cross-check protects nothing and would pass vacuously.
    # So a moved base input is a hard stop here, with the remedy named.
    if ! _fa_read_err="$(make_private_temp_file "first-adoption base-input read stderr")"; then
      die "could not allocate a temp file to capture the base-input read stderr" 2
    fi
    if ! _fa_base_input_changed="$(_rh_first_base_input_changed "$merge_base" "$base_sha" "$_fa_read_err")"; then
      _rh_die_read "a base render input between merge base $merge_base and current base $base_sha" "$_fa_read_err"
    fi
    rm -f "$_fa_read_err"
    if [[ "$basesha_pin" != "$head_pin" ]]; then
      err "check_managed_drift: first-adoption render NOT validated — current base $base_sha is at pin '${basesha_pin:-<unset>}' while the PR head is at '${head_pin}' (main advanced the pin past this branch's point). Validating the head alone would bless a render built from the older pin while the merge pairs it with main's newer one. Merge origin/main into the branch and re-run."
      exit 2
    fi
    if [[ -n "$_fa_base_input_changed" ]]; then
      err "check_managed_drift: first-adoption render NOT validated — main changed the base render input '${_fa_base_input_changed}' between the merge base $merge_base and the current base $base_sha, so this head was rendered from inputs the merge will not use. Merge origin/main into the branch and re-run."
      exit 2
    fi
    # Inputs are not enough: the render's OUTPUTS can go stale on main too. A
    # target that already existed and already matched the first render is
    # absent from the sync PR's diff, so `validate_sync_render` sees a head
    # that is still correct while the merge quietly takes main's edited copy
    # beside the new ledger. Watch every path the head ledger claims.
    if ! _fa_read_err="$(make_private_temp_file "first-adoption managed-target read stderr")"; then
      die "could not allocate a temp file to capture the managed-target read stderr" 2
    fi
    if ! _fa_target_changed="$(_rh_first_changed_managed_target "$merge_base" "$base_sha" "$_fa_head_keys" "$_fa_read_err")"; then
      _rh_die_read "a managed target between merge base $merge_base and current base $base_sha" "$_fa_read_err"
    fi
    rm -f "$_fa_read_err"
    if [[ -n "$_fa_target_changed" ]]; then
      err "check_managed_drift: first-adoption render NOT validated — main changed the managed target '${_fa_target_changed}' between the merge base $merge_base and the current base $base_sha. The PR head still matches the render, but the merge would pair main's copy of that file with this branch's new ledger and land drift on the spot. Merge origin/main into the branch and re-run."
      exit 2
    fi
    err "check_managed_drift: no ledger at $manifest_path on merge-base $merge_base or current base $base_sha, but the PR head introduces one — a first hstack sync adoption; validating the complete PR-head render before granting it (hstack#1660)."
    first_adoption_rc=0
    validate_sync_render || first_adoption_rc=$?
    if [[ "$first_adoption_rc" -ne 0 ]]; then
      exit "$first_adoption_rc"
    fi
    err "check_managed_drift: verified first-adoption render. Pass."
    exit 0
  fi
  rm -f "$_fa_read_err"
  err "check_managed_drift: no manifest at $manifest_path in merge-base $merge_base or current base $base_sha, and the PR head introduces none; nothing to check (this consumer has not yet adopted hstack sync)."
  exit 0
fi

# Subtract consumer-declared ``sync_exclude`` overlays from the
# protected manifest paths (hstack#736, redesigned in hstack#820).
#
# Background: ``.hstack.yaml: sync_exclude`` lists files the consumer
# intentionally overlays — e.g. ``scripts/agent-review-prompt.md``
# in QTP which carries consumer-domain reviewer rules layered on
# top of the canonical prompt. ``hstack sync`` skips those files, so
# the drift guard MUST exempt the same files, else a legitimate
# overlay edit reads as illegal canonical drift.
#
# Why the RESOLVED artifact, not raw ``sync_exclude`` (hstack#820):
# a ``sync_exclude`` entry may be written source-relative
# (``claude/commands/foo.md``) or target-relative
# (``.claude/commands/foo.md``), and ``.j2``/``.example`` templates
# render with the suffix stripped. ONLY ``hstack sync`` — which has
# the canonical source tree — can resolve an entry to its rendered
# manifest-target path. This guard runs in consumer CI with NO
# canonical tree, so it cannot. ``hstack sync`` writes the resolved
# target paths to ``.hstack-sync-excludes.json`` on every run; the
# guard matches them to the manifest with plain string equality.
#
# Transition fallback: a ref from before that artifact has none. For
# those refs ONLY, read ``sync_exclude`` straight from ``.hstack.yaml``
# (exact equality, imperfect for source-form entries).
#
# Security boundary preserved: read both the artifact and
# ``.hstack.yaml`` from the same refs as the manifest (merge-base +
# current base) — NEVER from the PR's working tree. A PR cannot
# bypass the guard by adding entries to its checkout because that
# change is not present at either base ref. The base tip decides: an
# exclusion only the merge base has does not count for a path the
# tip's ledger lists, which main has handed to hstack since.
sync_exclude_paths=""
sync_excludes_artifact="${SYNC_EXCLUDES_ARTIFACT_PATH:-.hstack-sync-excludes.json}"
sync_exclude_yaml_path="${SYNC_EXCLUDE_YAML_PATH:-.hstack.yaml}"
for ref in "$merge_base" "$base_sha"; do
  ref_excludes=""
  if git ls-tree "$ref" -- "$sync_excludes_artifact" >/dev/null 2>&1 \
     && [[ -n "$(git ls-tree "$ref" -- "$sync_excludes_artifact" 2>/dev/null)" ]]; then
    # Artifact present at this ref — authoritative resolved set.
    ref_excludes="$(read_sync_excludes_artifact "$ref" "$sync_excludes_artifact")"
  elif git ls-tree "$ref" -- "$sync_exclude_yaml_path" >/dev/null 2>&1; then
    # Transition fallback: no artifact at this ref — extract
    # ``sync_exclude:`` directly from ``.hstack.yaml`` (pre-#820
    # behavior). awk pattern: on the ``sync_exclude:`` header,
    # capture every subsequent indented ``- path`` line until
    # indentation drops back to column 0 (a sibling top-level key).
    yaml_probe_rc=0
    yaml_body="$(git show "$ref:$sync_exclude_yaml_path" 2>/dev/null)" || yaml_probe_rc=$?
    if [[ "$yaml_probe_rc" -eq 0 && -n "$yaml_body" ]]; then
      ref_excludes="$(printf '%s\n' "$yaml_body" | awk '
        /^sync_exclude:[[:space:]]*$/ { in_block = 1; next }
        in_block {
          if ($0 ~ /^[[:space:]]+-[[:space:]]+/) {
            sub(/^[[:space:]]+-[[:space:]]+/, "")
            gsub(/^"|"$/, "")
            gsub(/^'\''|'\''$/, "")
            print
            next
          }
          if ($0 ~ /^[[:space:]]*(#|$)/) { next }
          in_block = 0
        }
      ')"
    fi
  fi
  if [[ "$ref" == "$base_sha" ]]; then
    sync_exclude_paths="$(awk 'NR == FNR { tip[$0]; next } !($0 in tip)' \
      <(printf '%s\n' "$tip_manifest_paths") <(printf '%s\n' "$sync_exclude_paths"))"
  fi
  sync_exclude_paths="$(printf '%s\n%s\n' "$sync_exclude_paths" "$ref_excludes" | sort -u | sed '/^$/d')"
done

if [[ -n "$sync_exclude_paths" ]]; then
  # Subtract consumer-owned exclusions from the protected manifest
  # paths. The manifest file AND the resolved-excludes artifact stay
  # protected unconditionally below regardless of whether the
  # consumer tried to exclude either one (defensive against future
  # attempts to tamper with the trusted protection inputs).
  filtered_manifest_paths=""
  while IFS= read -r m; do
    [[ -z "$m" ]] && continue
    excluded=0
    while IFS= read -r e; do
      [[ -z "$e" ]] && continue
      if [[ "$m" == "$e" ]]; then
        excluded=1
        break
      fi
    done <<<"$sync_exclude_paths"
    if [[ "$excluded" -eq 0 ]]; then
      filtered_manifest_paths+="$m"$'\n'
    fi
  done <<<"$manifest_paths"
  # Strip the trailing newline that the loop appended.
  manifest_paths="${filtered_manifest_paths%$'\n'}"
fi

# Cross-check each changed file against the manifest path list. The
# manifest file ITSELF and the resolved-excludes artifact are
# unconditionally protected: neither ordinarily appears as one of the
# manifest's own keys, so without these explicit guards a PR could
# tamper with the trusted protection inputs and still pass with "no
# managed-path edits", setting up a later bypass. Treating both files
# as first-class managed paths means any consumer-side edit must go
# through the sync-PR or Mitigates-exemption paths just like any
# other managed file. The exemption branches below honour both.
violating_paths=()
while IFS= read -r changed; do
  [[ -z "$changed" ]] && continue
  if [[ "$changed" == "$manifest_path" || "$changed" == "$sync_excludes_artifact" || "$changed" == "$blocks_ledger_path" ]]; then
    violating_paths+=("$changed")
    continue
  fi
  while IFS= read -r managed; do
    if [[ "$managed" == "$changed" ]]; then
      violating_paths+=("$changed")
      break
    fi
  done <<<"$manifest_paths"
done <<<"$changed_files"

# Managed BLOCKS: a changed host file (CLAUDE.md, AGENTS.md) violates only when
# its block body no longer hashes to what either base ref's block ledger
# records — an edit outside the markers passes. Like the file ledger, the
# protected set and the accepted hashes come from the base refs, never the PR.
if ! blocks_changed_file="$(make_private_temp_file "managed-block changed paths")"; then
  exit 2
fi
printf '%s\n' "$changed_files" >"$blocks_changed_file"
block_violations_rc=0
block_violations="$(python3 -I -c "$(managed_block_program)" regular \
  "$merge_base" "$base_sha" "$head_sha" "$blocks_ledger_path" "$blocks_changed_file")" || block_violations_rc=$?
if [[ "$block_violations_rc" -ne 0 ]]; then
  err "check_managed_drift: the managed-block check exited $block_violations_rc; refusing to fail open."
  exit 2
fi
while IFS= read -r block_host; do
  [[ -n "$block_host" ]] && violating_paths+=("$block_host")
done <<<"$block_violations"

if [[ ${#violating_paths[@]} -eq 0 ]]; then
  err "check_managed_drift: no managed-path edits in diff. Pass."
  exit 0
fi

if [[ "$mitigates_token_present" -eq 1 ]]; then
  err "check_managed_drift: managed paths edited (${#violating_paths[@]}) but PR body declares 'Mitigates hstack#<N>' — exempted. Pass."
  for p in "${violating_paths[@]}"; do
    err "  exempted: $p"
  done
  exit 0
fi

# Drift detected. Fail loudly.
err ""
err "check_managed_drift: FAIL — this PR edits hstack-managed paths"
err "without bumping hstack_version and without an explicit"
err "'Mitigates hstack#<N>' declaration in the PR body."
err ""
err "Offending paths:"
for p in "${violating_paths[@]}"; do
  err "  $p"
done
err ""
err "Resolution paths (pick one):"
err "  1. Open the equivalent fix as a PR on hadrien-de-march/hstack"
err "     first; once merged, sync into this repo via 'hstack sync'."
err "     This is the canonical path."
err "  2. If the canonical fix is in flight but this consumer PR"
err "     genuinely cannot wait, file the hstack issue first using"
err "     the 'Canonical bug (consumer-surfaced)' template, then add"
err "     'Mitigates hstack#<N> pending canonical fix' to the PR body."
err "     The next 'hstack sync' will drop the consumer-side patch"
err "     in favour of the merged canonical fix."
err "  3. If this PR is itself the consumer-side sync PR, install the"
err "     exact target hstack tag, run 'hstack sync', and commit the"
err "     complete rendered files, hash ledger, resolved-excludes"
err "     artifact, and '${hstack_yaml}' pin together. A pin-only bump"
err "     does not receive the sync exemption."
err ""
err "Reference: hstack rules 'Consumer-Surfaced Bugs Go Through"
err "hstack Issues' and 'Drift Enforcement' sections."
exit 1
