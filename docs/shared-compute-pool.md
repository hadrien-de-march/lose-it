# Shared compute admission — consumer guide

When several repositories, CI runners, research jobs, trainers and deploy
checks share one host, they all enter ONE scheduler: hstack's `host-compute`.
Each request declares CPU slots, memory in MiB and GPU occupancy; the host's
configuration declares total capacity, a reserve for the operating system and
long-lived services, per-class profiles, weights and priorities. Admission is
atomic across all three resources. These are COOPERATIVE reservations: thread
environment caps are not OS quotas, so a program that ignores them is not
constrained.

This page says how a consuming repository plugs into that pool. The scheduler
itself — configuration schema, supervision, crash recovery, guard protocol and
configuration changes — is documented once, in hstack's
`docs/host_compute_pool.md`; read it before changing a host's pool.

## Classes

Every request names one class: `research`, `training`, `deployment`, `ci` or
`local` (an agent's local test run). Absent an explicit `priority` object the
ranks are `deployment` 3 > `ci` 2 > `training` 1 = `research` 1 > `local` 0.
Among class heads that fit, the highest rank enters first and equal ranks take
weighted turns. Weights govern queued admission only: they never interrupt
running work and do not promise equal elapsed CPU time. FIFO within a class,
plus aging of the oldest large request, keeps a stream of small requests from
starving an older one. Map your workloads honestly: a deploy-candidate check is
`deployment`, an ordinary PR lane is `ci`.

## Requesting work

```bash
host-compute run --config <absolute pool config> --class research --label <name> \
  --cpu 4 --memory-mib 8192 --gpu 0 --wait-seconds 7200 -- <command> <args>
host-compute status --config <absolute pool config> --json   # queue, running jobs, owners
```

- **Resources travel as structured flags, never inside the command's argv.**
- **An omitted resource uses the class's declared profile.** There is no
  guessed default: no profile and no flag refuses.
- **CPU must cover the job's real fan-out** (e.g. pytest-xdist workers), and
  **memory must cover the job's whole peak**, including any database or
  container the job starts. A persistent VM or serving process that a container
  runtime hides from the host's process table belongs in the host reserve, not
  in "free" memory.
- Exit status is preserved; `75` is an admission or safety refusal, never a
  test failure; `124` is a configured runtime deadline.
- **To lower a job's priority, pass `--payload-nice N` (1–19); do not wrap
  `host-compute run` itself in `nice`.**
  - **Why:** the wrapper would also slow the supervisor and its running-guard
    probes, for good, because an unprivileged process never lowers its niceness.
    On 2026-10-29 a research supervisor measured at nice 5 (hstack#3369).
  - **How:** the payload is started through `nice`, which execs it in place, so
    it keeps the pid, process group and start time the pool tracks.
  - **N is absolute.** When the supervisor already runs at N or higher, the
    payload inherits that, and the run says so.

**An `orphaned` admission in `status`** belongs to a job whose supervisor was killed. The next queued job and the host
janitor's tick free it once every process that could act for it is proven gone and the completion hook reports the
drain. To see what holds it, run `host-compute reclaim-orphans --config <absolute pool config>`: a dry run that names
each reading in the way. `--apply` frees what is proven; nothing else ever should.

CI lanes do not call `host-compute` directly: they go through
`scripts/ci-host-semaphore.py run`, which enters the pool when the host has one
and otherwise falls back to its lock-file semaphore (flock slots plus a memory
gate). `scripts/run-local-quality-gate.sh` uses the same gate for local runs.

## Host opt-in

A host opts in by having a pool configuration — `HSTACK_COMPUTE_CONFIG`, else
`~/.config/hstack/compute-pool.json` — and the executable named by
`HSTACK_COMPUTE_BIN` (default `~/.local/bin/host-compute`, a route symlink into
a versioned runtime installed with `hstack compute-pool install-runtime`).
The configuration is host-local and never lives in a synced checkout.

An explicitly configured path that is missing, an invalid configuration,
inaccessible state or a missing executable REFUSES work. Only an absent
IMPLICIT configuration selects the lock-file fallback. On a host that declares
itself shared, put `HSTACK_COMPUTE_POOL_REQUIRED=1` in each runner's `.env`:
then even an absent configuration refuses (exit 75) instead of letting lanes
silently leave the shared accounting while every other class still waits on the
pool. A lane may declare `HSTACK_COMPUTE_POOL_DISABLED=1` to stay on the flock
semaphore; combining the two is refused as a configuration error.

Size the reserve and the class profiles from measurements of THIS host. An
example configuration's numbers illustrate the admission arithmetic; they are
not a production sizing.

### Two runner users on one host (shared mode, hstack#3336)

When two runner users on one box must take ONE whole-host lease (for example
QTP's `runner` and hstack's `hstack-runner` on a shared Linux box), declare both
in the pool configuration:

```json
"peer_uids": [1000, 1001],
"group": "ci-pool",
"state_dir": "/var/lib/ci-pool/state"
```

- **Both keys or neither.** Without them, every state file and directory must
  be owned by the running uid with no group or world bit, as before.
- **Trust rule.** Pool state is trusted when its owner is a listed uid, its
  group is `group`, and it has no world bit. Anything else refuses, naming the
  path and the observed owner, group and mode. The running uid must be listed,
  and `group` must exist on the host.
- **Root pre-creates the state directory** as `root:<group>` with mode `02770`,
  under a root-owned parent with no group or world write above it. A runner
  never creates it in shared mode. A missing directory, or one that is not
  setgid, refuses loudly.
- **What runners create.** Files are `0660` and subdirectories setgid `02770`.
  Group bits are restored after creation, so a runner's umask cannot hide state
  from its peer.
- **Liveness and signals.** A peer's process is read as alive (`kill(pid, 0)`
  answering EPERM) and never signalled. Each job only signals the process groups
  it owns.

## The guard

The configuration's `guard.command` runs before every admission and while jobs
run. The canonical one is `host-compute-guard` (installed with the runtime),
configured by one settings file: it refuses below a reclaimable-memory
percentage (`min_available_percent`), while a benchmark lock file exists, while
an inference port has an established connection, or while a trainer runs that
is not an enrolled `training` job (the pool's separate `memory_floor_mib`
gates admission on an unused-memory floor). A refusal at
admission queues the request; a refusal at runtime drains the classes listed in
`guard.running_classes` (default: every class). An unreadable measurement
refuses rather than guesses.

### Local inference: a loaded model holds a share, a request in flight drains nothing

A benchmark lock is exclusive and drains. A local model server is different: its
per-request in-flight marker belongs under the guard settings' optional
`inference_markers`, which the guard reads and names but never refuses on, so a
request in flight neither holds back admission nor kills a running job. What a
LOADED model holds is the pool config's optional `inference_reservations`
(`{"dir": ..., "exempt_classes": ["training"]}`): the model server keeps one
file per loaded backend there, and admission subtracts the live files from usable
capacity, so new work waits for the model's share while admitted jobs run on.
A file whose backend is gone is ignored and named, never held forever. Both keys
need a runtime that contains them, and the pool key is a drained reconcile (see
docs/host_compute_pool.md).

### Changing the drain policy live (`guard.policy_file`)

The pool config is bound to the sha256 of its bytes. Editing it refuses every
call until a drained reconcile. `guard.policy_file` names a separate JSON file
that the running guard re-reads at every decision:
`{"version": 1, "running_classes": ["training"]}`.

- **Valid file:** it overrides `guard.running_classes` and is copied to
  `policy.last-good.json` in the state directory.
- **Unreadable or invalid file:** the last-good copy applies, or
  `guard.running_classes` when there is none. A stderr line names the reason
  on every read, so a broken edit never drains a job the last valid policy kept.

Validate a file before installing it with
`python3 -m hstack.compute_pool.live_policy check <file>`. Install it with an
atomic rename (hstack#3369).

**Yielding to local inference (`coexist_classes`).** The file may also list
`"coexist_classes": ["research"]`. While the running guard reports an in-flight
inference marker (`inference_markers` in the guard settings), every process of
an admitted job of a listed class is raised to nice +10. On macOS it is also put
on background QoS (`taskpolicy -b`), so a model request keeps the performance
cores. The job is never stopped or killed.

- **Duration:** an unprivileged process cannot lower its nice value again, so
  the demotion lasts until the job ends. On an otherwise idle host a nice +10
  process still gets a whole core.
- **Default:** absent, the list is empty and nothing is demoted.
- **Training:** `training` is refused in it, because it is pinned to drain.
- **Mixed versions:** the guard reports the markers only when the pool's own
  caller asks for them (`HSTACK_COMPUTE_GUARD_REPORT_INFERENCE=1`). An older
  parser, which accepts exactly `version`, `admit` and `reason`, therefore never
  sees the extra key.

**Sharing by need (`allocation`, `need_floors`, `max_cpu`).** Three optional knobs
change how the pool shares capacity between classes. The operator ruled that
allocation follows measured need, not a fixed key (hstack#3369, 2026-10-23).

- **`"allocation": "need"`** changes which class head that already fits goes
  next. The default `"turns"` keeps the weighted cyclic order by rank.
  - A class holding fewer CPUs than its `need_floors` entry goes first, by rank.
  - Beyond the floors, each class is entitled to the usable CPUs in proportion
    to its demand: the CPUs it holds plus the CPUs it has queued. The head of the
    class furthest below that share goes next. Rank, then queue order, breaks
    ties.
  - What fits is decided exactly as before, and so are the aged-head reservation
    and the backfill proof. This mode never admits a job that `turns` would
    refuse for capacity.
- **`"need_floors"`**, for example `{"ci": 1, "research": 2, "local": 1}`, maps
  a class to CPUs. A floor of 1 means "one job". It is refused unless
  `allocation` is `"need"`.
- **`"max_cpu"`**, for example `{"research": 6}`, caps the CPUs one request of
  that class is granted, at the measured plateau beyond which more workers are
  not faster. A larger request is admitted at the cap, with one stderr line. The
  job's thread variables (`OMP_NUM_THREADS` and friends) carry the grant.
- **Default:** all three are absent, which keeps today's behaviour.

**Pausing on a measured SLO breach (`slo_pause`).** With `coexist_classes` set, the
file may also hold an `slo_pause` object. It stops (SIGSTOP) an admitted job of a
coexist class while BOTH hold:
- inference is in flight;
- the local model measurably misses its SLO.

The measurement comes from the per-request records every hllm mlx_vlm backend
writes to `<metrics_dir>/<model>.jsonl`. A window breaches when at least
`min_requests` (default 2) records of the last `window_seconds` have a median
`decode_tok_s` under `decode_floor_tok_s`, a median `prefill_tok_s` under
`prefill_floor_tok_s`, or a median `ttft_s` over `ttft_ceiling_s`. At least one of
those three limits is required.

The job is continued (SIGCONT) once it has been clear for `resume_after_seconds`.

- **Example:** `{"metrics_dir": "/Users/<you>/.hstack/hllm/metrics",
  "window_seconds": 300, "resume_after_seconds": 120, "decode_floor_tok_s": 10}`.
- **Nothing is killed.** A paused job resumes where it stopped.
- **A paused job is never stranded.** It is continued when its class or
  `slo_pause` leaves the policy. Every drain sends SIGCONT right after its
  SIGTERM, so a paused job's own shutdown handler runs, rather than a SIGKILL at
  the end of the grace.
- **Unreadable records never pause anything.** The reason is said on stderr.
- **Default:** absent, which means never pause. The operator ruled that pausing
  waits for a measured breach (hstack#3369).

## Containers started inside an admission

Host process-group absence does not prove work inside a container VM finished.
A job that starts containers should use run-scoped compose project names
derived from its admission, and the pool's `completion` hook should verify
those exact projects are stopped and removed before releasing the reservation.
Container or probe failures RETAIN the admission; unrelated projects are never
reaped.

## Rollout checklist

1. Inventory every heavy entrypoint on the host — CI runners, trainers,
   research launchers, deploy checks — including copies installed outside the
   repositories. A source change does not update a copy.
2. Route each through `host-compute` (or `ci-host-semaphore.py`) before
   enabling the pool; anything left outside it competes unaccounted.
3. Drain old-style callers, or reserve their measured resources, before
   activation.
4. Never stop CI runners around a live job: use drain-first
   `scripts/runner-maintain.sh`.
5. Record queue time, execution time, resource peaks and terminal reasons
   separately for the first ordinary runs. A wait at admission is a contention
   observation, not a test result.
