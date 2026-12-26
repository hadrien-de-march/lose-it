# Declared CI execution jobs

`ci_lanes` selects obligations. `ci_execution.jobs` binds those obligations to
commands, setup actions, services and pytest jobs. Both PR CI and canonical Main
CI call the same generated `.github/workflows/ci-execution.yml`. Omit
`ci_execution` to preserve the existing workflows. A configured graph requires
both `templates.ci: true` and `templates.scripts: true`.

## A small configuration

```yaml
ci_lanes:
  - name: unit
    paths: ['src/**', 'tests/**']
    pytest_marker_expr: 'not db'
    shard_count: 2
    timeout_floor_minutes: 45
    runner_labels: [self-hosted, Linux, heavy]
  - name: db
    paths: ['src/**', 'tests/**']
    pytest_marker_expr: db
    runner_labels: [self-hosted, Linux, heavy]
ci_execution:
  jobs:
    - name: tests-unit
      modes: [pr, full, delta]
      lanes: [unit]
      test_lane: unit
      steps:
        - name: Install test dependencies
          run: python3 -m pip install -e '.[test]'
      pytest:
        binary: python3
        args: [-m, pytest]
        roots: [tests]
        cpu: 1
        memory_mib: 8192
        delta_selection: unit
    - name: tests-db
      # This repository deliberately keeps PR CI database-free.
      modes: [full, delta]
      lanes: [db]
      test_lane: db
      steps:
        - name: Install test dependencies
          run: python3 -m pip install -e '.[test]'
      services:
        database:
          image: postgres:16
          env: {POSTGRES_PASSWORD: fixture}
          ports: ['5432:5432']
          options: --health-cmd pg_isready --health-interval 10s --health-retries 5
      env:
        DATABASE_URL: postgresql://postgres:fixture@localhost:5432/postgres
      pytest:
        binary: python3
        args: [-m, pytest]
        delta_selection: db
    - name: structural-checks
      modes: [pr, full, delta, focus]
      gates:
        - name: Check repository structure
          run: python3 scripts/check-structure.py
```

The commands and dependency extra above are examples; use the repository's real
setup and checks. A job with no `lanes` runs whenever its mode applies, including
when the selector finds no test changes. Every declared lane must have full-mode
execution. Without a `ci_lanes` key, only lanes a job binds need full-mode
execution, so a lane-free graph needs no `ci_lanes`. `test_lane` must equal the job's single `lanes` entry. Jobs without
`test_lane` must contain at least one unconditional `gates` command.

## Fields and preparation dependencies

Each job declares `name`, `modes` (`pr`, `full`, `delta`, optional `focus`), optional `lanes`,
`needs`, `optional_needs`, `runner_labels`, `timeout_minutes`, `steps`, `gates`,
`env`, `outputs`, `services`, `test_lane`, `pytest`, `cleanup`,
`checkout_depth`, `checkout_clean`, `check_name`, `shard_count` and `aggregate_check`. Names are unique; unknown
keys, missing dependencies and cycles refuse rendering. The graph has 1–256
jobs. The `hstack_*` namespace belongs to the generated controller and reducer.

`steps` accepts named `run` or `uses` steps, optional `id`, `if`, `env`, `with`
and relative `working-directory`. Action inputs and environment values are
strings. Commands run with Bash. Setup and cleanup steps may declare boolean
`continue-on-error: true` for best-effort cache publication or diagnostics.
An advisory failure remains visible as a failed step outcome; it does not fail
the job by itself. Mandatory `gates` refuse advisory execution, and generated
checkout, runtime verification, pytest and completion steps remain required.
An expression or string in `continue-on-error` is refused so required execution
cannot become advisory conditionally. Use a required step for authoritative
preparation/seed handoffs; only optional publication or diagnostics should be
advisory. `gates` accepts unconditional commands; it
cannot hide a required check behind `if`. Checkout and execution evidence are
workflow-owned. A setup action cannot replace checkout. Protected GitHub,
runner, execution and host-admission environment variables cannot be overridden.

A preparation job can expose `outputs` such as
`cache-key: '${{ steps.seed.outputs.key }}'`; `seed` must be a declared step ID.
A dependent job declares `needs: [prepare-seed]` and can read
`${{ needs.prepare-seed.outputs.cache-key }}` in its step inputs. Jobs use separate
checkouts: transfer prepared data with a cache/artifact action or an external
service, rather than expecting a preparation job's filesystem to persist.

Required dependencies must succeed. `optional_needs` must be a subset of
`needs`; it permits a skipped dependency only when the protected controller
proved that dependency inapplicable. Failures and cancellations remain blocking.
Service containers require explicit Linux runner labels.

### Ordering behind PR-caller gates

A reusable workflow cannot wait for a job of the workflow that calls it, and a
`needs:` on the whole graph call would delay every graph job. A job that must
start only after a PR-caller job declares `pr_after`, a mapping from gate to
skip policy:

```yaml
    - name: structural-ratchets
      modes: [pr, full, delta]
      pr_after: {agent-review: success}
      gates: [{name: ratchet, run: scripts/structural-ratchets.sh}]
```

The gates are the `ci.yml` jobs `agent-review`, `quality` and `shellcheck`;
any other name refuses at sync time. `ci` and `managed-drift-guard` read the
graph's result, so ordering behind them would be a cycle. The policy is
`success` (a skipped gate refuses) or `success_or_skipped` (a skip from lane
selection or focus shedding is accepted). A failed or cancelled gate always
refuses. A gate carries one policy across the graph.

Each distinct gate set gets its own PR-caller invocation of the same graph,
`declared-execution-after-<gates>`, whose caller job `needs:` those gates. In
`pr` and `focus` mode an invocation runs only its own jobs and the reducer
records the others as NA. Graph `needs` may not cross invocations. The CI gate
and the focus drift guard require every invocation to succeed at the exact
head and mode, so a refused gate fails the merge check instead of passing
silently. Main CI keeps one invocation that runs the whole graph. A graph that
declares no `pr_after` renders exactly as before.

`cleanup` uses the setup-step fields and runs after gates/pytest, before the
completion marker. Its default condition is `always()`, so teardown can run
after failure or cancellation; an explicit condition can narrow it. A cleanup
failure blocks success unless explicitly declared advisory. Advisory cleanup
never overrides an earlier required failure; the completion marker still uses
GitHub's default success condition. `checkout_depth` defaults to 1; set it to 0 for
structural/diff gates that need full history. `checkout_clean` defaults to
`true`; set it to `false` on a shared self-hosted pool so the checkout keeps the
workspace's untracked files (warmed venvs, caches) instead of `git clean -ffdx`.
The job's shard planner follows it, and the controller and verdict jobs keep the
workspace only when every declared job sets `false`. A kept workspace is still
verified: HEAD must equal the requested commit and no tracked file may differ
from it. Every checkout still pins the requested commit and disables persisted
credentials.

## Pytest execution and evidence

`test_lane` takes its marker, shard count, timeout floor and runner labels from
`ci_lanes`. Job routing defaults to `ci_self_hosted_runner_labels`; controller
and reducer routing uses `ci_control_workflow_runner_labels`, falling back to
the heavy pool. No review pool is selected implicitly. A job timeout defaults
to 45 minutes and is raised to its bound lane's floor.

Pytest defaults are `binary: pytest`, empty arguments, configured
`repo.python_test_roots`, one CPU, 8192 MiB and `delta_selection: all`.
`delta_selection` chooses `unit`, `db` or their union for canonical Main CI delta
receipts. Jobs sharing a `test_lane` must declare the same source; different
sources require separate lane declarations so empty selections skip coherently. Full mode collects all roots; PR impact lanes use the selector's
explicit test files or its `FULL_SHARDS` token. Empty delta arrays prove a
selection skip; missing/malformed receipts refuse execution.

Collection and execution share one canonical host admission. Declared pytest
jobs require pytest >=8.2. Exact paths and node IDs travel through private
argument files and a JSON node receipt loaded by the pytest plugin. Execution
collects only the selected files, then keeps exactly the receipted nodes and
refuses missing nodes. Large parametrized files do not exceed OS argument limits
and remain one pytest session per shard. Multiline file paths refuse instead of
being split or truncated. Collection errors
and globally empty collections fail. A nonempty shard must produce a pytest
call-phase receipt: an all-skipped run cannot claim body execution. Files are assigned deterministically to
shards; each shard executes its collected node IDs, preserving markers and
avoiding whole-root expansion. A shard with zero assigned nodes succeeds only
when the global collection was nonempty. Non-executing/cache-dependent pytest
arguments and worker counts beyond the declared CPU budget are rejected.
Inherited `PYTEST_ADDOPTS` is cleared; declare arguments in the hashed graph.
Configuration and executor share argument validation. Test selectors belong in
`roots` or the controller receipt, never in `args`. The supported executable is
`pytest`/`py.test` (including a venv path), or a Python/PyPy executable with the
exact `[-m, pytest]` prefix. Configured `-m` restrictions and the lane marker are combined with parenthesized
`and` for both collection and execution; the lane never replaces a configured
exclusion. When configuration repeats `-m`, pytest's effective last expression
is preserved. Option arities are explicit in
`scripts/ci_lane_pytest_args.py`; supported values such as `-k`, `-m`, `-o`,
`-n`, timeout and coverage settings remain accepted. An unknown option refuses
instead of guessing whether its following token is a test selector.

Shard weights default to file byte size. A job declaring
`pytest.durations: run_snapshot` balances on measured per-file seconds instead
(`scripts/ci_lane_durations.py` over the host store of
`scripts/ci_shard_durations.py`, namespaced by the job name). Each shard merges
the job's recorded slices and publishes them once as the run's snapshot; the
first publication wins and every sibling balances on that one file, so the
shards still tile the selection. An empty snapshot (first run) balances by size
and says so in the log; a file the snapshot does not list weighs the
partitioner's unmeasured default with the stale-map warning; a corrupt snapshot
or slice refuses the shard. After execution each shard merges its measured
setup+call+teardown seconds into its own slice (a write failure is a warning,
never a verdict change). The store is per host, so every shard of such a job
must run on the host holding its store.

`pytest.durations: committed:<path>` (hstack#2745) balances on a per-file map
COMMITTED in the checkout instead: a flat `{"<repo-relative file>": seconds}`
JSON file read from the checked-out COMMIT (`git show HEAD:<path>`, never the
working tree, so an untracked or locally edited copy cannot move one shard's
weights), so every shard reads the same weights on any host and nothing is
recorded back. The path must be a normalized,
repository-relative `.json` file (absolute, `..` and non-normalized spellings are
refused at sync). A declared map that is absent at the SHA refuses the shard; it
never falls back to byte size. Files the map does not list weigh the unmeasured
default with the same stale-map warning. A `shard_plan` job's planner weighs on
the same map. Any other `durations` value is refused at sync.

The committed file may also be the table the `suite_shards` group harvests
(`scripts/suite_shard_durations.json`): `committed:<path>#<lane>` names one of its
lanes, and `#<lane>` may be left out when it holds only one. A file weighs its
total seconds there. The table's paths must be spelled as the job's files are,
from the repository root (`population.root` is `.`): other paths match nothing,
and the shard's log then says `0 measured`. The table counts, without naming them,
the files its harvest found no time for; that many unlisted files do not count as
stale. The log line of every shard on a committed file gives how many of its files
are measured and the share that is not, also below the warning's threshold, and
beside it the harvest's own count for the whole lane. A
table of another `schema_version`, or without the lane, refuses the shard.

`pytest.partitions: N` (hstack#2745, ported from QTP's pytest-unit) runs each
shard as N plain-pytest processes, concurrently, under the shard's one host
admission (`scripts/ci_lane_partitions.py`). The shard's files are split by
whole files on the shard's own weights (committed map, run snapshot or size)
into at most N nonempty groups, each with its own argument, selection,
call-receipt and duration-row files. Every partition must exit 0 AND leave a
test-body execution receipt; one that fails, dies by a signal or never executed
fails the shard, and the log names it (`partition 2/3: ...`). Duration rows from
all partitions merge into the shard's one slice. `N` may not exceed `cpu`, and
`N > 1` cannot be combined with xdist `-n` in `args`; both are refused at sync.
Because the N processes share one command line, `N > 1` accepts only allowlisted
`args` that write no per-process file (`PARTITION_SAFE_FLAGS`/`PARTITION_SAFE_VALUED`
in `scripts/ci_lane_pytest_args.py`); `--junitxml`, `--cov-report`, `-o` and any
other option are refused at sync and by the executor. A `--basetemp` is rewritten
to `<basetemp>/partition-<i>` so no partition wipes another's tmp files.

`N` is a request; the shard's memory decides the shape that runs
(`scripts/ci_partition_memory_plan.py`). One pytest process grows with the test
files it imports, so N large partitions side by side can exhaust a small box and
lose the shard to the kernel's OOM killer. The memory available is the smaller of
the job's `memory_mib` and the box's `MemTotal` less a reserve. From it the plan
caps the files one partition may hold, raises the partition count until the
largest one fits, and runs at once only as many as fit side by side, never more
than `N`. The log states every number of the decision and, after the run, the
peak resident memory of the largest process and any kernel OOM kill on the box,
also when the plan ends with one partition; on Linux a kill count that cannot be
read is a warning naming the cause.
On Linux an unreadable `/proc/meminfo` refuses the shard; a host without that
file is planned on `memory_mib` alone. A shard whose memory cannot hold one
partition of one file is refused.

`pytest.partition_memory` tunes it, for a job with `N > 1`: a mapping overrides
any of `base_mib` (504, a partition of one file), `mib_per_file` (8) and
`os_reserve_mib` (512); `false` starts all N together whatever they weigh.
Raise `mib_per_file` when the log warns that a process passed its plan.

A partition that outlives its job (the runner killed the job hard) is stopped by
the CI janitor's sweep 0, `scripts/reap_orphaned_ci_partitions.py`, once no
runner is above it and GitHub says its run is completed. Each repository's
janitor judges its own runs only.

A setup step that needs a container image pulls it by digest with
`python3 scripts/ci_image_pull.py --ref <registry>/<name>@sha256:<digest>`
(`--login` signs in with the job's token). It retries once when the registry
drops the connection and fails at once on anything else.

`pytest.working_directory` runs collection and execution from a sub-project
directory (for example `backend`), so pytest's rootdir, ini file and conftest
chain are the ones that directory's own runs use. It must be a normalized
relative directory inside the checkout: absolute paths, `..`, `.` and
non-normalized spellings are refused at sync, and the executor refuses a
directory that is absent or resolves outside the checkout. Roots, impact
selections and node receipts stay checkout-relative; every selected path must
lie inside the working directory (refused otherwise) and is rewritten relative
to it only on pytest's command line. A relative `binary` resolves against the
working directory. Undeclared, pytest runs from the checkout root and the spec
is unchanged.

`pytest.allow_empty_selection: true` is for a marker-filtered impact lane (for
example host tooling) whose explicit selection may legitimately hold no test of
its marker. When pytest finishes collecting an explicit selection (impact files
or a delta receipt) without error and keeps zero tests (exit 5, empty node
receipt), the shard passes and logs `EMPTY SELECTION ACCEPTED` with a
`declared empty selection` notice. It never applies to `FULL_SHARDS` or full
mode, which still refuse an empty collection, and a collection error, a usage
error or a missing receipt still fails. Undeclared or `false`, an empty
collection fails as before; any non-boolean value is refused at sync.

The generated `.github/ci-execution-contract.json` binds runtime checksums, commands, lane
partitioning, routing and test roots to the checkout. Sync and commit it with
the workflow. Controller and reducer reject a requested checkout whose contract
differs from the compiled workflow; resync instead of crediting an ancestor's
tests using a different graph. The trusted workflow itself verifies executor, collector, argument validator,
reducer, partition-helper and host-admission bytes; an older checker cannot approve its own
stale implementation. Jobs verify the exact requested commit before
and after setup and gates. A completion marker is written last.

The graph runs that runtime from `.github/hstack-execution/`, a directory sync
renders from the canonical `scripts/` sources whenever `ci_execution` is
declared. It never executes or verifies the consumer's `scripts/` copy of the
same name, so a consumer may keep `sync_exclude`-ing its own
`scripts/ci_unit_shard_files.py` (or never receive `scripts/ci-host-semaphore.py`)
without breaking the graph. Only the target path names a vendored file: an
exclude of `scripts/<name>` never removes it, and an exclude naming
`.github/hstack-execution/<name>` fails the sync, because every job would refuse.

The reducer covers every job, checking native outcomes, exact SHA, execution
mode and dependency closure. A missing receipt is UNKNOWN; a failed, cancelled
or unexpectedly skipped required job cannot pass. PR CI and Main CI require
the graph's successful matching SHA/mode before publishing green. A delta graph
cannot provide full-mode evidence. Canonical Main CI's existing full/delta gates
remain required alongside the declared graph; migrate commands deliberately to
avoid redundant execution. A configured graph alone is not consumer adoption
or live parity proof.

### Job permissions and shard resource policy

Each job may declare `permissions` as individual GitHub token scopes. Omitted
permissions default to `contents: read`; an omitted contents scope also retains
that checkout grant. `contents: none`, unknown scopes, all-write shorthand and
unsupported access levels fail during configuration. `id-token` accepts write or
none; `vulnerability-alerts` accepts read or none. Other documented scopes accept
read, write or none. Unspecified scopes receive no grant. Both PR and Main CI
callers grant the union of the graph's requested scopes because a reusable
workflow cannot increase its caller's token permissions. Each execution job then
receives only its own grants; the controller and verdict retain contents read.
GitHub can further restrict tokens on fork and Dependabot events; a requested
write grant does not override that platform policy.

A test job with a lane of multiple shards may set `max_parallel` to a positive
integer no larger than its shard count. This caps concurrent matrix jobs without
changing shard width, pytest worker count, or host admission pricing. A job may
also declare `concurrency` with `group`, boolean `cancel-in-progress` (default
false), and optional `queue` (`single` or `max`). `queue: max` preserves FIFO
waiting for shared shard pools; combining it with cancellation is refused.

```yaml
permissions:
  actions: write
  pull-requests: read
max_parallel: 5
concurrency:
  group: unit-pool-${{ matrix.shard }}
  queue: max
  cancel-in-progress: false
```

The example requires a bound test lane with at least five shards. The compiler
prefixes each group with `hstack-execution-<job-name>-` to separate execution jobs
and avoid a called job cancelling its parent workflow's concurrency group. The
remaining group is preserved verbatim, including shard and run/PR expressions.
Use a pool-wide group for deliberate cross-run OOM serialization; include a run
or PR identifier when serialization is intended only within that scope. These
fields enter the exact-checkout contract, so stale compiled policy is rejected.
Existing consumer resource guards must remain until adoption proves equivalent
admission and scheduling. This support alone does not prove live donor parity.

### Matrix fail-fast and a derived shard count

A matrix job may set `fail_fast: false` so one red shard does not cancel its
siblings and a red run reports every failing shard (Main CI's choice). Omitted,
the matrix keeps `fail-fast: true`. `fail_fast: false` on a job with no matrix
is refused. Fail-fast only cancels shards of that job's matrix, never another
job such as a quality gate.

Instead of a fixed lane `shard_count`, a test job may declare `shard_plan`. A
generated planning job, `hstack_plan_<job-name>`, then runs on the job's own
pool before the shards. It expands the job's selected files (the lane roots on a
full run, the impact or delta receipt otherwise) and estimates each file's
seconds: the job's run duration snapshot when `pytest.durations` is declared,
else `unmeasured_seconds`. It emits the SMALLEST count in `min..max` whose
packed shards each fit `target_seconds`. Only a shard holding a single file may
exceed the target. The shard job's matrix and `HSTACK_EXECUTION_TOTAL` come from
that output.

```yaml
fail_fast: false
shard_plan:
  min: 1
  max: 8
  target_seconds: 600
  unmeasured_seconds: 20
```

All four bounds are required. The bound lane must keep `shard_count: 1`: one
width source per job. `max_parallel` may not exceed `max`. When no count up to
`max` fits, when the selection holds no test files, or when the result is not an
integer within the bounds, the planning job fails loudly and the shard job never
runs. Nothing is clamped. A job without these keys renders and contracts exactly
as before.

## Check-run names

GitHub reports every job of a called reusable workflow as
`<caller job name> / <called job name>`, and the caller segment cannot be
removed. A graph job therefore reports, by default, as
`Declared PR lane execution / Execution pr · <job>` (PR CI) or
`Declared Main CI lane execution / Execution full · <job>` (Main CI).

An optional `check_name` pins the called segment exactly. It may use the
placeholders `{mode}`, `{shard}` and `{total}`; the last two need a sharded
`test_lane`, and a sharded job's `check_name` must contain `{shard}` so every
shard's name is explicit. Two jobs reporting one fully expanded name (per mode
and shard) in one mode, unknown placeholders, quotes, braces and the ` / `
separator refuse rendering: the merge gate would read two such jobs as re-runs
of one check. The
field enters the exact-checkout contract; an undeclared one leaves the contract
and the rendered workflow byte-identical.

```yaml
- name: guard_ratchets
  check_name: guard-ratchets            # Declared PR lane execution / guard-ratchets
- name: db_suite
  test_lane: db
  check_name: db-suite ({shard}/{total}) # Declared PR lane execution / db-suite (1/4)
```

The merge-gate readers (`tests_green_predicate.lane_matches`, used by
`guarded-gh-pr-merge.sh`, the `never_waived_checks` gate, the
`pr-merge-preflight.sh` advisory split and the focus drain) ALSO read a name
carrying the `Declared PR lane execution / ` prefix under its bare form. A
`merge_gate.never_waived_checks: [guard-ratchets]` entry is therefore satisfied
by the declared graph job; when a legacy inline `guard-ratchets` row and the
graph row both exist, both must be green. Consumer-local readers that compare
check-run names (deploy evidence, dashboards) must apply the same prefix rule.

## Planned gate shards and a stable aggregate check

A lane-free gate job may declare `shard_count` (2 to 64): the graph runs it as a
static matrix of exactly that many rows (declare `fail_fast: false` so every
row reports, as QTP's quality shards do), and each row reads its position from
`HSTACK_EXECUTION_SHARD` and `HSTACK_EXECUTION_TOTAL`. Its `check_name` must contain `{shard}`, and
`max_parallel` may cap concurrent rows. A test-lane job keeps taking its shard
count from `ci_lanes`; `shard_count` on it refuses.

`aggregate_check` names one check reported by the CALLER workflow, not by the
graph, so it carries the bare name (for example `quality`) that the merge gate,
`never_waived_checks` and deploy-evidence readers already compare; no
`Declared ... / ` prefix applies. PR CI and canonical Main CI each render a
small caller job of that name on the gate job's runner labels. It is green only
when the graph verdict's `gate_<job>` output equals `success <head SHA> <mode>`,
which it does only when GitHub's combined matrix result says every planned row
succeeded and the rows recorded the requested SHA and mode. A failed, cancelled,
skipped or missing row, a skipped graph and an empty output all fail it.

```yaml
- name: quality-shard
  modes: [pr, full]
  runner_labels: [self-hosted, quality-shard]
  shard_count: 4
  fail_fast: false
  check_name: quality-shard ({shard}/{total})  # Declared PR lane execution / quality-shard (1/4)
  aggregate_check: quality                     # quality
  gates:
    - name: Run the planned quality row
      run: bash scripts/quality-row.sh "$HSTACK_EXECUTION_SHARD"
```

In PR CI the caller job reads the graph invocation that runs the gate job,
including a `pr_after` invocation. The caller job runs only in the modes the
gate job declares. Without `focus`
in its modes, an active focus window skips it on PR heads: the check is
deferred with the graph, never reported green, and the focus restore rerun
reruns it. Main CI runs it in `full`/`delta` when declared. The name must
differ from every name the rendered graph reports (declared jobs and the
generated `Execution control/verdict` and plan jobs, in every mode and row),
from other aggregates and from
every check the rendered caller workflow already reports (`CI gate`, `lint +
typecheck + tests`, ...), because a name reader would otherwise read two rows as
one check and a green aggregate could stand in for a red gate. Commit-status
spellings (`ci`, or any name containing `/`) are refused for the same reason. Undeclared, the
graph, its contract and both callers are unchanged.

## Structural checks retained during focus

Add `focus` to the modes of cheap structural/domain jobs that must still run
while heavy PR CI is deferred. Focus jobs must have no test lanes; they execute
mandatory gates, not pytest shards. Their required prerequisites must also
support focus. An explicitly optional non-focus prerequisite may remain skipped
under the existing proved-skip policy. Split heavy coverage work into a separate
job whose modes omit focus, rather than making a retained gate conditional.

When at least one focus job is declared, PR CI calls the graph with mode `focus`
only while both protected focus controller outputs are literally active/hold
true. The graph needs no shed lane-selector receipt: all test lanes are false,
retained gate jobs run, and other jobs must be skipped. The reducer checks native
outcomes, exact SHA and focus mode; a failed, cancelled or unexpectedly skipped
retained check refuses completion. Normal PR, delta and full modes retain their
original obligations. Main CI never accepts focus evidence as full proof.

The existing required `managed-drift-guard` check keeps its name and its drift
scan. With declared focus jobs it also needs the graph, and its last step
requires the graph's successful result with the exact SHA and PR/focus mode.
The existing focus merge presence gate therefore waits for and enforces
retained checks without introducing a new waiver or an optional check that
could be shed. Outside focus it also enforces the normal PR graph. It stays one
job: a second job conditionally named `managed-drift-guard` would collide on
that key wherever the template is read statically. With no declared focus jobs,
the original drift job and focus deferral behavior remain. Existing consumer structural checks stay in
place until actual rendered gates and admission prove equivalent.

## Linux whole-host admission route and kill switch

A consumer that runs graph jobs on a measured whole-host Linux pool declares
`ci_execution.linux_admission` (hstack#2661):

```yaml
ci_execution:
  linux_admission:
    route_env: LOSEIT_LINUX_CI_ROUTE
    shell_entrypoint: /opt/loseit-ci/current/scripts/linux_ci_shell.py
    ephemeral_runner_prefix: loseit-eph-          # optional
    kill_switch_variable: LOSEIT_LINUX_LANE_ROUTING_DISABLED   # optional, with:
    fallback_runner_labels: [self-hosted, macOS, ARM64]
  jobs: [...]
```

Every job whose `runs-on` may land on Linux (self-hosted, naming neither macOS
nor Windows) then has each `run` step enclosed by a dispatcher shell. The step's
route is `admit` on a non-ephemeral self-hosted Linux runner and `plain`
elsewhere; `admit` execs the consumer's immutable admission shell, `plain` a
plain bash, and a missing or unknown route refuses with exit 75. `uses:` steps
stay outside. A Linux job declaring `services` or `container` is refused,
because those escape the run-step shell. With the kill switch, setting the
repository variable to `true` moves every such job to the fallback labels with
no PR; the route then evaluates to `plain` by itself. Without the block the
graph renders byte-identically. Nothing here installs or activates a host.

Workflows outside the graph are enrolled the same way, offline:
`python -m hstack.linux_ci_enrollment --repo . --output <new dir outside the repo>`
writes the enclosed workflows (original bytes kept apart from the route and
shell fields), `workflow-policy.json` (each file's SHA-256 and its jobs' modes)
and `linux-ci-workloads.json` (the whole-host reservation per admitted job), for
review; it applies nothing. A job reviewed to stay outside admission is listed in
`linux_admission.measured_lightweight` (`workflow`, `job`, `sha256` of the exact
workflow bytes, `why`); any change to those bytes refuses until re-reviewed.
