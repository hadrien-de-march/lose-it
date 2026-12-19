# shellcheck shell=bash
# run-local-quality-gate.sh, part 2 of 2 (run). Sourced by run-local-quality-gate.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

if $RUN_BACKEND; then
  if [[ -z "$BACKEND_DIR" || ! -d "$BACKEND_DIR" ]]; then
    echo "Python quality gate requested, but no backend/root Python project was found." >&2
    exit 1
  fi

  echo "=== Python Quality Gate ==="

  # ruff and mypy are mutually independent and idempotent. Running them
  # in parallel keeps the slower step (mypy) on the critical path
  # instead of stacking them sequentially — same shape as QTP's CI
  # quality job. Errors propagate through ``rc_*`` so failures surface
  # in ``$FAILURES`` exactly the way the sequential version did.
  ruff_log="$(mktemp -t hstack-quality-ruff.XXXXXX)"
  mypy_log="$(mktemp -t hstack-quality-mypy.XXXXXX)"
  trap 'rm -f "$ruff_log" "$mypy_log"' EXIT

  if [[ -n "${QUALITY_GATE_RUFF_CMD:-}" ]]; then
    (cd "$BACKEND_DIR" && bash -lc "$QUALITY_GATE_RUFF_CMD") >"$ruff_log" 2>&1 &
  else
    collect_lines python_ruff_targets "$BACKEND_DIR" || exit $?
    ruff_targets=(${COLLECTED_LINES[@]+"${COLLECTED_LINES[@]}"})
    (cd "$BACKEND_DIR" && ruff check ${ruff_targets[@]+"${ruff_targets[@]}"}) >"$ruff_log" 2>&1 &
  fi
  pid_ruff=$!

  if [[ -n "${QUALITY_GATE_MYPY_CMD:-}" ]]; then
    (cd "$BACKEND_DIR" && bash -lc "$QUALITY_GATE_MYPY_CMD") >"$mypy_log" 2>&1 &
  else
    mypy_target="$(python_mypy_target "$BACKEND_DIR")"
    (cd "$BACKEND_DIR" && mypy "$mypy_target" --strict) >"$mypy_log" 2>&1 &
  fi
  pid_mypy=$!

  rc_ruff=0; rc_mypy=0
  wait "$pid_ruff" || rc_ruff=$?
  wait "$pid_mypy" || rc_mypy=$?

  echo "--- ruff check (rc=$rc_ruff) ---"
  cat "$ruff_log"
  echo "--- mypy (rc=$rc_mypy) ---"
  cat "$mypy_log"

  [[ "$rc_ruff" -ne 0 ]] && FAILURES=$((FAILURES + 1))
  [[ "$rc_mypy" -ne 0 ]] && FAILURES=$((FAILURES + 1))

  if $STATIC_ONLY; then
    echo "Static quality: PR tests are not run under the fast-platform rule."
  elif [[ -n "${QUALITY_GATE_PYTEST_CMD:-}" ]]; then
    echo "--- pytest ---"
    run_backend_pytest "$BACKEND_DIR" "" bash -lc "$QUALITY_GATE_PYTEST_CMD" \
      || FAILURES=$((FAILURES + 1))
  else
    collect_lines python_pytest_args "$BACKEND_DIR" || exit $?
    pytest_args=(${COLLECTED_LINES[@]+"${COLLECTED_LINES[@]}"})
    pytest_cpu="$(pytest_cpu_spec ${pytest_args[@]+"${pytest_args[@]}"})"
    echo "--- pytest ---"
    run_backend_pytest "$BACKEND_DIR" "$pytest_cpu" python3 -m pytest ${pytest_args[@]+"${pytest_args[@]}"} \
      || FAILURES=$((FAILURES + 1))
  fi
fi

if $RUN_FRONTEND; then
  if [[ -z "$FRONTEND_DIR" || ! -d "$FRONTEND_DIR" ]]; then
    echo "Frontend quality gate requested, but no frontend package.json was found." >&2
    exit 1
  fi

  package_json="$FRONTEND_DIR/package.json"
  echo "=== Frontend Quality Gate ==="

  echo "--- typecheck ---"
  if frontend_has_script "$package_json" typecheck; then
    (cd "$FRONTEND_DIR" && npm run typecheck) || FAILURES=$((FAILURES + 1))
  elif [[ -f "$FRONTEND_DIR/tsconfig.json" || -f "$FRONTEND_DIR/tsconfig.app.json" || -f "$FRONTEND_DIR/tsconfig.node.json" ]]; then
    (cd "$FRONTEND_DIR" && npx tsc --noEmit) || FAILURES=$((FAILURES + 1))
  else
    echo "No frontend typecheck command detected; skipping."
  fi

  echo "--- test ---"
  if $STATIC_ONLY; then
    echo "Static quality: frontend tests are not run under the fast-platform rule."
  elif frontend_has_script "$package_json" test:ci; then
    (cd "$FRONTEND_DIR" && npm run test:ci) || FAILURES=$((FAILURES + 1))
  elif [[ -f "$FRONTEND_DIR/vitest.config.ts" ]]; then
    (cd "$FRONTEND_DIR" && npx vitest run) || FAILURES=$((FAILURES + 1))
  elif test_command="$(frontend_script_command "$package_json" test 2>/dev/null)"; then
    case "$test_command" in
      *vitest*)
        (cd "$FRONTEND_DIR" && npx vitest run) || FAILURES=$((FAILURES + 1))
        ;;
      *jest*)
        (cd "$FRONTEND_DIR" && npx jest --runInBand --ci) || FAILURES=$((FAILURES + 1))
        ;;
      *"react-scripts test"*)
        # ``react-scripts test`` defaults to watch mode, which hangs
        # a CI run. ``--watchAll=false`` (or ``--watchAll false``)
        # explicitly disables watch mode and makes the run CI-safe.
        # Accept either shape; reject bare ``react-scripts test``.
        # hstack#136.
        case "$test_command" in
          *"--watchAll=false"*|*"--watchAll false"*|*"--watch=false"*|*"--watch false"*)
            (cd "$FRONTEND_DIR" && CI=true npm test) || FAILURES=$((FAILURES + 1))
            ;;
          *)
            echo "Frontend test script '$test_command' is watch-mode and not CI-safe. Append --watchAll=false to the react-scripts test invocation, or switch to test:ci / vitest / jest." >&2
            FAILURES=$((FAILURES + 1))
            ;;
        esac
        ;;
      *)
        echo "Frontend test script must be CI-safe (prefer test:ci, vitest, jest, or react-scripts test --watchAll=false)." >&2
        FAILURES=$((FAILURES + 1))
        ;;
    esac
  else
    echo "Frontend tests required, but no CI-safe test command was found (prefer test:ci, vitest, jest, or react-scripts test --watchAll=false)." >&2
    FAILURES=$((FAILURES + 1))
  fi
fi

if [[ $FAILURES -gt 0 ]]; then
  echo "Quality gate FAILED with $FAILURES failures."
  exit 1
else
  echo "Quality gate PASSED."
fi
