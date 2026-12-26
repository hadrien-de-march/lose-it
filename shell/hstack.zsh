# >>> hstack managed block >>>
# Do not edit by hand; run `hstack shell-install` to update.
# Exports hstack-managed repo paths for the current repo plus the shared hstack checkout.
# This file is rendered by `hstack sync`; `hstack shell-install` uses `shell/hstack.zsh`.

: "${HSTACK_MANAGED_ROOT:=$HOME/.hstack}"
: "${HSTACK_REPO:=$HSTACK_MANAGED_ROOT/repos/hstack}"

export HSTACK_REPO
export HSTACK_ZIPS="$HSTACK_MANAGED_ROOT/zips/hstack"


export LOSEIT_REPO="/Users/hadriendemarch/VibeCode/LoseIt/loseit_repo"
export LOSEIT_ZIPS="$HSTACK_MANAGED_ROOT/zips/loseit"


# Prepend each repo's ``.safety-hooks/bin`` to PATH so the destructive-
# command wrappers (``git reset --hard``, ``git push --force`` to main,
# ``rm -rf /``, ``sudo``, etc.) intercept calls regardless of whether
# the shell is interactive or non-interactive (hstack#477). Subagent
# ``bash -c`` invocations inherit PATH from this parent shell, so the
# wrappers fire there too. Without this prepend the safety hooks were
# only loaded by the explicit ``source scripts/activate-safety-hooks.sh``
# step, which agents and non-interactive contexts skip — leaving the
# ``Forbidden Destructive Commands`` rules in CLAUDE.md aspirational
# rather than enforced for tool-issued commands.
#
# Order matters: each wrapper delegates to the real binary by iterating
# PATH and SKIPPING every ``.safety-hooks/bin`` entry (see
# ``templates/safety-hooks/bin/git.j2:30-38``), so wrappers do NOT
# cascade — only the FIRST (leftmost) wrapper on PATH actually checks,
# the rest are bypassed. Each wrapper is templated with one
# ``<PREFIX>_REPO`` / ``<PREFIX>_ALLOW_DANGEROUS`` pair, so the only
# wrapper that can correctly enforce ``cwd == protected_repo`` and
# honor the consumer's ``<PREFIX>_ALLOW_DANGEROUS`` bypass is the
# wrapper for THAT repo. We therefore prepend in
# least-specific-first → most-specific-last order so the most-specific
# (current consumer repo) ends up leftmost on PATH and wins:
#   1. HSTACK first  → PATH = HSTACK:orig
#   2. peers next    → PATH = peerN:...:peer1:HSTACK:orig
#   3. current last  → PATH = current:peerN:...:peer1:HSTACK:orig
# Universal blocks (``reset --hard``, ``push --force`` to main, ``rm
# -rf /``, ``sudo``) fire regardless of which wrapper runs because the
# checks don't depend on the wrapper's prefix; only branch-changing-
# inside-protected-repo and the ``<PREFIX>_ALLOW_DANGEROUS`` bypass
# are prefix-scoped, and those want the current-repo wrapper. (HIGH
# review finding on hstack#478.)
#
# Move each wrapper ahead of real binaries even when it is inherited later in
# PATH. Remove only exact copies of that wrapper; preserve other entries.
_hstack_prepend_safety_path() {
  local wanted="$1" entry remaining="" rest="${PATH}:" retained=0
  while [[ "$rest" == *:* ]]; do
    entry="${rest%%:*}"
    rest="${rest#*:}"
    if [[ "$entry" != "$wanted" ]]; then
      remaining="${remaining}${entry}:"
      retained=1
    fi
  done
  export PATH="$wanted"
  if [[ "$retained" == 1 ]]; then
    export PATH="${wanted}:${remaining%:}"
  fi
}
_hstack_prepend_safety_path "${HSTACK_REPO}/.safety-hooks/bin"


_hstack_prepend_safety_path "/Users/hadriendemarch/VibeCode/LoseIt/loseit_repo/.safety-hooks/bin"

unset -f _hstack_prepend_safety_path
# `claude` typed at a terminal tab's own shell becomes the tab's process (DECIDED on #6030, 2026-12-09, "exec by
# default"): the agent room types a late Telegram answer into a Claude dialog only when the tab runs `exec claude`
# with no shell left in it (a managed launch), so the tab closes when claude exits, like the Codex and Grok tabs.
# Only an interactive zsh defines the function, so scripts, `zsh -c` and Claude Code's own Bash tool see the plain
# command. It execs only when this shell's parent is `login`, the process Terminal and iTerm start for a tab:
# SHLVL is no test, since tmux, IDE terminals and `exec zsh` all move it, and a nested shell, a tmux pane or an
# IDE terminal (whose parent is a shell, tmux or the editor) keeps its shell. `command claude` still resolves the
# .safety-hooks/bin wrapper first, which execs the real CLI, so the wrappers apply either way.
# A missing real CLI (the .safety-hooks/bin wrapper alone is not one) never execs (an exec that fails would close the tab). Opt out with HSTACK_CLAUDE_EXEC=0.
# A call that only prints (--version, -v, --help, -h) is no session: exec would close the tab on its answer.
if [[ -n "${ZSH_VERSION:-}" && -o interactive ]]; then
  _hstack_claude_tab_shell() {
    local parent
    parent="$(command ps -o comm= -p "$PPID")" || return 1
    parent="${parent//[[:space:]]/}"
    parent="${parent##*/}"
    [[ "${parent#-}" == login ]]
  }
  _hstack_real_claude_exists() {
    local dir
    for dir in "${path[@]}"; do
      [[ "$dir" == */.safety-hooks/bin || "$dir" == */.safety-hooks/bin/ ]] && continue
      [[ -x "$dir/claude" && -f "$dir/claude" ]] && return 0
    done
    return 1
  }
  claude() {
    case "${1:-}" in
      --version|-v|--help|-h) command claude "$@"; return $? ;;
    esac
    if [[ "${HSTACK_CLAUDE_EXEC:-1}" != 0 ]] && _hstack_real_claude_exists && _hstack_claude_tab_shell; then
      exec command claude "$@"
    fi
    command claude "$@"
  }
fi
# <<< hstack managed block <<<
