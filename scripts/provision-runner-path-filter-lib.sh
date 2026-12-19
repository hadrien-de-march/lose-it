# shellcheck shell=bash
# Sourced by provision-runner-host.sh. Drops other repositories' safety-hook wrappers from the PATH a runner is
# provisioned with (hstack#3446).
#
# The runner's PATH is read from the operator's login shell, and a fleet operator's profile puts every repo's
# ``.safety-hooks/bin`` on it. A runner given that PATH ran ``git`` for ``actions/checkout`` through another
# repository's guard wrapper (ToDoVibeManager, hstack#3376). A job that needs its own repository's hooks puts them
# on PATH itself, so the runner-level PATH carries none. Each entry dropped is named on stderr, never dropped
# silently.

# drop_safety_hook_dirs PATH -- print PATH without its */.safety-hooks/bin entries, order otherwise kept.
drop_safety_hook_dirs() {
  local entry
  local -a parts=() kept=()
  IFS=: read -r -a parts <<< "$1"
  for entry in ${parts[@]+"${parts[@]}"}; do
    case "$entry" in
      */.safety-hooks/bin | */.safety-hooks/bin/)
        note "dropped ${entry} from the runner PATH: it holds another repository's safety-hook wrappers (hstack#3446)" >&2
        ;;
      *) kept+=("$entry") ;;
    esac
  done
  local IFS=:
  printf '%s' "${kept[*]+"${kept[*]}"}"
}
