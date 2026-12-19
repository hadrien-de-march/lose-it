# shellcheck shell=bash
# ci-janitor-sweeps.sh, the shared-read part (hstack#4342; the 15 numbered parts keep their numbers): sweep 2's
# "head covered" answer from one shared run listing per tick, instead of one paginated REST probe per open PR head.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in that
# shell: same variables, options and traps. Not executable on its own.
#
# Every consumer shares one 5,000/h REST bucket per account, and sweep 2 used to spend most of its calls proving
# "nothing to do". scripts/ci_janitor_shared_read.py decides, from the first pages of the CI workflow's
# pull_request runs (newest first, read once), which open PR heads the per-head probe would count as covered.
# Those heads skip the probe and are named in the tick log. It only ever PROVES coverage: a head it cannot prove
# (absent from the listing, only cancelled runs, an unreadable run, a run reaped this tick) is named and takes the
# probe exactly as before, and no cancel, rerun or dispatch decision is ever made from the listing.
# CI_JANITOR_SHARED_READ=off restores the per-head probe for every head.
#
# One page of 100 runs is the default because a page costs one REST call, the same as one probe: a further page
# pays for itself only when it proves two more heads covered. Measured on hstack's own board, a second page
# proved none. CI_JANITOR_SHARED_RUN_PAGES raises it for a board of many open PRs.

#: Space-delimited PR numbers sweep 2 may skip this tick (empty = probe every head).
janitor_shared_covered_prs=" "

# janitor_shared_read_enabled — 0 when CI_JANITOR_SHARED_READ is on (the default), 1 when off. A value that is
# neither is said loudly and reads as off: the direction that keeps today's probe for every head.
janitor_shared_read_enabled() {
  case "${CI_JANITOR_SHARED_READ:-on}" in
    on) return 0 ;;
    off)
      echo "ci-janitor: shared read: OFF (CI_JANITOR_SHARED_READ=off) — every open head takes its head-run probe"
      return 1 ;;
    *)
      printf 'ci-janitor: CI_JANITOR_SHARED_READ=%q is neither on nor off — the shared read is OFF this tick and every open head takes its head-run probe\n' \
        "${CI_JANITOR_SHARED_READ}" >&2
      return 1 ;;
  esac
}

# janitor_shared_run_pages <max pages> — up to <max> newest-first pages of the CI workflow's pull_request runs,
# each projected to the fields the coverage answer reads, one JSON value per page on stdout. Stops after a short
# page (the listing is exhausted). Returns 1 on ANY failed page; the caller then uses none of them.
janitor_shared_run_pages() {
  local max="$1" page out count
  for (( page = 1; page <= max; page++ )); do
    out="$(gh api "repos/${REPO}/actions/workflows/ci.yml/runs?event=pull_request&per_page=100&page=${page}" \
      --jq '{n: (.workflow_runs | length), runs: [.workflow_runs[] | {id, path: (.path // ""), event, status, conclusion, head_sha, head_branch: (.head_branch // ""), head_repo: (.head_repository.full_name // ""), prs: [.pull_requests[]?.number]}]}' \
      2>"${probe_err}")" || return 1
    printf '%s\n' "${out}"
    count="$(jq -r '.n' <<< "${out}" 2>"${probe_err}")" || return 1
    [[ "${count}" == "100" ]] || return 0
  done
}

# janitor_shared_read_verdicts <open-PR rows> — the module's `covered|probe <pr> <detail>` line for every row, on
# stdout. Returns 1 (and says why on stderr) when the listing is unreadable or unusable.
janitor_shared_read_verdicts() {
  local rows="$1" max pages rows_file verdicts rc=0
  max="$(positive_int_or_default CI_JANITOR_SHARED_RUN_PAGES "${CI_JANITOR_SHARED_RUN_PAGES:-1}" 1)"
  if (( max > 10 )); then
    echo "ci-janitor: CI_JANITOR_SHARED_RUN_PAGES=${max} is over the cap of 10; reading 1" >&2
    max=1
  fi
  if ! pages="$(janitor_shared_run_pages "${max}")"; then
    printf 'ci-janitor: shared read: the CI pull_request run listing is unavailable (%s) — every open head takes its head-run probe this tick\n' \
      "$(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
  rows_file="$(mktemp)"
  printf '%s\n' "${rows}" > "${rows_file}"
  verdicts="$(printf '%s' "${pages}" | python3 "${SWEEPS_DIR}/ci_janitor_shared_read.py" covered-heads \
    --per-page 100 --rows-file "${rows_file}" --exclude-runs "${janitor_cancelled_ids}" 2>"${probe_err}")" || rc=$?
  rm -f "${rows_file}"
  if (( rc != 0 )); then
    printf 'ci-janitor: shared read: the run listing is UNUSABLE (%s) — every open head takes its head-run probe this tick\n' \
      "$(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
  printf '%s\n' "${verdicts}"
}

# janitor_shared_read_pass <open-PR rows> — fill janitor_shared_covered_prs for this tick and name every head's
# outcome in the tick log: proven covered (skips its probe) or taking the probe, with the reason.
janitor_shared_read_pass() {
  local rows="$1" verdicts verdict pr detail sha_of
  janitor_shared_covered_prs=" "
  janitor_shared_read_enabled && [[ -n "${rows}" ]] || return 0
  verdicts="$(janitor_shared_read_verdicts "${rows}")" || return 0
  while read -r verdict pr detail; do
    [[ -n "${verdict}" ]] || continue
    sha_of="$(awk -v n="${pr}" '$1 == n { print substr($2, 1, 9) }' <<< "${rows}")"
    case "${verdict}" in
      covered)
        janitor_shared_covered_prs+="${pr} "
        echo "ci-janitor: shared read: PR #${pr} head ${sha_of} proven covered by CI run ${detail} — no head-run probe" ;;
      probe) echo "ci-janitor: shared read: PR #${pr} head ${sha_of} takes the head-run probe — ${detail}" ;;
      *) printf 'ci-janitor: shared read: unexpected verdict %q for PR #%s — it takes the head-run probe\n' "${verdict}" "${pr}" >&2 ;;
    esac
  done <<< "${verdicts}"
}

# janitor_shared_pr_is_covered <pr number> — 0 when the shared read proved this PR's head covered this tick.
janitor_shared_pr_is_covered() {
  [[ "${janitor_shared_covered_prs}" == *" $1 "* ]]
}
