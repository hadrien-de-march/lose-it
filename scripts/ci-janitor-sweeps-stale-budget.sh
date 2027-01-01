# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 5 of 15: per-workflow job stale budgets derived from the workflow revision that ran.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

summarize_cancelled_pr_runs() {
  local branch="$1" pr_number="$2" head_sha="$3" pr_head_repo="$4"
  jq -r --arg branch "${branch}" --arg head "${head_sha}" \
    --arg repo "${pr_head_repo}" --argjson pr "${pr_number}" '
    [.[].workflow_runs[]
      | (.pull_requests // []) as $prs
      | select((((.path // "") | split("@")[0]) == ".github/workflows/ci.yml") and .conclusion=="cancelled"
          and .event=="pull_request"
          and .head_branch==$branch
          and (any($prs[]?; .number==$pr)
              or (($prs|length)==0 and .head_sha==$head
                  and ((.head_repository.full_name // "")|ascii_downcase)==($repo|ascii_downcase))))]
    | if length == 0 then "0||||complete"
      else (length as $cancelled_rows
        | max_by(.updated_at) as $latest
        | any(.[]; (.run_attempt // 1) > 1) as $opaque_attempt_history
        | "\($cancelled_rows)|\($latest.updated_at)|\($latest.id)|\($latest.run_attempt // 1)|\(if $opaque_attempt_history then "opaque" else "complete" end)")
      end'
}

# janitor_fetch_workflow_revision <run_workflow_path> <sha> <dest_file>
# — write the workflow file an Actions run executed, at one immutable revision,
#   into <dest_file>. Returns 1 with a FATAL diagnostic on an unsafe path, a
#   malformed revision or an unreadable file. Shared by the dead-runner stale
#   line and the exact-job rerun plan, so both read the SAME bytes.
#
# Actions reports ``.github/workflows/name.yml@ref`` for workflow runs. The
# suffix is display metadata; content remains pinned to the revision given.
# Strip it before constructing the contents endpoint, while accepting only a
# conservative ref alphabet and a workflow basename in the authorized
# directory. Traversal and arbitrary repository paths remain impossible.
janitor_fetch_workflow_revision() {
  local run_workflow_path="$1" run_workflow_sha="$2" dest="$3" workflow_repo_path
  workflow_repo_path="${run_workflow_path%%@*}"
  if [[ ! "${workflow_repo_path}" =~ ^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$ ]] || \
      { [[ "${run_workflow_path}" != "${workflow_repo_path}" ]] && \
        [[ ! "${run_workflow_path}" =~ ^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml@[A-Za-z0-9_./-]+$ ]]; }; then
    printf 'ci-janitor: FATAL: unsafe or malformed Actions workflow path %q\n' \
      "${run_workflow_path}" >&2
    return 1
  fi
  if [[ ! "${run_workflow_sha}" =~ ^[0-9a-fA-F]{40,64}$ ]]; then
    printf 'ci-janitor: FATAL: malformed event-associated workflow SHA %q for %s\n' \
      "${run_workflow_sha}" "${run_workflow_path}" >&2
    return 1
  fi
  if ! gh api -H "Accept: application/vnd.github.raw+json" \
      "repos/${REPO}/contents/${workflow_repo_path}?ref=${run_workflow_sha}" \
      >"${dest}" 2>"${probe_err}"; then
    printf 'ci-janitor: FATAL: cannot read event-associated workflow %s@%s: %s\n' \
      "${workflow_repo_path}" "${run_workflow_sha}" \
      "$(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
}

# Split out of derive_job_stale_seconds for the size cap (#1489): its Python program that reads the largest
# job timeout-minutes of a workflow (following local reusable workflows), loaded once here and run with
# ``python3 -I -c`` instead of from a heredoc inside the function. It prints the largest of all jobs, then the
# largest of the jobs the long-job list (argument 6) does not cover, and that job's key. With a grace as argument 7
# it prints the listed jobs of this very file that need no entry instead.
IFS= read -r -d '' JANITOR_WORKFLOW_TIMEOUTS_PY <<'PY' || [[ -n "${JANITOR_WORKFLOW_TIMEOUTS_PY}" ]]
import json
import re
import subprocess
import sys
from pathlib import Path

path = Path(sys.argv[1])
source = sys.argv[2]
repo = sys.argv[3]
sha = sys.argv[4]
local_root = Path(sys.argv[5]).resolve() if sys.argv[5] else None
long_jobs = json.loads(Path(sys.argv[6]).read_text(encoding="utf-8")) if sys.argv[6:] and sys.argv[6] else {}

values = []
invalid = []
active = set()
local_uses_re = re.compile(
    r"\./(\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml)"
)


def read_reusable(rel_path):
    if local_root is not None:
        candidate = (local_root / rel_path).resolve()
        if not candidate.is_relative_to(local_root):
            raise OSError(f"resolved outside workflow repository root: {candidate}")
        return candidate.read_text(encoding="utf-8"), str(candidate)
    if not repo or not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
        raise OSError("repository and event-associated SHA are required")
    endpoint = f"repos/{repo}/contents/{rel_path}?ref={sha}"
    fetched = subprocess.run(
        ["gh", "api", "-H", "Accept: application/vnd.github.raw+json", endpoint],
        check=False,
        capture_output=True,
        text=True,
    )
    if fetched.returncode != 0:
        detail = " ".join(fetched.stderr.splitlines()) or "no gh diagnostic"
        raise OSError(f"gh api {endpoint} failed: {detail}")
    return fetched.stdout, f"{rel_path}@{sha}"


def parse_workflow(text, workflow_source, identity):
    if identity in active:
        invalid.append(f"reusable-workflow cycle at {workflow_source}")
        return
    active.add(identity)
    # The workflow's file by its WHOLE name: neither other@ci.yml nor ci.yml@other.yml is ci.yml. Only a revision read
    # from GitHub carries a ref after an @, such as refs/pull/9/merge; a path on this disk never does.
    own_path = workflow_source if identity == "<root>" else identity
    if identity == "<root>" and workflow_source != sys.argv[1]:
        own_path = workflow_source.partition("@")[0]
    file_name = Path(own_path).name
    try:
        lines = text.splitlines()
        jobs_headers = [
            index for index, line in enumerate(lines)
            if re.fullmatch(r"jobs:[ \t]*(?:#.*)?", line)
        ]
        if len(jobs_headers) != 1:
            invalid.append(
                f"{workflow_source}: expected exactly one top-level jobs mapping, "
                f"found {len(jobs_headers)}"
            )
            return

        # Job- and body-key indentation is NOT fixed at two/four spaces: a
        # workflow may use any CONSISTENT indent width (2- and 4-space are both
        # legal YAML and both appear in the wild). Derive the job-key indent from
        # the first content line under ``jobs:`` and match keys at exactly that
        # level; a hard-coded two-space match dropped every job in a 4-space file,
        # yielding "no parseable jobs" so sweep-4 skipped recovery entirely.
        job_starts = []
        job_indent = None
        for index in range(jobs_headers[0] + 1, len(lines)):
            line = lines[index]
            stripped = line.strip()
            # Blank lines and comments neither end the jobs block nor are keys.
            if not stripped or stripped.startswith("#"):
                continue
            # A non-indented content line is the next top-level mapping key: the
            # jobs block is over.
            if not line[0].isspace():
                break
            indent = len(line) - len(line.lstrip(" "))
            if job_indent is None:
                job_indent = indent
            # Deeper lines belong to a job body, not the job-key level.
            if indent != job_indent:
                continue
            # Job keys are legal YAML mapping keys: bare, single-, or
            # double-quoted. A quoted key is skipped by a bare-only regex, so a
            # quoted long-timeout job vanishes from the max and sweep-4 falls
            # back to the shorter default stale line — cancelling the healthy
            # long job (the HIGH this branch fixes). Match all three forms at the
            # job-key indent and use whichever group captured.
            match = re.match(
                r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z_][A-Za-z0-9_-]*)):"
                r"(?:[ \t].*)?$",
                line[job_indent:],
            )
            if match:
                job_name = match.group(1) or match.group(2) or match.group(3)
                job_starts.append((index, job_name))

        if not job_starts:
            invalid.append(f"{workflow_source}: top-level jobs mapping has no parseable jobs")
            return

        for position, (start, job_name) in enumerate(job_starts):
            end = (
                job_starts[position + 1][0]
                if position + 1 < len(job_starts)
                else len(lines)
            )
            # Direct job children (timeout-minutes, uses, ...) sit one YAML level
            # below the job key; that depth tracks the file's indent width, not a
            # fixed four spaces. Take it from the first content line of the body
            # and match direct children at EXACTLY that indent, so a step-level
            # timeout-minutes nested under steps: (deeper) is never read as the
            # job's own cap.
            body_indent = None
            for lineno in range(start + 1, end):
                body_stripped = lines[lineno].strip()
                if not body_stripped or body_stripped.startswith("#"):
                    continue
                body_indent = len(lines[lineno]) - len(lines[lineno].lstrip(" "))
                break
            timeout_rows = []
            uses_rows = []
            if body_indent is not None and body_indent > job_indent:
                for lineno in range(start + 1, end):
                    body_line = lines[lineno]
                    if len(body_line) - len(body_line.lstrip(" ")) != body_indent:
                        continue
                    body = body_line[body_indent:]
                    match = re.match(r"timeout-minutes:[ \t]*(.*)$", body)
                    if match:
                        timeout_rows.append(
                            (lineno + 1, match.group(1).split("#", 1)[0].strip())
                        )
                    uses_match = re.match(r"uses:[ \t]*(.*)$", body)
                    if uses_match:
                        uses_rows.append(
                            (lineno + 1, uses_match.group(1).split("#", 1)[0].strip())
                        )
            job_source = f"{workflow_source} job {job_name!r}"
            if uses_rows:
                if len(uses_rows) != 1 or not uses_rows[0][1]:
                    invalid.append(f"{job_source}: malformed reusable-workflow uses")
                    continue
                if timeout_rows:
                    invalid.append(
                        f"{job_source}: reusable-workflow jobs cannot declare timeout-minutes"
                    )
                    continue
                raw_uses = uses_rows[0][1]
                if (
                    len(raw_uses) >= 2
                    and raw_uses[0] == raw_uses[-1]
                    and raw_uses[0] in "'\""
                ):
                    raw_uses = raw_uses[1:-1]
                local_match = local_uses_re.fullmatch(raw_uses)
                if local_match is None:
                    invalid.append(
                        f"{job_source}: dynamic or external reusable workflow "
                        f"{raw_uses!r} cannot be bounded safely"
                    )
                    continue
                rel_path = local_match.group(1)
                try:
                    child_text, child_source = read_reusable(rel_path)
                except OSError as exc:
                    invalid.append(
                        f"{job_source}: cannot read reusable workflow {rel_path}: {exc}"
                    )
                    continue
                parse_workflow(child_text, child_source, rel_path)
                continue
            if not timeout_rows:
                invalid.append(f"{job_source}: missing timeout-minutes")
                continue
            if len(timeout_rows) > 1:
                invalid.append(f"{job_source}: duplicate timeout-minutes")
                continue
            lineno, raw = timeout_rows[0]
            if not re.fullmatch(r"[1-9][0-9]*", raw):
                invalid.append(f"{job_source}, line {lineno}: {raw!r}")
            else:
                values.append((int(raw), job_name, file_name))
    finally:
        active.remove(identity)


try:
    root_text = path.read_text(encoding="utf-8")
except OSError as exc:
    print(f"cannot read {source}: {exc}", file=sys.stderr)
    raise SystemExit(1)
parse_workflow(root_text, source, "<root>")

if invalid:
    print("missing, dynamic, or invalid timeout-minutes: " + ", ".join(invalid), file=sys.stderr)
    raise SystemExit(1)
if not values:
    print("workflow has no executable job timeout-minutes", file=sys.stderr)
    raise SystemExit(1)
if sys.argv[7:]:
    own = Path(source).name
    needed = {job for minutes, job, name in values if name == own and minutes * 60 + int(sys.argv[7]) > 3600}
    print("\n".join(sorted(set(long_jobs.get(own, {})) - needed)))
    raise SystemExit(0)
unlisted = [row for row in values if row[0] > long_jobs.get(row[2], {}).get(row[1], 0)]
print(max(values)[0], *max(unlisted, default=(0, "-"))[:2])
PY

# Compute the dead-runner stale line from the workflow content at the Actions
# run's immutable event-associated workflow revision. Reading today's checkout would
# apply later timeout edits retroactively to an older live run. A consumer that
# raises a job beyond the one-hour fleet bound
# creates an impossible choice: cancelling earlier risks a healthy job, while
# waiting breaches the recovery SLO. Refuse that configuration unless
# `ci_janitor_long_jobs` names the job (long-jobs part), plus missing,
# dynamic, or malformed declarations, rather than silently inheriting GitHub's
# six-hour default or guessing a destructive threshold.
derive_job_stale_seconds() {
  local run_workflow_path="${1:-.github/workflows/ci.yml}"
  local run_workflow_sha="${2:-}"
  local workflow_path workflow_display workflow_repo_path=""
  local workflow_local_root="" workflow_temp="" parse_ok=0
  local __r__stale_budget_workflow_source=''
  _stale_budget_workflow_source
  [[ -z "$__r__stale_budget_workflow_source" ]] || return "$__r__stale_budget_workflow_source"
  local grace measured stale_seconds
  grace="$(positive_int_or_default CI_JANITOR_JOB_STALE_GRACE_SECONDS \
    "${CI_JANITOR_JOB_STALE_GRACE_SECONDS:-900}" 900)"
  if measured="$(python3 -I -c "${JANITOR_WORKFLOW_TIMEOUTS_PY}" "${workflow_path}" "${workflow_display}" \
      "${REPO:-}" "${run_workflow_sha}" "${workflow_local_root}" "${JANITOR_LONG_JOBS_FILE:-}")"; then
    parse_ok=1
  fi
  if [[ -n "${workflow_temp}" ]]; then
    rm -f "${workflow_temp}"
  fi
  if [[ "${parse_ok}" -ne 1 ]]; then
    printf 'ci-janitor: FATAL: cannot derive a safe dead-runner threshold from consumer workflow %s\n' \
      "${workflow_display}" >&2
    return 1
  fi
  # Do the complete threshold calculation with arbitrary-precision Python.
  # Bash signed arithmetic wraps on unbounded digit-string overrides, which can
  # turn a value above the fleet maximum negative and bypass the safety check.
  if ! stale_seconds="$(python3 -I -c "${JANITOR_STALE_SECONDS_PY}" "${measured}" "${grace}")"; then
    printf 'ci-janitor: FATAL: cannot derive a bounded dead-runner threshold from max timeout %sm + grace %ss\n' \
      "${measured%% *}" "${grace}" >&2
    return 1
  fi
  printf '%s\n' "${stale_seconds}"
}

# The workflow to read: the operator override (with its repo root), else the revision the run executed,
# fetched to a temp file
# Split out of derive_job_stale_seconds for the size cap (#1489) and called in place, so it runs in
# derive_job_stale_seconds's scope.
_stale_budget_workflow_source() {
  if [[ -n "${CI_JANITOR_WORKFLOW_PATH:-}" ]]; then
    workflow_path="${CI_JANITOR_WORKFLOW_PATH}"
    workflow_display="${workflow_path}"
    workflow_local_root="${CI_JANITOR_WORKFLOW_REPO_ROOT:-}"
    if [[ -z "${workflow_local_root}" && "${workflow_path}" == */.github/workflows/* ]]; then
      workflow_local_root="${workflow_path%%/.github/workflows/*}"
    elif [[ -z "${workflow_local_root}" && "${workflow_path}" == .github/workflows/* ]]; then
      workflow_local_root="${PWD}"
    fi
  else
    workflow_repo_path="${run_workflow_path%%@*}"
    workflow_temp="$(mktemp)"
    if ! janitor_fetch_workflow_revision "${run_workflow_path}" "${run_workflow_sha}" "${workflow_temp}"; then
      rm -f "${workflow_temp}"
      { __r__stale_budget_workflow_source=1; return 0; }
    fi
    workflow_path="${workflow_temp}"
    workflow_display="${workflow_repo_path}@${run_workflow_sha}"
  fi
  return 0
}


# Derive a cancellation-safe stale line from every immutable workflow revision
# associated with one Actions run. Pull-request runs supply their recorded base
# and head parents; push/dispatch runs supply one head revision. Refuse the
# entire decision if either parent cannot be parsed, and choose the maximum so
# a base advance can never retroactively shorten an older run's healthy window.
derive_run_job_stale_seconds() {
  local run_workflow_path="$1" run_workflow_revisions="$2"
  local revision candidate maximum=0 revision_count=0

  for revision in ${run_workflow_revisions}; do
    revision_count=$(( revision_count + 1 ))
    if ! candidate="$(derive_job_stale_seconds "${run_workflow_path}" "${revision}")"; then
      printf 'ci-janitor: FATAL: cannot derive stale line from immutable workflow revision %s@%s\n' \
        "${run_workflow_path}" "${revision}" >&2
      return 1
    fi
    if [[ ! "${candidate}" =~ ^[1-9][0-9]*$ ]]; then
      printf 'ci-janitor: FATAL: malformed stale line %q from immutable workflow revision %s@%s\n' \
        "${candidate}" "${run_workflow_path}" "${revision}" >&2
      return 1
    fi
    if [[ "${candidate}" -gt "${maximum}" ]]; then
      maximum="${candidate}"
    fi
  done
  if [[ "${revision_count}" -eq 0 ]]; then
    printf 'ci-janitor: FATAL: no immutable workflow revisions supplied for %s\n' \
      "${run_workflow_path}" >&2
    return 1
  fi
  printf '%s\n' "${maximum}"
}
