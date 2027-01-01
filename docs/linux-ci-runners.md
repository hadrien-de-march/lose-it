# Linux CI runners — operator guide

Self-hosted Linux boxes that carry the Linux half of the CI runner pool, built
and guarded by the opt-in `linux_runners` template group
(`templates.linux_runners: true` in `.hstack.yaml`). This page says WHAT the
group builds on a box, WHY each piece exists, and the operating rules that past
incidents made load-bearing. Every name below is derived from your
`.hstack.yaml`: `<slug>` is `repo.slug`, `<PREFIX>` is `repo.env_var_prefix`.

Companion pages: [hcloud-ci-scaler.md](hcloud-ci-scaler.md) (throwaway boxes
rented per queued job), [shared-compute-pool.md](shared-compute-pool.md)
(admission on a shared host) and [ci-optimization.md](ci-optimization.md)
("Runner Priority on a Shared Self-Hosted Pool").

## The host inventory decides what may be provisioned

`linux_runners.provisioning.inventory` names a JSON file your repository owns:

```json
{"hosts": {"ci-box-1": {"address": "203.0.113.1", "role": "ci", "extra_labels": ["advisory"]},
           "app-1":    {"address": "203.0.113.9", "role": "app"}}}
```

Only a host declared with `linux_runners.provisioning.ci_role` (default `ci`)
is ever provisioned. A host with another role, an address shared with a
differently-roled entry, an undeclared host and an unreadable inventory are all
refused BEFORE any ssh — CI must never land on a box that runs production work.
The inventory is also the runner-host list every other tool reads:

```bash
python3 scripts/linux_runner_inventory.py list <inventory> --role ci
```

## Provisioning a box

```bash
bash scripts/provision-linux-ci-runner.sh <host>                 # full build
bash scripts/provision-linux-ci-runner.sh --verify-only <host>   # assert, change nothing
bash scripts/provision-linux-ci-runner.sh --guards-only <host>   # (re)install the box guards only
bash scripts/provision-linux-ci-runner.sh --liveness-only <host> # of the guards, the runner watchdog only
bash scripts/provision-linux-ci-runner.sh --janitors-only <host> # of the guards, the disk janitor only
```

The target needs working root ssh and a hostname matching `<host>`; the script
refuses otherwise rather than registering a runner under the wrong name. It is
re-runnable: an already-configured instance is unconfigured and re-registered.

The driver calls the stages in `scripts/provision-linux-ci-runner.d/` in order:

| File | Stages |
| --- | --- |
| `lib.sh`, `github.sh`, `config.sh` | logging, the remote-exec helpers, GitHub runner/label API helpers, the rendered configuration |
| `10-base.sh` | packages, the runner user, runner tarballs |
| `20-credentials.sh` | the opt-in `credential_copy` from a declared source host |
| `30-toolcache.sh` | the optional root-owned Python toolcache (see "The toolcache libpython trap") |
| `40-register.sh` | registration with NO pool labels, the systemd drop-in |
| `45-box-guards.sh` | the liveness watchdog and the disk janitor with their timers |
| `46-update-guard.sh` | an automatic OS update never restarts a running job (see "The update guard") |
| `50-finish.sh` | pool labels (LAST), then verification |

Two invariants hold across all of them, both of them past defects in the donor
consumer:

- **Every multi-command remote block runs under `set -euo pipefail`.** A bare
  `ssh host 'a; b; c'` returns only `c`'s status — that is how a failed
  listener restart followed by a successful one read as success, and a box with
  a dead listener got labelled.
- **Every GitHub API lookup is explicitly checked.** A failed label read must
  never fall through as "no pool labels attached": that is the fail-open
  direction, and the next stage restarts the service. "Absent" and "could not
  tell" stay distinguishable, and the latter aborts.

Every knob is a `linux_runners.provisioning` key (`instances`, `runner_version`,
`packages`, `service_overrides`, `extra_stages`, `tenancy`, `python_toolcache`,
`retired_labels`, …); the group README (`templates/linux-runners/README.md` in
hstack) carries the full table with defaults.

### Sharing a box another repository owns (`tenancy: guest`)

`tenancy: owner` (the default) provisions the whole box. `tenancy: guest`
registers only this repository's runner(s) on a box another repository owns: no
packages, the runner user is never added to `docker`, the box guards are left
to the owner (a second janitor would prune the owner's docker state on its own
idle census), and a proof run as the guest user refuses unless it cannot write
the docker socket, has no passwordless sudo and reads no other runner's `.env`.

## The order is load-bearing: register UNLABELLED, label LAST

**A runner is schedulable the moment it registers with pool labels** — not when
it is finished, not when a healthcheck passes. From then on real jobs land on
it, and every remaining provisioning step that restarts the service kills them.
Measured on the donor fleet: a real `structural-ratchets` job was handed to a
half-built box and killed 0.2 s in by the drop-in restart; two other jobs were
cancelled the same way within ten seconds.

So the script:

1. **quiesces** — strips every pool label the box can carry from any existing
   registration, then polls `.busy` until false (bounded; it refuses rather
   than restart a runner under a live job);
2. installs everything;
3. **registers every instance with NO pool labels** (GitHub's defaults
   `self-hosted`, `Linux`, `X64` only). An unlabelled box takes no job, because
   every self-hosted job must name a pool label (or `macOS`);
4. restarts services and installs drop-ins — while the box is unschedulable;
5. **only then adds the pool labels**, one API call per instance.

The same rule binds manual work on a live box: never restart or reconfigure a
runner while it carries pool labels. Strip the labels, wait for `busy=false`,
do the work, re-add the labels last. A pool label no instance gets any more
belongs in `retired_labels`, so a re-provision still strips it and verify
refuses it.

**Keep every self-hosted job naming a pool label.** A workflow job on bare
`runs-on: [self-hosted]` matches a stripped box and defeats the quiesce. The
runner-priority test (`tests/test_ci_priority_routing.py` in hstack) pins which
jobs may ask for which pool; mirror it in your repository.

## Several runner instances per box

`linux_runners.provisioning.instances` declares one `{suffix, dir, labels}` per
runner. The pattern that earned its place: a work-pool instance plus a
dedicated review-only listener, so an agent-review job is never starved behind
a long test shard on the same box. Each `dir` is a dedicated absolute directory,
distinct from and not nested in another instance's. `{host}` in a label is the
box name: give instance 0 a per-box label such as `box-{host}` — it is not a
pool label, it is how the stack reaper (below) pins one job to each box.

## Box guards

Two guards run ON the box from a systemd timer installed by `45-box-guards.sh`
(skipped under `tenancy: guest`). The box holds no GitHub token by design, so
both decide from box-local readings only.

### The update guard — `/etc/needrestart/conf.d/<slug>-keep-running-work.conf`

**The defect.** Ubuntu installs security updates by itself, and `needrestart` then restarts every service that uses
a replaced library. An update of `libc6` stopped a runner in the middle of an Agent Review, and with `docker` it
stops every container under the jobs.

**The guard.** One file in needrestart's `conf.d` keeps `actions.runner.*`, the repository's own `<slug>-*` services,
`docker` and `containerd` running. Updates stay on; needrestart still lists these units, and each takes the new
library at its next start. It is no timer: a full run and `--guards-only` write the file, and they and
`--verify-only` prove its effect with needrestart's own rule over the box's whole configuration. A box set up before
this guard existed fails `--verify-only` until one `--guards-only` run, which touches no runner. Way back: delete
the file. A box without needrestart needs none, and a `tenancy: guest` never writes it: it is box-wide.

### Liveness watchdog — `<slug>-runner-liveness.timer` (every 60 s)

**The defect.** An actions-runner listener can go GitHub-`offline` while its
systemd unit stays `active` with zero restarts: after a broker transport error
its `_diag/Runner_*.log` shows `_getMessagesTokenSource is already disposed`,
a back-off line, and then silence. The process lives and never polls again;
only a unit restart recovers it.

**The signal.** A healthy `Runner.Listener` always holds at least one
ESTABLISHED TCP connection to port 443 (its broker long-poll) — measured 1-5
on idle and busy listeners alike, never 0. Each tick counts them per listener
pid; at **3 consecutive zeros** the listener is wedged and the tick restarts
the unit it resolves from `/proc/<pid>/cgroup`, never the box's other instance.

**It never restarts a listener with a job in flight.** A wedged listener that
still owns any live child is logged and left alone until the child exits. The
restart goes through a protected handoff — SIGSTOP the listener, confirm every
task reads state `T`, re-verify its identity (comm plus start time) and
re-check for children under the stop, then restart — because a scan followed
by a restart races a fork. Every refusal path SIGCONTs what it stopped.

Anything the tick cannot read (no `ss`, an unreadable cgroup, a non-runner
unit, an unparseable census) is a loud error and a non-zero exit that restarts
nothing. A stopped unit is not a finding: that is systemd's business.

```bash
systemctl is-active <slug>-runner-liveness.timer
journalctl -u <slug>-runner-liveness.service -n 50   # every tick
tail -20 /var/log/<slug>-runner-liveness.log         # actions only
```

Overrides: `<PREFIX>_LIVENESS_*` (`PROC_ROOT`, `STATE_DIR`, `LOG`, `KILL_CMD`,
the library paths).

### Disk janitor — `<slug>-runner-disk-janitor.timer` (every 10 min)

**The defect.** Nothing on a CI box prunes anything. Measured on the donor
fleet: a test lane failed for want of 2 GiB on a box whose root held a 10.7 GB
docker build cache, 100% reclaimable; the whole fleet sat at 72-84% used the
same day — every box a few gigabytes from the same failure.

**What it reclaims.** Only regenerable bytes — docker build cache, dangling
images, stopped containers, old `_diag` logs, `_work/_temp` — plus the separate
`/tmp` filesystem, only on an IDLE box and only past an age grace window. It is
threshold-driven: below the high-water mark a tick logs a no-op with its
reading.

| Override (`<PREFIX>_DISK_JANITOR_…`) | Default |
| --- | --- |
| `HIGH_WATER_PCT` | 78 |
| `MIN_FREE_KIB` | 8 GiB |
| `TMP_HIGH_WATER_PCT` | 70 |
| `TMP_MIN_FREE_KIB` | 512 MiB |
| `DIAG_MAX_AGE_DAYS` | 3 |
| `GRACE_MINUTES` | 30 |
| `FS`, `TMP_FS`, `LOG`, `RUNNER_DIRS` | the root fs, `/tmp`, `/var/log/<slug>-runner-disk-janitor.log`, every instance dir |

## Room before a job

A disk that fills in the middle of a job ends it with `No space left on device`, which reads like a red test. The
job-start hook `scripts/lib/linux_runner_job_start.sh` reads the free disk of `/` before the first step of each job:

| Free disk | What happens |
|---|---|
| at or over `warn_below_mib` | the job starts, nothing is said |
| under `warn_below_mib` | the job starts, with one warning per `warn_every_minutes` on that machine |
| under `refuse_below_mib` | a clean-up, then a wait, then the job is refused |
| cannot be read, no answer in 10 s, or impossible | the job starts, and a warning says why it is unchecked |

A refused job fails in its "Set up runner" step with exit 75 and the message `CI machine disk full, not a test failure`,
with the machine, its free disk, the limit, what was tried and, where a root janitor measured it in the last hour, the
largest folder on that disk. A step marked `if: always()` can still run after it. Run the job again: another machine can take it.
GitHub does not move a refused job by itself, and nothing here runs it again. A pool machine then makes room or leaves
before it takes another job ("A full disk between jobs" in `docs/hcloud-ci-scaler.md`). When every machine is under the
limit, every job is refused after its wait, each naming its machine; the wait keeps a queue from failing in a few
seconds. There is no switch for one job: the limit is a setting.

The clean-up (`scripts/lib/linux_runner_room.py clean`) runs with the rights of the runner's account, for at most
`clean_seconds`. It removes the build cache unused for 8 hours. When the starting job is the machine's only one, it
also removes images without a name that no container uses, and the account's pip and npm download caches. Beside another
job every image stays: a build served whole from the cache hands that job an old image with its old times. An image with
a name always stays here. On a permanent machine the root janitor runs the docker part itself every 10 minutes, once the
disk is over its mark: beside live jobs the build cache, without one the images without a name too. It stops that part
after 120 s, and the measure of the largest folder after 250 s; the tick then fails and its other steps still run. The
disk is read again after each of the two, and the other steps decide on that reading.

```yaml
linux_runners:
  disk_room:                # optional; these are the defaults
    refuse_below_mib: 3072  # 0: never refuse
    warn_below_mib: 5120    # 0: never warn; else not under refuse_below_mib
    warn_every_minutes: 60
    clean_seconds: 120
    wait_seconds: 90
    # next_hook: /opt/ci/fence.sh  # a job-start hook that `bash -e` runs after this one: a runner takes only one
```

A `next_hook` that is this hook itself, also through a link, refuses each job and says so: it would start itself without
end.

A machine of the pool has the hook from its image ("Room before a job" in `docs/hcloud-ci-scaler.md`). A permanent
machine receives the files with its janitors, in `/usr/local/lib/<slug>/`, and runs the hook only once an operator
enrols each of its listeners:
`scripts/drain-linux-ci-runner.sh --known-hosts <file> --job-start-hook /usr/local/lib/<slug>/linux_runner_job_start.sh <host> <instance> configure`.
A review box keeps its own hook.

## The toolcache libpython trap

`actions/setup-python`'s Linux interpreter is built `--enable-shared` with no
rpath (`ldd` reports `libpython3.X.so.1.0 => not found`). The action exports
`LD_LIBRARY_PATH` into the job, so pytest runs — but every test that spawns the
interpreter under a SCRUBBED environment (`env -i`, a hand-built `env=` dict)
exits `rc=127`. macOS builds carry an rpath and never hit this. Measured on the
donor fleet: ~120 of 185 failures across four Linux shards were this one cause.

An `ldconfig` in a job-completed hook is one job too late: the first job
installs the interpreter and fails before the hook runs. So
`linux_runners.provisioning.python_toolcache` (`{version, release}`) installs
that build ONCE during provisioning, into a root-owned tree whose `lib` alone
goes into `ld.so.conf.d`, and links each instance's
`_work/_tool/Python/<version>/x64` to it with the `x64.complete` marker —
`setup-python` then reuses it with no workflow change. Verification is the
failure's own shape: the interpreter is run under `env -i` as the runner user.

`ldconfig` does not glob directory entries, so the pin is per version: when
`setup-python` resolves the next patch release, bump `python_toolcache` and
re-provision. The structural fix is to stop needing it — install the lane's
interpreter with a build that carries an `$ORIGIN` rpath.

## The Linux portability lane

`scripts/ci-linux-portability-lane.sh` runs your script suite inside your own
deploy-gate container, as a pre-merge signal for BSD-vs-GNU userland
divergence that macOS-only CI cannot see. It is configured by
`linux_runners.lane` (`compose_service`, `gate_script`, `admission_gate`,
`selection`, `workers`, …). The checkout is never bind-mounted: on a Mac host
the colima virtiofs share holds one host file descriptor per guest-cached
inode, and bind-mounted lanes filled the host file table in about four hours.
The tree is streamed into a run-scoped named volume instead
(`scripts/workspace-volume.sh`).

## Leaked compose stacks

A SIGKILLed CI job leaks its compose stack. `scripts/gc-orphaned-ci-stacks.sh`
reaps a stack once GitHub reports the owning run `completed`. A Linux box holds
no git credential, so the reaper runs from the scheduled workflow
`.github/workflows/ci-stack-reaper.yml` with the job's own `GITHUB_TOKEN`, ONCE
PER BOX, pinned by the per-box label. Enable it with
`linux_runners.stack_reaper` (`runs_on` must name `{host}` exactly once).

## Disk a runner host gets back while it works

The root janitor above reclaims only while NOTHING runs on the box, which a box
with several runners rarely is. Two more steps of `ci-stack-reaper.yml` judge
each thing on its own proofs. They are on with `linux_runners.stack_reaper` and
are a **dry run** until `host_reclaim.apply: true`: the job log then lists every
path as "would remove", with its size.

| Step | What it gives back | What must be proven first |
| --- | --- | --- |
| `scripts/ci_host_leaked_stacks.py`, every tick | containers of a finished remote test run (`<slug>-agent-pytest[-<lane>]-<run id>-<attempt>[-app]`), the untagged images only they ran from, then every dangling anonymous volume, theirs included | GitHub reads the run `completed`; every container is older than 30 min, every volume than 8 h; no process on the box carries the run's id. One unreadable run removes nothing |
| `scripts/ci_host_reclaim.py`, only below `free_floor_mib` | `bin.<v>`/`externals.<v>` older than the version the listener runs, `_diag` files older than 7 days, superseded `uv` and `Python` versions, the bytecode caches | the runner is on no job, by the box's processes AND GitHub's busy flag; nothing holds the path (process, open file, container mount), a log's included. A tool cache also waits 30 min after the last job |

The version a listener runs from, a staged newer version, the newest `_diag`
logs, a `python_toolcache` that provisioning placed, named volumes and tagged
images are never removed. The runner that runs the job counts as idle: its one
job is the reclaim.

```yaml
linux_runners:
  stack_reaper:
    host_reclaim:
      apply: true            # default false: print, remove nothing
      free_floor_mib: 6144
      project_prefixes: ["{slug}-agent-pytest"]
      bytecode_caches: ["{slug}-pycache"]
      runners_token_secret: RUNNER_HEALTH_WATCHDOG_ADMIN_TOKEN
```

GitHub's busy flag needs a token with Administration read, which a job's
`GITHUB_TOKEN` cannot have. Without the secret, only the runner that runs the
job is reclaimed; every other one is kept and the log says why. To look at a box
above the floor, run the script there without `--apply` and with a high
`--free-floor-mib`. `enabled: false` drops both steps.

## Review-pool failover

GitHub has no runner priority, so a review label carried by both the Linux
review boxes and the Macs keeps landing reviews on the Macs.
`scripts/review-pool-failover.py` (scheduled by
`scripts/install-review-pool-failover-launchd.sh` on the CI Mac) moves the ONE
review label on the Macs only: removed the moment a Linux review runner is
online, re-added after two consecutive polls see none. The label comes from
`ci_review_runner_labels`.

With a `review_failover` block (the named mode) it also fails over on STUCK
JOBS (hstack#5385): while a primary reads online, a job asking for the label
that stays queued `stuck_job_seconds` (default 180), or that GitHub cancelled
as "not acquired by Runner of type self-hosted" within
`not_acquired_window_minutes` (default 15), arms the fallbacks too. That
failover ends only once a primary COMPLETES a job, so a listener that flaps
online and offline cannot end it at once. Its latch is
`<state>.stuck.json` beside the hysteresis state. The queue read is bounded
(3 run listings, at most 10 job listings and 3 annotation reads a poll); when
it fails, the poll logs a WARNING: with no stuck-job failover active it keeps
the both-offline rule, and an active one HOLDS (DECIDED on hstack#5439), since
a read that saw nothing saw no primary complete a job.

An `on_demand` sub-block (plan row M8, hstack#4715) adds a second failover for
review jobs on the universal pool's review box (`pool-review`): the box's
just-in-time runners are its primaries, the Mac review listeners its fallbacks.
No primary online is that pool's idle state, so only the stuck-job signal arms
it, and it ends when a box runner completes a job or after `max_hold_minutes`.

## Review box: Agent Review on a fixed box of the universal pool

Reviewer logins (`claude`, `codex`, `grok`) live in a unix account's home, and
the scaler delivers no credential, so Agent Review cannot run on a throwaway
box. It runs on a FIXED box of the pool's **review kind** (hstack#4715): the
operator's rulings of 2026-11-26 chose the box (D1, `hstack-universal-ci-1`)
and retired every repository-specific runner ("move all runners to universal,
no repo specific runners"). So the box registers no listener: for each queued
review job of ANY pool member, the scaler mints a just-in-time runner and
starts it in a free review slot of the box, as the account that holds the
logins.

| Piece | What it is |
|---|---|
| `role: review` on a `linux_runners.pool.guest_boxes` entry | the box's declaration: pool-native (`dedicated_runners: []`), guests labelled exactly `[self-hosted, pool-review]`, `slots: N` (2 on a CX33). `hstack.linux_review_kind` refuses `pool-review` on any other box, kind, `pool_label` or dedicated label, so the scaler never buys a throwaway for a review and no other kind ever waits on that box. The scaler (directly supplied settings included) refuses the same, and hands the box's guests only a job that asks for `pool-review`: GitHub's subset rule alone would give them a job asking only for `self-hosted` (hstack#5074) |
| `runner_targets: {profile: universal-pool}` | derives `ci_review_runner_labels: [self-hosted, pool-review]`: a repository's review job asks for the kind |
| account `hstack-review`, home `/var/lib/hstack-review` (mode 0700) | holds the three reviewer logins; no login shell; refused in `docker`, `sudo` or any group that is root on the box; never `runner` or `ci-pool-guest`. Created by `install-review-box.sh install` |
| `/usr/local/lib/hstack-review/job-started.sh` and `/etc/hstack-review/slots` | the ONE host lock every review takes (below) |
| `/etc/hstack-review/reviewer.env` (root, mode 0600) | the reviewer tokens each review job is started with, and `HSTACK_TRUSTED_SOURCE=/opt/hstack-mirror` |
| `/opt/hstack-mirror` (root's, no remote) | the verified hstack mirror a review renders the pinned tag from, as on a pool image (hstack#5473). Installed and refreshed by `install-review-box.sh mirror --bundle-dir <dir>` |
| `/etc/ci-pool-guest/review-account` | written by `install-ci-pool-guest.sh --review-account hstack-review`: every slot job, of any member, runs as `hstack-review` in the slot's owner runner directory, with the hook as `ACTIONS_RUNNER_HOOK_JOB_STARTED`, the tokens file as its `EnvironmentFile`, `UMask=0077`, `HSTACK_TRUSTED_SOURCE=/opt/hstack-mirror` and the reviewer CLIs' PATH (`~/.local/bin`, `~/.grok/bin`, then the system's; `ci_pool_guest_slots.py`). The installer writes it last, once the runner and the scaler key are installed. The hook kills the `Runner.Worker` of any job but `ci.yml`'s `agent-review` and `agent-pr-review.yml`'s `review`, read from `GITHUB_REPOSITORY`, `GITHUB_WORKFLOW_REF` and `GITHUB_JOB` (hstack#5074), so none of its steps runs (a hook that only exits non-zero still lets an `if: always()` step run): GitHub may hand a slot's runner any job of its repository whose labels it carries. It does not bound a pull request that edits the review workflow itself |

**The host lock.** The slot count already bounds how many reviews the box runs,
under the guest slot's own lock. Each review also takes a slot of the
lane-counting host semaphore (`scripts/ci-host-semaphore.py`, slots mode)
through the job-started hook, in ONE lock directory: at most N reviews at once,
N from `/etc/hstack-review/slots` (2 on a new box, `--slots N`). The slot
follows the job's `Runner.Worker` and is an `flock`, so a job that dies frees
it. A review that finds no slot within 720 s, or whose lock cannot be taken,
runs anyway with a `::warning::` that carries the semaphore's own reason. The
lock bounds capacity; it is not a security boundary.

**The per-repository listeners are retired.** `install-review-box.sh` refuses
`install --repos-file` and `start` (`review_box_jit.py`), naming the ruling. A
box that an earlier install left with listeners is refused too: unregister
them and remove `/etc/hstack-review/repos` by hand first.
`scripts/mint-review-box-tokens.sh` only served those listeners.

**In this order.** `<review-box>` is the box's own `hostname`. The box needs
`/usr/bin/python3` with `python3-venv` (below), the runner's own dependencies (`bin/installdependencies.sh`
of the runner archive) and the three reviewer CLIs in `/usr/local/bin` (or in
the account's `~/.local/bin` or `~/.grok/bin`). In hstack's own checkout the
files are under `templates/linux-runners/scripts/`. Run
`install-review-box.sh` directly, never as `bash install-review-box.sh`: its
first line, `#!/bin/bash -p`, keeps the caller's `BASH_ENV`, functions and PATH
out of root's shell, and it refuses to run without it.

```bash
# 1. The account, its host lock and its tokens file; no listener.
ssh root@<review-box> 'mkdir -p /root/hstack-review-install'
scp scripts/install-review-box.sh scripts/review_box_*.py scripts/runner_log_rules.py \
    scripts/ci-host-semaphore.py scripts/ci_host_semaphore_part0?.py root@<review-box>:/root/hstack-review-install/
ssh root@<review-box> '/root/hstack-review-install/install-review-box.sh install --host <review-box> --slots 3'

# 2. The three reviewer logins, by the operator, as the account.
ssh -t root@<review-box> 'sudo -u hstack-review -H codex login'
ssh -t root@<review-box> 'sudo -u hstack-review -H claude setup-token'
ssh -t root@<review-box> 'sudo -u hstack-review -H grok login'
bash scripts/install-reviewer-token.sh --key CLAUDE_CODE_OAUTH_TOKEN --known-hosts <file> \
    --target root@<review-box>:/etc/hstack-review/reviewer.env

# 2b. The verified hstack mirror, from the newest bundle the scaler host stages (~/.<slug>/hstack-pool-mirror/<tag>).
scp scripts/hstack_pool_mirror.py scripts/hstack_pool_mirror_fs.py scripts/hstack_pool_mirror_trust.py \
    root@<review-box>:/root/hstack-review-install/
#     Each release lands at its own per-tag path under one staging parent, so a later release never nests
#     inside an earlier copy; earlier tags can stay.
ssh root@<review-box> 'mkdir -p /root/hstack-pool-mirror'
scp -r ~/.<slug>/hstack-pool-mirror/<tag> root@<review-box>:/root/hstack-pool-mirror/
ssh root@<review-box> '/root/hstack-review-install/install-review-box.sh mirror --bundle-dir /root/hstack-pool-mirror/<tag>'

# 3. The leak test, then every check the retired `start` made, with no listener; starts nothing.
ssh root@<review-box> '/root/hstack-review-install/install-review-box.sh leak-test'
ssh root@<review-box> '/root/hstack-review-install/install-review-box.sh ready --require-tag <tag>'

# 4. The review slots: three on the CX33 (4 vCPU, 7.6 GiB), each a third of it, every job as hstack-review. The
#    installer refuses slots whose MemoryMax add up past the box's RAM.
ssh root@<review-box> 'mkdir -p /root/ci-pool-guest-install'
scp scripts/install-ci-pool-guest.sh scripts/ci_pool_guest.py scripts/ci_pool_guest_slots.py \
    scripts/ci_pool_guest_mirror.py scripts/ci_pool_guest_runner.py scripts/actions_runner_release.py \
    scripts/runner_log_rules.py scripts/review_box_*.py \
    scripts/hstack_pool_mirror.py scripts/hstack_pool_mirror_fs.py scripts/hstack_pool_mirror_trust.py \
    root@<review-box>:/root/ci-pool-guest-install/
#    It downloads the runner release `actions_runner_release.py` pins and checks its sha256.
ssh root@<review-box> '/root/ci-pool-guest-install/install-ci-pool-guest.sh \
    --scaler-key <scaler key.pub> --slots 3 --cpu-per-slot 133 --memory-per-slot 2048M \
    --review-account hstack-review'
```

**A newer runner.** GitHub stops giving jobs to a runner version on a date it publishes (the board row
`ci_runner_version`), and a slot's runner does not update itself. Copy the scripts again and rerun the installer
with `--scaler-key` alone: it keeps the box's settings and stages the pinned release beside each slot's runner,
and each slot takes it at its own next start (`ci_pool_guest_runner.py`), so no running job is stopped.

Then a scaler bundle whose config carries the `role: review` entry is switched
in, and each repository moves its review label (`runner_targets`, or
`ci_review_runner_labels: [self-hosted, pool-review]`). `ready` is run before
the scaler serves the box: while a review runs, its slot unit runs as the
account, and `ready` names it. `ready` refuses a box that still records
per-repository listeners (`/etc/hstack-review/repos`, of any type) before its
checks, as `install` does; `leak-test` still inspects them (hstack#5074).

**What a review job runs (hstack#5407).** `ready` also runs, as the account
and on exactly a review slot's PATH, what the review job needs besides the
logins, and refuses the box until each holds:

- **gh**, knowing every `gh pr view --json` field the reviewer reads. gh
  itself is asked (`gh pr view --json` with no field lists the fields that
  build knows), never a version guessed at. Ubuntu's own gh 2.46.0 lacks
  `closingIssuesReferences`: install gh from GitHub's apt repository
  (https://cli.github.com/packages).
- **jq** (`apt-get install jq`).
- **each reviewer CLI that is installed**, at or above its row of
  `MIN_CLI_VERSIONS` in `review_box_jit.py`, the one table of the oldest
  releases whose output the reviewer parses: grok 1.0.89 (1.0.13 printed prose
  around a fenced verdict and no message).

**The trusted hstack source (hstack#5473).** A review renders the hstack tag the
pull request pins, to tell canonical files from consumer code. With no trusted
source on the box the job clones hstack with the consumer's own token, which
cannot read a private hstack: on 2026-11-30 the 0.15.18 sync reviews of three
consumers ran on this box with no render, graded the 15 files that release
adds as consumer code and were blocked by HIGHs on them. So the box carries the
pool image's verified mirror (`scripts/hstack_pool_mirror.py`, step 2b), every
review job gets `HSTACK_TRUSTED_SOURCE=/opt/hstack-mirror`, and `ready` refuses
a box whose tokens file does not name it, whose mirror the account cannot read
(`dubious ownership` when `/etc/gitconfig` lacks its `safe.directory` entries),
or which lacks a `--require-tag`, naming each. The mirror has no remote, so a
release reaches it only by a refresh: after each release tag, once the scaler
host has staged it, copy the newest stage to the box and rerun step 2b, then
`ready --require-tag <tag>`. `mirror` swaps the new mirror in atomically.

**The verifier venv (`python3-venv`).** The trusted render installs the pinned
hstack into a venv it creates with `python3 -I -m venv` (python3.12 when the
PATH holds it). Ubuntu ships `ensurepip` only in `python3-venv`, which the pool
image carries and a fresh box does not: on 2026-11-30 a consumer's 0.15.19
sync review on this box read `Using trusted local hstack source`, then
`trusted hstack render unavailable: failed to create verifier venv`, and graded
canonical files as pull request code. The installer installs no OS package, so
`install` refuses a box whose `python3 -m venv` fails, before it touches
anything, and `ready` creates a venv in a temporary directory AS the account on
the review job's PATH, removes it, and names `python3-venv` and `ensurepip` when
it cannot (`review_box_mirror.py`). The fix: `apt-get install -y python3-venv`
as root (`python3.12-venv` where python3.12 is not the default python3), then
rerun the verb.

The review job's own "Ensure gh available" step installs gh with brew on a
macOS runner only; on any other runner a missing gh fails the step, naming the
runner and this fix.

**No trusted hstack source.** A review box does without `HSTACK_TRUSTED_SOURCE`,
and `ready` says so rather than checking it: each consumer pins its own hstack
tag, so no check at install time could prove the tags of every member's next
sync, and the pool image's mirror (`hstack_pool_mirror.py install`) writes the
guest runner's `.env`, not the review account's tokens file. The consequence:
a review job clones the pinned tag with its own token ("reviewer will fall back
to gh repo clone"), and where that token cannot read hstack the trusted render
is unavailable and the review of an hstack sync PR fails closed on its managed
paths (hstack#3526).

A rerun of `install` upgrades the hook and never changes a mode through a link: before it
touches anything, it refuses one of root's directories, the account's home or a kept slot count
that is a link, another owner's, or writable by another account (`--slots N` replaces the count).

## Taking a runner out of service

Drain first; never `svc.sh stop` a runner that may hold a job. Strip its pool
labels, wait until the API reads `busy=false` and no `Runner.Worker` runs under
its directory, then stop the unit. `scripts/runner-maintain.sh` is the
drain-first wrapper for the Mac pool and documents the same order. Stopping a
unit does not disable it: a reboot starts it again.

## Verification

```bash
bash scripts/provision-linux-ci-runner.sh --verify-only <host>
```

asserts every instance is online and carries exactly its own pool labels and
none of the box's others (a `retired_labels` entry included), and that each
instance's toolcache marker is present when `python_toolcache` is declared. It
installs, registers, restarts and relabels nothing.
