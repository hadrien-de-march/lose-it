# shellcheck shell=bash
# ci-janitor-sweeps.sh part: the checks split out of the gh mutation guard (size cap, #1489).
# Sourced by ci-janitor-sweeps.sh before its other parts; it runs in that shell. Not executable on its own.

# Keep the mutation guard and diagnostic ledger around every listing. Only the
# transport changes: individual plain GETs can use the quota wrapper's ETags.
# Split out of gh for the size cap (#1489) and called in place, so it runs in gh's scope.
# A count race the adapter explains and accepts is also appended to count-race-settled.log in the state directory:
# the sweep discards the stderr of a listing that succeeds, so the end-of-tick gate prints that file instead.
_gh_listing_transport() {
  local item
  if [[ "${1:-}" == api && "${api_method}" == GET ]]; then
    for item in "$@"; do
      if [[ "${item}" =~ ^repos/[^/]+/[^/]+/actions/(runs|runs/[0-9]+/jobs)(\?|$) ]]; then
        HSTACK_GH_CALLER="${HSTACK_GH_CALLER:-ci-janitor-sweeps.sh}" \
          HSTACK_LISTING_SETTLED_LOG="${JANITOR_STATE_DIR:+${JANITOR_STATE_DIR}/count-race-settled.log}" \
          python3 "${SWEEPS_DIR}/gh_actions_listing.py" "$@"
        return
      fi
    done
  fi
  command gh "$@"
}

# Refuse GraphQL, any pull/issue write but creating a comment, pr/issue close or reopen, and every command
# outside api / run rerun
# Split out of gh for the size cap (#1489) and called in place, so it runs in gh's scope.
_gh_refuse_forbidden_call() {
  if [[ "${graphql_seen}" -eq 1 ]]; then
    echo "ci-janitor: FATAL: GraphQL is forbidden in the janitor process; use a reviewed REST read or Actions endpoint" >&2
    { __r__gh_refuse_forbidden_call=97; return 0; }
  fi
  if [[ "${pr_endpoint}" -eq 1 && ( "${api_method}" != "GET" || "${api_body}" -eq 1 ) ]]; then
    echo "ci-janitor: FATAL: mutating pull/issue API request is forbidden (${api_method}, body=${api_body}); rerun the existing Actions run instead" >&2
    { __r__gh_refuse_forbidden_call=97; return 0; }
  fi
  # THE ONE CARVE-OUT: CREATING a comment on `issues/<n>/comments`, which the
  # futile-rerun notice needs — a diagnosis that reaches only a host log reaches
  # nobody. A comment changes neither PR state nor head, which is the property
  # this wrapper protects. POST only (explicit, or the implicit POST a body
  # makes): editing or deleting a comment, and every other pull/issue write,
  # stay refused.
  if [[ "${comment_endpoint}" -eq 1 && "${api_method}" != "POST" && "${api_method}" != "GET" ]]; then
    echo "ci-janitor: FATAL: only CREATING a PR comment is permitted (${api_method}, body=${api_body}); edits and deletions are forbidden" >&2
    { __r__gh_refuse_forbidden_call=97; return 0; }
  fi
  if [[ "${joined}" =~ [[:space:]](pr|issue)[[:space:]] ]] && \
      [[ "${joined}" =~ [[:space:]](close|reopen)([[:space:]]|$) ]]; then
    echo "ci-janitor: FATAL: gh pr/issue lifecycle mutation is forbidden; rerun the existing Actions run instead" >&2
    { __r__gh_refuse_forbidden_call=97; return 0; }
  fi
  _gh_refuse_outside_allowlist "$@"
  [[ -z "$__r__gh_refuse_forbidden_call" ]] || return 0
  return 0
}

# Allow only the two gh command families the janitor needs (api, run rerun), so an alias that expands to pr
# close never reaches gh
# Split out of _gh_refuse_forbidden_call for the size cap (#1489) and called in place, so it runs in
# _gh_refuse_forbidden_call's scope.
_gh_refuse_outside_allowlist() {
  # Avoid alias/config bypasses by allowing only the two gh command families
  # this process actually needs. In particular, an operator-defined alias that
  # expands to `pr close` never reaches the real binary.
  if [[ "${1:-}" != "api" ]]; then
    if [[ "${1:-}" != "run" || "${2:-}" != "rerun" ]]; then
      echo "ci-janitor: FATAL: gh command forbidden outside the janitor allowlist (api, run rerun)" >&2
      { __r__gh_refuse_forbidden_call=97; return 0; }
    fi
  fi
  return 0
}

# Classify one argument of a gh call (API method, body, GraphQL, pull/issue or comment endpoint) and refuse a
# pull-request state change outright
# Split out of gh for the size cap (#1489) and called in place, so it runs in gh's scope (one iteration of its
# loop).
_gh_scan_arg() {
  joined+="${arg} "
  if [[ "${expect_method}" -eq 1 ]]; then
    api_method="$(printf '%s' "${arg}" | tr '[:lower:]' '[:upper:]')"
    expect_method=0
    return 0
  fi
  _gh_note_api_option
  # Match pull/issue as complete endpoint path SEGMENTS. A repository may
  # legally begin with "pulls" or "issues" (for example issues-tools), so a
  # broad wildcard over the whole repos/... path misclassifies its Actions
  # endpoints whenever a GET carries -f query parameters.
  api_path="${arg#https://api.github.com/}"
  if [[ "${api_seen}" -eq 1 && "${api_path}" =~ ^repos/[^/]+/[^/]+/issues/[0-9]+/comments$ ]]; then
    comment_endpoint=1
  elif [[ "${api_seen}" -eq 1 &&
        "${api_path}" =~ ^repos/[^/]+/[^/]+/(pulls|issues)(/|\?|$) ]]; then
    pr_endpoint=1
  fi
  case "${arg}" in
    state=open|state=closed|state:=open|state:=closed|\
    -fstate=open|-fstate=closed|-Fstate=open|-Fstate=closed|\
    --field=state=open|--field=state=closed|\
    --raw-field=state=open|--raw-field=state=closed)
      echo "ci-janitor: FATAL: pull-request lifecycle mutation is forbidden (${arg}); rerun the existing Actions run instead" >&2
      { __r__gh_scan_arg=97; return 0; }
      ;;
  esac
  return 0
}

# Note what an API option says: the HTTP method, a request body, a GraphQL endpoint
# Split out of _gh_scan_arg for the size cap (#1489) and called in place, so it runs in _gh_scan_arg's scope.
_gh_note_api_option() {
  case "${arg}" in
    api)
      api_seen=1
      ;;
    -X|--method)
      [[ "${api_seen}" -eq 1 ]] && expect_method=1
      ;;
    -X*)
      if [[ "${api_seen}" -eq 1 ]]; then
        api_method="$(printf '%s' "${arg#-X}" | tr '[:lower:]' '[:upper:]')"
      fi
      ;;
    --method=*)
      if [[ "${api_seen}" -eq 1 ]]; then
        api_method="$(printf '%s' "${arg#--method=}" | tr '[:lower:]' '[:upper:]')"
      fi
      ;;
    graphql|https://api.github.com/graphql|https://api.github.com/graphql\?*)
      [[ "${api_seen}" -eq 1 ]] && graphql_seen=1
      ;;
    -f|-F|--field|--raw-field|--input|-f*|-F*|--field=*|--raw-field=*|--input=*)
      [[ "${api_seen}" -eq 1 ]] && api_body=1
      ;;
  esac
  return 0
}

# janitor_list_lines <api path carrying per_page=N> <jq emitting ONE line per listed item> — the listing's lines.
# One plain GET first: --paginate keeps a read out of the gh quota wrapper's ETag cache, so sweep 1 paid for the
# open-PR list on every tick even when no PR had changed (~240 user-token REST calls a day on hstack's own janitor,
# measured 2026-12-09), while a plain GET is replayed with its ETag and an unchanged list costs a 304 GitHub does
# not count. A page that came back FULL may have a next one, so the listing is then read again with --paginate:
# a board of more than one page is still read completely. The poll floor is off for that GET: the wrapper would else
# answer a repeat within its window (60 s by default) from its cache, with the PR heads of the sweep before. Returns gh's code on a failed read, 64 on a bad path.
janitor_list_lines() {
  local path="$1" jq_expr="$2" out rows=0
  if [[ ! "${path}" =~ [?\&]per_page=([0-9]+)(\&|$) ]]; then
    echo "janitor_list_lines: ${path} carries no per_page=N, so a full page cannot be told from a last one" >&2
    return 64
  fi
  local per_page="${BASH_REMATCH[1]}"
  out="$(HSTACK_GH_POLL_FLOOR_SECONDS=0 gh api "${path}" --jq "${jq_expr}")" || return $?
  [[ -z "${out}" ]] || rows="$(printf '%s\n' "${out}" | wc -l)"
  if (( rows < per_page )); then
    [[ -z "${out}" ]] || printf '%s\n' "${out}"
    return 0
  fi
  gh api "${path}" --paginate --jq "${jq_expr}"
}

# GitHub reworded the 409 for a run that is not queued ("has not yet queued", now "has not been
# queued yet"). Every janitor site matches either wording through this one pattern.
JANITOR_NOT_QUEUED_PATTERN='has not (yet queued|been queued yet)'
