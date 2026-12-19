# Coverage delta dispatch for Main CI

A full Main CI run remains the verification a focus-waived merge owes. Delta is
an immediate, selected test run over **every change since a proven full run**.
It never discharges a full verification or advances the full baseline.

Enable it with the canonical `main-ci.yml` adoption contract, the `ci`, `scripts`
and `docs` template groups, and these consumer declarations:

```yaml
main_ci:
  mode_select: true
  full_schedule_cron: '0 8 * * *'
  coverage_impact:
    map: tests/impact_coverage.json
    source_paths: ['src/**/*.py']
    hub_paths: ['src/pkg/config.py']
  delta_gate_steps:
    - name: Prepare the toolchain
      run: bash scripts/main-ci-prepare-env.sh
    - name: Run selected tests under host admission
      run: python3 scripts/ci-host-semaphore.py run -- python3 scripts/main_ci_delta_tests.py -- python3 -m pytest
```

The map must be harvested and committed. A consumer can let a post-merge job keep it
current: `main_ci.coverage_impact.harvest_on_merge` (keys `setup`, `python`,
`max_files`, `token_secret`, `runner_labels`, `timeout_minutes`, all optional)
renders `.github/workflows/coverage-impact-harvest.yml`. On every push to main it
measures each unmapped test file alone under `coverage run -m pytest`
(`scripts/ci_coverage_impact_harvest.py`), writes the edges to a fragment, folds the
store and opens one PR with a PAT (`scripts/coverage-impact-harvest-open-pr.sh`). A
test whose completed run reaches no source is kept in
`<map without .json>.unmappable.json` while its bytes are unchanged; that ledger
accepts nothing. A test whose run failed is kept in
`<map without .json>.harvest-failures.json` and, while its bytes are unchanged, is
measured after every file never tried, so a file that always fails alone cannot hold
the `max_files` cap; it is still reported and still fails the job. An open harvest PR that GitHub reports CONFLICTING or DIRTY is
closed and replaced, only after the run proves it measured the current main.

Declare repository-specific preparation,
static checks and test commands in `delta_gate_steps`, using the same admission
and worker limits as the full gate. These steps are gating: any nonzero exit
fails delta. Missing `mode_select`, coverage policy or full schedule refuses the
configuration. A consumer without delta steps retains full/skip dispatch behavior.

Dispatch `full: 'false'` with the exact 40-character SHA under the contract's
`sha_input`. `full: 'true'` always runs the full gate, including every post-merge
focus backstop. Scheduled runs are full; pushes select skip. Quality-only runs
keep their existing independent behavior.

The control job reads at most 100 commits in one GraphQL history request. It
credits only a successful `main-ci/full` commit-status context and proves that
commit is an ancestor of the requested checkout. This replaces the donor's
host-local stamp so Linux control and Mac test hosts share the same evidence.
The API token needs `contents: read` and `statuses: read`; the verdict job retains
its separate `statuses: write` permission. Missing proof, API refusal, malformed
history or a failed cumulative diff selects the complete gate with diagnostics.
A full proof older than the bounded history also selects full.

The existing docs-only gate classifies the cumulative range; coverage selection
and the unmapped-test ratchet determine the test set. Unknown changed files,
coupling hubs, stale maps and new unmapped tests widen to full. A later docs-only
merge cannot hide an earlier unverified source change. An empty cumulative range
may select an empty delta because that exact tree already passed full tests.

Delta steps receive these job environment variables:

| Variable | Value |
|---|---|
| `MAIN_CI_UNIT_TESTS_JSON` | JSON array of exact repo-relative test paths |
| `MAIN_CI_DB_TESTS_JSON` | JSON array of sound DB candidates when `db_candidate_impact` is declared |
| `MAIN_CI_BASE_SHA` | Successful full ancestor used for the cumulative range |

`main_ci_delta_tests.py` defaults to combining both arrays. Separate lanes use
`--selection unit` or `--selection db` before the command separator. It appends
`--` plus the selected paths to
the declared command without a shell. It preserves whitespace in file names,
refuses paths outside the checkout, and never invokes pytest with no paths:
pytest's default would silently run the full suite. An empty selection succeeds
without starting a test command. Every command failure, including pytest exit 5,
remains a failure.

A delta run checks out and proves the requested SHA, then publishes only
`main-ci/delta`. A fallback full run publishes `main-ci/full`. Full and delta
requests have separate concurrency groups. Delta run titles cannot supersede
an owed full run, even when their selection later widens to full: the canceller
conservatively requires an explicitly full run to carry that obligation.

No CI speed improvement is claimed until repeated real delta/full timings
support it. This feature changes selected work; it does not add runner capacity.

For a map harvested inside a subdirectory, declare `map_root`. The map and
baseline **file locations**, source/test patterns and closure roots remain
repo-relative; only entries inside the map and frozen baseline use `map_root`.
The baseline digest is checked on its original entries before normalization,
so adopting a map root does not rewrite measured data or its existing pin.

```yaml
main_ci:
  coverage_impact:
    map: backend/tests/impact_coverage.json
    map_root: backend
    map_source_roots: {'repo-root': '.'}
    source_paths: ['backend/app/**/*.py']
    test_paths: ['backend/tests/**/test_*.py']
    db_candidate_impact:
      import_roots: [backend, backend/app]
      test_roots: [backend/tests]
      flat_dirs: []
      always_on_token: ''
```

Unit selection stays coverage-based. DB candidates union the reverse-import
closure, changed tests and the selected coverage guards; the consumer's DB
marker filters actual DB tests. A closure parse or import anomaly widens the
whole selection to full. Leaving `db_candidate_impact` absent preserves the
empty DB set. Roots must be safe repo-relative directories; normalized aliases
inside maps or baselines are refused rather than silently losing edges.

Maps containing multiple source bases can declare source-only namespaces in
`map_source_roots`: the example maps `repo-root:scripts/tool.py` to
`scripts/tool.py`, while unqualified rows and **all test entries** still use
`map_root: backend`. The same source normalization applies to `__unharvested__`.
Namespaces are explicit, safe directory mappings; undeclared namespaces refuse
delta. A source appearing under both spellings is refused as a duplicate.

## The selector's interpreter (`MAIN_CI_PYTHON`)

The mode job's selector reads `.hstack.yaml` with PyYAML. The select step asks
`scripts/main-ci-python.sh` which interpreter to run it under:

- `MAIN_CI_PYTHON`, from the runner's `.env`, when set; otherwise
  `python3.12` on `PATH`. If that interpreter imports `yaml`, it is used as is.
- If `yaml` is absent, the helper creates a venv with PyYAML only under
  `RUNNER_TEMP`, once per job, and the selector uses that venv. This is the
  usual case on a macOS runner: Homebrew's `python@3.12` has no PyYAML, and
  PEP 668 blocks installing into it (hstack#3376).
- An import of `yaml` that fails for any other reason fails the job and
  prints the traceback, rather than hiding a broken install behind a venv.
- An interpreter that is not on `PATH` fails the job, and the error names the
  variable.

A commit that predates the helper, verified by a dispatch, runs the selector
under `MAIN_CI_PYTHON` (default `python3.12`) directly, as it did before.

Set `MAIN_CI_PYTHON` only to skip the per-run venv on a runner whose own
interpreter lacks PyYAML, for example `~/.hstack/ci-python/bin/python`, a venv
with PyYAML installed.
