# check-platform: the platform board

`scripts/check-platform` is the read-only board for the platform's targets:
what the platform costs, how fast PR test lanes are under fast-platform, how
fast a deploy can be proven, whether every shard fits its wall bound, and
whether the branch deploys ship from is green.

It is a thin entry point over the package `scripts/check_platform/`, one
module per section. It re-implements no measurer: each row calls or reads an
existing one and grades what came back. It runs no workflow, opens no window,
deploys nothing and writes no issue. What it writes
is its own: its caches, the earlier readings some rows compare with, and the archive of its runs.

It ships to EVERY consumer that takes the `scripts` template group (hstack#4410): the board core, the
`backlog` section (open issues without a PR, open issues with a PR, open PRs and draft PRs) and the
self-mode `consumers` section are universal, so a consumer without `deploy_evidence` still has all four
backlog rows. The deploy, shards and quality rows read NA where their data is absent. A consumer that also
sets `templates.deploy_evidence: true` renders the same files once, beside the window, exact-SHA quality
and attestation readers the group adds. The `deploy_evidence` and `check_platform` JSON configs default
from `repo.slug` when the group is off.

## Contract

- **Row**: `id`, `section`, `status`, `value` (what was measured), `target`,
  `evidence` (run URL, file path, timestamp) and `action`.
- **Statuses**: PASS, WARN, FAIL, UNKNOWN, UNMEASURED, NA. UNKNOWN means a
  measurer could not answer, and the row names the command and the end of its
  error. UNMEASURED means nothing has been recorded yet. NA means no target
  applies right now, or the row is informational. A seventh, DANGER, means
  money at risk now: it ranks above FAIL, and only a repository's own section
  or the urgent-lane rows can give it. It is printed only when a row has it.
- **Every row that is not PASS or NA names an action to take now.** The row
  type refuses to be built without one.
- **A failing measurer never passes and never crashes the board.** It becomes
  that row's UNKNOWN. A section that raises is one UNKNOWN row.
- **Every section is timed and bounded** (`section_clock.py`). One stderr line
  at the end of the run names each section's wall time. A run stopped by
  SIGTERM or SIGINT prints the same line with the section still running, then
  exits `128 + signal`. A section past `section_deadline_seconds` is ONE
  UNKNOWN row, `<section>_section`, and the next section runs.
- **Bounded retries.** A `gh` call GitHub throttles (a secondary rate limit or
  HTTP 429), drops, or answers with a server error (HTTP 5xx, except the job
  pages below) is read again after 5 s, then 20 s, at most 6 times per board
  run over all calls; past that its row is UNKNOWN (`gh_throttle.py`). A run
  whose job pages keep failing is dropped for the whole board run
  (`pool_tier_jobs.py`).
- **Stop at the quota floor.** Once the gh quota floor refuses a REST read,
  the run starts no further REST read of that account (`gh_floor_stop.py`):
  each would only be refused too, and count in `gh_rest_floor`. A read
  already under way can still be refused: the `reviews` section has up to 4
  at a time (`reviews_batch.py`), every other section has one. The rows
  that needed one are UNKNOWN and name the reset. GraphQL reads go on, and
  an owner's account stops on its own refusal only.
- **Exit code**: `0` no DANGER, FAIL or UNKNOWN, `1` any DANGER or FAIL, `2`
  any UNKNOWN without one of them. WARN, UNMEASURED and NA do not change it.
- **Totals**: one line per section and one for the board, in the order
  `FAIL | UNKNOWN | WARN | UNMEASURED | PASS | NA | total`. The "kpi" trigger
  reports these counts.
- **Tiers**: the default run reads local files and GitHub; `--live` adds the
  rows that reach production, and a run without it shows the newest archived
  live answer of such a row for 30 hours, with its time (`live_reading.py`);
  `--offline` reads the cache only, whatever its
  age, and a read with no cached answer is UNKNOWN.
- **GitHub budget**: every call goes through one counted reader
  (`scripts/check_platform/context.py`) and is cached in
  `<state_dir>/cache.json` (5 minutes for live listings, 1 hour for finished
  runs and merged heads). A cold default run is about 20 calls; the footer
  prints the count.
- **A large answer** (over 1 MB) serves the run that read it and is not saved;
  stderr names it. Its reader should keep only what its row needs.
- **Saving the cache** is tried once before anything is measured: a run that
  cannot save (a full disk, an unreadable file) does not start, says why and
  exits non-zero. An `--offline` run saves nothing, so it always starts. When
  the last save fails, the board still prints and the run exits non-zero. Two
  boards of one host share the file without erasing each other's answers. It
  keeps 7 days of answers, one day for those of another configuration
  (`answer_cache.py`).
- **Credentials**: every `gh` child goes through the group's one seam and is
  pinned to `repo.github_login` when that is set. When it is not and the
  `scripts` group is installed, the board pins the repository owner's mapped
  account (`scripts/_daemon_gh_user_map.json`) for the whole run, and refuses
  to read as the ambient account when that account cannot be resolved.

Row ids, the grades, the tiers and the exit codes are a stable contract: a
report compares two runs by row id.

## Sections and rows

`ORDER` in `scripts/check_platform/sections.py` names the sections as the board prints them. A module says its section
and its place there itself, in its constants `SECTION` and `PLACE`.
What a row grades is one line of `scripts/check_platform/guide/<section>/<module>.md`, the text file of the module that
builds the row; the module's docstring holds the detail. `grep -rn '<row id>' scripts/check_platform/guide` finds a row.

### `cost`

Reads the platform-cost snapshot store `<cost_snapshot_dir>/snapshots.json`
and nothing else. **It never measures**: one `hstack platform-cost` run spends
most of the measuring account's hourly GitHub calls.

Rows: [`guide/cost`](../scripts/check_platform/guide/cost/).

### `ci`

Rows: [`guide/ci`](../scripts/check_platform/guide/ci/).

`ci_pool_tier_wait_bulk` grades apart the runs that queue 20 or more tiered jobs at once (dispatched or scheduled).
PASS while no job of the worst run waits longer than 1.25 times the time its size needs (`bulk_bound` in
`pool_tier_wait.py`). WARN past that, or when a run that was not read could be worse: one whose workflow file can start
20 jobs or more, or is not readable in a checkout here (`pool_tier_files.py`). UNMEASURED when no such run was
read but an unread one could exist. No row means that a complete sample found none. `ci_pool_tier_wait_untiered` is
NA: it counts the runs whose ledger records name no tier. A repository whose list of runs keeps changing while it is
read is left out and named on the rows: the other repositories are graded, WARN at best (`pool_tier_settle.py`).

### `deploy`

Rows: [`guide/deploy`](../scripts/check_platform/guide/deploy/).

### `shards`

Needs the `suite-shards` group; without it all four rows are NA, unless
`shard_wall_mode: single-job` declares the weekly check to be ONE job whose
`timeout-minutes` is the bound (hstack#3961). Then `shards_weekly_check_ran`
grades as its row says, `shards_real_walls` is PASS when the newest completed
scheduled or dispatched run concluded `success` and FAIL otherwise (a timeout is
the shard over the bound), and `shards_committed_derivation` and
`shards_ledger_debt` are NA: there is no committed partition or ledger.

Rows: [`guide/shards`](../scripts/check_platform/guide/shards/).

### `main`

Rows: [`guide/main`](../scripts/check_platform/guide/main/).

## Configuration

The board reads `scripts/deploy_evidence_config.json` (the repository, the
branch, the Phase 0 budget, the quality workflow and job) and its own
`scripts/check_platform/config.json`, rendered from the optional
`check_platform:` block of `.hstack.yaml`. Every key is optional; a present
key is validated strictly and an unknown key is refused.

| Key | Default | Meaning |
|---|---|---|
| `timezone` | `kpi.timezone`, else `Europe/Paris` | The zone every instant is printed in. |
| `state_dir` | `<deploy_evidence.state_dir>/check-platform` | Holds `cache.json`. The environment variable `<env_var_prefix>_CHECK_PLATFORM_DIR` overrides it for one run. |
| `cost_snapshot_dir` | `platform_cost.snapshot_dir` | The snapshot store the `cost` section mirrors. |
| `host_pool_min_reserve_cpu` | none | CPUs the host's compute pool must keep reserved; unset, the `host` row is NA. |
| `review_listener_labels` | none | Labels the review and static-quality jobs ask for; unset, `ci_review_listeners` is NA. Set it when few listeners carry them. |
| `pool_served_ledger` | none | The pool scaler's served ledger (`hcloud-ci-scaler.pool-served.json` in its state folder), absolute or `~/`, on the host that runs the pool; the scaler's other files are read beside it. Unset, the rows read from these files are NA, unless `pool_member_ledger` is set. Detail: `pool_queue_wait.py`. |
| `pool_member_ledger` | none | The same file, for a CONSUMER that reads the scaler's state folder but does not run the pool: queue wait and fixed-runner idle grade only this repository; pool blind, feeder and full disk grade the whole pool; tier wait, spend, idle cause, idle beside queue and guest record are NA. Refused together with `pool_served_ledger`. |
| `pool_queue_wait_warn_seconds` | 600 | A pool member whose p90 queue wait is past this WARNs. |
| `pool_tier_wait_quality_seconds` | 120 | The `quality` tier's p90 pool wait past this WARNs (`ci_pool_tier_wait_quality`). |
| `pool_tier_wait_warn_seconds` | 600 | Every other tier's p90 pool wait past this WARNs. |
| `pool_idle_beside_queue_warn_hours` | 2 | Runner-hours idle beside a queued job of their kind over 24 hours; past it `ci_pool_idle_beside_queue` WARNs. A positive integer. UNVALIDATED: the retrospective's own bound. |
| `pool_mirror_stamp` | none | Rendered only while `linux_runners.pool_mirror.enabled` is true: `hstack-pool-mirror.json` in `~/.<slug>`, the stage stamp `ci_pool_mirror_tag` reads; absent, that row is NA. |
| `pool_mirror_image_record` | none | Rendered only while `linux_runners.pool_mirror.build_image` is true: `hstack-pool-mirror-image.json` in `~/.<slug>`, the image builder's record, which `ci_pool_mirror_tag` grades beside the stamp (hstack#4711 row 5); absent, the row grades the stamp alone. |
| `disk_runway_ledger` | none | The ledger `scripts/disk_runway_record.py` appends (its default `--ledger` is `~/.hstack/disk-runway.jsonl`), absolute or `~/`, without a `..` segment; any other value is refused. Unset, `host_disk_runway` and `host_session_folders` are NA. |
| `disk_runway_warn_hours` | `24` | A runway to the floor under this many hours (1 to 8760) makes `host_disk_runway` WARN. |
| `disk_runway_fail_hours` | `6` | A runway under this many hours (1 to 8760) makes it FAIL. It must be under `disk_runway_warn_hours`, or `.hstack.yaml` is refused. |
| `trusted_source_max_age_hours` | 24 | The `consumers` section's trusted hstack source (its tags and `origin/main` code) whose last fetch is older than this many hours, or unrecorded, makes the rows WARN naming the age (hstack#4393). A positive integer; a render older than this key reads 24. |
| `cost_scope` | `owner` | `owner` grades the whole shared store; `repo` only the rows that name this repository (`cost_snapshot_cadence`, `cost_monthly_spend` and `fleet_unused_boxes` are then NA); `none` makes every `cost` row NA. The owner is the repository with `platform_cost.weekly_snapshot.enabled: true`; any other sets `repo` or `none` and does not run `--snapshot` into the shared store. |
| `pr_lane_bound_seconds` | `180` | A merge-gating PR job at or over this job wall breaks the `ci` target. |
| `pr_no_run_bound_minutes` | `30` | A ready PR head with no `pr_ci_workflow` run from a PR event this many minutes after it appeared FAILs its `backlog_no_ci_run/<N>` row (hstack#4631). A positive integer; a render older than this key reads 30. |
| `pr_ci_workflow` | `ci.yml` | The workflow file (under `.github/workflows/`) whose `pull_request`, `pull_request_target` or `workflow_dispatch` runs count as a PR head's CI run. A render older than this key reads `ci.yml`. |
| `control_checks` | the canonical PR workflow's review and control rows | Check rows that are never test lanes. Since hstack#4475 no row reads it: `ci_pr_lane_wall` grades the named merge-gating jobs (`quality`, `managed-drift-guard`) under the base rule, and the timed windows that graded every other row are retired. |
| `review_check` | `Agent PR Review` | The check whose job wall the informational latency row reports. |
| `review_logins_max_age_hours` | `2` | A review machine's stored login result older than this many hours proves nothing: `reviewer_machine_logins` and `reviewer_codex_weekly_headroom` read UNMEASURED. A positive integer. Detail: `review_machines.py`. |
| `section_deadline_seconds` | `900` | The wall time one section may run; past it, it is interrupted and reads one UNKNOWN row naming the deadline, and the next section runs. A positive integer. On a loaded host `reviews` took 712.5 s with a cold cache. Detail: `section_clock.py`. |
| `review_high_under_min_pr_lines` | `400` | The changed lines from which a PR is large for `review_rung_high`, which WARNs under its band only when the rate on all PRs and the rate on large ones are both under it, each with its whole interval. Lines of synced files do not count. A positive integer. |
| `freshness_workflow` | `pytest-freshness-watchdog.yml` | The workflow whose newest run prints the freshness verdict. `null` declares that the repository runs no freshness watchdog (hstack renders none): `main_watchdog_cadence` is then NA instead of UNKNOWN, and `main_pytest_proof_window` grades the `branch_verdict_context` status against `proof_ttl_hours` instead. |
| `freshness_issue_label` | `pytest-freshness` | The label of its rolling issue. |
| `freshness_max_age_hours` | `6` | When its newest run is late. This is the board's choice, not a ruling. |
| `shard_wall_workflow` | `shard-wall-budget.yml` | The weekly real-wall check. |
| `shard_wall_mode` | `suite-shards` | What that check is: `suite-shards` (the group's partition check, graded from its rolling issue and ledger) or `single-job` (one job bounded by its own `timeout-minutes`, as a single-shard repository runs it; its conclusion is the verdict). Any other value is refused when `.hstack.yaml` is parsed. |
| `quality_commit_limit` | `8` | How many newest first-parent commits the exact-SHA quality lookup examines. Set, it also bounds the no-watchdog walk of `main_pytest_proof_window`, which otherwise reads up to 50 commits (`proof_commit_ceiling` in the rendered config). |
| `quality_run_commit` | `run_name` | The commit a quality run answers for: `run_name`, the one its name carries, or `head`, the one it runs on, for quality runs that start on a push or on a tag of the commit. With `head` a run that has ended counts by its `quality_job` alone, and a cancelled one is not read. It moves this board only, never the deploy gate. |
| `branch_verdict_context` | `main-ci/full` | The commit status the quality workflow stamps on a commit it fully verified. |
| `fleet_command` | `[]` | Argv of a reader that compares the production fleet's revisions (exit 0 = agree). Empty means no such reader: the row is NA. |
| `consumers` | `[]` | The repositories hstack grades from its own board, set only in hstack's base `.hstack.yaml`: a list of `{repo, checkout, innovation_exclude, kept_retired, adopted, looked_after_by}`, all optional but `repo`. Empty: the repository itself is graded. Write `checkout` as an environment variable name (`TVM_REPO`), not as a user path. Each key: `hstack.check_platform_consumers`. |
| `innovation_globs` | `scripts/*.py`, `scripts/*.sh`, `.github/workflows/*`, `.claude/commands/*` | The consumer-only files whose functions the innovation census counts. `*` stays inside one directory, `**` crosses them. |
| `innovation_exclude` | `[]` | Globs of domain code the census leaves out. In self mode this is the repository's own list; in list mode it applies to every consumer, beside each consumer's own `innovation_exclude`. |
| `responsible_for` | `[]` | The repositories with no session of their own that THIS repository looks after: a list of `{repo: owner/name, checkout: <env var name or absolute path, optional>}`, graded by the `looked_after` section. An unknown key, a repository listed twice and the repository itself are refused. |
| `kept_retired` | `[]` | EXACT paths (no glob character) hstack once shipped that the repository took over and still uses: `consumer_up_to_date` names them as kept, not as files to remove. A path that is not a retired file present here WARNs. A `consumers` entry carries its own list. |
| `daemons` | `[]` | The launchd units the `daemons` section grades: a list of `{label, log, kind, interval_seconds, result_pattern, detail_pattern}`. `kind: merge-janitor` needs `interval_seconds` (its `StartInterval`); `kind: unit` (the default) may set `result_pattern` (its result lines) and `detail_pattern` (what a FAIL is about). Empty: one NA row. Each key: `hstack.check_platform_daemons`. |
| `room_listeners` | `[]` | The agent-room members this repository's sessions answer for: a list of `{room, member, hub, telegram}`, its own pairs only. `hub` defaults to `room.hub.url`, else loopback at `room.hub.port`. `telegram` says where the room's Telegram relay runs: `here` (default), `elsewhere` or `none` (NA here). Empty: NA rows. Each key: `hstack.check_platform_room_listeners`. |
| `programme_ping.owner_members` | `{}` | Plan owner to room member, for the hourly programme-stall ping, where the two names differ (owner `hstack-platform`, member `platform`); an owner not listed maps to itself. An owner the room has no member for fails the tick (exit 1), naming this key: no recipient is guessed. Detail: `programme_ping.py`. |
| `open_rows` | absent (no row has an owner, nobody is told) | `owners` maps a board row id, or how it starts, to the owner who answers for it (for example `{ci_pool_: platform}`); the longest entry a row id starts with wins. `--open` groups by it; `--archive-tick` tells each owner once a day of its new open rows. See "Open rows and their history". Each key: `hstack.check_platform_open_rows`. |
| `fail_rows` | `[]` | The rows this repository grades more strictly: a list of row ids, or how they start (for example `[issues_deferral_chain, review_rung_medium/]`). A WARN there reads FAIL, with a note in its evidence; no other grade changes, and `archive_changes` is never raised. An entry that fits no row changes nothing. Each key: `hstack.check_platform_fail_rows`. |
| `gate_starvation` | absent (both rows NA) | For `ci_pr_gate_wait` and `ci_box_busy_ratio`: `scaler_log`, `gate_kinds` (`linux_runners` kinds whose jobs gate a PR; `[]`: both NA, only slow machines said), optional `notify_member`, told once per episode through the first `room_listeners` (none: no watch), of `ci_fixed_runner_idle` and `ci_pool_full_disk` too. Detail: `gate_starvation_watch.py`. |
| `expected_runners` | this repository's own permanent runners in `linux_runners` | The permanent runners the `ci_declared_runners_*` rows expect online: a list of `{name, labels}`, `labels` optional. Leave out a runner that is offline by design. `[]` turns the rows off. How the default is read: `hstack.check_platform_expected_runners`. |
| `sections` | `[]` | The repository's OWN board sections, beside the built-in ones: a list of `{name, module, collector, before}`; see "A section of your own". Unset, the rendered `config.json` carries no `sections` key and the board is unchanged. |
| `kpi` | every default | How `--kpi` reads the board archive (`interval_minutes`, `run_allowance_minutes`, `readings`, `goal_rows`); see "Archive and `--kpi`". |
| `review_audits` | `folder: docs/reviews/audits`, `valid_days: 14` | The folder of the reviewer audits, inside the checkout, and the most days one may hold (1 to 14). Without that folder every row stays as graded. See "Filing a reviewer audit" under `reviews`. |
| `review_rates` | absent (95 % interval, no epoch) | How the HIGH and MEDIUM rates of each rung are graded; see "The `review_rates` knob" under `reviews`. |
| `medium_inflow` | every default | The two MEDIUM rows and the class checks; see "The `medium_inflow` knob" under `reviews`. |

### `host`

Reads the live config of `host-compute` (its default path), the disk-runway ledger, the `gh` call ledger, the actor budget measure history, the process list and the agent-room hub (GETs only) on the machine running the board, and nothing else: no row runs a measure or changes anything.

Rows: [`guide/host`](../scripts/check_platform/guide/host/).

The measured machines are this host (`this_host`), each CI box of `linux_runners.pool.guest_boxes` and each research box of `actor_budgets.remote.research.hosts`. Their rows read the actor budget histories and the stored fleet status; the board opens no connection to a machine. The floor of this host is `disk_floor_gib`, else the higher of `host_disk.floor_gib` and 20 GiB, and its need `disk_need_gib`, else the disk its research floor reserves; its share, where none is declared, is the cores that floor reserves.

The optional `actor_budgets.machines` block of the board repository's `.hstack.yaml` (not `config.json`) says more. Every key has a default; an unknown key, a malformed value or a machine nothing measures is refused naming it:

```yaml
actor_budgets:
  machines:
    max_age_hours: 2            # an older measure is no reading
    disk_warn_used_percent: 90  # the bands of a machine with no disk floor
    disk_fail_used_percent: 95
    ram_floor_percent: 10       # of its RAM, for a machine with no ram_floor_gib
    under_minutes: 90           # under its CPU share this long: FAIL
    ci_disk_alert_gib: 5        # a CI box with less free disk is told to the room; 0: never
    notify_member: <member>     # the room member the watches tell; absent: they are off
    hosts:
      <machine>: {disk_floor_gib: 15, disk_need_gib: 30, ram_floor_gib: 2, cpu_share_percent: 85, under_minutes: 180,
                  paused: "why its use is not graded", provider_name: <name at the provider>, owner: <room member>,
                  owner_room: <the owner's room, when not the first room_listeners entry's>}
```

`scripts/disk_runway_record.py` writes the disk-runway ledger: run it hourly, from a timer or the host's reclaim tick. It appends one JSON line per run (time, host, volume, free bytes and the floor of `--floor-gib`, default 20) and drops samples older than `--keep-days` (14). `--ledger` and `--volume` are absolute paths. A line it cannot read as a sample is kept, and the row is UNKNOWN naming its number. The full contract is in the docstrings of that script and of `scripts/disk_runway_format.py`.

### `programmes`

Runs `scripts/check_standing_programmes.py` (`docs/standing-programmes.md`) with the repository's open PRs read through the board's GitHub reader. `quality` runs the same check `--offline` (headers only): a stall is a fact about the repository, not one PR's diff, so it is graded here.

Rows: [`guide/programmes`](../scripts/check_platform/guide/programmes/).

### `backlog`

One row per item, so the FAIL, WARN and PASS counts of the section equal the item counts. Every open issue and open PR counts, whatever its label; the open deferral trackers of one THEME count once, as one `backlog_theme/<theme>` row. One GraphQL query, 100 per page, reads both listings, cached five minutes.

An open PR addresses issue #N by one of three signals, and the row names which matched:

- GitHub lists #N in the PR's `closingIssuesReferences`: the PR closes the issue when it merges.
- The PR body has a WHOLE LINE `Addresses #N`, or a list, `Addresses #N, #M and #K`. A mention inside a sentence does not count.
- An OPEN PR of ANOTHER repository closes the issue, or a line of its body starts `Addresses <owner>/<repo>#N`. A mere mention does not count.

Rows: [`guide/backlog`](../scripts/check_platform/guide/backlog/).

For `backlog_no_ci_run`, a run counts when it is `pr_ci_workflow`'s, from a PR event, on the PR's own head branch (or with no branch, as on a fork head). A queued or running run counts; a startup failure, or a completed run with no job, does not. The clock starts at the latest of the PR's creation, its last ready-for-review, force-push or base-change event, and the commit's date: GitHub gives no push time, so a commit pushed long after it was made FAILs too soon, never too late. The board only detects; `pr-ci-observability-watchdog.yml` (the `ci` group) dispatches the missing run.

An unreadable answer (a `gh` failure, a PR that closes more than 50 issues, an issue with more than 100 cross-references, a listing past 50 pages), or `--offline` with no cached answer, makes the six rows (`backlog_issues`, `backlog_prs`, `backlog_drafts`, `issues_tracker_tail`, `backlog_no_ci_runs`, `issues_theme_cap`) UNKNOWN naming why, never PASS.

### `consumers`

Whether each consumer is on hstack's newest release, and which functions it has that hstack lacks. Two rows per repository graded, `<name>` being the repository's name:

- **List mode** (`check_platform.consumers` is set; hstack's own board): a pair per listed consumer. The pin is ONE GitHub contents read of its `.hstack.yaml`, as its owner's account. The census reads its local checkout's `origin/main`, with no fetch.
- **Self mode** (no list; every consumer's board): a pair about the repository itself, read from its own checkout with no GitHub call. The hstack side is `$HSTACK_TRUSTED_SOURCE`, else the `hstack` checkout under `repos` of `$HSTACK_MANAGED_ROOT`, else the same under `~/.hstack`, at its `origin/main`. With none of them, both rows are UNKNOWN and name every path tried.
- **A failed read is UNKNOWN, never green.** Only a declaration (no `checkout`, or `adopted: false`) is UNMEASURED.
- **A stale trusted source WARNs**: one not fetched for more than `check_platform.trusted_source_max_age_hours` (24) turns a PASS of either row into WARN; any other grade stays. The row names the source's age and the `git fetch` to run.

Rows: [`guide/consumers`](../scripts/check_platform/guide/consumers/).

An **innovation** is a function (Python `def`, shell `name() {`) in a file the consumer owns whose NAME exists nowhere in hstack's tracked code outside `tests/`. The consumer **owns** every `sync_exclude` path of its `.hstack.yaml` and every file under `innovation_globs` that its `.hstack-rendered-hashes.json` does not list, minus `innovation_exclude`. The answer is cached 24 h per pair of commits, because the census takes minutes on a large repository. Method: `consumer_census.py`.

A **retired canonical file** is an owned file whose path hstack once shipped and no longer does. It is no innovation: `consumer_up_to_date` names it, even when `innovation_exclude` covers it. A code file named `<name>.local.<suffix>` is neither: a repository extends a script of hstack with it. For every other file, only an exact `kept_retired` path stops it from counting.

### `daemons`

One row per unit of `check_platform.daemons`, read-only: the only program it runs is `launchctl print gui/<uid>/<label>`, so it never loads, unloads, kicks or restarts a unit.

Rows: [`guide/daemons`](../scripts/check_platform/guide/daemons/).

A scheduled job is this repository's when it starts in its checkout, or its program or an argument names the checkout or a path under it. launchd keeps no date of a last success, so each board run compares the job's run count and exit code with those the one before kept (`scheduled-jobs.json` in the state folder); exit 75 is a deferral and changes nothing. A job that is late only because its run in progress is not over PASSes, as long as that run began inside the limit and is no older than the limit. The optional `scheduled_jobs` block of `.hstack.yaml` holds what a plist does not say: `required` (labels that must be installed here), `ok_exits` (label to the exit codes that mean the job did its work, default `[0]`; 75 stays a deferral even when it is named) and `period_hours` (label to its real period, for a job launchd starts more often than it works). Two keys are for `host_launchd_background` alone: `label_prefix` (such as `com.example.`: each job named so is this repository's, also when it runs from a folder outside the checkout) and `background_by_design` (labels of jobs that must yield to all other work). A malformed block is UNKNOWN, naming the key.

A log that cannot be read, or a janitor log with no finished tick, is UNKNOWN. So is a `kind: unit` row on a host without `launchctl`, for a unit that is not loaded, or without a parseable `last exit code`; janitor rows need no `launchctl`. A failed read is never green.

### `reviews`

The review targets: median rounds to merge at most 2, reviewer wait p90 at most 5 min, and every reviewer rung at 0.15 to 0.25 HIGH and at most 1 MEDIUM per review (founders' decisions, 2026-11-25 and 2026-12-15; hstack#4862).

**What is graded.** The rows grade the PRs merged in the last 7 days.
- A verdict is a TRUSTED Agent Review publication, read through the classifier's own `trusted_publications`: comments and submitted reviews by the Actions bot. A lookalike comment never counts.
- An INFRASTRUCTURE verdict decides nothing.
- A verdict published after the merge is left out.
- Severities come from the canonical `_review_counts`.

**What it reads.**
- One listing of the window's merged PRs by merge time, cached an hour, however many they are (`reviews_listing.py`). A later update of an old PR, such as the deletion of its branch, changes nothing in it.
- One reduced record per merged PR, kept in the host's shared `gh_immutable_cache` until the PR is updated, whatever changes in the board's config (`reviews_read.py`). Its definition is versioned (`reviews-pr:v11`): a record of an older one is read again once. It never holds a verdict body.
- The PRs that have no record are read 40 per GraphQL call, plus one call per batch for their check suites. A head whose suites do not settle its first run costs one REST listing, as in a repository that deletes branches on merge. Each batch is stored before the next is read, so a run cut by its deadline loses at most one (`reviews_batch.py`).

**What makes the rows UNKNOWN**: an unreadable or partial answer, a search that serves fewer PRs than it counts, a trusted verdict without its `**SHA:**` line, more than 1,000 comments or 100 reviews on one PR or 50 check suites on one head, or an unreadable `.hstack-rendered-hashes.json`. The value names which; nothing is guessed.

Rows: [`guide/reviews`](../scripts/check_platform/guide/reviews/).

**How a rung's rates are graded** (`reviews_rates.py`, `reviews_interval.py`). `review_rung_high`, `review_rung_medium` and `review_rung_agreement` count a rung's own findings only. Left out, and named in the value of the first two, is what the review tooling puts into a verdict by rule: a `Previous-round` finding of the same severity, an unresolved deferred original, an incomplete grading of the originals, and an unproven fixed-on-main ledger line. The review itself still counts. The first two WARN only when the whole exact Poisson interval of the rate is outside the target: 7 HIGHs over 25 reviews are 0.28, with a 95 % interval of 0.113 to 0.577, which PASSes. The agreement row compares the two rates themselves.

**The `review_rates` knob.** Every key is optional.
- `confidence` (0.95): the confidence of the interval, between 0 and 1.
- `epochs` (none): the changes of the review prompt or models, a list of `{start, engines, reason}`. `start` is when the reviews began to run it, with its UTC offset; `engines` absent covers every rung, and `claude` covers `claude2`. A rung is graded on its verdicts from the latest epoch that covers it; the earlier ones are counted and shown, never graded. With none left the row is NA. `review_healthy_rungs`, the rounds and the wait read the whole window all the same.

**How the MEDIUM rows count.** This is `review_medium_inflow` and `review_medium_class_recurrence`.
- A head reviewed twice counts once, by the verdict with the most MEDIUMs of its own. A MEDIUM re-posted from a previous round is not counted again in the inflow. A reused verdict is no review, and neither is a runner gate's, which names no reviewer.
- The class comes from the `**MEDIUM classes:**` line of each verdict. A verdict without that line comes from a reviewer that was not asked for a class (posted before the line existed, or by a review script that does not print it): its MEDIUMs are counted as not asked. A MEDIUM the line calls `unlabelled` was asked and carries none. Both rows give the two numbers apart. A line whose classes do not match the MEDIUM count makes these two rows UNKNOWN. A verdict with more re-posted MEDIUMs than MEDIUMs also makes the rung's `review_rung_medium` and `review_rung_agreement` UNKNOWN, never the others.
- Each online run records its reading in `review-medium-inflow-weeks.json`, in the board's state directory, one entry per ISO week; `--offline` never writes it.

**Filing a reviewer audit.** A rung whose whole interval is over 1 MEDIUM per review WARNs until its rate falls, or until somebody has checked it and filed what they found (founders' decision, 2026-11-29).
1. Take a sample of the rung's MEDIUMs from the window, read each one against the code at the reviewed head, and compare it with another rung's review of the same pull request where there is one.
2. Commit one Markdown file per audit to `docs/reviews/audits/` (setting `review_audits.folder`), for example `2026-11-29-codex-gpt-6.2-sol.md`. It starts with these four lines and a blank line; the sample, the grade of each finding and the conclusion follow.

   ```
   Rung: codex:gpt-6.2-sol
   Audit verdict: NOT ABUSING
   Audited at: 2026-11-29T11:33:11Z
   Valid until: 2026-12-13T11:33:11Z
   ```

3. The verdict is `NOT ABUSING` or `OTHERS TOO LAX`, which clear the WARN, or `ABUSING` or `INCONCLUSIVE`, which do not. The rung is written as in the row id. The two instants carry a zone and are at most 14 days apart (`review_audits.valid_days`).

From `Audited at` until just before `Valid until`, the WARN of `review_rung_medium/<rung>` reads PASS and names the file and its expiry. Of several audits of a rung in force, the newest decides. No other row changes. A file that does not parse makes its rung's row UNKNOWN, or the row `review_audits` when its rung cannot be read or has no MEDIUM row. Every `.md` file of the folder is read as an audit, so keep other pages elsewhere. An expired audit may stay.

**The `medium_inflow` knob.** Every key is optional, and class ids are those of `review.medium_classes`.
- `target_from` (no default: until it is set, the inflow row never reads FAIL), `first_after_days` and `first_per_review` (28, 0.80), `second_after_days` and `second_per_review` (56, 0.70): the bars of the inflow and the days after `target_from` they start.
- `fixes` (class id to `pr`, `merged`, `baseline_week_count`, `baseline_week_merges`), `graded_after_days` (7), `recurrence_pass_at_most` (0.5), `recurrence_fail_at_least` (1.0) and `fixed_share_at_most` (0.10): the recurrence row. It compares MEDIUMs of the class per merged change, so that a week with more changes does not read as a fix that failed. Copy the class's count and the number of merged changes from this row on the day the fix merges; both are needed.
- `checks` (class id to one question; `null` drops a default one). A default check applies only to a class that keeps its default definition.

**The week's class checks.** `python3 scripts/medium_classes.py top --block` prints, out of the classes that have a check, the five that gave the most MEDIUMs in the same window, as a stamped `Class checks:` block to paste in a builder's brief; where no class has a check, the stamped line says so. When over half of the MEDIUMs were not asked for a class, 100 with a class still rank the classes and the first line says what was counted; with fewer, it says so and the block holds the first five checks of the list instead. Without `--block` it prints JSON; `--offline` answers from the caches, stamped with the time they were read. It exits 2, naming the cause, when the window cannot be read. The brief lint warns about a `Changes: code` brief without a block stamped in the last 7 days, and never refuses it.

### `reviewer_auth`

One REST listing of the open `reviewer-health` issues. `agent-review.sh` opens and rewrites the rolling issue `Reviewer credential dead: <rung> (<cause>)` on every review that skips a codex rung for a dead login.

Rows: [`guide/reviewer_auth`](../scripts/check_platform/guide/reviewer_auth/).

`reviewer_machine_logins` and `reviewer_codex_weekly_headroom` read what is written already and ask no machine. The review machines are the runners of `review_rung_auth.runner_hosts` and the `linux_runners.pool.guest_boxes` entries with `role: review`. The configured reviewers are the repository's `AGENT_REVIEW_REVIEWERS`. The newer of two sources counts: the open `reviewer-auth` issues, which `scripts/review-rung-auth.py` keeps, and one stored result per machine, `~/.hstack/review-logins/<machine>.json` on the host that runs the board. A runner whose name starts with a machine's name and `-` counts as that machine. `scripts/review_pool_failover_logins.py` writes the stored result of each review machine among the guest boxes, called by the review pool failover job (`com.<slug>.review-pool-failover`) at most every 30 minutes. Another writer replaces the file whole (a new file, then a rename), at least every `review_logins_max_age_hours`:

```json
{"schema": 1, "taken_at": "2026-12-26T11:00:00Z",
 "reviewers": {
   "codex": {"state": "ok", "weekly": {"used_percent": 62, "floor_percent": 5, "resets_at": "2026-12-28T09:00:00Z"}},
   "grok": {"state": "refused", "cause": "auth_missing"},
   "claude": {"state": "unknown", "cause": "not_tried_yet"}}}
```

`state` is `ok` (signed in, also when the allowance is used up), `refused` (a person must sign in) or `unknown`. `cause` is an optional code of `a-z`, `0-9` and `_`. `weekly` is optional and only read for Codex: `python3 scripts/codex_weekly_headroom.py --format json` gives its `used_percent`, `threshold_percent` (here `floor_percent`) and `reset_at` (here `resets_at`). The file never holds an account name, a token or a path; a malformed one reads UNKNOWN by its field, and its text is not printed.

### `merge_flow`

The knobs are the optional `merge_flow` block of `.hstack.yaml`: `open_pr_bound` (default 10), `green_to_merge_minutes` (default 10), `dispatch_target_per_day` (default 3), `dispatch_classes` (label to ref, or ref prefix ending in `-` or `/`; the deploy branch is always the first class) and `post_merge` (`workflow`, `job`, `needle`, `max_age_hours`, default 18); a malformed block makes the rows that read it UNKNOWN, naming the key. Every read of the section is REST except those of `merge_flow_open_prs`, `merge_flow_dirty`, `merge_flow_green_to_merge_latency`, `merge_flow_clean_reviews_open` and the listing of `merge_flow_deferred_unmerged`; those two listings are one, which `review_delivery` reads.

GitHub runs no `pull_request` workflow on a PR that conflicts with its base, so such a PR gets no CI and no Agent Review. The merge janitor's conflict step (`conflict_notify.py`, every tick) writes ONE notice comment per conflicting PR, edited in place, and `merge_flow_dirty` reads those notices back. Only the janitor account's comments count. A room post the hub refuses for good is a wrong setting: the step reports it as `REFUSED` with the settings to correct, and keeps the notice pending.

Rows: [`guide/merge_flow`](../scripts/check_platform/guide/merge_flow/).

A SILENT lease is a pull request's writer lease whose holder gave no sign of life for over 30 minutes while it refused the merge. The merge janitor names each one once in its log and keeps its minutes in `silent-leases.json`, beside its decision ledger (`merge_sweep_silent.py`). The row counts those that fall between a verdict and its merge, and names the five longest of the 24 h (`merge_silent_leases.py`). A pass charges a lease only for the time since the pass before it: until then, something else may have held the merge. Without a record of the last 24 h it says "not measured", never 0; a janitor that wrote nothing for over an hour is named beside the minutes, and after such a break the row says for how long it has recorded since and whether minutes from before the break are counted. The lease still refuses the merge: its holder releases it.

### `claude_reviews`

A Claude reviewer rung runs only with a founders' approval worth 20 reviews (founders' decision, 2026-12-16). The ledger is the issues of one repository, `review.claude_grants.ledger_repo` of `.hstack.yaml` (absent: this repository): grants labelled `claude-review-grant` and requests labelled `claude-review-grant-request`. A ledger in another repository needs its token file. A ledger that cannot be read makes every row UNKNOWN, never green. A closed grant untouched for 8 days is graded on its slot labels only. Detail: `claude_reviews_ledger.py`.

Rows: [`guide/claude_reviews`](../scripts/check_platform/guide/claude_reviews/).

### `fleet_claude_gate`

One Claude account serves every repository, and the gate lives in each repository's review script. So this section grades each repository's READINESS for gated Claude reviews apart from whether its rotation lists a Claude rung today. It needs `check_platform.consumers`: one NA row otherwise. The row's `--json` carries `rotation_has_claude` (`null` when unread) and `ready`: a Claude rung is restored only where `ready` is true.

- **Rotation:** the repository variable `AGENT_REVIEW_REVIEWERS` when set, else that line of `.github/agent-review-policy.sh` (then `scripts/`) on its default branch.
- **Readiness** needs two things. Its `review.claude_grants.ledger_repo` is this board's. And it runs the gate: either its pin is at or above `review.claude_grants.gate_release` of this board's `.hstack.yaml` with its review script not in `sync_exclude`, or its default-branch head carries a passing `claude-review-gate-adoption` commit status for the review script it runs now and for this ledger. The board's own repository is judged on that status only; while its head has none, on the newest one of the 10 commits before it.
- **The status** is set by `scripts/claude_review_gate_adoption_check.sh`, which proves with stub CLIs that a review script never calls Claude without an approval; its header gives the usage. A repository with its own review script runs it on every push to its default branch.

Rows: [`guide/fleet_claude_gate`](../scripts/check_platform/guide/fleet_claude_gate/).

### `issues`

Where the open issues come from, read from the `issue_flow` block of `.hstack.yaml` and graded by the same functions as `python3 scripts/issue_flow board`. The `backlog` section grades each issue by the pull request on it; these rows grade the sources.

Rows: [`guide/issues`](../scripts/check_platform/guide/issues/).

A listing that fails or is partial turns every row UNKNOWN with its cause; unreadable comments turn only `issues_remaining_scope` UNKNOWN, and an unreadable seal only the source rows.

GitHub reads per run: one GraphQL call per 100 open issues, plus one per 10 issues the scope rule binds. REST calls: none, unless two open trackers of one theme share a key; then one per section author, at most 3 (the section's own allowance), each cached for an hour.

#### The drain of the open MEDIUM sections (module `followup_drain_rows.py`)

How fast the open sections of the theme trackers are picked up and closed. On by default; the targets are `followup_drain.targets` in `.hstack.yaml`. The planner that drains them: `python3 scripts/followup_drain plan`.

A tracker that cannot be read is named, and a row that would pass without it is UNKNOWN. A snapshot that cannot be written is the row `issues_followup_stock_flow_snapshot`.

`issues_followup_cost` is measured on the machine where the sessions run (`followup_cost.py`). The calls made for a work folder belong to the change that this folder pushes next. The folders come from the push record (`pr_push.record_dir`) and the push service; the calls from the session transcripts, priced at the rate of the `retro` group. A follow-up whose folder or calls are not found is named, and leaves the quotient with its cost and its sections. While fewer than half of the week's follow-ups can be read the row keeps the estimate (merged follow-ups x `followup_drain.launch_percent`) and says why. The week is kept for 6 hours.

GitHub reads per run: the open-issue listing, one GraphQL call per 10 theme trackers and per 50 parents, one per 50 merged follow-ups (measured: at least one per day of the week, a day that is over being asked once). REST calls: at most 10, for the section authors' permissions and the voided sections.

### `looked_after`

A repository with no session of its own shows on the board of the repository that looks after it. Four rows per entry of `check_platform.responsible_for`, `<name>` being the repository's name. With no entry (and no `consumers` list) the section is one NA row and calls nothing.

Rows: [`guide/looked_after`](../scripts/check_platform/guide/looked_after/).

Three GitHub calls per repository on a cold cache (one GraphQL query, two REST reads), as the owner's account for another owner. A failed read is UNKNOWN, never green, and once the gh quota floor refuses a REST read the section sends no other REST read of that owner.

### `github`

What piles up on GitHub for this repository, how fast, and what to do about it. Each count carries its change over a day and a week. FAIL only past a limit GitHub publishes, its page in the evidence, and WARN from 80 % of it; a bound marked UNVALIDATED is a board choice and grades WARN at most. The limits on branches, disk size and directory width are maximums GitHub recommends, not enforced ones. A listing that cannot be read is UNKNOWN naming the call, never zero. The section deletes nothing.

Rows: [`guide/github`](../scripts/check_platform/guide/github/).

The kept readings are `github-growth-history.json` in the board's state directory: at most one sample an hour per number, nine days. With no sample near a day or a week ago the row says so.

GitHub calls on a cold cache: 23 REST calls, 2 more for each run window that GitHub's ceiling makes it count in halves (at most 57), and 3 GraphQL points plus 1 per 100 open PRs (at most 13; that listing costs nothing here when an earlier section of the run read it), under the section's own allowances; an hourly board spends about 112 REST calls and at most 56 points a day. Branches come from one `git ls-remote`, files from local git. A run after a failed page reads only the missing ones, and the first artifact page again.

The knobs are a top-level block of `.hstack.yaml`, read from the checkout the board runs in; an unknown key or a malformed value makes the section one UNKNOWN row naming it:

```yaml
github_growth:
  enabled: true              # false: one NA row, nothing is read
  artifact_storage_mb: 500   # the account's artifact storage; 500 is the Free plan's
  dead_branches_warn: 500
  watched_thread: 1234       # optional: an issue or PR number whose comments are paced; absent: none
  kept_branches: []          # branches the command below never deletes: names, or patterns such as release/*
```

**Deleting the dead branches (`scripts/dead_branches.py`).** It lists them by the row's own rule and deletes nothing by default; `--check` also asks GitHub about each one, and counts the branches with a merged pull request apart from those whose pull requests were all closed without a merge. `--apply` needs `--decided <address>`, the address of a comment in this repository. Its whole first line is exactly this, with a plain number for `<N>`:

```text
DECIDED: delete the dead branches, at most <N>
```

Any other first line is refused, and so is a comment that was edited or that an account outside the repository wrote. `<N>` covers every delete under that comment together, by whatever run, folder or computer; a branch made again and deleted again counts twice. The count is kept on GitHub: the tags `dead-branches/c<comment id>/began` and `dead-branches/c<comment id>/<count>` stay there, and the count moves in the same all-or-nothing call as the deletes. A run that would pass `<N>` is refused before its first delete, and when two computers delete at once, GitHub refuses the call of the one that read an older count, and that run stops. On one computer only one `--apply` runs at a time.

The command asks again just before each delete. It keeps the default branch, the branches of `kept_branches`, and one whose tip moved, that holds commits which neither a pull request nor the default branch has, that an open pull request uses, that GitHub protects or that a work folder of this clone has checked out. Each branch is written to a record in the board's state directory (`dead-branches/`) before it goes, and the first refusal ends the run. `--restore <record>` makes the branches again: a dry run too, until `--apply` with the address of the comment the record was made under. A closed pull request whose branch is gone cannot be reopened until its branch is made again.

No job, hook or other command starts it.

### `api_budget`

Who spent the board's own GitHub call budget (next chapter) and which rows went without. It makes no GitHub call and has no knob of its own. It is collected after every other section, a declared one included.

Rows: [`guide/api_budget`](../scripts/check_platform/guide/api_budget/).

The evidence has one line per section. A run that sent no read (`--offline`, `--section api_budget` alone, or every answer from the cache) has not measured what a board costs: the row then reads the newest full online reading of the archive that did, and names it; one too old for `--kpi`, or written before this row, is UNKNOWN. What the `gh` quota floor refuses is the `gh_rest_floor` row's.

### `retro`

Programme qtp-reference-2026-12, row a36 (module `retro_weekly.py`). Reads local files and git, never GitHub.

Rows: [`guide/retro`](../scripts/check_platform/guide/retro/).

The last retrospective is the newest of two: the reports committed at the checkout's HEAD (`<retro.reports_dir>/<YYYY-MM-DD>*.md` whose first line opens `# Retrospective`; a draft nobody committed and a measurement note do not count), and this repository's newest completed weekly run on this host (`runs.jsonl` in `retro.weekly.out_dir`; another repository's run in that file does not count). A board on another host sees only the committed reports.

With no retrospective at all, the row is UNMEASURED while the findings ledger is empty, because nothing has stopped, and FAIL once it holds a finding. One completed weekly run or one committed report clears that FAIL.

An applied finding is due that same period after it was applied, and not before its metric's `by`; `verified` or back to `open` settles it.

## GitHub call budget

Every `gh` call of a board run goes through `api_budget.budgeted_runner`, which charges it BEFORE it is sent: 1,200 REST calls and 400 GraphQL points per run (`HSTACK_BOARD_CORE_CALLS`, `HSTACK_BOARD_GRAPHQL_POINTS`; a value that is not a positive integer raises). A call past a ceiling is not sent; the reading that needed it is UNKNOWN naming the ceiling, the spend and the scope. A cache hit never reaches the runner and spends nothing, and an owner's runner is admitted through `api_budget.admit`. `CallBudget.allowance(resource, points, scope)` gives one scope its own allowance, so it cannot starve the rest; GraphQL cost is `graphql_points`, rounded up (a query whose pagination cannot be proven is charged 1). The `--json` document carries the per-scope ledger, and the spend, refusals and starved rows of each section (`by_section`), under `github_calls.budget`; the account-wide per-caller view stays the `host_gh_callers` row.

`gh_immutable_cache` keeps answers that can never change (the job pages of a finished run attempt, and a merged PR's review record as of one `updatedAt`) in one directory per host (`HSTACK_GH_IMMUTABLE_CACHE`, else a `gh-immutable` folder in the host cache directory (`$XDG_CACHE_HOME`)), bounded at 4,096 entries per folder, shared by every reader and board run. An unreadable entry is named on stderr, removed and read as a miss, never returned as an answer.

## Archive and `--kpi`

Modules: `archive.py`, `kpi.py`, `kpi_config.py`.

The "kpi" answer is ONE deterministic read of the board's archive, never a live board, which can take minutes.

- `scripts/check-platform --archive` runs the board as usual, then publishes the run as one completed reading under
  `<state_dir>/archive/`: the full `--json` document plus the board's own commit (`git rev-parse HEAD`, refused when it
  is not a full SHA) in `runs/<UTC instant>-<sha12>.json`, written atomically and never overwritten, and one summary
  line in `history.jsonl` (row id to status, the totals, the `live`, `offline` and `sections` flags), appended under a
  kernel lock. A reading that cannot be archived prints `the run was NOT archived: <why>` on stderr and exits 2 unless
  the board already exits 1.
- `scripts/check-platform --kpi` makes no GitHub, SSH or subprocess call. It reads that index and the newest snapshot
  of the measured repository and prints the per-status totals of the newest `readings` readings, oldest first, each
  with its age, its scope and its cleared / gone / new / still open counts against the reading before it (PASS and NA
  pass, as in `scripts/kpi_evolution.py`), then the goal's own rows (`goal_rows`) quoted from the newest snapshot with
  their status (ABSENT, naming the sections it held, when the reading has no such row). It takes no other flag, and a
  `--repo-root` naming another checkout is refused.
- A newest reading older than 2 x `interval_minutes` + `run_allowance_minutes` (one missed run tolerated, two are a
  stale answer), a reading in the future, or an empty archive is REFUSED with exit 3, naming the age and
  `scripts/check-platform --archive`; an unreadable config or a damaged index (totals that disagree with the row
  statuses, a duplicate identity, a snapshot that disagrees with its summary) is exit 2.
- `scripts/check-platform --archive-tick` is the scheduled archiver (module `kpi_schedule.py`, row a30b): a full
  board without `--live`, archived; where `live_from` is set, the first tick of the day from that time on runs with
  `--live`, and a section whose live answer is UNKNOWN is read live again, alone, after each later tick, 3 times a day
  at most, also when a reading ends before its archive (`live-again.json` in the archive directory counts them). That
  second reading exits 2 only when it was not archived; one that finds UNKNOWN again is archived, and the row and
  the log say so, as for the tick's own reading, which stands either way. It defers with exit 75, naming why on stderr, when another tick holds its kernel
  lock (`kpi-archive.lock` in the archive directory), inside a declared `quiet_windows` window, when the board's
  GitHub account pin does not resolve, or when the token's REST (`core`) or GraphQL quota keeps less than
  `quota_floor_percent` of its hourly limit (`gh api rate_limit`, which costs no quota). A tick that ran must add
  exactly one completed, full, online archive of the kind it asked for, live or not; anything else exits 2 naming it. It logs one line with the
  board's counted calls and the quota spent between its two readings (`unmeasured` when the hourly reset fell inside
  the run).
- After the archive, the same tick runs the programme-stall ping (module `programme_ping.py`, row a4): it fetches
  `origin/<branch>`, reads the `stalled` list of `scripts/standing_programmes_kpi.py --json` over the open PRs (read
  through the board's pinned account; a full 100-PR page is refused as partial), and posts one short chat message
  per STALLED programme to the `owner` its plan header declares: `hstack room post <room> --as <member> --hub <hub>
  --kind chat --to <owner>`, with the room, member and hub of the FIRST `check_platform.room_listeners` entry. A
  stall is pinged once, keyed by (programme, owner, next PR) in `<state_dir>/programme-stalls.json`; a programme
  that reads not STALLED leaves that memory, so its next stall pings again. A stall with no owner is never pinged
  (the board already FAILs it). The ping is off, said on stderr, when no room listener is declared or the KPI script
  is not shipped; a tick that finds it off removes that memory, so a stall left open does not silence the next one. A failed post is not recorded (the next tick retries it) and exits 1; an unreadable read exits 2
  and is recorded with its cause; an unreadable state file stops the tick before any post; a held
  `programme-ping.lock` defers it with 75. The ping does not run when the archive deferred (75): a quiet
  window, the quota floor or an unresolved account pin holds for it too. The tick's exit is the archive's own
  failure first, then the ping's.
- Then the same tick posts the jobs newly red on the default branch (module `main_red_watch.py`), from the same record as the
  `main_red/` rows, to the room of the FIRST `check_platform.room_listeners` entry, addressed to its member. The first
  tick posts one digest of what was already red; after it, one post per job that turned red, or one digest when more
  than 3 did at once. A job is told once per red: `<state_dir>/main-red.json` remembers which red of which issue was
  told, so a job green and red again between two ticks is told again. A failed post is retried by the next tick (exit 1), an
  unreadable issue or state file posts nothing (exit 2), and a held `main-red.lock` defers (75). It is off, said on
  stderr, without a room listener or without the workflow.
- Then `session_review_watch.py` tells the same member once when the job that compares session reviews with their logs
  (`docs/session-review.md`, "The audit") has not run for 2 hours, seen by two ticks at least 30 minutes apart, and once
  when it runs again. `<state_dir>/session-review-watch.json` remembers it. A failed post is retried by the next tick
  (exit 1), an unreadable file posts nothing (exit 2), a held `session-review-watch.lock` defers (75). It is off where
  that job never ran, without a room listener, and while `review.session.mode` is `off` in the checkout.
- Then the same tick posts the machines not used as declared (module `machine_watch.py`): the `machine_use/*` and
  `machines_undeclared_use` rows, graded again from the stored measures, to the machine's `owner`, else
  `actor_budgets.machines.notify_member`, in the room of the FIRST `check_platform.room_listeners` entry, or in the
  owner's `owner_room` when it declares one: a room no entry names, or an owner that room does not know, is a refused
  block. An episode is
  posted once: a FAIL at once, an UNKNOWN when the next tick reads it too, and an unreadable one once more if it
  then reads FAIL. A PASS or NA ends it. The open episodes are in `<state_dir>/machine-use-watch.json`. A failed post is
  retried by the next tick (exit 1), a refused block or an unreadable state file posts nothing (exit 2), and a held
  `machine-use-watch.lock` defers (75). It is off without `notify_member`, and, said on stderr, without a room listener;
  a tick that finds it off removes its state, so an episode left open does not silence the next one.
- Then the same tick posts each CI box whose newest measure has less than `ci_disk_alert_gib` of free disk (module
  `machine_disk_watch.py`), once, and once more when it has 1.2 times that again. A box that cannot be read is
  posted on the second tick in a row, and once more when it is read again, unless the watch above posts it: that one
  does not when the box was already posted as not used, or is `paused`. Same recipient, same exits and same off
  switches as the watch above, plus `ci_disk_alert_gib: 0`. Its state is `<state_dir>/machine-disk-watch.json`; a tick
  that finds the watch off removes it, so an alarm left open does not silence the next one.
- Then the same tick posts the projects over their share of a machine (module `machine_share_watch.py`). The share is
  the project's actor budget there, so the rows are `host_actor_budget/*` and `host_actor_budget_remote/*`, graded
  again from the stored measures: no machine is read. An episode is posted once, when a second measure of the
  machine also reads FAIL; a PASS ends it. A machine whose history row is not PASS changes nothing, nor does a FAIL that
  repeats an older complete reading past a partial measure. The rows of one machine due together make one post, in the
  room of the FIRST `check_platform.room_listeners` entry, addressed to its member. The open episodes are in
  `<state_dir>/machine-share-watch.json`. A failed post is retried by the next tick (exit 1), an unreadable state file,
  or a budget reader that could not read, posts nothing (exit 2), and a held `machine-share-watch.lock` defers (75).
  It is off without a room listener, said on stderr, and where no actor budget is declared. A tick that finds it off
  removes the state file, so an episode left open does not silence the next one; a project still over its share when
  the watch is on again is posted once more, at the second measure it then reads.
- Last, the same tick tells each owner of its new open rows (module `open_rows_ping.py`); see "Open rows and their
  history".
- `scripts/check-platform --print-schedule` prints the launchd agent that runs a tick every `interval_minutes`,
  nights included, with its output in `<state_dir>/archive/kpi-archive.log`. Its label is `schedule_label`, by
  default `<env-var prefix, lowercased>.check-platform-kpi`. Its `EnvironmentVariables.PATH` starts with the
  directory of the interpreter that printed it, then `/usr/bin:/bin:/usr/sbin:/sbin`, so the tick's `python3` is
  that interpreter, not launchd's system one; an interpreter older than Python 3.11 is refused (exit 2), naming
  its version. Print it with the `python3` the tick should use first on PATH. Its
  `GH_CONFIG_DIR` is the repository's isolated daemon config, resolved and seeded by
  `scripts/setup-daemon-gh-config.sh <repo_root>` (hstack#870), because under launchd the default config's
  `gh auth token` waits on a keychain prompt; a failing helper is refused (exit 2) with its error. Printing also
  creates `<state_dir>/archive`, because launchd opens the log there before the first tick runs; a directory that
  cannot be created is refused (exit 2), naming it. Install it from the long-lived main checkout:
  `scripts/check-platform --print-schedule > ~/Library/LaunchAgents/<label>.plist`, then
  `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`.
  Its `ProcessType` is `Interactive`, never `Background`: macOS throttles a `Background` job about tenfold, so a
  full board overran its 30-minute allowance (hstack#6494).
- `archive_changes` names what changed since the newest archived reading. It reads two files and no GitHub, and the
  archive's format is unchanged. Only sections both runs have are compared. It names the rows that are new (open
  now, not then), fixed (PASS now), no longer apply (NA now), gone (this run has no such row: not known to be
  fixed) and still open.

Rows: [`guide/archive`](../scripts/check_platform/guide/archive/).

The `kpi` knob of the `check_platform:` block (`hstack.check_platform_kpi`), every key optional:

| Key | Default | Meaning |
|---|---|---|
| `interval_minutes` | `60` | How often a reading is archived. |
| `run_allowance_minutes` | `30` | How long one archiving run may take. |
| `readings` | `4` | How many readings the table shows. |
| `goal_rows` | `programmes_goal`, `programmes_in_flight`, `main_quality_on_tip`, `main_pytest_proof_window` | The rows quoted as the goal's own counts: a non-empty list of `{label, row}`, each row once. |
| `quota_floor_percent` | `25` | A tick defers while the REST or GraphQL quota keeps less than this share (1 to 100) of its hourly limit. |
| `quiet_windows` | `[]` | Distinct `HH:MM-HH:MM` windows of the board's time zone in which no tick starts; one may cross midnight. |
| `schedule_label` | `<prefix>.check-platform-kpi` | The launchd label `--print-schedule` writes. |
| `weekly_max_age_days` | `8` | The `archive_full_board_ran` row FAILs past this age, and `archive_changes` WARNs. |
| `live_from` | none | `"HH:MM"` (quoted) of the board's time zone: the first tick of the day from then on runs with `--live`, so it reaches production. A section whose live reading failed is read again after the next ticks, 3 times a day at most. |

At the defaults the rendered `config.json` carries no `kpi` key, so a render written before this knob is unchanged.

## Open rows and their history

Modules: `archive_readers.py`, `open_rows.py`, `open_rows_config.py`, `open_rows_ping.py`, `evolution.py`. All of it is
read from the archive above; no GitHub call is made and nothing else is stored but the notice's own memory.

- `scripts/check-platform --open` lists every row that is not PASS or NA, one table per owner (`open_rows.owners`),
  oldest first, with the time it has been open since and its age. Rows nobody is named for come last, under
  `NO OWNER`, and an `owners` entry that fits no row is named. `--owner NAME` shows one owner's rows.
- The board shown is the online reading with the most sections among those fresh enough for `--kpi`, the newest of
  these. An empty or stale archive, or an owner the config does not name, is refused with exit 3.
- A row is open since the first reading of its current run of open readings. A reading that was offline, did not run
  the row's section, or in which that whole section failed, neither ends nor starts a run. A row that is only missing
  may be missing for 2 x `interval_minutes` + `run_allowance_minutes`; after that it comes back as new. An age that
  reaches back to the oldest reading says "at least".
- The daily notice: `--archive-tick` posts to each owner the rows that are new since its last notice, at most once per
  owner and day of the board's time zone, not before 08:00, and not when nothing is new. It names 10 rows and counts
  the rest. It goes to the room of the FIRST `check_platform.room_listeners` entry, to the owner's member
  (`programme_ping.owner_members`, else the owner itself). An owner that room has no member for is named on stderr and
  not told. Without an owner, or without a room, the notice is off.
- `<state_dir>/open-rows-notice.json` remembers the day of each owner's last notice and the rows it knew of. A failed
  post is retried by the next tick (exit 1). A post the room took but whose command timed out counts as failed, so it
  can arrive twice. A stale archive, an unreadable state file or an unreadable member list posts nothing (exit 2), and
  a held `open-rows-notice.lock` defers (75).
- `scripts/check-platform --evolution` shows the status counts and the total of the last 8 archived readings (`--runs N`
  for another number), each with its changes against the one before, then names the rows that changed between the last
  two. It shows an old archive too and says that it is old; an empty one is refused with exit 3.

## Adding rows or a section

Rows that every board needs are added in hstack: one module in `scripts/check_platform/` with
`collect(ctx) -> list[Row]`, `SECTION = "<section>"` and `PLACE = <number>`. The board finds it by these lines; it
prints the smaller place first. What the rows grade goes to the module's text file,
`scripts/check_platform/guide/<section>/<module>.md`. No list names them. A new section is one more name in `ORDER`
(`scripts/check_platform/sections.py`): `cli.py`, `render.py`, `rows.py` and `context.py` never name a section.

Inside the module, build each row behind `guarded(...)`, reuse an existing
measurer, read every per-consumer value from `ctx.board` or `ctx.evidence`,
and add a fixture test (no network, no SSH, no real `gh`). Say what its
rows grade in `scripts/check_platform/guide/<section>/<module>.md`, one line of
at most 400 characters each (hstack's `tests/test_check_platform/test_check_platform_guide_limit.py`
checks it); the module's docstring holds the detail.

### A section of your own

A section only one repository needs is declared by that repository, never by copying the board:

```yaml
check_platform:
  sections:
    - name: stock_levels             # the --section value and the printed heading
      module: board_sections.stock   # scripts/board_sections/stock.py
      collector: collect             # optional, the default
      before: cost                   # optional; absent: after every other section
```

- `module` is a dotted path importable from `scripts/`, and `collector` its function `(ctx) -> list[Row]`, the
  contract of a built-in section: it reads `ctx`, builds rows of `check_platform.rows` and may reuse any module
  of the board. Keep it outside `scripts/check_platform/`, so that no file hstack ships later takes its path.
- Sections print and run in registry order: the built-in ones, then the declared ones in the order of the list.
  `before` puts one just before a built-in section, or before one declared above it. Only the built-in
  `api_budget` runs out of that order: after every other section, because it reports what they spent.
- `--section`, `--json`, the archive, `--archive-tick`, the section deadline and the exit code treat it like a
  built-in one. After a change of the list, `archive_full_board_ran` counts only archives that hold the new list.
- The module is imported when its section runs. One that is missing, fails, calls `sys.exit`, or returns
  anything but a non-empty list of rows is ONE UNKNOWN row, `<name>_section`, naming the module and the cause;
  the other sections still run.
- A row that needs `--live` reads NA or UNMEASURED without it and names `--live` in its value: the board then shows its
  newest live answer for 30 hours. `scripts/check-platform --live --archive --section <name>` renews one section;
  that reading is archived apart (`renewed-sections/`), so `--kpi`, `--evolution` and `--open` keep the whole board. Leave
  `--live` out of the value of a row whose old answer says nothing, such as the age of a capture.
- A row id names one row of the whole board. A built-in row that reads NA here gives way to a declared row of the
  same id: it says that the board does not measure this in this repository, and the section does.
- Any other declared rows that repeat an id are replaced by one UNKNOWN row,
  `<name>_section` (`<name>_section_2` when a row that stays has that id), naming the ids and their grades: the
  archive refuses a run that holds an id twice.
- A name the board already has, an unknown `before`, a repeated name and an unknown key are refused when
  `.hstack.yaml` is read. When hstack ships a section under a declared name, `hstack sync` refuses until the
  entry is renamed or deleted.

## Fast platform rule

With `fast_platform: true`, `deploy_fast_platform_window` reports PASS:
"fast platform rule ON (.hstack.yaml)" without reading window variables.
`ci_pr_lane_wall` grades the merge-gating PR jobs (`quality` and
`managed-drift-guard`) against `pr_lane_bound_seconds`; the PR-time tests run
inside `quality` unless the base sets `fast_platform_pr_tests: false`, so the
graded wall includes them (hstack#7354). A job over the bound that ran on a
machine the CI scaler let serve under its speed floor is shown with that machine and its
score, read from `gate_starvation.scaler_log`, when the score is older than the job; the grade stays FAIL. A repository whose
jobs run on another repository's scaler names that log with `gate_kinds: []`. Review and queue measurements still run. With the rule off, both rows report the rule as OFF and ignore stale window values. See [fast platform rule](fast-platform-rule.md).

### Weekly board destinations

The rendered board config derives `shard_wall_publish` from `suite_shards.publish` and
`cost_weekly_publish` from `platform_cost.weekly_snapshot.publish`; set the publisher keys
in `.hstack.yaml`, not separate reader overrides. Both default to `issue`, including older
rendered JSON without these keys.

With `page`, the shard wall row reads `boards/shard-wall-budget.md` and the owner cost
scope adds `cost_weekly_page` from `boards/platform-cost.md`, on branch `boards`.
Reads use the counted cache. A missing, unreadable or future-dated page is UNKNOWN naming
the board; a page older than seven days plus one day of grace FAILs. No issue fallback runs.
The `single-job` shard mode still grades its workflow job, and non-owner cost scopes retain
their existing scope. The helper `scripts/board_page.py` owns the publication header contract.
