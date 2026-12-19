#!/usr/bin/env bash

set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash scripts/codex-summon-daemon.sh [pr-number-or-url[,pr-number-or-url...]] [more refs ...] [--all-open] [--multi-agent] [-- extra instructions]
       bash scripts/codex-summon-daemon.sh 1471,1469
       bash scripts/codex-summon-daemon.sh 1471 1469
       printf '%s\n' 1471,1469 | bash scripts/codex-summon-daemon.sh

Summons the own-pr daemon for the provided PR refs by forwarding to:
  bash scripts/codex-own-pr-daemon.sh start ...

Refs may be separated by spaces, commas, or pasted from stdin. Daemon flags such
as `--all-open` and `--multi-agent` pass through to the Codex daemon. Use `--`
to pass extra instructions through to the daemon unchanged.
EOF
}

require_command() {
  local cmd="$1"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Missing required command: $cmd" >&2
    exit 2
  fi
}

repo_env_prefix_for_repo() {
  local repo_root="$1"

  if [[ -f "$repo_root/.hstack.yaml" ]]; then
    awk '
      /^repo:[[:space:]]*$/ { in_repo=1; next }
      in_repo && /^[^[:space:]]/ { exit }
      in_repo && /^[[:space:]]+env_var_prefix:[[:space:]]*/ {
        line=$0
        sub(/^[[:space:]]+env_var_prefix:[[:space:]]*/, "", line)
        gsub(/[[:space:]]+$/, "", line)
        gsub(/^["'"'"']|["'"'"']$/, "", line)
        print line
        exit
      }
    ' "$repo_root/.hstack.yaml"
  fi
}

repo_slug_for_repo() {
  local repo_root="$1"
  local raw

  raw="$(basename "$repo_root")"
  if [[ -f "$repo_root/.hstack.yaml" ]]; then
    raw="$(
      awk '
        /^repo:[[:space:]]*$/ { in_repo=1; next }
        in_repo && /^[^[:space:]]/ { exit }
        in_repo && /^[[:space:]]+slug:[[:space:]]*/ {
          line=$0
          sub(/^[[:space:]]+slug:[[:space:]]*/, "", line)
          gsub(/[[:space:]]+$/, "", line)
          gsub(/^["'"'"']|["'"'"']$/, "", line)
          print line
          exit
        }
      ' "$repo_root/.hstack.yaml"
    )"
    raw="${raw:-$(basename "$repo_root")}"
  fi

  raw="$(printf '%s' "$raw" | sed -E 's/[^A-Za-z0-9._-]+/-/g; s/^-+//; s/-+$//')"
  printf '%s\n' "${raw:-$(basename "$repo_root")}"
}

env_value() {
  local name="$1"
  printf '%s\n' "${!name:-}"
}

collect_ref_tokens() {
  local token chunk
  for token in "$@"; do
    token="${token//$'\r'/}"
    token="${token//,/ }"
    for chunk in $token; do
      [[ -n "$chunk" ]] || continue
      printf '%s\n' "$chunk"
    done
  done
}

if [[ "${1:-}" =~ ^(-h|--help)$ ]]; then
  usage
  exit 0
fi

require_command git

repo_root="$(git rev-parse --show-toplevel)"
daemon_script="$repo_root/scripts/codex-own-pr-daemon.sh"
repo_env_prefix="$(repo_env_prefix_for_repo "$repo_root")"
repo_env_prefix="${repo_env_prefix:-HSTACK}"
repo_slug="$(repo_slug_for_repo "$repo_root")"
# hstack sync replaces this default from the validated RepoIdentity. The
# canonical hstack checkout is a symlink to this template and safely uses slug.
repo_worktree_dir="loseit" # hstack-sync: validated repo.worktree_dir

# Codex-owned PR loops must not inherit stale Claude worktree pools from a
# long-lived shell. Respect an explicit non-Claude override, otherwise default
# Codex daemon children to the repo-scoped Codex pool.
codex_worktree_root_var="${repo_env_prefix}_CODEX_WORKTREE_ROOT"
worktree_root_var="${repo_env_prefix}_WORKTREE_ROOT"
default_codex_worktree_root="$(env_value "$codex_worktree_root_var")"
default_codex_worktree_root="${default_codex_worktree_root:-$HOME/CodexWorktrees/$repo_worktree_dir}"
current_worktree_root="$(env_value "$worktree_root_var")"
case "$current_worktree_root" in
  ""|*"ClaudeWorktrees"*)
    export "$worktree_root_var=$default_codex_worktree_root"
    ;;
esac

if [[ ! -f "$daemon_script" ]]; then
  echo "Missing own-pr daemon script: $daemon_script" >&2
  exit 2
fi

refs=()
extra_args=()
mode="refs"

for arg in "$@"; do
  if [[ "$arg" == "--" ]]; then
    mode="extra"
    continue
  fi
  if [[ "$mode" == "refs" ]]; then
    refs+=("$arg")
  else
    extra_args+=("$arg")
  fi
done

normalized_refs=()
while IFS= read -r ref; do
  [[ -n "$ref" ]] || continue
  normalized_refs+=("$ref")
done < <(collect_ref_tokens "${refs[@]}")

if [[ ! -t 0 ]]; then
  while IFS= read -r token; do
    while IFS= read -r ref; do
      [[ -n "$ref" ]] || continue
      normalized_refs+=("$ref")
    done < <(collect_ref_tokens "$token")
  done
fi

if [[ ${#normalized_refs[@]} -eq 0 && ${#extra_args[@]} -eq 0 ]]; then
  usage >&2
  exit 2
fi

if [[ ${#extra_args[@]} -gt 0 ]]; then
  exec bash "$daemon_script" start "${normalized_refs[@]}" -- "${extra_args[@]}"
fi

exec bash "$daemon_script" start "${normalized_refs[@]}"
