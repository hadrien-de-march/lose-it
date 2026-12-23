#!/usr/bin/env bash
# Sourceable helper for ``hstack-dashboard.sh``: renders the launchd plist
# (XML escaping, the opt-in CI-fleet env passthrough, the plist body) and
# names which CI-fleet vars got baked in. Split out of the installer to keep
# both files under the fleet size caps; behaviour is unchanged.
#
# Sourced (not exec'd) by ``hstack-dashboard.sh`` after it defines ``_log``,
# ``_LABEL``, ``_PORT`` and ``_LOG_DIR``, which these functions read.

# shellcheck shell=bash

_xml_escape() {
  # sed avoids Bash 5.2+ patsub_replacement where & in replacements expands to matched text.
  printf '%s' "$1" \
    | sed -e 's/&/\&amp;/g' \
          -e 's/</\&lt;/g' \
          -e 's/>/\&gt;/g' \
          -e 's/"/\&quot;/g' \
          -e "s/'/\&apos;/g"
}

# The CI-fleet section (hstack#1409) is opt-IN and every value is
# consumer-specific, so the canonical installer bakes in none of them: it
# forwards these vars from the operator's install-time environment into the
# plist. launchd does NOT inherit the invoking shell's environment, so a var
# that never reaches the plist can never reach the service — without this
# passthrough the section is unreachable through the supported install path.
# Absent vars emit nothing, so a plain ``install`` is byte-identical to the
# pre-hstack#1409 plist and the section stays off.
_CI_PASSTHROUGH_ENV=(
  HSTACK_DASHBOARD_CI
  HSTACK_DASHBOARD_CI_REPOS
  HSTACK_DASHBOARD_CI_REFRESH_S
)

# Emit the ``<key>/<string>`` pairs for whichever CI vars are set, already
# XML-escaped and indented to sit inside EnvironmentVariables. Empty output
# when none are set.
_ci_env_xml() {
  local name value
  for name in "${_CI_PASSTHROUGH_ENV[@]}"; do
    # Indirect expansion (bash 3.2-safe): read the var named by $name.
    eval "value=\${$name:-}"
    [[ -n "$value" ]] || continue
    printf '    <key>%s</key><string>%s</string>\n' \
      "$(_xml_escape "$name")" "$(_xml_escape "$value")"
  done
}

# The plist up to and including EnvironmentVariables. Args (all already
# XML-escaped): label, python, port, HOME, HSTACK_REPO, and the CI-fleet env
# block (empty, or newline-prefixed key/string pairs).
_plist_program_xml() {
  local label_escaped="$1" py_escaped="$2" port_escaped="$3"
  local home_escaped="$4" repo_escaped="$5" ci_env_xml="$6"
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label_escaped</string>
  <key>ProgramArguments</key>
  <array>
    <string>$py_escaped</string>
    <string>-m</string><string>hstack.dashboard</string>
    <string>--port</string><string>$port_escaped</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>$home_escaped</string>
    <key>PATH</key><string>$repo_escaped/.safety-hooks/gh-only:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONPATH</key><string>$repo_escaped/src</string>
    <key>HSTACK_REPO</key><string>$repo_escaped</string>$ci_env_xml
EOF
}

# The rest of the plist: lifecycle keys and the log paths. Arg: the
# XML-escaped log directory.
_plist_lifecycle_xml() {
  local log_dir_escaped="$1"
  cat <<EOF
  </dict>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>RunAtLoad</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$log_dir_escaped/dashboard-launchd.out</string>
  <key>StandardErrorPath</key><string>$log_dir_escaped/dashboard-launchd.err</string>
</dict>
</plist>
EOF
}

# Emit the launchd plist content to stdout.
_render_plist() {
  local py="$1"
  local label_escaped port_escaped home_escaped repo_escaped py_escaped log_dir_escaped
  local ci_env_xml
  label_escaped="$(_xml_escape "$_LABEL")"
  port_escaped="$(_xml_escape "$_PORT")"
  home_escaped="$(_xml_escape "$HOME")"
  repo_escaped="$(_xml_escape "$HSTACK_REPO")"
  py_escaped="$(_xml_escape "$py")"
  log_dir_escaped="$(_xml_escape "$_LOG_DIR")"
  ci_env_xml="$(_ci_env_xml)"
  # Keep the dict tight when no CI var is set: no blank line, no trailing
  # newline artefact from the command substitution.
  [[ -z "$ci_env_xml" ]] || ci_env_xml=$'\n'"$ci_env_xml"
  _plist_program_xml "$label_escaped" "$py_escaped" "$port_escaped" \
    "$home_escaped" "$repo_escaped" "$ci_env_xml"
  _plist_lifecycle_xml "$log_dir_escaped"
}

# Name what got baked in: a plist is invisible state, and a silently
# forwarded (or silently absent) fleet config is exactly what makes an empty
# CI Fleet section hard to debug later.
_log_ci_passthrough() {
  local name value found=""
  for name in "${_CI_PASSTHROUGH_ENV[@]}"; do
    eval "value=\${$name:-}"
    [[ -n "$value" ]] && found+="${found:+, }$name"
  done
  if [[ -n "$found" ]]; then
    _log "forwarding CI-fleet env into the plist: $found"
  else
    _log "no CI-fleet env set (${_CI_PASSTHROUGH_ENV[*]} unset) — the CI \
Fleet section will stay off. Set them before ``install`` to enable it."
  fi
}
