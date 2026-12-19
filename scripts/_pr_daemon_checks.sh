#!/usr/bin/env bash
# Sourceable helper for ``pr-daemon.sh``: the canonical CI check names, how
# a check's conclusion is resolved from ``gh pr view``'s rollup, the
# ``.hstack.yaml``-derived opt-out list, and the ok / terminal-failure
# predicates. Split out of the daemon to keep both files under the fleet
# size caps; behaviour is unchanged.
#
# Sourced (not exec'd) by ``pr-daemon.sh`` before it derives
# ``OWN_PR_DAEMON_OPTIONAL_CHECKS``, which ``_check_ok_or_optional`` reads.

# shellcheck shell=bash

# Canonical CI check names rendered by ``templates/ci/workflows/ci.yml.j2``.
# When the canonical CI job names change, this list MUST move with them —
# the daemon uses these strings to match against ``gh pr view``'s
# ``statusCheckRollup[].name`` (case-sensitive). hstack#102 traces the
# fallout of letting these drift: the daemon stayed in ``waiting_for_checks``
# indefinitely on a v0.4.x consumer because the legacy ``Quality checks``
# / ``Backend tests`` / ``CI Gate`` (capital G) names no longer matched
# what canonical CI emits.
#
# Each list entry is a check whose ``conclusion`` (or ``status`` while
# in-flight) the daemon evaluates. ``CHECK_QUALITY`` is the consolidated
# Python+frontend gate that replaced the split ``Quality checks`` /
# ``Backend tests`` jobs in v0.4.x.
# shellcheck disable=SC2034  # read by pr-daemon.sh, which sources this file
# ``quality`` is the name the static lane reports under the fast-platform rule
# (hstack#4228, default on since v0.14.23); the older name stays for repos with it off.
CHECK_QUALITY="quality|lint + typecheck + tests"
CHECK_SHELLCHECK="shellcheck safety hooks"
CHECK_GATE="CI gate"
# shellcheck disable=SC2034  # read by pr-daemon.sh, which sources this file
CHECK_REVIEW="Agent PR Review|agent-review"

# Resolve a check's conclusion/status by canonical name. Empty string
# when the check isn't present on the PR — could be "still booting"
# (will appear shortly) OR "disabled by consumer template config".
# The daemon can't tell those apart from the API alone, so by default
# every canonical check is mandatory; consumers that genuinely don't
# render a check declare it via ``OWN_PR_DAEMON_OPTIONAL_CHECKS``.
#
# ``name`` may be a pipe-separated list of acceptable names; the first
# rollup entry that matches any of them wins. This is how
# ``CHECK_REVIEW`` accepts both the workflow-dispatch label
# (``Agent PR Review``) and the ci.yml job name (``agent-review``)
# without the daemon hanging on consumers that emit the other one
# (hstack#613).
_resolve_check() {
  local json="$1" name="$2"
  printf '%s' "${json}" | jq -r --arg n "${name}" '
    ($n | split("|")) as $names
    | .statusCheckRollup[]?
    | select(.name as $n2 | $names | index($n2))
    | (.conclusion // .status // "")
  ' | tail -1
}

# Print the opt-out list implied by ``templates.ci`` in the given
# ``.hstack.yaml`` (empty unless ``ci: false``).
_hstack_yaml_ci_optional_checks() {
  local config_path="$1"
  # Look up the ``templates.ci:`` value. Naive but stable: scan for
  # the ``templates:`` block and the ``ci:`` line within it. Avoids
  # adding a YAML dependency to a shell script.
  local in_templates="" line value
  while IFS= read -r line; do
    if [[ -z "${in_templates}" ]]; then
      [[ "${line}" == "templates:" ]] && in_templates="1"
      continue
    fi
    # End of the templates block when we hit a non-indented line.
    if [[ -n "${line}" && "${line}" != [[:space:]]* ]]; then
      break
    fi
    if [[ "${line}" =~ ^[[:space:]]+ci:[[:space:]]*([A-Za-z]+) ]]; then
      value="${BASH_REMATCH[1]}"
      if [[ "${value}" == "false" ]]; then
        printf '%s,%s' "${CHECK_SHELLCHECK}" "${CHECK_GATE}"
      fi
      return 0
    fi
  done < "${config_path}"
  # Reached EOF without finding ``ci:``. Either the consumer omitted
  # the key (canonical default = enabled) or the file is malformed in
  # a way the regex didn't catch. Either way, return strict (no opt-
  # out) — explicit ``return 0`` so the implicit exit code from the
  # while-loop EOF doesn't leak.
  return 0
}

# Comma-separated list of canonical check names the consumer
# explicitly opts out of (e.g. QTP with ``templates.ci: false`` does
# not emit ``shellcheck safety hooks`` or ``CI gate``). The daemon
# treats a missing-AND-opted-out check as non-blocking; a missing
# check that's NOT opted out keeps the daemon in waiting_for_checks
# until the check appears (in-flight) or until the opt-out list
# changes (genuinely disabled).
#
# Default behaviour:
#   * If the operator presets ``OWN_PR_DAEMON_OPTIONAL_CHECKS`` in
#     the env, that value wins (manual override).
#   * Otherwise the daemon reads ``.hstack.yaml`` and auto-derives
#     the opt-out list from ``templates.ci``: when ``ci: false``,
#     the canonical CI workflow does not render so neither
#     ``shellcheck safety hooks`` nor ``CI gate`` will ever appear,
#     and both are auto-added to the opt-out list. ``Agent PR Review``
#     is never opt-out (every consumer ships it).
_derive_optional_checks_from_hstack_yaml() {
  # Locate the consumer's ``.hstack.yaml`` via ``git rev-parse``.
  # Surface the resolver's stderr instead of swallowing it — a
  # silent failure here makes CI-disabled consumers sit in
  # ``waiting_for_checks`` forever with no log signal about the
  # config-resolution miss. hstack#106d.
  local repo_root resolver_err
  resolver_err="$(mktemp 2>/dev/null || mktemp -t pr-daemon-resolver.XXXXXX)"
  if ! repo_root="$(git rev-parse --show-toplevel 2>"${resolver_err}")"; then
    echo "pr-daemon: cannot derive opt-out checks — 'git rev-parse --show-toplevel' failed:" >&2
    [[ -s "${resolver_err}" ]] && cat "${resolver_err}" >&2
    echo "pr-daemon: pre-set OWN_PR_DAEMON_OPTIONAL_CHECKS to opt out of canonical checks that won't be emitted on this consumer." >&2
    rm -f "${resolver_err}"
    return 0
  fi
  rm -f "${resolver_err}"

  local config_path="${repo_root}/.hstack.yaml"
  if [[ ! -f "${config_path}" ]]; then
    # No .hstack.yaml is legitimate (e.g. running pr-daemon.sh in a
    # non-hstack repo for ad-hoc PR monitoring). Stay silent.
    return 0
  fi

  _hstack_yaml_ci_optional_checks "${config_path}"
}

# Returns 0 if ``$value`` (= a check's resolved conclusion/status) is
# acceptable for ready_to_merge. Accepts:
#   * SUCCESS — explicit green.
#   * NEUTRAL / SKIPPED / STALE — GitHub's non-blocking terminal
#     conclusions (``_check_terminal_failure`` documents these as
#     non-blocking and branch protection treats them the same way).
#     Without accepting them here, a PR that produces e.g. a SKIPPED
#     conclusion for ``quality`` leaves the daemon in ``waiting_for_
#     checks`` forever — not blocked by ``ci_failed`` (non-terminal)
#     and not cleared for merge (not SUCCESS). hstack#106g — surfaced
#     by QTP PR #1534's agent-review on the v0.4.17 sync.
#   * Empty — check is not present on the PR. Passes only when
#     ``$name`` appears in ``OWN_PR_DAEMON_OPTIONAL_CHECKS`` (explicit
#     opt-out). Otherwise the daemon keeps polling.
# Anything else (FAILURE, in-flight non-success status, missing but
# not opted out) blocks.
_check_ok_or_optional() {
  local value="$1" name="$2"
  case "${value}" in
    SUCCESS|NEUTRAL|SKIPPED|STALE) return 0 ;;
  esac
  if [[ -n "${value}" ]]; then
    return 1
  fi
  # ``name`` may list alternatives (``a|b``); opting out of any one of them counts (hstack#4243).
  local alt alts
  IFS='|' read -r -a alts <<< "${name}"
  for alt in "${alts[@]}"; do
    case ",${OWN_PR_DAEMON_OPTIONAL_CHECKS}," in
      *,"${alt}",*) return 0 ;;
    esac
  done
  return 1
}

# Returns 0 if ``$value`` is a terminal non-SUCCESS conclusion that
# the daemon should treat as ci_failed. GitHub's check ``conclusion``
# field reports any of FAILURE / CANCELLED / TIMED_OUT / ACTION_REQUIRED
# / STARTUP_FAILURE / NEUTRAL / SKIPPED / STALE / SUCCESS. Of these,
# SUCCESS is green, NEUTRAL/SKIPPED/STALE are non-blocking, and the
# rest are terminal failures the daemon should surface immediately
# instead of waiting for them to flip — they never will. An empty
# value (= ``status`` in-progress / queued, no conclusion yet) is
# NOT terminal; the daemon should keep polling. hstack#106f.
_check_terminal_failure() {
  local value="$1"
  case "${value}" in
    FAILURE|CANCELLED|TIMED_OUT|ACTION_REQUIRED|STARTUP_FAILURE)
      return 0 ;;
    *)
      return 1 ;;
  esac
}
