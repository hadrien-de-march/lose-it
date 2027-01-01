# shellcheck shell=bash
# worktree-claim helpers: the `worktrees.sparse` knob (hstack#4316). Sourced by worktree-claim-admission.sh.
#
# A FULL checkout is the default and stays it: tests, syncs and review tooling need the whole tree, and sparse
# runner workspaces broke CI before. A consumer whose agents only ever need part of the tree (QTP, where a full
# worktree is 1.4-1.5 GiB against 0.15 GiB sparse) opts in from its own `.hstack.yaml`:
#
#   worktrees:
#     sparse: true            # default false
#     sparse_dirs:            # cone directories; files at the root are always checked out in cone mode
#       - src
#       - tests
#
# The knob is read from `${REPO}/.hstack.yaml` like `agents:` and `repo:`. A malformed value, `sparse: true`
# with no directories, or a directory that is not a plain relative path refuses the claim BEFORE anything is
# created, naming the key: a guess here would hand an agent a tree it cannot work in.
#
# A sparse claim adds the worktree with --no-checkout, sets the cone, and only then checks out, so the files
# outside the cone are never written. A claim with the knob off DISABLES sparse checkout on a slot that an
# earlier sparse claim left sparse, so the default really is a full tree.
#
# Per claim (hstack#4477): `claim <agent> --sparse` or `claim <agent> --full` wins over the knob for that claim
# only, so a consumer can keep the repo full (reproduction lanes need the whole tree) and still hand its builders
# a slim one. `--sparse` uses the declared `worktrees.sparse_dirs` cone and refuses when the repo declares none;
# `--full` is a full tree whatever the knob says. No flag is the knob alone, as before. The claim's export lines
# name the mode it got (HSTACK_WORKTREE_CHECKOUT=full|sparse), so a brief can assert it.

SPARSE_ENABLED=0
SPARSE_ADD_FLAG=""
SPARSE_DIRS=()
# The claim's --sparse/--full, without the dashes: "" (no flag, the knob decides), "sparse" or "full".
CLAIM_CHECKOUT_REQUEST=""
checkout_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_CHECKOUT"
CLAIM_USAGE="claim <agent> [--sparse|--full] [--urgent money-at-risk:<what>|operator-approved:<quote or reference>]"

# Split cmd_claim's arguments: the agent into cmd_claim's local `agent`, a --sparse/--full into
# CLAIM_CHECKOUT_REQUEST, an --urgent reason (next word, or attached with ``=``) into CLAIM_URGENT_REASON
# (hstack#4582). Called in place. Both checkout flags, a bad --urgent, an unknown option or a second agent refuse.
_claim_parse_args() {
  agent="" CLAIM_CHECKOUT_REQUEST="" CLAIM_URGENT_REASON=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --sparse|--full) _claim_take_checkout "$1" || return 1 ;;
      --urgent=*) _claim_take_urgent "${1#--urgent=}" || return 1 ;;
      --urgent) _claim_take_urgent "${2-}" "$#" || return 1; shift ;;
      -*) echo "ERROR: worktree-claim: unknown claim option '${1}' (usage: ${CLAIM_USAGE}). Nothing was claimed." >&2; return 1 ;;
      *) _claim_take_agent "$1" || return 1 ;;
    esac
    shift
  done
  [[ -n "$agent" ]] && return 0
  echo "ERROR: worktree-claim: no agent given (usage: ${CLAIM_USAGE}). Nothing was claimed." >&2
  return 1
}

_claim_take_checkout() {
  if [[ -n "$CLAIM_CHECKOUT_REQUEST" && "$CLAIM_CHECKOUT_REQUEST" != "${1#--}" ]]; then
    echo "ERROR: worktree-claim: --sparse and --full contradict each other; pass one (usage: ${CLAIM_USAGE}). Nothing was claimed." >&2
    return 1
  fi
  CLAIM_CHECKOUT_REQUEST="${1#--}"
}

_claim_take_agent() {
  if [[ -n "$agent" ]]; then
    echo "ERROR: worktree-claim: claim takes one agent, got '${agent}' and '${1}' (usage: ${CLAIM_USAGE}). Nothing was claimed." >&2
    return 1
  fi
  agent="$1"
}

# The agent of a `claim` argument list (its first argument that is no option, nor the word after --urgent), for
# the unlocked parent.
_claim_agent_arg() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --sparse|--full|--urgent=*) ;;
      --urgent) shift ;;
      *) printf '%s\n' "$1"; return 0 ;;
    esac
    shift
  done
}

# The scalar `worktrees.$1` from .hstack.yaml as `=<value>` (comments and quotes stripped; the value is empty for
# `key:` followed by a block or nothing), or NOTHING when the key is absent. The `=` keeps "absent" apart from
# "present and empty", which is a malformed value and not the default.
_sparse_yaml_scalar() {
  [[ -f "${REPO}/.hstack.yaml" ]] || return 0
  awk -v key="$1" '
    /^worktrees:[[:space:]]*(#.*)?$/ { in_block = 1; next }
    in_block && /^[^[:space:]#]/ { exit }
    in_block && $0 ~ "^[[:space:]]+" key ":" {
      line = $0
      sub("^[[:space:]]+" key ":[[:space:]]*", "", line)
      sub(/[[:space:]]+#.*$/, "", line)
      gsub(/[[:space:]]+$/, "", line)
      gsub(/^["'"'"']|["'"'"']$/, "", line)
      print "=" line
      exit
    }
  ' "${REPO}/.hstack.yaml"
}

# The entries of `worktrees.sparse_dirs`, one per line: a block list or a flow list `[a, b]`.
_sparse_yaml_dirs() {
  [[ -f "${REPO}/.hstack.yaml" ]] || return 0
  awk '
    function clean(s) { sub(/[[:space:]]+#.*$/, "", s); gsub(/^[[:space:]]+|[[:space:]]+$/, "", s); gsub(/^["'"'"']|["'"'"']$/, "", s); return s }
    /^worktrees:[[:space:]]*(#.*)?$/ { in_block = 1; next }
    in_block && /^[^[:space:]#]/ { exit }
    in_block && /^[[:space:]]+sparse_dirs:/ {
      rest = $0; sub(/^[[:space:]]+sparse_dirs:[[:space:]]*/, "", rest)
      if (rest ~ /^\[/) {
        sub(/[[:space:]]+#.*$/, "", rest)
        if (rest !~ /\][[:space:]]*$/) { print "worktrees.sparse_dirs: the flow list [" rest " is not closed with a ]" > "/dev/stderr"; exit 3 }
        gsub(/^\[|\][[:space:]]*$/, "", rest); n = split(rest, parts, ",")
        for (i = 1; i <= n; i++) { v = clean(parts[i]); if (v != "") print v }
        exit
      }
      in_list = 1; next
    }
    in_list && /^[[:space:]]+-[[:space:]]*/ { v = $0; sub(/^[[:space:]]+-[[:space:]]*/, "", v); v = clean(v); if (v != "") print v; next }
    in_list && /^[[:space:]]*(#.*)?$/ { next }
    in_list { exit }
  ' "${REPO}/.hstack.yaml"
}

# A cone directory: a plain relative path, no `..`, nothing git or the shell would read as an option or pattern.
_sparse_dir_is_plain() {
  local dir="$1" part
  [[ "$dir" =~ ^[A-Za-z0-9._][A-Za-z0-9._/@+-]*$ ]] || return 1
  [[ "$dir" != */ && "$dir" != *//* ]] || return 1
  local IFS=/
  for part in $dir; do
    [[ "$part" != ".." && "$part" != "." ]] || return 1
  done
  return 0
}

# A read of the knob that FAILED (awk exited non-zero: an unreadable file, a broken awk) is not an absent knob: an
# unreadable configuration must not silently select the default. Said once, naming the file and the key.
_sparse_read_failed() {
  echo "ERROR: worktree-claim: cannot read worktrees.$1 from ${REPO}/.hstack.yaml (awk exited non-zero; its message is above). Nothing was claimed." >&2
}

# Fill SPARSE_DIRS from `worktrees.sparse_dirs`, refusing (return 1, having said why) an entry that is not plain.
_sparse_collect_dirs() {
  local dir listing
  SPARSE_DIRS=()
  listing="$(_sparse_yaml_dirs)" || { _sparse_read_failed sparse_dirs; return 1; }
  while IFS= read -r dir; do
    [[ -n "$dir" ]] || continue
    if ! _sparse_dir_is_plain "$dir"; then
      echo "ERROR: worktree-claim: ${REPO}/.hstack.yaml: worktrees.sparse_dirs entry '${dir}' must be a plain relative directory (letters, digits, . _ / @ + -, no '..', no leading or trailing '/'). Nothing was claimed." >&2
      return 1
    fi
    SPARSE_DIRS+=("$dir")
  done <<<"$listing"
}

# Read and validate the knob into SPARSE_ENABLED / SPARSE_DIRS / SPARSE_ADD_FLAG. Returns 1 having said why.
_sparse_load() {
  local raw
  SPARSE_ENABLED=0
  SPARSE_ADD_FLAG=""
  SPARSE_DIRS=()
  raw="$(_sparse_yaml_scalar sparse)" || { _sparse_read_failed sparse; return 1; }
  case "$raw" in
    ""|"=false") return 0 ;;
    "=true") ;;
    *) echo "ERROR: worktree-claim: ${REPO}/.hstack.yaml: worktrees.sparse must be true or false (default false); got '${raw#=}' (an empty value, or a list or map, is not a boolean). Nothing was claimed." >&2; return 1 ;;
  esac
  _sparse_collect_dirs || return 1
  if [[ "${#SPARSE_DIRS[@]}" -eq 0 ]]; then
    echo "ERROR: worktree-claim: ${REPO}/.hstack.yaml: worktrees.sparse is true but worktrees.sparse_dirs lists no directory, so the cone would hold only the root files. Declare the directories agents need, or set worktrees.sparse to false. Nothing was claimed." >&2
    return 1
  fi
  SPARSE_ENABLED=1
  SPARSE_ADD_FLAG="--no-checkout"
}

# Apply the claim's --sparse/--full over what _sparse_load read from the knob. Returns 1 having said why.
_sparse_apply_claim_request() {
  case "$CLAIM_CHECKOUT_REQUEST" in
    "") return 0 ;;
    full) SPARSE_ENABLED=0; SPARSE_ADD_FLAG=""; SPARSE_DIRS=(); return 0 ;;
    sparse) [[ "$SPARSE_ENABLED" -eq 0 ]] || return 0 ;;
    *) echo "ERROR: worktree-claim: internal: checkout request '${CLAIM_CHECKOUT_REQUEST}' is neither sparse nor full. Nothing was claimed." >&2; return 1 ;;
  esac
  _sparse_collect_dirs || return 1
  if [[ "${#SPARSE_DIRS[@]}" -eq 0 ]]; then
    echo "ERROR: worktree-claim: claim --sparse needs a cone, but ${REPO}/.hstack.yaml declares no worktrees.sparse_dirs. Declare the directories agents need there, or claim without --sparse for a full tree. Nothing was claimed." >&2
    return 1
  fi
  SPARSE_ENABLED=1
  SPARSE_ADD_FLAG="--no-checkout"
}

# 0 when this claim may finish its slot outside the mutation mutex (_claim_split_eligible): always for a full one, and
# for a sparse one only when git keeps the cone in the slot's own config.worktree. With extensions.worktreeConfig off in
# the repository's config, `git sparse-checkout set` first turns it on there, in the file every worktree shares, which
# needs the mutex. Read with --local: git takes a repository extension from no other file. A failed read is said.
_sparse_may_split() {
  [[ "${SPARSE_ENABLED:-0}" -eq 1 ]] || return 0
  local own="" rc=0
  own="$(git -C "$REPO" config --local --type=bool --get extensions.worktreeConfig)" || rc=$?
  [[ "$rc" -le 1 ]] || echo "WARNING: worktree-claim: extensions.worktreeConfig of '${REPO}' cannot be read (git exited ${rc}, above); this sparse claim is finished under the mutex." >&2
  [[ "$rc" -eq 0 && "$own" == true ]]
}

# In _claim_split_take_estimate's scope: turn the estimate of a sparse claim (mode `sparse`, its cone in `source`) into
# the plain checkout it is. Returns 1 when the estimate and this claim differ in mode or cone (the .hstack.yaml
# changed in between), so the claim is never charged for another tree than the one it writes.
_sparse_take_estimate_mode() {
  if [[ "${SPARSE_ENABLED:-0}" -eq 0 ]]; then
    [[ "$mode" != sparse ]]
    return
  fi
  [[ "$mode" == sparse && "$source" == "${SPARSE_DIRS[*]}" ]] || return 1
  mode=checkout source=""
}

# The checkout mode the slot at $1 HAS: sparse when core.sparseCheckout is true, else full. Read back, not
# assumed: a session that claims a slot it already holds keeps its tree as it is (its work is never reset).
_sparse_slot_mode() {
  local current="" rc=0
  # `config --get` exits 1 for an unset key (the full-tree default); any other status is a real failure.
  current="$(git -C "$1" config --get core.sparseCheckout)" || rc=$?
  [[ "$rc" -le 1 ]] || return "$rc"
  if [[ "$current" == "true" ]]; then echo sparse; else echo full; fi
}

# In _claim_try_slot's scope: 0 when the slot must be brought to origin/main before it is handed out. Always for a slot
# this session did not hold yet. A slot it held keeps its work, except when its directory was gone and a sparse claim
# added it again (it is still at its staging path): that add is --no-checkout, and only this reset sets the cone and
# writes the files. Without it the slot was handed out empty, with every file staged as deleted.
_claim_slot_needs_reset() {
  [[ "$reused_existing_claim" -eq 0 || ( "$SPARSE_ENABLED" -eq 1 && "$wt_path" != "$slot_path" ) ]]
}

# The slot's checkout mode as _claim_read_checkout_mode last read it, and whether a read of it FAILED.
CLAIM_CHECKOUT_MODE=""
CLAIM_MODE_READ_FAILED=0

# Read the checkout mode of the slot at $1 into CLAIM_CHECKOUT_MODE (hstack#4484). A read that fails (git exits
# above 1) is not a mode, so nothing stands in for one: it names the slot and the git command, sets
# CLAIM_MODE_READ_FAILED and returns git's status. Both callers then stop the claim with no export.
_claim_read_checkout_mode() {
  local rc=0
  CLAIM_CHECKOUT_MODE="$(_sparse_slot_mode "$1")" || rc=$?
  [[ "$rc" -ne 0 ]] || return 0
  CLAIM_CHECKOUT_MODE=""
  CLAIM_MODE_READ_FAILED=1
  echo "ERROR: worktree-claim: 'git -C $1 config --get core.sparseCheckout' exited ${rc}, so the checkout mode of slot '${sname:-$1}' cannot be read (git's own message is printed with this one). Nothing will be exported for it." >&2
  return "$rc"
}

# The claim's export lines naming the mode _claim_read_checkout_mode read for the slot at $1 (hstack#4477), so a
# brief can assert it. Called only after that read succeeded.
_sparse_print_mode_exports() {
  if [[ -n "$CLAIM_CHECKOUT_REQUEST" && "$CLAIM_CHECKOUT_MODE" != "$CLAIM_CHECKOUT_REQUEST" ]]; then
    echo "WARNING: worktree-claim: --${CLAIM_CHECKOUT_REQUEST} was asked, but '$1' is a ${CLAIM_CHECKOUT_MODE} tree: this session already held the slot, and a held slot is never reset. Release it and claim again for a ${CLAIM_CHECKOUT_REQUEST} tree." >&2
  fi
  echo "export HSTACK_WORKTREE_CHECKOUT=\"${CLAIM_CHECKOUT_MODE}\""
  if [[ "$checkout_env_var_name" != "HSTACK_WORKTREE_CHECKOUT" ]]; then
    echo "export ${checkout_env_var_name}=\"${CLAIM_CHECKOUT_MODE}\""
  fi
}

# Put the slot at $1 in the declared cone, or back to a full tree when the knob is off. Called in place by
# _claim_bring_to_origin_main through _run_integrity_reset, so git's stderr is captured and a failure quarantines.
# A failed read of the mode also stops the claim there (_claim_quarantine_failed_integrity, hstack#4484).
_claim_sparse_set() {
  local wt="$1"
  if [[ "$SPARSE_ENABLED" -eq 1 ]]; then
    git -C "$wt" sparse-checkout set --cone "${SPARSE_DIRS[@]}"
    return
  fi
  _claim_read_checkout_mode "$wt" || return
  [[ "$CLAIM_CHECKOUT_MODE" != "sparse" ]] || git -C "$wt" sparse-checkout disable
}

# hstack#4484: the claim ends here, non-zero, with no export, after a read of a slot's checkout mode failed. An
# unreadable git configuration is most often the shared repository's or the host's, which the next slot would hit
# too (the hstack#3726 lesson), so the walk does not go on. $1 says what became of the slot. Runs in
# _claim_try_slot's scope.
_claim_stop_unreadable_mode() {
  echo "ERROR: worktree-claim: claim for agent '${agent}' STOPPED: the checkout mode of slot '${sname}' could not be read, so nothing was exported and no further slot was tried. $1 Fix the git configuration before claiming again." >&2
  __r__claim_try_slot=1
}
