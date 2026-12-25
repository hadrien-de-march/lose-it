# shellcheck shell=bash
# run-local-quality-gate.sh, part 1 of 2 (helpers). Sourced by run-local-quality-gate.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

compute_class_for_gate() {
  # The host compute-pool class this gate's pytest is admitted as (hstack#1749,
  # operator ruling 2026-09-28 item 2: deployment > ci > training = research >
  # local). An explicit HSTACK_COMPUTE_CLASS wins; a GitHub Actions job is
  # ``ci``; anything else is a local agent run, the lowest class.
  if [[ -n "${HSTACK_COMPUTE_CLASS:-}" ]]; then
    printf '%s\n' "$HSTACK_COMPUTE_CLASS"
  elif [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
    printf 'ci\n'
  else
    printf 'local\n'
  fi
}

# Exported AFTER the override hand-off above on purpose: a repo-local override
# owns its own admission and may validate the class against a list that does not
# know ``local`` yet, so the canonical gate body is the only thing routed here.
HSTACK_COMPUTE_CLASS="$(compute_class_for_gate)"
export HSTACK_COMPUTE_CLASS
echo "run-local-quality-gate: host compute class ${HSTACK_COMPUTE_CLASS}" >&2

RUN_BACKEND=false
RUN_FRONTEND=false
AUTO_DETECTED=false

resolve_backend_dir() {
  if [[ -n "${QUALITY_GATE_BACKEND_DIR:-}" ]]; then
    printf '%s\n' "$QUALITY_GATE_BACKEND_DIR"
    return
  fi
  if [[ -f "$REPO_ROOT/backend/pyproject.toml" || -d "$REPO_ROOT/backend/src" || -d "$REPO_ROOT/backend/app" ]]; then
    printf '%s\n' "$REPO_ROOT/backend"
    return
  fi
  if [[ -f "$REPO_ROOT/pyproject.toml" || -d "$REPO_ROOT/src" || -d "$REPO_ROOT/app" ]]; then
    printf '%s\n' "$REPO_ROOT"
  fi
}

resolve_frontend_dir() {
  if [[ -n "${QUALITY_GATE_FRONTEND_DIR:-}" ]]; then
    printf '%s\n' "$QUALITY_GATE_FRONTEND_DIR"
    return
  fi
  if [[ -f "$REPO_ROOT/frontend/package.json" ]]; then
    printf '%s\n' "$REPO_ROOT/frontend"
    return
  fi
  if [[ -f "$REPO_ROOT/package.json" ]]; then
    printf '%s\n' "$REPO_ROOT"
  fi
}

python_ruff_targets() {
  local project_dir="$1"
  if [[ -d "$project_dir/src" && -d "$project_dir/tests" ]]; then
    printf 'src\ntests\n'
  elif [[ -d "$project_dir/app" && -d "$project_dir/tests" ]]; then
    printf 'app\ntests\n'
  elif [[ -d "$project_dir/src" ]]; then
    printf 'src\n'
  elif [[ -d "$project_dir/app" ]]; then
    printf 'app\n'
  elif [[ -d "$project_dir/tests" ]]; then
    printf 'tests\n'
  else
    printf '.\n'
  fi
}

python_mypy_target() {
  local project_dir="$1"
  if [[ -n "${QUALITY_GATE_MYPY_TARGET:-}" ]]; then
    printf '%s\n' "$QUALITY_GATE_MYPY_TARGET"
  elif [[ -d "$project_dir/src" ]]; then
    printf 'src\n'
  elif [[ -d "$project_dir/app" ]]; then
    printf 'app\n'
  else
    printf '.\n'
  fi
}

pool_required_flag() {
  # The ONE shell reader of HSTACK_COMPUTE_POOL_REQUIRED (hstack#1749 ruling
  # 4b), with exactly the rule of ``ci-host-semaphore.py`` ``_pool_required``:
  # unset or ``0`` prints 0, ``1`` prints 1, and ANY other value -- the empty
  # string, ``yes``, ``1 `` -- is refused (stderr names it, return 75) rather
  # than guessed. tests/test_ci_host_pool_required.py pins the two readers to
  # the same table.
  if [[ -z "${HSTACK_COMPUTE_POOL_REQUIRED+set}" ]]; then
    printf '0\n'
    return 0
  fi
  case "$HSTACK_COMPUTE_POOL_REQUIRED" in
    0|1) printf '%s\n' "$HSTACK_COMPUTE_POOL_REQUIRED" ;;
    *)
      echo "::error title=HOST ADMISSION REFUSED (not a test failure)::run-local-quality-gate:" \
           "unrecognised HSTACK_COMPUTE_POOL_REQUIRED='${HSTACK_COMPUTE_POOL_REQUIRED}'; expected one of" \
           "('0', '1'). Set it to 1 on a shared host that has a pool, or unset it. NO test ran." >&2
      return 75 ;;
  esac
}

shared_host_refuses_unguarded() {
  # Return 75 (after saying why) when the missing helper ``$1`` must NOT be
  # bypassed: on a host that declares itself shared nothing could reach the
  # pool, and an unreadable declaration is refused, never read as "off".
  local helper="$1" required
  required="$(pool_required_flag)" || return 75
  [[ "$required" == "1" ]] || return 0
  echo "::error title=HOST ADMISSION REFUSED (not a test failure)::run-local-quality-gate:" \
       "HSTACK_COMPUTE_POOL_REQUIRED=1 declares host $(hostname) shared, but the admission helper" \
       "${helper} is missing, so pytest would run outside the compute pool. Run 'hstack sync' to" \
       "restore it, or unset HSTACK_COMPUTE_POOL_REQUIRED. NO test ran." >&2
  return 75
}

run_backend_pytest() {
  # CI funnels its pytest step through ``scripts/ci-host-semaphore.py`` (a
  # host-wide flock, default 2 slots) so heavy lanes cannot oversubscribe the
  # shared Mac. This gate did NOT, so every agent running it competed freely
  # with CI and with every other agent. Measured consequence: the same suite
  # takes ~203s uncontended and 2133s inside a CI lane (hstack#1546).
  # Routing local runs through the SAME flock puts them in one queue with CI
  # instead of stacking on top of it.
  #
  # Fail-soft by design: a consumer that has not synced the helper, or an
  # explicit ``QUALITY_GATE_HOST_SEMAPHORE=0``, runs exactly as before. A
  # missing helper must never block someone from testing their own code.
  #
  # ``cpu`` is the width this pytest really runs at (``pytest_cpu_spec``), so
  # the helper asks the host for that and not for a fixed 8 (hstack#1749 PR 3).
  # Empty means "unknown" (a custom ``QUALITY_GATE_PYTEST_CMD``): the helper's
  # default request applies.
  local project_dir="$1" cpu="$2"
  shift 2

  if [[ "${QUALITY_GATE_HOST_SEMAPHORE:-1}" == "0" ]]; then
    # The bypass stays (operator ruling 2026-09-28 on hstack#1749, item 4a),
    # but every use is announced: it is load the host gate cannot see. The
    # ``::warning::`` prefix matches gated-pytest.sh's UNIT_GATE_DISABLE line,
    # so inside CI the bypass is a run annotation rather than a line buried in
    # the log (hstack#1740); ci-heartbeat.sh §6c reports the load host-side.
    echo "::warning::run-local-quality-gate: QUALITY_GATE_HOST_SEMAPHORE=0 -- running pytest" \
         "WITHOUT the host admission gate in ${project_dir}; this load is invisible to the host admission gate." >&2
    (cd "$project_dir" && "$@")
    return $?
  fi

  # Resolve the helper from ``$REPO_ROOT``, NOT from the pytest working
  # directory. Under the supported ``backend/`` layout ``$project_dir`` is
  # ``$REPO_ROOT/backend`` while the synced helper stays at
  # ``$REPO_ROOT/scripts/ci-host-semaphore.py`` -- deriving it from
  # ``$project_dir`` would silently find nothing on exactly the consumers that
  # have a backend, and run both pytest paths unguarded.
  local helper="$REPO_ROOT/scripts/ci-host-semaphore.py"
  if [[ ! -f "$helper" ]]; then
    shared_host_refuses_unguarded "$helper" || return 75
    # Fail SOFT but never SILENT: a missing helper must not stop anyone testing
    # their own code, but it must not look like the semaphore was applied
    # either. Naming the path is what makes an unsynced consumer diagnosable.
    echo "run-local-quality-gate: host semaphore helper not found at ${helper};" \
         "running pytest WITHOUT the host cap (set QUALITY_GATE_HOST_SEMAPHORE=0" \
         "to silence this, or run 'hstack sync' to install it)." >&2
    (cd "$project_dir" && "$@")
    return $?
  fi

  # Re-entrant by construction: if an ancestor already holds a slot the helper
  # sees its own ``HSTACK_CI_HOST_SEMAPHORE_HELD`` marker and runs straight
  # through, so wrapping here is safe even when CI has already wrapped the
  # whole gate.
  if [[ -n "$cpu" ]]; then
    (cd "$project_dir" && python3 "$helper" run --cpu "$cpu" --label local-quality-gate -- "$@")
  else
    (cd "$project_dir" && python3 "$helper" run --label local-quality-gate -- "$@")
  fi
}

pytest_cpu_spec() {
  # The ``--cpu`` a pytest argv needs: the value after ``-n`` (``auto`` and
  # ``logical`` both mean "the whole box", which the helper clamps to the
  # pool's usable CPU), ``1`` for ``-n 0`` or no ``-n`` at all -- one process.
  local cpu=1 prev=""
  local arg
  for arg in "$@"; do
    if [[ "$prev" == "-n" ]]; then
      case "$arg" in
        auto|logical) cpu=auto ;;
        0) cpu=1 ;;
        *[!0-9]*|'') ;;
        *) cpu="$arg" ;;
      esac
    fi
    prev="$arg"
  done
  printf '%s\n' "$cpu"
}

# Used ONLY when ``scripts/ci-host-semaphore.py`` is absent or too old to
# answer ``workers-per-lane``. It MUST equal that helper's ``WORKERS_PER_LANE``
# (pinned by ``tests/test_local_gate_xdist_workers.py``): the helper is the one
# place the fleet's per-lane width is declared, and the measurement behind it
# lives in ``docs/ci_optimization_audit.md`` ("pytest worker count: -n auto ->
# -n 8"). Do not retune it here. It is a ceiling, cut by the function below.
QUALITY_GATE_PYTEST_XDIST_WORKERS_FALLBACK=8

fallback_pytest_xdist_workers() {
  # The ceiling cut to this host's cores: 8 workers used up the memory of a 2-core server (hstack#7511). An
  # unreadable core count is told and takes 2, the helper's own small width.
  local cores
  if ! cores="$(getconf _NPROCESSORS_ONLN 2>&1)" || [[ ! "$cores" =~ ^[1-9][0-9]*$ ]]; then
    echo "run-local-quality-gate: getconf gave no core count (it said: ${cores:-<no output>}); using 2 workers." >&2
    cores=2
  fi
  (( cores < QUALITY_GATE_PYTEST_XDIST_WORKERS_FALLBACK )) || cores="$QUALITY_GATE_PYTEST_XDIST_WORKERS_FALLBACK"
  printf '%s\n' "$cores"
}

default_pytest_xdist_workers() {
  # The default worker count is DERIVED from ``ci-host-semaphore.py`` rather
  # than declared a second time: the semaphore sizes its host slots on that
  # width, and ``-n auto`` both broke that arithmetic and MEASURED slower than
  # ``-n 8`` on this suite (hstack#1754).
  local helper="$REPO_ROOT/scripts/ci-host-semaphore.py"
  local said="" width=""
  if [[ -f "$helper" ]]; then
    # BOTH streams are captured, not discarded. An outdated copy (usage line
    # on stderr) and a genuinely broken one (syntax error, failed import, no
    # usable ``python3``) both land in the fallback, and dropping the message
    # would send a reader holding a traceback to ``hstack sync``, which does
    # not fix it. A WORKING helper prints the integer last; what it says before
    # that (a core count it could not read) goes to the log.
    said="$(python3 "$helper" workers-per-lane 2>&1)" || true
    width="$(printf '%s\n' "$said" | tail -n 1)"
    if [[ "$width" =~ ^[1-9][0-9]*$ ]]; then
      printf '%s' "${said%"$width"}" >&2
      printf '%s\n' "$width"
      return 0
    fi
    echo "run-local-quality-gate: ${helper} did not answer 'workers-per-lane'" \
         "with a positive integer (an outdated pre-hstack#1754 copy prints a" \
         "usage line; anything else is a broken helper or python3). It said:" \
         "$(printf '%s' "${said:-<no output>}" | tr '\n' ' ')." \
         "Defaulting pytest-xdist to at most" \
         "-n ${QUALITY_GATE_PYTEST_XDIST_WORKERS_FALLBACK}; if that message is" \
         "a usage line, run 'hstack sync' to refresh the helper." >&2
  else
    echo "run-local-quality-gate: ${helper} is missing; pytest workers fit the cores alone, memory not checked." >&2
  fi
  fallback_pytest_xdist_workers
}

python_pytest_args() {
  local project_dir="$1"
  if [[ -d "$project_dir/tests" ]]; then
    printf 'tests/\n-x\n-q\n'
  else
    printf '-x\n-q\n'
  fi
  # Auto-enable pytest-xdist parallelism when the plugin is available.
  # Detection is narrow: a deliberately-installed ``pytest-xdist`` opts
  # every subsequent ``pytest`` invocation into ``-n <workers-per-lane>``
  # (see ``default_pytest_xdist_workers``), which compresses a
  # subprocess-heavy suite (~50%+ of tests spawning ``subprocess``) from
  # minutes to under a minute on M-class hardware. The default is a BOUNDED
  # count, never ``-n auto``: a consumer that wants the whole box must say so
  # with ``QUALITY_GATE_PYTEST_XDIST_WORKERS=auto`` (any pytest-xdist value
  # is passed through verbatim, so a fixed count works too).
  # Consumers who do NOT want parallel test collection (debug sessions,
  # race-prone tests awaiting redesign) simply omit ``pytest-xdist``
  # from their ``[dev]`` extras — the gate falls back to serial.
  if (cd "$project_dir" 2>/dev/null && python3 -c 'import xdist' >/dev/null 2>&1); then
    local workers="${QUALITY_GATE_PYTEST_XDIST_WORKERS:-}"
    if [[ -z "$workers" ]]; then
      workers="$(default_pytest_xdist_workers)"
    fi
    printf -- '-n\n%s\n' "$workers"
  fi
}

collect_lines() {
  # Bash-3.2-safe stand-in for ``mapfile -t``: runs "$@" and stores one element
  # per stdout line in the global ``COLLECTED_LINES`` array. ``mapfile`` is a
  # bash-4 builtin, so under macOS ``/bin/bash`` (3.2) it was "command not
  # found" and ``set -e`` killed the gate before any check ran, leaving a
  # zero-byte log that read like a clean run (hstack#1643).
  #
  # The output is captured BEFORE the loop so the producer's exit status is
  # observable: a ``< <(...)`` process substitution discards it, which would
  # turn a failed producer into a silently short argument list. Empty output
  # yields ZERO elements (a here-string of "" would yield one empty string);
  # callers still expand with ``${arr[@]+"${arr[@]}"}`` because bash 3.2 treats
  # an empty array as unbound under ``set -u``.
  local output line rc=0
  COLLECTED_LINES=()
  output="$("$@")" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "run-local-quality-gate: '$*' exited ${rc}; refusing to run the" \
         "check with a partial or empty argument list." >&2
    return "$rc"
  fi
  [[ -n "$output" ]] || return 0
  while IFS= read -r line; do
    COLLECTED_LINES+=("$line")
  done <<<"$output"
}

frontend_has_script() {
  local package_json="$1"
  local script_name="$2"
  [[ -f "$package_json" ]] || return 1

  python3 - "$package_json" "$script_name" <<'PY'
import json
import sys
from pathlib import Path

package_json = Path(sys.argv[1])
script_name = sys.argv[2]

try:
    data = json.loads(package_json.read_text(encoding="utf-8"))
except Exception:
    raise SystemExit(1)

scripts = data.get("scripts")
if isinstance(scripts, dict) and isinstance(scripts.get(script_name), str) and scripts[script_name].strip():
    raise SystemExit(0)
raise SystemExit(1)
PY
}

frontend_script_command() {
  local package_json="$1"
  local script_name="$2"
  [[ -f "$package_json" ]] || return 1

  python3 - "$package_json" "$script_name" <<'PY'
import json
import sys
from pathlib import Path

package_json = Path(sys.argv[1])
script_name = sys.argv[2]

try:
    data = json.loads(package_json.read_text(encoding="utf-8"))
except Exception:
    raise SystemExit(1)

scripts = data.get("scripts")
if not isinstance(scripts, dict):
    raise SystemExit(1)

command = scripts.get(script_name)
if isinstance(command, str) and command.strip():
    print(command.strip())
    raise SystemExit(0)
raise SystemExit(1)
PY
}

BACKEND_DIR="$(resolve_backend_dir)"
FRONTEND_DIR="$(resolve_frontend_dir)"

if [[ $# -eq 0 || "$*" == "--static" ]]; then
  AUTO_DETECTED=true
  [[ -n "$BACKEND_DIR" ]] && RUN_BACKEND=true
  [[ -n "$FRONTEND_DIR" ]] && RUN_FRONTEND=true
fi

STATIC_ONLY=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --static) STATIC_ONLY=true; shift ;;
    --backend) RUN_BACKEND=true; shift ;;
    --frontend) RUN_FRONTEND=true; shift ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if ! $RUN_BACKEND && ! $RUN_FRONTEND; then
  echo "No Python project or frontend package.json detected under $REPO_ROOT." >&2
  if $AUTO_DETECTED; then
    echo "Default quality gate supports common root or backend/frontend layouts; add repo-specific CI steps if needed." >&2
  else
    echo "Pass --backend or --frontend explicitly, or set QUALITY_GATE_* overrides for a custom layout." >&2
  fi
  exit 1
fi

FAILURES=0
