#!/usr/bin/env bash
# gh-cache-daemon.sh helpers: find the repo a working directory belongs to.
#
# Sourced by ``gh-cache-daemon.sh`` (split out of it to keep both files under
# the size cap, #1489); not intended for standalone execution. ``_resolve_repo``
# in the manager combines these with ``_repo_env_vars``.

# The longest $<PREFIX>_REPO value (of the names in $1) that contains $PWD, or empty.
_repo_from_env_vars() {
  local candidates="$1" repo="" longest=0 var
  for var in $candidates; do
    local val="${!var-}"
    if [[ -n "$val" && "$PWD/" == "$val/"* ]]; then
      local len=${#val}
      if (( len > longest )); then
        repo="$val"
        longest="$len"
      fi
    fi
  done
  printf '%s' "$repo"
}

# repo.env_var_prefix of the .hstack.yaml at $1, else repo.slug upper-cased, else empty.
_hstack_yaml_prefix() {
  python3 -c '
import re, sys
in_repo = False
prefix = None
slug = None
with open(sys.argv[1], encoding="utf-8") as fh:
    for line in fh:
        if not in_repo:
            if line.strip() == "repo:":
                in_repo = True
            continue
        if line and not line[0].isspace():
            break
        m = re.match(r"^\s+env_var_prefix:\s*(.+?)\s*$", line.rstrip("\n"))
        if m:
            prefix = m.group(1).strip().strip("\x27\"")
            break
        m = re.match(r"^\s+slug:\s*(.+?)\s*$", line.rstrip("\n"))
        if m:
            slug = m.group(1).strip().strip("\x27\"")
if prefix:
    print(prefix)
elif slug:
    print(slug.upper())
' "$1"
}

# The value of $<PREFIX>_REPO for prefix $1, or empty. Slug fallback can yield
# GitHub-style names like ``my-repo``. Those are valid repo slugs but NOT valid
# bash variable identifiers, so skip promotion instead of triggering an invalid
# indirect expansion (#653 round-4 HIGH).
_promoted_repo_env() {
  local prefix_upper env_var_name
  [[ -n "$1" ]] || return 0
  prefix_upper="$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')"
  if [[ "$prefix_upper" =~ ^[A-Z_][A-Z0-9_]*$ ]]; then
    env_var_name="${prefix_upper}_REPO"
    printf '%s' "${!env_var_name-}"
  fi
}

# Walk up from $PWD to the nearest .hstack.yaml; print its promoted $<PREFIX>_REPO
# (so sibling worktrees share a socket, #649 follow-up MEDIUM round-2) or that
# directory. Prints nothing when there is none; exit 1 on an unparseable file.
_repo_from_hstack_yaml() {
  local probe="$PWD" prefix canonical
  while [[ -n "$probe" && "$probe" != "/" ]]; do
    if [[ -f "$probe/.hstack.yaml" ]]; then
      # NOTE: do NOT swallow python stderr -- an unreadable yaml or syntax
      # error must not let the daemon manager proceed with an empty prefix,
      # masking real config errors (#653 round-3 MEDIUM).
      if ! prefix="$(_hstack_yaml_prefix "$probe/.hstack.yaml")"; then
        echo "gh-cache-daemon: failed to parse $probe/.hstack.yaml for repo.env_var_prefix/slug" >&2
        return 1
      fi
      canonical="$(_promoted_repo_env "$prefix")"
      printf '%s' "${canonical:-$probe}"
      return 0
    fi
    probe="$(dirname "$probe")"
  done
}
