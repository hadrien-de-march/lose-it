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
  applies right now, or the row is informational.
- **Every row that is not PASS or NA names an action to take now.** The row
  type refuses to be built without one.
- **A failing measurer never passes and never crashes the board.** It becomes
  that row's UNKNOWN. A section that raises is one UNKNOWN row.
- **Every section is timed and bounded** (`section_clock.py`, hstack#6443).
  One stderr line at the end of the run, `check-platform: section wall times:
  cost 1.2s, ci 45.0s, ...; total ...; deadline 120s per section`, names each
  section's wall time. On SIGTERM or SIGINT the same line names the sections
  finished and the one still running, then the board exits `128 + signal`, so
  a killed run still names its slow section. A section still running past
  `section_deadline_seconds` is interrupted (`SIGALRM`, main thread only; the
  line says `deadline not enforced` elsewhere): it is ONE UNKNOWN row,
  `<section>_section`, naming the deadline, and the next section runs.
- **Bounded retries.** A `gh` call GitHub throttles (a secondary rate limit or
  HTTP 429), drops, or answers with a server error (HTTP 5xx, except the job
  pages below) is read again after 5 s, then 20 s, and the board run spends at
  most 6 such retries over every call, its own reader's and the owner
  runners' alike (`gh_throttle.py`); past that the refused answer stands and
  its row is UNKNOWN. A run whose job pages answer a server error at every
  page size is dropped once per board run and never read again by a later
  read of the same board run; the same-page 5xx retries share one allowance
  of 6 per board run (`pool_tier_jobs.RunMemo`).
- **Stop at the quota floor.** Once the gh quota floor refuses a REST read,
  the run sends no other REST read of that account (`gh_floor_stop.py`):
  each would only be refused too, and count in `gh_rest_floor`. The rows
  that needed one are UNKNOWN and name the reset. GraphQL reads go on, and
  an owner's account stops on its own refusal only.
- **Exit code**: `0` no FAIL and no UNKNOWN, `1` any FAIL, `2` any UNKNOWN
  without a FAIL. WARN, UNMEASURED and NA do not change it.
- **Totals**: one line per section and one for the board, in the order
  `FAIL | UNKNOWN | WARN | UNMEASURED | PASS | NA | total`. The "kpi" trigger
  reports these counts.
- **Tiers**: the default run reads local files and GitHub; `--live` adds the
  rows that reach production; `--offline` reads the cache only, whatever its
  age, and a read with no cached answer is UNKNOWN. A watchdog run listing
  cached under its older projection (the cadence row still writes it) still
  answers `main_pytest_proof_window` offline for a
  first attempt, the row value and stderr naming that substitute by its
  projection, never by its writer. A rerun listed there has no `run_started_at`
  and stays UNKNOWN (hstack#5168), and so does a GREEN line with no readable
  timestamp, the row still naming the older listing (hstack#5273). Since
  hstack#5287 the listing is read 100 runs a page, so a listing an earlier
  release cached as one page of 10 is under another path and answers nothing:
  the first live read after the upgrade writes the new one.
- **GitHub budget**: every call goes through one counted reader
  (`scripts/check_platform/context.py`) and is cached in
  `<state_dir>/cache.json` (5 minutes for live listings, 1 hour for finished
  runs and merged heads). A cold default run is about 20 calls; the footer
  prints the count.
- **Saving the cache** is tried once before anything is measured: a run that
  cannot save (a full disk, an unreadable file) does not start, says why and
  exits non-zero. An `--offline` run saves nothing, so it always starts. A
  save rewrites the whole file, so a run spaces its saves
  (`answer_cache.py`): after one, the next waits 50 times what it took, and
  the end of the run saves the rest, a run stopped by SIGTERM or SIGINT
  included. When that last save fails, the board still prints and the run
  exits non-zero. Two boards of one host take turns on the state folder, and
  a save first takes in what the other one saved, so neither erases an answer
  the other read; a file broken meanwhile is refused, never written over. The file keeps 7 days of the current configuration's
  answers and one day of any other's, which this configuration never reads.
- **Credentials**: every `gh` child goes through the group's one seam and is
  pinned to `repo.github_login` when that is set. When it is not and the
  `scripts` group is installed, the board pins the repository owner's mapped
  account (`scripts/_daemon_gh_user_map.json`) for the whole run, and refuses
  to read as the ambient account when that account cannot be resolved.

Row ids, the six grades, the tiers and the exit codes are a stable contract: a
report compares two runs by row id.

## Sections and rows

`scripts/check_platform/sections.py` names the modules of each section, in the order the board prints them.
A module's docstring holds the detail behind its rows.

### `cost`

Reads the platform-cost snapshot store `<cost_snapshot_dir>/snapshots.json`
and nothing else. **It never measures**: one `hstack platform-cost` run spends
most of the measuring account's hourly GitHub calls.

| row | grades |
|---|---|
| `cost_snapshot_cadence` | PASS while the newest snapshot is at most 7 days (+1 day grace) old, FAIL after; UNMEASURED with no snapshot. The value says whether the weekly timer has ever published (`weekly-issue-state.json`) or the snapshot is a manual run. The 1 day of grace is this board's allowance, not a ruling. |
| `cost_snapshot_fail`, `_unknown`, `_warn`, `_unmeasured` | Each mirrors the count of that status in the newest snapshot and takes that status when the count is not zero. The first three findings are named (recommendations first) with every monthly amount their detail states. |
| `cost_monthly_spend` | NA (informational): the sum of the snapshot's EUR cost lines and of its `ai` lines. Hosted-CI scenario lines are excluded. |
| `fleet_unused_boxes` | Reads `<cost_snapshot_dir>/fleet-status.json`, the document the last complete `hstack compute-pool fleet status` run left there; the board never runs that command. PASS when no paid box in it is `UNUSED` or `UNDECLARED`; WARN naming each such box with its verdict and monthly cost (an `UNUSED` box needs work or the operator's decision to close it; an `UNDECLARED` one has low CPU and no runner but no owner declares it, so its owner declares it under `fleet_status.owners`); UNMEASURED when the document is absent or older than 24 h, the action being the command to run; NA when it says no provider project is configured; UNKNOWN when it is not that document. |

### `ci`

| row | grades |
|---|---|
| `ci_pr_lane_wall` | Merged PRs' (`--prs`) `quality` and `managed-drift-guard` jobs. FAIL when a wall, even cancelled, or own work (from the end of `Set up job` to the start of `Complete job`) reaches `pr_lane_bound_seconds`, runner overload aside. UNMEASURED without a verdict. UNKNOWN on unreadable checks or a malformed time. NA without merged PRs or `fast_platform`. PASS otherwise. `ci.py`. |
| `ci_agent_review_latency` | NA (informational): median and longest wall of the `review_check` job on the same merged PRs. Detail: `ci.py`. |
| `ci_review_listeners` | Whether a runner with every label of `review_listener_labels` is online. With `review_failover.on_demand`, only runners its `fallback_runners` name count. PASS when one is seen online. FAIL when the full list has none. UNKNOWN when the read fails (it needs repository administration) or an incomplete list has none. NA without the labels. Detail: `review_listeners.py`. |
| `ci_secrets_box` | Whether the dedicated runner for the jobs that hold secrets (`ci_secrets_box` in `.hstack.yaml`) is kept apart. PASS when it is online with exactly its declared labels and no other runner of the repository carries its own label. FAIL names what is wrong: not registered, offline, other labels, or another runner with its label. UNKNOWN when the block is malformed or the runners cannot be listed (repository administration is needed). NA without the block. Detail: `secrets_box_row.py`. |
| `ci_pool_queue_wait` | Per member repository, the p90 over 7 days of each run's wait for its first pool box, from the scaler's ledger. PASS up to `pool_queue_wait_warn_seconds`, WARN past it. UNMEASURED when the ledger is missing or over 30 min old. NA when the pool served nothing, or without `pool_served_ledger` or `pool_member_ledger`. Detail: `pool_queue_wait.py`. |
| `ci_pool_blind` | Whether the pool scaler's GitHub login is out of quota, so that it starts no box. FAIL when that lasts longer than `linux_runners.quota_blind_fail_minutes`. WARN when shorter, or over within the last hour. Else PASS. UNMEASURED when its file is over 30 min old. NA without the file, or without `pool_served_ledger` or `pool_member_ledger`. Detail: `pool_blind.py`. |
| `ci_pool_feeder` | Whether the loop that hands ready pool boxes their next job between two scaler ticks still runs. PASS when one ran within the last 15 min. FAIL when the last ran longer ago, even if the scaler still ticks, or when none ran in the scaler's first 15 min. UNKNOWN before the first one, or when its file is missing, unreadable or dated over 15 min ahead. NA when `scaler_service.run_seconds` is 0, or without `pool_served_ledger` or `pool_member_ledger`. Detail: `pool_feeder.py`. |
| `ci_pool_idle_cause` | Idle pool runner-hours by cause (waiting for a config, no job, other) and fatal scaler ticks, over 1 hour and 24 hours. WARN on a fatal tick in the last hour, else PASS: idle time is reported, not graded. UNMEASURED when the newest tick is over 30 min old. NA without `pool_served_ledger` or the scaler's metrics file. Detail: `pool_idle_cause.py`. |
| `ci_pool_idle_beside_queue` | Runner-hours idle over 24 hours while a job of the same kind waited. WARN past `pool_idle_beside_queue_warn_hours`, also when a part is unread (`at least`). PASS at or under it with every listing resolved and half the day covered by ticks, else UNMEASURED. UNKNOWN when a tick cannot be read. NA as `ci_pool_idle_cause`. Detail: `idle_beside_queue.py`. |
| `scaler_guest_record_unpublished/<repo>` | One WARN row per repository where the scaler cannot publish `POOL_GUEST_RECORD` because its GitHub App is not installed there. One PASS row, with no repository, when the last tick found none. UNMEASURED when the state file is over 30 min old. NA without it or `pool_served_ledger`. Other failures stop the scaler itself. Detail: `pool_guest_record.py`. |
| `ci_pool_tier_wait_<tier>` | p90 wait for a box over 7 days, per tier (`review`, `quality`, `control`, `tests`), from sampled GitHub job times. PASS up to `pool_tier_wait_quality_seconds` (quality) or `pool_tier_wait_warn_seconds` (others). WARN past it or if the sample was cut. UNMEASURED without a job. NA when none was served or without `pool_served_ledger`. Detail: `pool_tier_wait.py`. |
| `ci_pr_gate_wait` | Whether queued jobs of a PR gate kind (`gate_starvation.gate_kinds`) get no box now, from the scaler's tick log. FAIL when a kind lacked boxes at every tick for more than 10 min up to the newest, else PASS. UNMEASURED without a tick in the last 10 min. UNKNOWN when the newest tick lacks the kind. NA without `gate_starvation`. Detail: `gate_starvation.py`. |
| `ci_box_busy_ratio` | Whether a paid box waits for its next config while jobs of its kind queue, from the same log. FAIL when one box did at every tick for at least 10 min up to the newest, serving no job, with under 70 % of the boxes busy. Else PASS. UNMEASURED, UNKNOWN and NA as `ci_pr_gate_wait`. Detail: `gate_starvation.py`. |
| `ci_pool_full_disk` | The pool machines that left in the last hour because their disk stayed full after a clean-up, from the readings the CI scaler writes at every tick (no GitHub call). FAIL when two or more did: the pool fills as fast as it is replaced. WARN for one, PASS for none. UNMEASURED without a tick in the last 30 min, or with a scaler too old to write them. NA without `pool_served_ledger` or `pool_member_ledger`, or the scaler's metrics file. Detail: `pool_full_disk.py`. |
| `ci_fixed_runner_idle` | Whether a permanent runner takes no job, from the readings the CI scaler writes at every tick (no GitHub call). FAIL when one was idle at every reading for more than 15 min beside a queued job it can take; it names the runner, the job and since when. Before a restart, read the end of the log its listener holds open: it hangs only if no `JobState: Online` follows the last `Worker finished`; else `max-parallel` holds the job back, or short jobs ran between two readings. Else PASS. UNMEASURED without a reading in the last 30 min, or with a scaler too old to write them. NA without `pool_served_ledger` or `pool_member_ledger`, or the scaler's metrics file. Detail: `fixed_runner_idle.py`. |
| `ci_schedule_cadence/<workflow>` | Per workflow with a `cron`: PASS when a run served it within 3 of its longest intervals, else FAIL. For a `schedule_catchup.targets` workflow the catch-up's own dispatch counts too and the limit can be longer. NA when it is disabled or newer than the limit. UNKNOWN when GitHub does not list it or older runs were not read. Detail: `schedule_cadence.py`. |
| `ci_schedule_tick_kick` | Whether the catch-up of missed schedules still runs. PASS when its newest run, of any event, is at most 6 h old. FAIL when it is older or the workflow is disabled; start it with `gh workflow run schedule-catchup.yml --ref <branch>`. UNKNOWN without a readable run. NA without `schedule_catchup.targets`. Detail: `schedule_cadence.py`. |
| `review_delivery` | Whether Agent Review answered, from each open pull request's newest 20 comments. FAIL when the newest review of a current head gave no verdict (`INFRASTRUCTURE`). WARN when only a superseded head had one in 6 h. Both name who refused and why. PASS otherwise, naming heads whose review may be in older comments. NA with no open one. UNKNOWN on an unreadable listing. |
| `ci_pr_runs_pending` | Whether GitHub holds a pull request run behind another run of its concurrency group. FAIL when one is pending for over 15 min, naming the pull request. UNKNOWN when the listing is unreadable, or more runs are pending than its page of 100 holds and none on it is late. PASS otherwise. Detail: `pr_runs_pending.py`. |
| `ci_pool_app_coverage` | Whether the scaler's GitHub App covers the owner of every pool member, read from the settings. FAIL names each other member, which the scaler skips: add its owner to `github_app.installations`. PASS when all are covered or no `github_app` is set. It cannot see which repositories an installation selects. NA without `linux_runners.pool`. Detail: `pool_app_coverage.py`. |
| `ci_pool_mac_share/<member>` | One row per pool member: the jobs of one recent run, a pull request's if there is one, that ran on a Mac. WARN when one did, never FAIL; PASS when none did. UNMEASURED when no run or job ran. UNKNOWN when a call fails or the job list is incomplete. Read once a day. NA, in one row, without `linux_runners.pool`. Detail: `pool_mac_share.py`. |
| `ci_pool_spend_by_member` | What each member was charged for pool boxes over 24 hours and 7 days, in box-hours and in EUR at `linux_runners.price_table_eur_per_hour`. PASS when the record is current: amounts are not graded (hstack#4121). UNMEASURED when it is missing or over 30 min old. UNKNOWN for an unreadable or unpriced line. NA without `pool_served_ledger`. Detail: `pool_spend.py`. |
| `ci_pool_mirror_tag` | Whether the pool image carries the newest hstack release tag. PASS when it does. FAIL when it lags, its tag is unknown, or staging or building the newest tag failed. WARN while that build runs, for at most 50 min. UNMEASURED when the scaler's stamp is missing or over 30 min old. NA unless `linux_runners.pool_mirror.enabled` is on. Detail: `pool_mirror.py`. |
| `ci_review_mirror_tag` | Whether every review box carries the newest hstack release tag. PASS when all do, or the tag was staged at most 16 min ago. WARN past that, naming each late box and its last attempt. UNMEASURED before the first record. NA without a review box, or unless `linux_runners.pool_mirror.enabled` is on. Detail: `review_mirror.py`. |
| `ci_runner_version` | Whether GitHub will soon refuse the version of a self-hosted runner that took a job in the last 24 h, from a sample of job logs. FAIL when a version is refused already or within 7 days, else PASS, naming each date. UNMEASURED when none took a job. UNKNOWN when a call fails (the dates need admin access) or a log names no version. Detail: `runner_version.py`. |

`ci_pool_tier_wait_bulk` grades apart the runs that queue 20 or more tiered jobs at once (dispatched or scheduled).
PASS while the last job of the worst run starts within 1.25 times the time its size needs (`bulk_bound` in
`pool_tier_wait.py`). WARN past that, or when a run that was not read could be worse. UNMEASURED when no such run was
read but an unread one could exist. No row means that a complete sample found none. `ci_pool_tier_wait_untiered` is
NA: it counts the runs whose ledger records name no tier. A repository whose list of runs keeps changing while it is
read is left out and named on the rows: the other repositories are graded, WARN at best (`pool_tier_settle.py`).

### `deploy`

| row | grades |
|---|---|
| `deploy_phase0_duration` | The duration of the newest SATISFIED evidence check in the sealed attestation ledger (`<deploy_evidence.state_dir>/attestations.jsonl`, written by `deploy_evidence_gate.py`). A check that used a kept shard verdict (its record has `shards.reused`) counts with its own, short duration. PASS at `deploy_evidence.phase0_budget_seconds` or less, FAIL above. FAIL when a ledger line has a broken seal. UNMEASURED until a check has been SATISFIED on this host. |
| `deploy_fast_platform_window` | Stable row ID: PASS when the base rule is ON, NA when OFF. Reports the rule, never reads Actions window variables. |
| `deploy_green_quality_sha` | The newest first-parent commit whose exact-SHA quality is green by the evidence gate's own rule (`ensure_exact_quality_decide`), and its lag behind the tip. WARN when none of the newest `quality_commit_limit` commits has one: the next evidence check then dispatches the quality-only run itself and waits for it inside the budget. |
| `deploy_fleet_agree` | NA unless `fleet_command` is configured and `--live` is passed. Then the command runs: exit 0 is PASS, anything else FAIL. |

### `shards`

Needs the `suite-shards` group; without it all four rows are NA, unless
`shard_wall_mode: single-job` declares the weekly check to be ONE job whose
`timeout-minutes` is the bound (hstack#3961). Then `shards_weekly_check_ran`
grades as below, `shards_real_walls` is PASS when the newest completed
scheduled or dispatched run concluded `success` and FAIL otherwise (a timeout is
the shard over the bound), and the two static rows are NA: there is no
committed partition or ledger.

| row | grades |
|---|---|
| `shards_weekly_check_ran` | PASS when a scheduled or dispatched `shard_wall_workflow` run completed within 7 days (+1 day grace), FAIL otherwise. A `failure` conclusion means the check reported findings. |
| `shards_real_walls` | The weekly check's own verdict, read from its one rolling issue (the label in `scripts/suite_shard_config.json` `wall_check.issue_label`): PASS when its state line counts 0 OVER, 0 UNMEASURED and 0 SHARED BOX, FAIL otherwise, naming the worst shard. With no open issue it is PASS only when the newest check itself concluded success: a closed issue beside a failed check proves nothing. UNKNOWN when the body has no state line. |
| `shards_committed_derivation` | PASS when `shard_bound_guard` reports no ratchet violation for the committed derivation, FAIL otherwise. |
| `shards_ledger_debt` | PASS when the shard wall ledger records no shard and no file over the bound, and no lane whose durations were measured on another runner label than `bound.runner_label` (MODEL debt: its modeled walls say nothing about the ruled box), WARN otherwise. The value names each such lane and its label. |

### `main`

| row | grades |
|---|---|
| `main_quality_on_tip` | The newest commit with a green `quality_job` run, among the last `quality_commit_limit`. PASS on the tip. NA while the tip's own run is at most 20 min old and none ended red. Else WARN behind the tip, FAIL when there is none. If a WARN lasts, inspect the tip's quality run. The default `quality_job` is `Main CI quality`. Detail: `main_branch.py`, `quality.py`. |
| `main_pytest_proof_window` | Whether the full pytest proof is fresh. PASS when the last verdict `freshness_workflow` printed is GREEN and at most `proof_ttl_hours` old, else FAIL. When that key is `null`, the newest decided `branch_verdict_context` status is graded the same way. The walk to it reads first-parent commits from the tip and stops at the first decided status, or at the first commit committed before the `proof_ttl_hours` window once it has read at least `quality_commit_limit` commits (its own statuses are read), or at the root commit: FAIL when it found none. It reads at most `proof_commit_ceiling` commits (50, or `quality_commit_limit` when the repository sets it): when that ceiling stops it, the row is UNKNOWN and names how many commits it read. The walk is cached apart from the exact-SHA quality reading, so a status it fails to read turns this row UNKNOWN and leaves `main_quality_on_tip` and `deploy_green_quality_sha` graded. UNKNOWN when no run printed a verdict. Detail: `main_branch.py`, `proof_walk.py`, `watchdog_runs.py`. |
| `main_watchdog_cadence` | Age of the newest `freshness_workflow` run that reached a verdict. PASS up to `freshness_max_age_hours`, WARN past it. NA when `freshness_workflow` is `null`. Detail: `main_branch.py`. |
| `main_verdict_issue` | PASS with no open `freshness_issue_label` issue, FAIL with one open. Detail: `main_branch.py`. |
| `main_red/<job>` | One FAIL row per judged job red on the default branch, read from the rolling issue of `main-red-issue.yml` (`main_red` in `.hstack.yaml`): its first failures, the merges each can come from, the first and newest runs that show it. It advises a revert only when one merge brought them all. It leaves at a green run on a commit that holds the red; a job of named test files, when a run there ran those files green in any job, or no longer has them. Detail: `main_red_rows.py`. |
| `main_red/issue` | UNKNOWN, printed only when that issue or its record cannot be read: never read as no red. Detail: `main_red_rows.py`. |
| `main_red/record` | Whether that workflow works. FAIL when the latest attempt of one of its runs failed in 24 h (rerun it), or when a judged run of the default branch ended over 30 minutes ago, in 24 h, and no run of the workflow names it in its title (start it with the printed command). UNKNOWN when one waits over 3 h, or 1,000 runs do not reach back 24 h (1,000 of one failed conclusion, 31 days). Cost: the day's pages, 4 calls, one per judged workflow (its newest 100 ended runs) and one where the workflow never ran; more over 100 failures. UNMEASURED while no listed run has succeeded. NA without the workflow. Detail: `main_red_rows.py`. |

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
| `pool_served_ledger` | none | The universal pool scaler's served ledger, absolute or `~/`, on the host that runs the board (the scaler writes `<state_dir>/hcloud-ci-scaler.pool-served.json`); unset, `ci_pool_queue_wait`, `ci_pool_blind`, `ci_pool_idle_cause`, `ci_pool_idle_beside_queue` and `ci_pool_spend_by_member` are NA. `ci_pool_blind` reads `hcloud-ci-scaler.blind.json` in the same directory, `scaler_guest_record_unpublished` the guest record's `.unpublished.json`, `ci_pool_spend_by_member` the charge file and its note. |
| `pool_member_ledger` | none | A CONSUMER's read of the same served ledger (hstack#6302), on a host that can read the pool scaler's state directory but does not run the pool: `ci_pool_queue_wait` grades only this repository's runs, `ci_pool_blind` reads the scaler's blind state, and every fleet row (`ci_pool_tier_wait_*`, which reads the pool host's runs on GitHub, `ci_pool_spend_by_member`, which needs the pool's prices, `ci_pool_idle_cause`, `ci_pool_idle_beside_queue`, `scaler_guest_record_unpublished`) stays NA, so the board makes none of their GitHub calls. Refused together with `pool_served_ledger`. |
| `pool_queue_wait_warn_seconds` | 600 | A pool member whose p90 queue wait is past this WARNs. |
| `pool_tier_wait_quality_seconds` | 120 | The `quality` tier's p90 pool wait past this WARNs (`ci_pool_tier_wait_quality`). |
| `pool_tier_wait_warn_seconds` | 600 | Every other tier's p90 pool wait past this WARNs. |
| `pool_idle_beside_queue_warn_hours` | 2 | Runner-hours idle beside a queued job of their kind over 24 hours; past it `ci_pool_idle_beside_queue` WARNs. A positive integer. UNVALIDATED: the retrospective's own bound. |
| `pool_mirror_stamp` | none | Rendered only while `linux_runners.pool_mirror.enabled` is true: `hstack-pool-mirror.json` in `~/.<slug>`, the stage stamp `ci_pool_mirror_tag` reads; absent, that row is NA. |
| `pool_mirror_image_record` | none | Rendered only while `linux_runners.pool_mirror.build_image` is true: `hstack-pool-mirror-image.json` in `~/.<slug>`, the image builder's record, which `ci_pool_mirror_tag` grades beside the stamp (hstack#4711 row 5); absent, the row grades the stamp alone. |
| `disk_runway_ledger` | none | The disk-runway ledger, absolute or `~/` without a `..` segment (the `.hstack.yaml` reader and the rendered-config reader both refuse any other value, a relative one included), that `scripts/disk_runway_record.py` appends on the host that runs the board (the writer's default `--ledger` is `~/.hstack/disk-runway.jsonl`); unset, `host_disk_runway` is NA (hstack#4684). |
| `disk_runway_warn_hours` | `24` | A runway to the floor under this many hours (1 to 8760) makes `host_disk_runway` WARN. |
| `disk_runway_fail_hours` | `6` | A runway under this many hours (1 to 8760) makes it FAIL. It must be under `disk_runway_warn_hours`, or `.hstack.yaml` is refused. |
| `trusted_source_max_age_hours` | 24 | The `consumers` section's trusted hstack source (its tags and `origin/main` code) whose last fetch is older than this many hours, or unrecorded, makes the rows WARN naming the age (hstack#4393). A positive integer; a render older than this key reads 24. |
| `cost_scope` | `owner` | Whose cost the `cost` section grades: `owner` grades the whole shared store (unchanged), `repo` grades only the snapshot rows whose id names this repository's `<owner>/<repo>` (the other rows are counted as out of scope; `cost_snapshot_cadence`, `cost_monthly_spend` and `fleet_unused_boxes` are NA, fleet-owned), `none` grades every `cost` row NA. The fleet-cost owner is the repository with `platform_cost.weekly_snapshot.enabled: true`; a non-owner sets `cost_scope: repo` or `none` and does not run `--snapshot` into the shared default store. Any other value is refused when `.hstack.yaml` is parsed. |
| `pr_lane_bound_seconds` | `180` | A merge-gating PR job at or over this job wall breaks the `ci` target. |
| `pr_no_run_bound_minutes` | `30` | A ready PR head with no `pr_ci_workflow` run from a PR event this many minutes after it appeared FAILs its `backlog_no_ci_run/<N>` row (hstack#4631). A positive integer; a render older than this key reads 30. |
| `pr_ci_workflow` | `ci.yml` | The workflow file (under `.github/workflows/`) whose `pull_request`, `pull_request_target` or `workflow_dispatch` runs count as a PR head's CI run. A render older than this key reads `ci.yml`. |
| `control_checks` | the canonical PR workflow's review and control rows | Check rows that are never test lanes. Since hstack#4475 no row reads it: `ci_pr_lane_wall` grades the named merge-gating jobs (`quality`, `managed-drift-guard`) under the base rule, and the timed windows that graded every other row are retired. |
| `review_check` | `Agent PR Review` | The check whose job wall the informational latency row reports. |
| `section_deadline_seconds` | `900` | The wall time one section may run before it is interrupted and reads one UNKNOWN row naming the deadline, and the next section runs (hstack#6443). A positive integer; a render older than this key reads 900. Measured on a loaded host: `reviews` 584.6 s warm and 712.5 s cold, `ci` 56-249 s, `consumers` 76-113 s, so 120 read `reviews` UNKNOWN on every run; hstack#6447 is the speed fix that may bring the default back down. |
| `review_high_under_min_pr_lines` | `400` | `review_rung_high` WARNs under the band only when its all-PR rate AND its rate on fresh verdicts of PRs with at least this many changed lines, additions plus deletions, are both under it (DECIDED on hstack#4783; rule A, DECIDED on hstack#5472). Lines of files the checkout's `.hstack-rendered-hashes.json` names, and of that file, do not count. A positive integer; a render older than this key reads 400. |
| `freshness_workflow` | `pytest-freshness-watchdog.yml` | The workflow whose newest run prints the freshness verdict. `null` declares that the repository runs no freshness watchdog (hstack renders none): `main_watchdog_cadence` is then NA instead of UNKNOWN, and `main_pytest_proof_window` grades the `branch_verdict_context` status against `proof_ttl_hours` instead. |
| `freshness_issue_label` | `pytest-freshness` | The label of its rolling issue. |
| `freshness_max_age_hours` | `6` | When its newest run is late. This is the board's choice, not a ruling. |
| `shard_wall_workflow` | `shard-wall-budget.yml` | The weekly real-wall check. |
| `shard_wall_mode` | `suite-shards` | What that check is: `suite-shards` (the group's partition check, graded from its rolling issue and ledger) or `single-job` (one job bounded by its own `timeout-minutes`, as a single-shard repository runs it; its conclusion is the verdict). Any other value is refused when `.hstack.yaml` is parsed. |
| `quality_commit_limit` | `8` | How many newest first-parent commits the exact-SHA quality lookup examines. Set, it also bounds the no-watchdog walk of `main_pytest_proof_window`, which otherwise reads up to 50 commits (`proof_commit_ceiling` in the rendered config). |
| `branch_verdict_context` | `main-ci/full` | The commit status the quality workflow stamps on a commit it fully verified. |
| `fleet_command` | `[]` | Argv of a reader that compares the production fleet's revisions (exit 0 = agree). Empty means no such reader: the row is NA. |
| `consumers` | `[]` | The consumers hstack grades from its own board: a list of `{repo: owner/name, checkout: <env var name or absolute path, optional>, innovation_exclude: [globs, optional], adopted: false (optional), looked_after_by: owner/name (optional)}`. `looked_after_by` names the repository whose sessions answer for this one, which has none of its own (see `looked_after`). `adopted: false` lists a consumer before its adoption PR merges: a 404 on its `.hstack.yaml` and its census read UNMEASURED, a pin found WARNs until the key is dropped, and the release-close check (`scripts/check_release_consumers.py`) owes it no sync. Set in hstack's base `.hstack.yaml` only; absent, the `consumers` section grades the repository itself (self mode). Prefer an environment variable NAME (`TVM_REPO`) for `checkout`, so no user path is written into the file. |
| `innovation_globs` | `scripts/*.py`, `scripts/*.sh`, `.github/workflows/*`, `.claude/commands/*` | The consumer-only files whose functions the innovation census counts. `*` stays inside one directory, `**` crosses them. |
| `innovation_exclude` | `[]` | Globs of domain code the census leaves out. In self mode this is the repository's own list; in list mode it applies to every consumer, beside each consumer's own `innovation_exclude`. |
| `responsible_for` | `[]` | The repositories with no session of their own that THIS repository looks after: a list of `{repo: owner/name, checkout: <env var name or absolute path, optional>}`, graded by the `looked_after` section. An unknown key, a repository listed twice and the repository itself are refused. |
| `kept_retired` | `[]` | EXACT paths (no glob character) hstack once shipped that the repository took over and still uses (hstack#4452). The pin row names each one as kept by declaration instead of a retired file to remove; a declared path that is not a retired file present in the repository is a stale declaration and WARNs. In list mode each `consumers` entry carries its own; this key is the repository's own board. |
| `daemons` | `[]` | The launchd units the `daemons` section grades, one row each (hstack#4408): a list of `{label, log, kind, interval_seconds, result_pattern, detail_pattern}`. `label` is the unit's launchd label and `log` the log it writes (absolute or `~/`). `kind: merge-janitor` grades the tick log `scripts/merge-janitor-tick.sh` writes and needs `interval_seconds` (its plist's `StartInterval`); `kind: unit` (the default) grades `launchctl print`'s last exit code and the log's newest line matching `result_pattern` (default `\b(FAILED|FATAL|OK|done)\b`). A unit's optional `detail_pattern` names what a FAIL is about: the newest line matching it since the newest result line that names no failure leads the row's value, from its match on (the CI janitor's `COUNT RACE PERSISTS: ` names the listing, its last `<seen> of <total>` read and the consecutive ticks). Empty, the section is one NA row. |
| `room_listeners` | `[]` | The agent-room members this repository's sessions answer for, one `host` row each (operator order 2026-12-07): a list of `{room, member, hub}`. `room` and `member` are names as the hub accepts them; `hub` is the room hub's URL, default the repository's `room.hub.url`, else loopback at `room.hub.port` (the room hub resolver's repository levels, `hstack.agent_room.hub_url`). Each repository declares its OWN pairs in its own `.hstack.yaml` (for example `{room: team, member: platform}`). Unknown keys, a malformed name or URL and a repeated pair are refused at `hstack sync`; a room the hub lacks or a member it does not have can only be read from the live hub, so the row FAILs naming them. `telegram` (optional, operator order 2026-12-09) says where the room's Telegram mirror runs, for `room_telegram/<room>`: `here` (the default: this host runs it), `elsewhere` (another host runs it and grades it on its own board: NA here) or `none` (a Telegram-less room: NA); every entry of one room gives the same value, and the render writes it only when it is not `here`. Empty, the rows are one NA row. |
| `programme_ping.owner_members` | `{}` (none: an owner maps to itself) | The plan owner to room member map of the hourly programme-stall ping (`programme_ping.py`, run by `--archive-tick`): a plan header names its `owner:` as a session-role name (for example `hstack-platform`), while the room member answering for it may be named otherwise (`platform`). The ping posts `--to` the mapped member, else to the owner itself. An owner the room has no member for fails the tick (exit 1) naming the owner, the room, the room members and this key; the ping never guesses a recipient. Keys and values are names as the hub accepts them; anything else is refused at `hstack sync`. The render writes the key only when declared. |
| `gate_starvation` | absent (both starvation rows NA) | The live PR-gate starvation rows' source: `scaler_log` (the file the CI scaler's ticks are logged to, absolute or `~/`), `gate_kinds` (the scaler kinds, `linux_runners.kinds[].name`, whose jobs gate a PR) and the optional `notify_member`: the room member the hourly `--archive-tick` posts to ONCE per starvation episode, `ci_fixed_runner_idle` and `ci_pool_full_disk` included (`gate_starvation_watch.py`, through the first `room_listeners` entry; state in `gate-starvation.json`). An episode is a row's span of FAIL ticks: a row still FAIL is never posted again, a PASS closes it, an unreadable reading changes nothing. |
| `sections` | `[]` | The repository's OWN board sections, beside the built-in ones: a list of `{name, module, collector, before}`; see "A section of your own". Unset, the rendered `config.json` carries no `sections` key and the board is unchanged. |
| `kpi` | every default | How `--kpi` reads the board archive (`interval_minutes`, `run_allowance_minutes`, `readings`, `goal_rows`); see "Archive and `--kpi`". |
| `medium_inflow` | every default | The two MEDIUM rows and the class checks; see "The `medium_inflow` knob" under `reviews`. |

### `host`

Reads the live config of `host-compute` (its default path), the disk-runway ledger, the `gh` call ledger, the actor budget measure history, the process list and the agent-room hub (GETs only) on the machine running the board, and nothing else: no row runs a measure or changes anything.

| Row | Grades |
|---|---|
| `host_pool_reserve` | Whether the `host-compute` config keeps CPUs free for everything outside its pool. PASS when `reserve.cpu` is at least `host_pool_min_reserve_cpu` and `reserve_classes` is `[]`, FAIL otherwise. UNKNOWN when the file is absent or unreadable. NA without the setting. Detail: `host_pool.py`. |
| `host_gh_callers` | Who spent this host's GitHub REST calls (user token) last hour. A paginated read counts its pages, or as 2 calls when they were not counted. WARN when one caller passes `HSTACK_GH_CALLER_WARN_SHARE` (0.5) of one login's calls and that login used over half of its hourly allowance, else PASS; a login whose allowance is not known is named, not graded. The board's own calls are not graded. NA without graded calls, UNMEASURED without a ledger, UNKNOWN on a bad line. Detail: `gh_callers.py`. |
| `gh_rest_floor` | Calls the `gh` quota floor refused in the last 24 h, and the callers that spent the quota. Only sent calls count as spent; one stopped mid-run counts as both. A refusal on a user token names its own login's spenders (`bucket`), as each login has its own allowance; the tokens of one account count as one. The value ends with the user login's hour according to GitHub against this ledger's calls on that login, so calls made outside the wrapper show; it says how many calls name no login and which reading was unreadable; ungraded. PASS without a refusal, WARN with one, FAIL on a `critical` one or more than `HSTACK_GH_FLOOR_FAIL_REFUSALS` (10). NA without calls, UNMEASURED without a ledger, UNKNOWN on a bad line. Detail: `gh_rest_floor.py`. |
| `host_disk_runway` | Hours until free space reaches its floor, from the last 6 h. FAIL under the floor or `disk_runway_fail_hours`, WARN under `disk_runway_warn_hours`, PASS otherwise or when not falling in the last hour. UNMEASURED under 3 samples or when the newest is over 2 h old. UNKNOWN on a bad line. NA without `disk_runway_ledger`. Detail: `disk_runway.py`, `disk_runway_growers.py`. |
| `host_actor_budgets` | Shown only when the actor budget rows below cannot be read. NA when `.hstack.yaml` has no `actor_budgets:` block or the checkout lacks the `actor_budgets*.py` scripts. UNKNOWN when the config or the history is refused, naming the cause. Detail: `actor_budget_rows.py`. |
| `host_actor_budget_history` | Age of the newest measure in the history file (`actor_budgets.history.path`, or `HSTACK_ACTOR_HISTORY_LOG`), written hourly. PASS up to 2 h, WARN past 2 h, FAIL past 24 h. UNMEASURED when it holds none. UNKNOWN when a line is unreadable, unless the row already FAILs. Detail: `actor_budget_rows.py`. |
| `host_actor_budget_totals` | Whether all RAM and disk budgets together fit what the host has left after `actor_resources.research_floor`. FAIL when a sum does not fit, PASS otherwise. UNMEASURED without a capacity reading or when the measure is too partial to tell. The CPU sum is graded only when `actor_budgets.cpu_budgets` is `reservations`. Detail: `actor_budget_rows.py`. |
| `host_actor_budget/<repo>/<runtime>` | Whether one actor (a repository and an agent runtime) stays within its budget in `actor_budgets.actors`, at the newest measure. FAIL when a budgeted resource is over, naming it. UNMEASURED when one has no reading, or only a lower bound under its budget. PASS otherwise. Detail: `actor_budget_rows.py`. |
| `host_actor_budget_remote` | Shown only when the remote host rows below cannot be read. NA when `.hstack.yaml` has no `actor_budgets.remote` block or the checkout lacks its module. UNKNOWN when the config is refused, naming the cause. The board never contacts a remote host itself. Detail: `actor_budget_remote_rows.py`. |
| `host_actor_budget_remote_history/<host>` | Age of a remote host's newest stored measure. PASS up to 2 h, WARN past 2 h, FAIL past 24 h. UNMEASURED when there is none. UNKNOWN when the newest attempt to read the host failed or a stored line is unreadable. For a research box, a missing, malformed or too old facts file is a failed attempt. Detail: `actor_budget_remote_rows.py`. |
| `host_actor_budget_remote/<host>/<repo>/<runtime>` | Whether an actor stays within its budget on a remote host (`actor_budgets.remote.budgets`). FAIL when a resource is over. UNKNOWN when the newest attempt failed, the measure is over 24 h old, or a stored line is unreadable. UNMEASURED when a resource has no full reading. PASS otherwise. Detail: `actor_budget_remote_rows.py`. |
| `host_actor_budget_storage_target/<target>` | Free space of a storage target in `actor_budgets.storage`, from its stored reading. FAIL under the reserve or when the reading is over 24 h old. WARN past `max_age_hours` or without a reserve. UNKNOWN when the newest attempt failed. UNMEASURED without access or a reading. NA without the block. PASS otherwise. Detail: `actor_budget_storage_rows.py`. |
| `host_actor_budget_storage_writer/<target>/<repo:job>` | Whether a job's write budget fits the target's free space above its reserve. FAIL when it does not, PASS when it does. UNMEASURED without a budget or a reserve. UNKNOWN when the target has no usable reading. Before writing, a job asks `actor_budgets.py storage-check`. Detail: `actor_budget_storage_rows.py`. |
| `memory_free_disk/<machine>` | Free disk of each measured machine at its newest stored measure. FAIL under its floor, WARN under what its work needs; without a declared floor, WARN at 90 % used and FAIL at 95 %, and a CI box also WARN under 8 GiB free and FAIL under 3. PASS otherwise. UNKNOWN when that measure is missing, failed, damaged or over `max_age_hours` old. |
| `memory_free_ram/<machine>` | Free RAM of each measured machine. This host on macOS: the kernel's pressure level, 1 PASS, 2 WARN, 4 FAIL, another UNKNOWN. Elsewhere FAIL under `ram_floor_gib`, or under 10 % of its RAM, and PASS otherwise. UNKNOWN as above, or when the measure holds no RAM size and no floor is declared. |
| `machine_use/<machine>` | Whether the machine's share of cores is in use. Under it: WARN, then FAIL after `under_minutes`; a gap over `max_age_hours` restarts the count. A box without a CPU reading: the provider's 24 h mean. No share: PASS when its measure answered. NA when `paused`. UNKNOWN when the newest measure did not answer. |
| `machines_undeclared_use` | Whether each paid box in `fleet-status.json` is a measured machine or has a role. FAIL naming the others with their price, PASS when there is none. UNKNOWN when an owner that could declare them was not read. UNMEASURED when that file is absent, malformed or over 24 h old. NA without a provider project. |
| `machines` | Shown only when the four kinds of machine row above cannot be read: UNKNOWN naming the cause, such as a refused key. A repository without an `actor_budgets:` block has none of them. |
| `room_listener` | NA when `room_listeners` declares no pair. Detail: `room_listeners.py`. |
| `room_listener/<room>/<member>` | Whether a room member listens and answers. FAIL: no process, no heartbeat for 2 min, failed request, one queued over 2 h, operator message past `answer_deadline`, or pair unknown to the hub. WARN: restart due (first 5 min), request queued over 10 min, typing failed, inbox unread. UNKNOWN: hub silent. PASS otherwise. Detail: `room_listeners.py`. |
| `room_answer_latency` | NA when `room_listeners` declares no pair. Detail: `room_answer.py`. |
| `room_answer_latency/<room>/<member>` | Whether the member answered each question of the last 24 h within the room's `answer_deadline`. A question is an operator message naming the member, or one the hub routed to it. FAIL when an answer came late or is overdue, PASS otherwise. NA without a question or with the deadline `off`. UNKNOWN when the hub does not answer. Detail: `room_answer.py`. |
| `room_delivery` | NA when `room_listeners` declares no pair. Detail: `room_delivery.py`. |
| `room_delivery/<room>` | Whether the relay logged each room message, sent or not. FAIL when one over 5 min old, above the log's first cursor, has no line. WARN when a send of the last hour took over 3 attempts, or the log is empty. NA without a relay report. UNKNOWN when the hub is silent, the report over 5 min old, or the log unreadable or without cursor. PASS otherwise. `room_delivery.py`. |
| `room_inbound` | NA when `room_listeners` declares no pair. Detail: `room_inbound.py`. |
| `room_inbound/<room>` | Whether the relay on this host still reads from Telegram; not whether the room got the message. FAIL when the last success is over `HSTACK_ROOM_INBOUND_STALE_MINUTES` (5) old. WARN after more than 10 failures in a row in the last hour, or without a health file. NA without a relay here. UNKNOWN when a file is unreadable. PASS otherwise. Detail: `room_inbound.py`. |
| `room_telegram` | NA when `room_listeners` declares no pair. Detail: `room_telegram.py`. |
| `room_flood` | NA when `room_listeners` declares no pair. Detail: `room_flood.py`. |
| `room_flood/<room>` | Whether the room setting `flood_limit` folded one sender's posts into a digest in the last 24 h. WARN when it did, naming each sender and the number of posts. PASS otherwise. NA when this host runs no relay for the room. UNKNOWN when the relay's state file is unreadable. Detail: `room_flood.py`. |
| `room_telegram/<room>` | Whether a relay connects the room to Telegram, as the room's hub reports. PASS when a relay with a Telegram chat reported in the last 5 min. FAIL when none did, naming the missing link and the repair command. NA when the room declares `telegram: elsewhere` or `none`. UNKNOWN when the hub does not answer. Detail: `room_telegram.py`. |
| `room_ask` | NA when `room_listeners` declares no pair. Detail: `room_ask.py`. |
| `room_ask/questions` | Whether each question an agent asked the operator in the last 24 h reached Telegram. FAIL when one was not posted, was not sent within 5 min, or is still held open past the hook's own timeout. PASS otherwise. A question older than the send log is not graded. UNKNOWN when the audit or a send log is unreadable. Detail: `room_ask.py`. |
| `room_ask/sessions` | Whether each room member still points at its live session. FAIL when its `session_id` has been idle for 2 h while another session of the same project is live, or when its `typing` process is dead (local hub only). PASS otherwise. An id with no Claude transcript here is not graded. UNKNOWN when a hub does not answer. Detail: `room_ask_sessions.py`. |
| `room_ask/hook/<runtime>` | Whether `claude`, `codex` and `grok` each have the hook that sends their questions to the room. FAIL when the hook is absent or its program cannot run, naming the install command. PASS otherwise. NA when the runtime is not on this host. UNKNOWN when its configuration is unreadable. Detail: `room_ask_hooks.py`. |
| `room_lifts` | NA when `room_listeners` declares no pair. UNKNOWN when the ledger folder cannot be listed. Detail: `room_lifts.py`. |
| `room_lifts/<room>/<member>` | How often the budget check on a member's costly jobs was right over 7 days, judged on their measured cost. PASS from 80 %, WARN below. UNMEASURED when no job has a measured cost and a verdict before and after. NA when the check (`heavy_gate=real_risk`) is unused. UNKNOWN when a ledger is unreadable. Detail: `room_lifts.py`. |
| `push_spool_stale` | Whether each commit left to the push spool was pushed, or its refusal acted on. FAIL when a request has no end after `push_spool.stale_hours` (1), or a file is unreadable. WARN for 24 h on a refused or failed one whose branch nobody submitted again. NA when the spool is off or never used here. UNKNOWN when its settings are unreadable. PASS otherwise. `push_spool_rows.py`. |
| `push_spool_queue_wait` | Minutes from a submission to its first worker, over 24 h; one not started counts at its age. WARN when the 90th percentile is over `push_spool.queue_p90_minutes` (15). NA without a request, or when the spool is off. UNKNOWN when its settings are unreadable. PASS otherwise. Detail: `push_spool_rows.py`. |
| `voice_call_service` | FAIL when not loaded, without a process, on another pid than its heartbeat names, without a heartbeat of the last 5 min, `refused`, `stopped`, on drifted versions or another commit than its pin. WARN when reconnecting over 10 min, unpinned, or after a failed deploy. UNKNOWN when a check cannot run. NA when not set up or not macOS. PASS otherwise. `voice_call_service.py`. |
| `host_launchd_background` | Whether loaded `com.hstack.*` jobs run in the `Background` class, which macOS starves on a busy host. FAIL when such a job's last run failed. UNKNOWN when a job could not be read. WARN for any other `Background` job, or a failed job without a `ProcessType`. NA off macOS or without such jobs. PASS otherwise. Detail: `launchd_background.py`. |
| `agent_stalls`, `agent_stalls/<session>` | Subagents the stream watchdog killed in 24 h: a row per Claude Code session with one, with causes. WARN on 1 or 2. FAIL on 3, or on any in the last hour. UNKNOWN when one is unreadable. `agent_stalls` is PASS with the count of the sessions without one, NA without a session of this repository's worktrees in 24 h. Detail: `agent_stalls.py`. |
| `hygiene_shared_checkout_on_main` | The checkout every worktree shares. FAIL on another branch than the deploy branch, or on none. WARN when over one commit behind the remote branch it last fetched. PASS otherwise. UNKNOWN when git refuses. On a CI runner the five `hygiene_*` rows are one NA row, `hygiene`. Detail: `hygiene.py`. |
| `hygiene_worktrees_missing` | WARN on a registered worktree whose folder is gone; the locked ones, which `git worktree prune` skips, are counted apart. PASS without one. UNKNOWN when git refuses. Detail: `hygiene.py`. |
| `hygiene_untracked_in_shared_checkout` | WARN on an untracked file of the shared checkout named like a secret (`.env.bak*`, `*token*`, `*.pem`). Names only: no file is opened. PASS without one. UNKNOWN when git refuses. Detail: `hygiene.py`. |
| `hygiene_git_config_entries` | The `[branch]` sections of the shared git config, which every git command of every worktree reads. PASS up to 5,000, WARN over that, FAIL over 10,000. UNKNOWN when the file is unreadable. Detail: `hygiene.py`. |
| `hygiene_claim_locks` | WARN on a worktree claim lock over an hour old that names no worktree: nothing owns it, and it refuses its slot name to every later claim. PASS without one. UNKNOWN when the lock folder is missing or unreadable. Detail: `hygiene.py`. |
| `host_first_gh_wrapper` | `gh_first_wrapper.py`: the first `gh` on the board's PATH serves the whole host. WARN when a helper file is not its release's, when the release after its pin (an hstack checkout: its last tag) is over 12 h old, or the hstack source was not fetched lately. UNKNOWN: pin, tag or releases unreadable. UNMEASURED: no wrapper first though this checkout has one (a scheduled run). NA: hstack not behind, no wrapper, or a pin that a freshly fetched source does not know yet |
| `secret_audit/<host>` | Where a host can hold a secret, from its stored `hstack secret audit`. UNMEASURED without one of the last 8 days. UNKNOWN when it is unreadable or a place was not looked at. WARN when others can read such a place, or a container or launchd job names a secret. PASS otherwise. Names and counts only. Detail: `secret_audit.py`. |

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

The input contract (top of `scripts/disk_runway_format.py`, enforced by the writer and the board alike; every refusal names its cause first and the path last, so the board's 400-character cut keeps the cause): a path is absolute after `~` expansion (an unexpanded `~user` or a relative path is refused, exit 2, nothing created); the ledger and its lock are regular files or absent (a FIFO, socket, device or directory is UNKNOWN on the board and exit 2 in the writer, never read or opened blocking); `--floor-gib` is 1 to 1048576, `--keep-days` 1 to 36500, and a record's byte counts 0 to 2**63-1. The trust model beside it (round 27) adds: a path with leading or trailing whitespace is refused by both config readers, the writer and the board; a ledger name that file systems could compare equal to a lock or staging name (case, ignorable code points such as U+200C, trailing dots and spaces), or one over 241 bytes, is refused; a replaced ledger keeps its owner, group and mode, fsynced, or the run exits 1 and the ledger is unchanged; a record has exactly its six fields, each once, a `host` and `volume` without surrounding whitespace, and a `ts` year from 1970 to 9998, else it is kept and UNKNOWN naming its line.

The ledger writer, `scripts/disk_runway_record.py`, appends one JSON line per run: `version` (2), `ts` (UTC), `host`, `volume` (absolute), `free_bytes` and `floor_bytes` (`--floor-gib`, default 20). Samples stamped before `--keep-days` (14) are dropped by an atomic rewrite through a uniquely named temp file the run creates beside the ledger (no other file is opened for writing, truncated or deleted); the trim and the board read the ledger with ONE reader, `scripts/disk_runway_format.py`'s `records`: a record is the bytes between two LF bytes (a U+2028 inside a JSON string is no boundary), every record is numbered and decoded alone, and a sample is a record with every field above (`version` 2 and an absolute `volume` included), so any other record (blank or whitespace only, a missing field, another version, a relative volume, bytes that are not UTF-8) is kept byte for byte for the board to name by its number, every kept record is rewritten with its original bytes, and a last record with no final newline is ended before the next one, never joined to it. A symlinked ledger is resolved to its target first: the lock, the append, the trim and the replacement act on that file, the link survives, and the board reads through the link. The append and the rewrite run under one `flock` on the target's sibling `.<ledger name>.lock`, so two overlapping runs both keep their line. `--ledger` and `--volume` must be non-empty and go through ONE rule: `~` expanded, then required to be absolute (a relative path is refused, exit 2; the working directory never anchors it), then `Path.resolve()`, which follows each symlink before the `..` after it (a `--volume` of `/checkout/link/..`, with `/checkout/link` pointing at `/data/real`, is `/data`, not `/checkout`); a LEDGER spelling (`--ledger` and `disk_runway_ledger`) is refused, exit 2 and nothing created, when its text or a symlink target met while walking it has a `..` component or ends in `/` or `.`, and any path needing more than 40 symlink hops is refused (round 35); the ledger's lock and the ledger itself are never opened through a symbolic link (a lock that is a link, a dangling one included, is refused, exit 2, nothing created), and a ledger that is a directory, `/` included, is refused, exit 2; a `--volume` that is the ledger or its lock is refused, and `--host` is a non-empty name without surrounding whitespace (exit 2). Run it hourly, from a timer (launchd, a systemd timer or cron) or the host's reclaim tick.

### `programmes`

Runs `scripts/check_standing_programmes.py` (`docs/standing-programmes.md`) with the repository's open PRs read through the board's GitHub reader. `quality` runs the same check `--offline` (headers only): a stall is a fact about the repository, not one PR's diff, so it is graded here.

| Row | Grades |
|---|---|
| `programmes_in_flight` | NA when the check is not shipped. PASS on exit 0, FAIL on exit 1 (a stalled programme, a bad header field, a PR declared open that is not), UNKNOWN on exit 2, on 100 open PRs or more, or when the shared open-PR listing is refused (`merge_flow_open_prs`). |
| `programme/<id>` | One row per programme plan header (OPERATOR 2026-12-09: "unfinished program adds a warn to check-platform", for every hstack repo), read from the JSON output of `scripts/standing_programmes_kpi.py`. WARN while the programme is open and something is in flight (value: owner, rows done/total, the next row id and title, what is in flight). FAIL when it is STALLED or another finding fails it (value adds the quiet hours). NA when its status is `done` or `paused-by-operator`. UNKNOWN for a header the check cannot read, with `<id>` the plan path. No such rows when the KPI script is not shipped. |
| `programmes_goal` | The goal count line of the KPI block: `open programmes N of M; stalled k: <id> (<owner>, <hours> h)`. FAIL when any programme is stalled or failing, WARN while any is open, PASS when none is open. |

### `backlog`

OPERATOR request 2026-11-15 (hstack#4379), verbatim: "for Check-platform, add open iossues without open PRs as fail, open issues with PRs as Warn, open PRs as fail", then ~10:05 Paris: "PRs in Draft is one more Fail". Corrected the same evening (hstack#4410), verbatim "This is wrong" after 13 open PRs and 9 issues read as 3 rows: the section has ONE ROW PER ITEM, so its FAIL, WARN and PASS counts equal the item counts. This replaces the four aggregated rows of #4381. Every open issue and open PR counts, whatever its label; the open deferral trackers of one THEME count once, as one `backlog_theme/<theme>` row. One GraphQL query (`gh api graphql`, 100 per page, followed to the end) reads the open issues and the open PRs with their `closingIssuesReferences` and body, through the board's counted reader (cached five minutes). An open PR addresses issue #N by one of three signals, and the row names which matched (`PR #40 closes`, `PR #41 addresses`). PRIMARY: GitHub lists #N in `closingIssuesReferences`, its own parse of the closing keywords and sidebar links, so exactly what closes the issue on merge. SECOND (hstack#4393, QTP port feedback): the PR body has a WHOLE LINE `Addresses #N` (case-sensitive key, a number of this repository, trailing blanks and CRLF tolerated; `Addresses other/repo#N`, a mid-sentence mention or a list on one line never match). It serves a repository whose `issues.agent_close` is `ledger_pr`. A reference into another repository never closes a same-numbered issue here. THIRD (hstack#4468): an OPEN PR of ANOTHER repository, read from each open issue's cross-references in the same query (`timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], first: 100)`), so an hstack issue fixed in the consumers (a retired-file prune, a sync) is WARN while their PRs are in flight instead of FAIL "no open PR". It reads `closes` when GitHub says the PR will close the issue (`willCloseTarget`, its own closing-keyword parse) and `addresses` when a line of its body STARTS `Addresses <owner>/<repo>#N` naming this repository (case-insensitive) and this number; text after the number is allowed, because a consumer PR that is one part of the work says so there (`(part 2 of 3 for <repo>)`). The row names the other repository (`PR o/consumer#96 addresses`) and each PR once, `closes` winning. A mere mention, a merged or closed PR, a cross-reference from an issue, and a PR of this repository (graded by its own two signals) count for nothing. More than 100 cross-references on one issue (the most measured on 2026-11-17 was 24), a missing `timelineItems`, or an open cross-referencing PR without its body or repository name makes the rows UNKNOWN. A PR body missing from the answer makes the rows UNKNOWN, never a closes-only grade.

| Row | Grades |
|---|---|
| `backlog_issue/<N>` | FAIL when no open PR closes or addresses issue #N; WARN when one does, naming each PR and the signal. |
| `backlog_theme/<theme>` | One row for all open deferral trackers of a theme (exact title `Deferred MEDIUM findings, theme <theme>`), which get no `backlog_issue/<N>` row. FAIL while no open PR closes or addresses one of them (a partial follow-up's `Refs #N` does neither), WARN otherwise. The value gives the number of trackers and of open sections, the age of the oldest and the three oldest numbers; the evidence gives each tracker's reading, its open sections and the PR that sealed it. A sealed tracker counts while GitHub lists it open. No open theme tracker, no row. A title that starts like a theme tracker's and is not one keeps its `backlog_issue/<N>` row, flagged. A theme whose comments cannot be read is UNKNOWN. Detail: `backlog_themes.py`. |
| `backlog_pr/<N>` | FAIL for each open PR, drafts included. |
| `backlog_draft/<N>` | One more FAIL for each draft PR (`isDraft`, same query), on top of its `backlog_pr/<N>` row. |
| `backlog_no_ci_run/<N>` | FAIL for each ready PR into the measured `branch` (drafts, PRs labelled `do-not-merge` and stacked PRs left out: a PR on any other base gets no `ci.yml` run by design, so the `backlog_no_ci_runs` PASS row names it instead, and a PR whose `baseRefName` is missing makes the rows UNKNOWN, hstack#5287) whose head has no run of `pr_ci_workflow` from a PR event `pr_no_run_bound_minutes` after it appeared (hstack#4631). The value names the head, its age and GitHub's `mergeable`; the action names the cause to check first: a CONFLICTING head gets no `pull_request` run until the conflict is resolved; a head whose only runs never started a job (a `STARTUP_FAILURE` or zero-job suite, hstack#4881) gets the documented re-check `gh workflow run <pr_ci_workflow> --ref <head branch> -f pr=<N>`, its arguments shell-quoted, when GitHub confirms the head is in the base repository (`isCrossRepository` false); a fork head, or one GitHub does not confirm, gets no dispatch command, because a dispatch resolves its ref in the base repository: the action names that limit; otherwise a runless head fails closed and is escalated (`USER DECISION REQUIRED:`), never an empty commit, a close and reopen or a dispatch. |
| `issues_tracker_tail/<N>` | FAIL for each open deferral tracker (named as the tracker ACTION names one: the `deferred-medium` label, the producers' title or the Rule 3 `**Source SHA:**` line) older than 24 h that no open or merged PR of this repository names in its title or body. **The grammar of a name** (hstack#5305, words only since hstack#5316): a whitespace-separated word that is exactly `#N`, or exactly this repository's `https://github.com/<owner>/<name>/issues/N`, case ignored, once the opening brackets, emphasis and quotes at its start and the closing brackets, emphasis, quotes and sentence punctuation at its end are stripped. No Markdown is parsed (DECIDED on hstack#5318): the rule reads the raw text, so it applies alike inside a link's text and inside its destination. `[see #N here](url)` and `[t]( <URL> )`, with whitespace inside the parentheses, name the tracker, because each holds the form as a word of its own; `[#N](url)` and `[t](<URL>)` name nothing, because the form is glued to the link's brackets. So an unclosed `[t](<URL>`, a `#N` glued after a link's `)` and an escaped `\[t](<URL>)` name nothing (hstack#5316); no producer writes a tracker as a link (the deferral cross-links and `Fixes #N` lines are bare `#N`). Every other form names nothing: a relative `/issues/N`, http, `www.`, another host or repository (hstack#5204), a port, a trailing `/`, a query, a fragment, leading zeros, a pull URL, or any text glued to either end. A missed credit makes the row FAIL loudly, while a false one would hide an idle tracker, so the grammar refuses. The number is compared as text, so a digit run of any length raises nothing. The row is ported from a consumer repository's row `issues_tracker_tail` (hstack consumer-port row d2, DECIDED on hstack#5198). How it differs from `backlog_issue/<N>` (and from `backlog_theme/<theme>`, which grades a theme's trackers by the same rule): it FAILs a tracker an open PR links ONLY through the sidebar (`closingIssuesReferences` with no mention in the PR's text), which `backlog_issue/<N>` WARNs on; it does not FAIL a tracker 24 h old or younger, one an open or merged PR names in its title or body, or an issue that is no tracker. A PR names it when its title or body carries the number and it is either in the section's open-PR listing (same query) or an open or merged PR the issue's cross-references hold (same query; each PR's `title` and `body` are read): since hstack#5204 an open PR naming it counts even when GitHub recorded no cross-reference, so a mention only in a PR comment (the parent's `MEDIUMs deferred to issue #N` cross-link) names nothing, and a PR closed unmerged or of another repository counts for nothing. The action: open its follow-up PR with `Fixes #N` in the body, or land a doc-only disposition record when a merged PR already fixed it; never close it by hand. A THEME tracker (`Deferred MEDIUM findings, theme <theme>`, `review.medium_trackers.mode: theme`) holds one section comment per parent and closes once, when the follow-up naming it with `Fixes #N` merges (hstack#5572), so its action is a follow-up naming its sections on a `Sections: #<parent>, ...` line, with `Fixes #N`, or `Refs #N` and a `Partial:` line to leave it open. One row per tracker, like every row of this section, where the donor grades one aggregated row (WARN at 1, FAIL at 5). A tracker without `createdAt`, an open PR or a cross-referencing PR of this repository without its title or body, or an open or merged cross-referencing PR without its repository name (hstack#5204: before, a merged one was read as foreign), makes the rows UNKNOWN. Module `backlog_tracker_tail.py`. |
| `issues_theme_cap/<N>` | FAIL for each open THEME deferral tracker (`Deferred MEDIUM findings, theme <theme>`) one of whose sections, posted since the 16 KB cap took effect (OPERATOR RULING 2026-12-13, DECIDED c7666382663), landed on open sections that, with it, crossed `BODY_BYTE_LIMIT` (16,000 bytes): `_deferral_theme_cap.cap_breaches`, the deferral writer's own measure (open = counted before the first seal, no done tick by the Actions bot covering it). A theme holding N open trackers is never a defect, a lone section over the cap on a tracker with no open section is its own tracker, and a tracker already past the cap before the ruling keeps draining unflagged. One PASS row when none breaches; a comment page that cannot be read is ONE UNKNOWN row, and so is a section or seal by an author without write permission on the repository, or an author whose permission cannot be read, naming the tracker (the append path's writer check, `_deferral_theme_sections.writer_checked_bodies`): a comment anyone can post never makes a FAIL nor hides one behind a PASS. Reads each open theme tracker's comments, 100 per page, and each section author's permission once. |
| `backlog_issues`, `backlog_prs`, `backlog_drafts`, `issues_tracker_tail`, `backlog_no_ci_runs` | One PASS row for a kind with no item. With only theme trackers open, `backlog_issues` is that PASS row and says so. |

The `backlog_no_ci_run` rows (hstack#4631, ported from a consumer repository's retrospective: two ready PRs sat 21 h with no CI run and nothing reported it) read the same query, so they add no GitHub call: each open PR also carries `createdAt`, `mergeable`, its labels (first 50), its `baseRefName`, its last ready-for-review, force-push or base-change event and its head commit's `oid`, `committedDate` and check suites (first 50, each with its status, conclusion, branch, check-run count and its workflow run's event and file path), and its `headRefName` and `isCrossRepository`. A head has a CI run when one suite is a run of `pr_ci_workflow` from a PR event on the PR's own head branch, whatever its status (hstack#4866: two PRs sharing a head SHA are not both credited by one PR's run; a suite with no branch, a fork head, cannot be attributed and is credited), unless it never started a job: a `STARTUP_FAILURE` suite or a COMPLETED one with zero check runs is no run (hstack#4881); a `push` run (a backstop workflow) is not PR CI. The clock starts when the head appeared, as far as GitHub records it: the latest of the PR's creation, that event and the commit's committer date. GitHub no longer reports a push time (`pushedDate` reads null), so a commit pushed long after it was committed FAILs sooner than the bound, never later. A truncated label or suite list, a PR without its head commit, or a COMPLETED suite whose `checkRuns.totalCount` is missing or not a count makes the rows UNKNOWN. `pr-ci-observability-watchdog.yml` (the `ci` group) is a different tool: it dispatches CI for a runless head and reports by turning its own scheduled run red, with no bound; the board only detects.

This section ships to every consumer that takes the `scripts` group (hstack#4410), whether or not it takes `deploy_evidence`. An unreadable answer (a `gh` failure, a GraphQL error, a repository the account cannot read, a PR that closes more than 50 issues, a listing past 50 pages) or `--offline` with no cached answer makes the five kind rows (`backlog_issues`, `backlog_prs`, `backlog_drafts`, `issues_tracker_tail`, `backlog_no_ci_runs`) UNKNOWN naming why (the same `MeasureError` path as `programmes`: exit 2 and a stderr line), never PASS (OPERATOR ruling 2026-11-15, hstack#4381: "UNKNOWN, exit 2"). Any FAIL row exits 1.

### `consumers`

OPERATOR REQUEST 2026-11-15 ~10:45 Paris (hstack#4383), verbatim: "specifically for hstack, add in check platform a check of the up to date of consumers (on warn for each) and one warn for all inovations in one consumer not centralized"; extended ~10:50 Paris: "propagate it to ocnsumers check-platform, but only on their up-to-date-ness and their innovations not pushed to hstack". Two rows per repository graded, `<name>` being the repository's name:

- **List mode** (`check_platform.consumers` is set; hstack's own board): a pair per listed consumer. The pin is ONE GitHub contents read of its `.hstack.yaml` (counted in the board's call total; a consumer under another owner is read as that owner's account from `_daemon_gh_user_map.json`). The census reads its local checkout's `origin/main`, with no fetch.
- **Self mode** (no list; every consumer's board): a pair about the repository itself. The pin is its own checkout's `.hstack.yaml` (no GitHub call); its own `HEAD` is the census side. The hstack side is the trusted hstack source the sync uses: `$HSTACK_TRUSTED_SOURCE`, else the `hstack` checkout under `repos` of `$HSTACK_MANAGED_ROOT`, else the same under `~/.hstack`, read at its `origin/main`. With none of them a git checkout, both rows are UNKNOWN (exit 2) and name every path tried (as proof lines too). A failed read of `origin/main` (a timeout, a permission error, a missing ref) is UNKNOWN naming the ref and git's stderr: it never falls back to the newest tag (hstack#4401).
- **Failed reads are UNKNOWN, never green** (OPERATOR ruling 2026-11-15 on hstack#4381, "UNKNOWN, exit 2", applied here by hstack#4393). Only a consumer LISTED with no `checkout` is UNMEASURED, because that is a declaration, not a failed read.
- **A stale trusted source WARNs** (hstack#4393). Its age is the mtime of its `FETCH_HEAD`, else the newest reflog entry of its `origin/main`; no record at all reads as stale. Older than `check_platform.trusted_source_max_age_hours` (24), both rows WARN, the value leading with the age and the action naming `git -C <source> fetch --tags origin main`; a row already WARN or UNKNOWN keeps its own grade and gains the same note. A fresh source leaves the rows unchanged.

| Row | Grades |
|---|---|
| `consumer_up_to_date/<name>` | PASS when `hstack_version` equals hstack's newest `v*` release tag (from hstack's own git, never a GitHub call). WARN when behind, naming the pin, the newest tag and how many releases behind, and WARN when the consumer still carries RETIRED hstack files (`N retired hstack files still present (first 10 named)`, the files as proof lines, `git rm` as the action), even on the newest tag. When the retired-file check was declared out (a listed consumer with no `checkout`), the pin grade stands and the value says `retired-file check not run: <why>`. UNKNOWN when the read fails, the file has no pin, the pin is newer than every known tag (fetch the tags), or the retired-file check could not be READ (`retired-file check FAILED, so the row is UNKNOWN: <cause>`, the pin sentence kept in the value). |
| `consumer_innovations/<name>` | One row for every innovation the consumer has not centralized. PASS: none. WARN: the count of functions and files, the top 10 files by count as proof lines, the checkout's last-fetch age in the value. UNMEASURED: no `checkout` is configured for the listed consumer (a declaration). UNKNOWN: its variable is unset, the path is missing, or the checkout is unreadable (the row names which). |

An **innovation** is a function (Python `def`, shell `name() {`) defined in a file the consumer owns whose NAME exists nowhere in hstack's tracked code, so a renamed or split hstack module is never miscounted. Hstack's tracked code is every `.py`, `.sh`, `.j2`, `.yml` and `.yaml` file outside `tests/` (workflows are included because a consumer's workflow can define shell functions). The consumer **owns** every `sync_exclude` path of its `.hstack.yaml` and every file under `innovation_globs` that its `.hstack-rendered-hashes.json` does not list (a managed file is hstack's), minus `innovation_exclude`. The census runs through `git cat-file --batch` at a commit (no checkout, no fetch), and its answer is cached 24 h in the board's `cache.json`, keyed by the consumer's and hstack's commit SHAs, because it takes minutes on a large repository. `--offline` answers from that cache only.

A **retired canonical file** is an owned file whose path hstack once shipped and no longer does (the timed focus-review window files, `scripts/focus_review_part*.py`, retired 2026-11-09, which `hstack sync` stopped rendering but never deleted). It is not an innovation: it is left out of `consumer_innovations` (and of its owned-file count) and named on `consumer_up_to_date` instead. The path history is ONE `git log --all --no-renames --name-only` over `templates` and `scripts` of the trusted hstack source (the packaged template copy is a byte mirror), each path mapped to the file it renders to (the group's target prefix, `.j2` and `.example` dropped), against the paths hstack ships at the commit read; it is cached 24 h per hstack commit beside the census. A retired file is reported even when `innovation_exclude` covers it, and a managed file (listed in the consumer's rendered-hashes manifest) never is. Only an exact `kept_retired` path stops one from counting: hstack's early history shipped a few consumer-named paths (`scripts/deploy-datasight.sh`) that the consumer still runs, and a glob could hide a stale file.

### `daemons`

OPERATOR REQUEST 2026-11-15 (hstack#4408), verbatim: "add the health checks of these stuff to check-platform", then "propagate to hstack". One row per unit of `check_platform.daemons`, read-only: the only program it runs is `launchctl print gui/<uid>/<label>`, so it never loads, unloads, kicks or restarts a unit.

| Row | Grade |
|---|---|
| `daemon/<label>` (`kind: merge-janitor`) | FAIL when the newest finished tick FAILED, naming its error line, the length of the failure streak and when it started ("at least" when the streak reaches the start of the 4 MiB tail read); FAIL when the newest finished tick started more than 3 x `interval_seconds` ago; WARN when it was deferred (`tick OK (deferred: quota floor)`: a spent GitHub bucket put some or all of its work off; what it still merged is in its log), with how many in a row; PASS otherwise. A tick with no outcome (a lock skip, a tick still running) is not graded. |
| `daemon/<label>` (`kind: unit`) | FAIL on a nonzero `last exit code`, or when the log's newest line matching `result_pattern` names FAILED or FATAL, naming both, led by the `detail_pattern` line when one is declared and found since the last success; PASS otherwise (`never exited` passes). |
| `daemons` | NA when no unit is declared. |
| `scheduled_job/<label>` | Last success of each scheduled LaunchAgent. FAIL when not loaded, `required` but not installed, without a success for over twice its period (at least 2 h), or when its newest run failed and none was ever read. WARN when it failed inside that limit. UNMEASURED until one is dated. UNKNOWN if launchd or its log is unreadable. PASS otherwise. `scheduled_jobs.py`. |
| `scheduled_jobs`, `scheduled_jobs/state` | NA off macOS, with `--offline`, or when the repository has no scheduled job on this host. UNKNOWN naming a plist, the `scheduled_jobs` block or the LaunchAgents folder when it cannot be read; `/state` when the state file cannot, and then no success is dated. No such row otherwise. Detail: `scheduled_jobs.py`. |

A scheduled job is this repository's when it starts in its checkout, or its program or an argument names a path under it. launchd keeps no date of a last success, so each board run compares the job's run count and exit code with those the one before kept (`scheduled-jobs.json` in the state folder); exit 75 is a deferral and changes nothing. The optional `scheduled_jobs` block of `.hstack.yaml` holds what a plist does not say: `required` (labels that must be installed here), `ok_exits` (label to the exit codes that mean the job did its work, default `[0]`; 75 stays a deferral even when it is named) and `period_hours` (label to its real period, for a job launchd starts more often than it works). A malformed block is UNKNOWN, naming the key.

A log that cannot be read, a log with no finished tick, a host without `launchctl` (the section is macOS only), a unit that is not loaded, or a `launchctl` answer without a parseable `last exit code` is UNKNOWN (exit 2): a failed read is never green (operator rule 2026-11-15).

### `reviews`

OPERATOR goal 2026-11-25 (the platform goals of ShapeVibeManager and TravelVibeManager), verbatim: "median rounds to merge ≤ 2; reviewer wait p90 ≤ 5 min; every reviewer rung at 0.15-0.25 HIGH/review and ≤ 1 MEDIUM/review (measured daily)". Until hstack#4862 each consumer measured these by hand. #4864 recorded the row design this follows. The operator raised the MEDIUM target to at most 3 per review on 2026-12-06 (DECIDED on hstack#4862, comment 7455783566), then set it to at most 1 per review on 2026-12-15 (hstack#4862, comment 7748667806); the HIGH band is unchanged.

**What is graded.** The rows grade the PRs merged in the last 7 days.
- A verdict is a TRUSTED Agent Review publication, read through the classifier's own `trusted_publications`: comments and submitted reviews by the Actions bot. A lookalike comment never counts.
- An INFRASTRUCTURE verdict decides nothing.
- A verdict published after the merge is left out.
- Severities come from the canonical `_review_counts`.

**What it reads.**
- One listing of the window's merged PRs, cached an hour (hstack#5237). It pages `repository.pullRequests(states: MERGED)` by update time, newest first, 100 a page, down to the first page that reaches a PR last updated before the window opened: a merge updates its PR, so nothing merged in the window lies past it. Until hstack#5237 it was one GitHub search, which serves at most 1,000 results, so a consumer merging more than 1,000 PRs a week could not list its window. A walk of several pages is no snapshot (a PR updated meanwhile moves above the cursor), so it is followed by a walk from the top down to the newest update its first page served, until one walk fits in one page. A cold listing costs one call per 100 merged PRs updated in the window, plus one, at 1 point each; a PR merged before the window and updated in it is listed but never read.
- One record per merged PR, read once until the PR is updated (hstack#6447). It is kept in the host's shared immutable cache (`gh_immutable_cache`, its own `reviews` folder, so records and job pages never evict each other), keyed by the record's definition, the repository, the review check and the PR's `updatedAt` as the listing gave it: a PR updated after its merge (an edited comment) is read again, any other is not, whatever changes in the board's config or state directory. Until hstack#6447 it lived in `cache.json` under the fingerprint of the whole config, so each config change read the whole window again. An update is seen when the listing is next read, within the hour.
- Merged PRs are read 40 per GraphQL call (`reviews_batch.py`): each one's first 100 comments, submitted reviews, head branch, creation time, size (`additions` plus `deletions`, hstack#4783), its first 100 changed files with their sizes and the oids of its last 100 commits. A PR with more than 100 comments costs one call per further page. Each batch is stored before the next is read, so a run cut by its deadline loses at most one batch and the next run continues from there.
- One more GraphQL call per batch for the listed heads that carry a verdict: their check suites, and every Agent Review attempt (`review_check`, `checkType: ALL`) on a head with a second verdict. A first verdict's start, the head's earliest pull_request run from the PR's own branch, is read from those suites when every one of them names its run and its branch.
- One REST run listing for a head whose suites do not settle it (hstack#5069): `actions/runs?head_sha=<oid>&event=pull_request&branch=<headRefName>`, 100 a page, read to its last page. A suite's `branch` reads null once the branch is deleted, while a REST run keeps its `head_branch`, so a repository that deletes branches on merge pays one such call per head.
- A batch GitHub answers with a 502, 503, 504 or its GraphQL timeout message is read again in halves, down to one PR, each split named on stderr.
- The cache keeps the REDUCED record, never a verdict body. Bodies run to tens of KB. A kept record that cannot be read is named on stderr and its PR is read again.

**What makes the rows UNKNOWN** (exit 2): an unreadable or partial answer, including a page that does not say whether another follows (`hasNextPage` missing or not a boolean) and a merged-PR listing node without its number, merge time or update time; a listing that would pass its cap of 50 pages (5,000 PRs updated in the window, every walk included), named in the value, never a truncated window (hstack#5237); a cached listing that is not a list of number, merge-time and update-time entries; a trusted verdict with no `**SHA:**` line published before the merge (the merge cutoff applies first, so a post-merge one is outside the sample); more than 1,000 comments, 100 reviews or 50 check suites on one head (hstack#5008); a PR without its head branch, or without a non-negative `additions` or `deletions`, on the PR or on a listed file (hstack#4783), a changed file without its path, an unreadable `.hstack-rendered-hashes.json`, a run listing that is not a total and a list of runs, a listed run without its `head_sha`, `head_branch`, event or creation, or more than 1,000 pull_request runs on one head of one branch (hstack#5069); an Agent Review attempt that started (any status but queued, pending, requested or waiting) with an unreadable `startedAt` (hstack#5292). The record's definition is versioned (`reviews-pr:v10`, DECIDED on hstack#5014; v3 since the 2026-11-27 definition change, v4 since a first verdict published before its head's pull_request run stopped counting a negative wait, hstack#5292, v5 since a first verdict stopped waiting from another PR's run on a head two PRs share, hstack#5069, v6 since a record carries its PR's size, hstack#4783, v7 since a record carries its verdict's run id, v8 since a record carries its MEDIUMs' classes and how many a previous round raised, v9 since it carries the PR's file list, v10 since it carries how many HIGHs a previous round raised), so records written before reasons existed, or under an older definition, are read again once, never guessed.

| Row | Grades |
|---|---|
| `review_rounds_median` | Per merged PR, the distinct heads carrying a verdict. A reused verdict re-affirms its head and adds no round. FAIL over 2, naming the PR with the most rounds. NA with no verdict in the window. |
| `review_wait_p90` | Per FRESH verdict: its time minus its start. Since 2026-11-27, a head's FIRST verdict starts at the creation of the head's earliest pull_request-event CI run (the run that dispatches Agent Review) from the PR's own head branch, created once the PR was open (hstack#5069: until then the earliest Actions suite of the head, so a head two PRs share lent one PR's run to the other, and a run of an earlier PR of the same branch counted too), and a LATER verdict of the same head (a re-review after a FAIL, a body edit, an exact-job rerun) starts at its own Agent Review attempt: the newest one started after the head's previous verdict. Before, every verdict counted from the head's earliest check suite of any event, so a re-review carried the author's fix time and a push-event suite could start before the PR existed. The value names the definition and how many verdicts each rule measured, so a drop reads as a metric change. FAIL over 5 min, pointing at `ci_agent_review_latency` and `pool_queue_wait`. A start that cannot be read is never guessed: the verdict is counted by its reason, a head no longer in the PR's last 100 commits (hstack#5008), a first verdict on a head with no pull_request run from its PR's own branch (never another PR's run in its place), a first verdict published before its head's first pull_request run (never a negative wait, never clamped to 0), a re-review with no attempt since the previous verdict, or a head whose attempts overflow one page. A COMPLETED (or any other started) Agent Review attempt whose `startedAt` is unreadable makes the section UNKNOWN, naming the head: only a queued, pending, requested or waiting attempt may lack a start. |
| `review_rung_high/<engine:model>` | HIGH per FRESH verdict of that rung. A reused verdict ran no reviewer. A HIGH that a later round re-posts as `Previous-round HIGH <n>` counts once, in the round that found it. The rung is engine AND model, read from `**Used reviewer:**`, because the model behind one engine changes with its weekly headroom; a verdict without that line is `unnamed`. WARN over 0.25 on every fresh verdict. WARN under 0.15 only when BOTH the all-PR rate and the rate on the fresh verdicts of PRs of at least `review_high_under_min_pr_lines` changed lines (default 400), from 20 of them, are under 0.15 (rule A, DECIDED on hstack#5472: no rung that passed before turns WARN). For that low side only, a PR's size leaves out the files the checkout's `.hstack-rendered-hashes.json` names and the manifest itself, because the review prompt forbids a finding on a synced file: an hstack sync PR would otherwise count as large while it can hardly give a HIGH (this refines the size of hstack#4783 and hstack#5472, not their rule). A PR whose file list GitHub cut (over 100 files) has an unknown size and is not large. The value counts the verdicts left out and why. Without a manifest every line counts; a manifest that cannot be read makes the section UNKNOWN, naming the file; with fewer large-PR verdicts the low side is not graded and the row PASSes at or under the band (DECIDED on hstack#4783: the audit in its comment 7272288203 measured sol at 0.03 HIGH per review under 400 lines and 0.12 over, grok at 0.07-0.10 and 0.22, with 5 true HIGHs missed by sol and 6 by grok over 14 days, nearly all caught on the next head, so a clean, small diff has few HIGHs to find). The value adds the large-PR rate and its n, or their count and "low side not graded"; under 20 reviews it still shows the large-PR count. NA under 20 reviews, with n shown: at p = 0.2 the standard error is 0.18 at n = 5 and 0.09 at n = 20, against a band half-width of 0.05. The value names the PR that contributes most and the rate without it, because one treadmill PR can be a whole week's rate. The grade reads the full rate. |
| `review_rung_medium/<engine:model>` | MEDIUM per fresh verdict, read the same way. WARN over 1. |
| `review_healthy_rungs` | The named rungs (engine and model) that answered a fresh verdict in the window, built from the verdicts already read. PASS with 2 or more engines (two models of one engine share one login; a rung absent from the list is unproven, not dead). UNMEASURED when no second engine answered anywhere in the shared pool: no reading says whether a backup nobody asked has a working login, and one real review on it proves it. WARN when the pool could not be read. With fewer than 2 engines here, a rung of another engine that answered in any repository of the shared pool counts too, and the row names that repository: one login per engine serves the whole pool. It is read from what the other boards kept on this host, with no GitHub call, for hstack's own repository and those its `check_platform.consumers` lists in the trusted hstack source. It proves the rung, not that this repository's own cascade lists it. Programme qtp-reference-2026-12 row a25; the dead-login case is `reviewer_credentials`. |
| `review_rung_agreement` | Per pair of rungs, HIGH per review on the PRs both reviewed, each PR weighing the same. WARN when a graded pair differs by more than 0.05 (the ruling "on a similar PR, all models give the same ratios"); a pair is graded from 20 reviews of each rung on those PRs, else NA with the counts (never PASS on a thin sample). MEDIUM gaps are shown, not graded. |
| `review_rungs` | NA when no fresh verdict was published in the window. UNKNOWN, with the other six fixed rows, when the read fails. |
| `review_medium_inflow` | New MEDIUMs per review, one verdict per head, with the trend over four calendar weeks and the count per class. PASS at or under the bar; FAIL over it, or after two weekly rises in a row. Before the first bar applies, and without `target_from`, the reading is held to `first_per_review`, and a reading over it or two weekly rises give WARN, never FAIL; the row says from which day the bar applies, or names the key to set. NA under 20 reviews, before and after the bar applies; a week under 20 reviews is shown in the trend and never counts as a rise. Absent when no named reviewer answered. Limits: `medium_inflow`. Detail: `reviews_medium.py`. |
| `review_medium_class_recurrence` | Per class with a fix in `medium_inflow.fixes`: its MEDIUMs in the window over its count of the week before the fix. FAIL when the fix did not hold, WARN when it held only in part or fixed classes keep too large a share, else PASS. UNKNOWN when it would not pass with the MEDIUMs without a class counted against the fix. NA with no fix old enough to grade. Absent when no named reviewer answered. |

**How the MEDIUM rows count.**
- A head reviewed twice counts once, by the verdict with the most MEDIUMs of its own. A MEDIUM re-posted from a previous round is not counted again in the inflow. A reused verdict is no review, and neither is a runner gate's, which names no reviewer.
- The class comes from the `**MEDIUM classes:**` line of each verdict. A verdict without that line comes from a reviewer that was not asked for a class (posted before the line existed, or by a review script that does not print it): its MEDIUMs are counted as not asked. A MEDIUM the line calls `unlabelled` was asked and carries none. Both rows give the two numbers apart. A line whose classes do not match the MEDIUM count makes these two rows UNKNOWN, never the others.
- Each online run records its reading in `review-medium-inflow-weeks.json`, in the board's state directory, one entry per ISO week; `--offline` never writes it.

**The `medium_inflow` knob.** Every key is optional, and class ids are those of `review.medium_classes`.
- `target_from` (no default: until it is set, the inflow row never reads FAIL), `first_after_days` and `first_per_review` (28, 0.80), `second_after_days` and `second_per_review` (56, 0.70): the bars of the inflow and the days after `target_from` they start.
- `fixes` (class id to `pr`, `merged`, `baseline_week_count`), `graded_after_days` (7), `recurrence_pass_at_most` (0.5), `recurrence_fail_at_least` (1.0) and `fixed_share_at_most` (0.10): the recurrence row.
- `checks` (class id to one question; `null` drops a default one). A default check applies only to a class that keeps its default definition.

**The week's class checks.** `python3 scripts/medium_classes.py top --block` prints, out of the classes that have a check, the five that gave the most MEDIUMs in the same window, as a stamped `Class checks:` block to paste in a builder's brief; where no class has a check, the stamped line says so. When over half of the MEDIUMs were not asked for a class, the first line says so and the block holds the first five checks of the list instead. Without `--block` it prints JSON; `--offline` answers from the caches, stamped with the time they were read. It exits 2, naming the cause, when the window cannot be read. The brief lint warns about a `Changes: code` brief without a block stamped in the last 7 days, and never refuses it.

### `reviewer_auth`

hstack#6072. One REST listing of the open `reviewer-health` issues, the rolling `Reviewer credential dead: <rung> (<cause>)` issue that `agent-review.sh` opens and rewrites on every review that skips a codex rung for a dead login (#6067 is one). No second check: the issue body already carries the gate's line and `Last seen: <time> on runner <runner>`.

| Row | Rule |
|---|---|
| `reviewer_credentials` | FAIL while such an issue is open, naming the rung, the cause, when (Paris) and on which runner it was last seen, and the operator's re-login command `ssh -t <box> 'sudo -u <account> -H codex login --device-auth'`, then "close #N". The box is the `linux_runners.pool.guest_boxes` entry of `.hstack.yaml` whose name starts the runner's name. The account is the one the gate's re-login hint names, else the owner of the CODEX_HOME (its parent directory). When either is unknown or is no plain name, the action is `codex login --device-auth` alone, with where to run it in words: unchecked text of the issue never enters the command. Since hstack#6072 the gate refreshes an expired token itself, so an open issue means the refresh token was refused too. PASS with no such issue; UNKNOWN when the listing cannot be read. |

### `merge_flow`

Programme qtp-reference-2026-12, rows a35 and b4b. The knobs are the optional `merge_flow` block of `.hstack.yaml`: `open_pr_bound` (default 10), `green_to_merge_minutes` (default 10), `dispatch_target_per_day` (default 3), `dispatch_classes` (label to ref, or ref prefix ending in `-` or `/`; the deploy branch is always the first class) and `post_merge` (`workflow`, `job`, `needle`, `max_age_hours`, default 18); a malformed block makes the rows that read it UNKNOWN, naming the key. Every read of the section is REST except those of `merge_flow_open_prs`, `merge_flow_dirty`, `merge_flow_green_to_merge_latency` and `merge_flow_clean_reviews_open`, which in a full run reads only what other rows read.

Row b4b. GitHub runs no `pull_request` workflow on a PR that conflicts with its base, so such a PR gets no CI, no `quality` and no Agent Review. The merge janitor's conflict step (`merge_janitor_conflicts.py`, running `conflict_notify.py`, every tick) writes ONE notice comment per conflicting PR, edited in place: since when the head conflicts, the files, the owner and the room member told. A room post the hub refuses for good (HTTP 4xx, for example a member name the room no longer has) is a wrong setting: the step reports it once per pass as `REFUSED`, with the settings to correct, keeps the notice pending, and does not fail the tick; the `room_listener/<room>/<member>` row FAILs when the sender is no member of the room. This row reads those notices back and never recomputes them. Only the janitor account's comments count (`repo.github_login`, else the owner part of `repo.github`); a consumer's legacy `<name>-conflict-notify` marker is read too. Reads: one GraphQL call per 100 open PRs, then one per 20 conflicting PRs for their newest 50 comments, cached 5 minutes as the parsed notices only.

| Row | Rule |
|---|---|
| `merge_flow_dirty` | WARN while an open PR conflicts, one evidence line per PR: its age, since when (in `merge_janitor.timezone`), the owner and the room member, the files; a head with no conflicting notice yet is named, with the step that posts one (past `conflict_notify.min_age_minutes` plus a tick, a missing notice means the step is not running). UNMEASURED with no conflict while GitHub has not computed some PR's mergeability. PASS with no conflict. NA when the checkout ships no notifier or `conflict_notify.enabled` is false. UNKNOWN when a listing, a comment read, a notice or `.hstack.yaml` is unreadable. |
| `merge_flow_green_to_merge_latency` | Minutes from a merged head's `agent-review/verdict` status, or its later move out of draft, to its merge, over 24 h, and how many a silent lease cost (below). FAIL: p90 above `green_to_merge_minutes`. PASS otherwise. NA: no merge after a verdict (named, not counted). UNKNOWN: unreadable listing or lease record, over 500 PRs. `merge_flow_latency.py`. |
| `merge_flow_clean_reviews_open` | Each open pull request whose head has a PASS review, its wait and what holds it: `do-not-merge`, draft, conflict, this host's writer lease, merge hold. WARN when one waits over `green_to_merge_minutes` with nothing holding it. UNMEASURED when what holds one, or its review, was not read. PASS otherwise. NA with none. UNKNOWN on an unreadable listing. |
| `merge_hold` | Only while a hold on the merges is live (`scripts/merge_hold.py`): WARN, naming its level, owner, reason and end time. No hold, no row; a listing that cannot be read (or is not cached under `--offline`) is an UNKNOWN row. |
| `merge_flow_open_prs` | FAIL at `open_pr_bound` open PRs or more, drafts included (the goal "Merges flow: < N open PRs"); the cell names the drafts and the oldest PR's age. PASS under it. UNKNOWN when the listing is unreadable, longer than 20 pages of 100, or in disagreement with GitHub's own count three times in a row, or a PR carries no boolean `isDraft`. `open_listing.py` reads it once per run (1 GraphQL point per 100 open PRs) for this row, `programmes_in_flight` and `github_branches`: with fewer than 100 open PRs, one call where they spent three. |
| `main_post_merge_shards` | The newest completed `post_merge.workflow` run whose `post_merge.job` reached a result: FAIL when the job failed, quoting its last line holding `post_merge.needle`; WARN when newer jobs were cancelled or skipped (that verdict is not the current state), when the success is older than `max_age_hours`, or when none of the 20 newest runs graded; PASS otherwise. A run without the job is a superseded tick (skipped) only when the run was cancelled, else UNKNOWN; UNKNOWN too when a graded job printed no verdict line. NA without `post_merge`. hstack declares its 6-hourly Deploy Proof Refresher. |
| `main_deploy_candidate_dispatches` | The deploy-evidence `producer_workflow` runs of event `workflow_dispatch` created in the last 24 h: the not-success count, split by ref class (the deploy branch, each `dispatch_classes` entry, then other refs). WARN above `dispatch_target_per_day`, PASS at or under it. UNKNOWN when the listing is unreadable, longer than 10 pages of 100, or does not add up to GitHub's count. NA when nothing asks for a producer: no `shard_lanes`, no `deploy_evidence.producer_workflow` in `.hstack.yaml` and no such workflow file. |

A SILENT lease is a pull request's writer lease whose holder gave no sign of life for over 30 minutes while it refused the merge. The merge janitor names each one once in its log and keeps its minutes in `silent-leases.json`, beside its decision ledger (`merge_sweep_silent.py`). The row counts those that fall between a verdict and its merge, and names the five longest of the 24 h (`merge_silent_leases.py`). A pass charges a lease only for the time since the pass before it: until then, something else may have held the merge. Without a record of the last 24 h it says "not measured", never 0; a janitor that wrote nothing for over an hour is named beside the minutes, and after such a break the row says for how long it has recorded since and whether minutes from before the break are counted. The lease still refuses the merge: its holder releases it.

### `claude_reviews`

Programme claude-review-budget-2026-12, row 7 (hstack#6573). Founders' decision, 2026-12-16: a Claude reviewer rung runs only with a founders' approval worth 20 reviews. The ledger is the issues of one repository: grants labelled `claude-review-grant` (one claim comment per review, one `crg-<approval>-<k>` label per slot) and requests labelled `claude-review-grant-request`. The ledger repository is `review.claude_grants.ledger_repo` of `.hstack.yaml` (absent: this repository); its token is the grant helper's (`claude_review_grants_ledger.ledger_token`), so a ledger in another repository needs its token file. The formats, the approval test and the counting rules are the helper's (`claude_review_grants_rules.py`); the board imports them. REST only. A ledger that cannot be read makes every row UNKNOWN (exit 2), never green. A grant touched in the last 8 days, or open, is read in full (claims and approval); an older closed one is graded on its slot labels only.

| Row | Rule |
|---|---|
| `claude_reviews_rung_daily/<rung>` | The counted claims (claimed, with a verdict or without; never released or uncertain) of that rung created in the last 24 h over the whole ledger, with the three repositories that used most. WARN above 20 (founders' decision, 2026-12-16); PASS otherwise. One NA row, `claude_reviews_rung_daily`, when no Claude review ran. |
| `claude_review_grants` | Open grants, slots left, and the last approval (its comment link, author and time in Paris). FAIL when an approval has more slot labels, or more unreleased claims, than its size; when a grant issue's approval fails the approval test (missing, not by the OWNER, not starting with `/approve-claude-reviews`, not on a request issue); or when an OPEN grant issue names an approval a lower-numbered grant already names (a copy closed as a duplicate is harmless). WARN for an open grant with no slot used after 7 days. NA when the ledger holds no grant. |
| `claude_review_request` | PASS with no open request. WARN while an unapproved request is open: its age, how many reviews wait and in which repositories, and the action "the founders comment `/approve-claude-reviews` on <request url>". WARN for more than one unapproved request open. WARN for an approved request 30 minutes after its approval: with no relay record on it the relay is down and the jobs not yet recorded are named; with records on it a job still without one is pending verification. WARN for a notice-uncertain record. Relay records count only from the Actions bot or the ledger's OWNER. |
| `claude_review_unclaimed` | From the merged-PR verdicts the `reviews` section reads: a fresh verdict of a Claude rung (`claude`, `claude2`, `claude-fallback`, ...), newer than the first grant, whose run has no claim in the ledger. FAIL naming up to 5 PRs: a Claude review ran outside the gate. A verdict with no `**Run:**` link counts as unclaimed. NA before the first grant. |

### `fleet_claude_gate`

Programme claude-review-budget-2026-12, row 8 (hstack#6573). Founders' decisions, 2026-12-16: every Claude reviewer rung runs last and only with a founders' approval; ONE fleet ledger, in hstack (per-repository ledgers are not supported). A Claude rung is one account shared by every repository and the gate lives in each repository's review script, so this section grades each repository's READINESS for gated Claude reviews apart from whether its rotation lists a Claude rung today. Active only in LIST mode (`check_platform.consumers` set): one NA row otherwise. REST only; any failed read is UNKNOWN, never safe nor ready. The row's `--json` carries two extra fields, `rotation_has_claude` (`null` when unread) and `ready`: the release row restores a Claude rung only where `ready` is true.

- **Rotation:** the repository variable `AGENT_REVIEW_REVIEWERS` when set, else the `AGENT_REVIEW_REVIEWERS` line of `.github/agent-review-policy.sh` (then `scripts/`) on its default branch.
- **Readiness**, judged as if Claude rungs were added at the end: (a) its `review.claude_grants.ledger_repo` (absent: the repository itself) is the fleet ledger (this board's own `ledger_repo`, absent: this repository); and (b) its pin is at or above `review.claude_grants.gate_release` of this board's `.hstack.yaml` (the first release carrying the gate, recorded by the release row; unset: nobody is ready by version) with its review script not in `sync_exclude`, OR its default-branch head carries a passing `claude-review-gate-adoption` commit status, `pass script=<blob> ledger=<ledger>`, whose blob is the blob of the review script that head executes (`.github/agent-review.sh`, else `scripts/agent-review.sh`; a changed script makes the status stale) and whose ledger is the fleet ledger. The board's own repository is judged on that status only, never exempt (while its head carries none yet, on the newest one of the 10 commits before it, which holds only for the same script blob); hstack's own workflow `claude-review-gate-adoption.yml` sets it on every push to main.
- **The status** is set by `scripts/claude_review_gate_adoption_check.sh --publish-repo <owner/name> --publish-sha <head> --publish-script <executed review script> --ledger <ledger> <review script>...`. It runs each review script with stub codex and grok CLIs that fail, a stub approval helper answering 10 then 11, a trap on the `claude` command and a scrubbed environment, and passes only when no claude call was recorded, both Claude rungs carry `CLAUDE-REVIEW-APPROVAL-NEEDED` (then `-UNPROVABLE`) and the verdict is INFRASTRUCTURE. It spends no review and needs no credential. A repository with its own review script runs it in its own CI on every push to its default branch, staged from hstack's trusted main.

| Row | Rule |
|---|---|
| `fleet_claude_gate/<name>` | Claude in rotation and ready: PASS. Claude in rotation and not ready: FAIL, naming the missing part, with the action to remove the Claude rungs from its variable now. No Claude and ready: PASS, "Claude may be restored". No Claude and not ready: WARN, "safe now, NOT ready", naming each missing part and its fix. A consumer declared `adopted: false`: UNMEASURED, not ready. Any failed read: UNKNOWN, not ready. |

### `issues`

Programme qtp-reference-2026-12, row a27. Where the open issues come from, read from the `issue_flow` block of `.hstack.yaml` and graded by the same functions as `python3 scripts/issue_flow board`. The `backlog` section grades each issue by the pull request on it; these rows grade the sources.

| Row | Rule |
|---|---|
| `issue_flow_registry` | NA when `.hstack.yaml` has no `issue_flow` block: nothing is read. UNKNOWN when the block cannot be read or is malformed, naming the key. No such row otherwise. |
| `issues_source_<id>` | One per declared source, dashes as underscores: its open issues, its cap, the age of the oldest and its owner. FAIL over its cap, or when a dedup key is open twice, naming the issues. A sealed theme tracker is no duplicate of its successor. PASS otherwise. |
| `issues_unregistered` | FAIL naming each open issue no declared source claims (at most 15). PASS on none. |
| `issues_remaining_scope` | FAIL naming each task or finding open over `remaining_scope_days` whose comments state neither its remaining scope nor its resolution evidence. PASS on none. |

A listing that fails or is partial turns every row UNKNOWN with its cause; unreadable comments turn only `issues_remaining_scope` UNKNOWN, and an unreadable seal only the source rows.

GitHub reads per run: one GraphQL call per 100 open issues, plus one per 10 issues the scope rule binds. REST calls: none, unless two open trackers of one theme share a key; then one per section author, at most 3 (the section's own allowance), each cached for an hour.

#### The drain of the open MEDIUM sections (module `followup_drain_rows.py`)

Programme qtp-reference-2026-12, row n14. How fast the open sections of the theme trackers are picked up and closed. On by default; the targets are `followup_drain.targets` in `.hstack.yaml`. The planner that drains them: `python3 scripts/followup_drain plan`.

| Row | Rule |
|---|---|
| `issues_followup_drain` | NA with no open section (and none before), or with `followup_drain.enabled: false`. UNKNOWN when the config or the trackers cannot be read. No such row otherwise. |
| `issues_followup_stock_flow` | Open sections, and what opened and closed since the newest snapshot at least 7 days old, a section that did both in between included when a snapshot (one every 6 hours) saw it. FAIL when the net growth is over `net_per_day` (0). UNMEASURED until a snapshot is a week old. |
| `issues_followup_pickup` | The p50 and p90 age of the open sections of each theme, from the merge of the parent. FAIL over `pickup_p90_days` (7), or a theme's own value. |
| `issues_followup_unowned` | WARN naming each deferral tracker with findings over `unowned_hours` (72) that nobody works on: no open pull request, recent branch, writer lease, pickup claim or taken batch. PASS otherwise. UNKNOWN when a tracker or its owner cannot be read. |
| `issues_followup_cost` | Merged pull requests with a `Sections:` line since that snapshot x `launch_percent`, per closed section: an estimate. FAIL over `percent_per_section` (0.05), or when nothing closed while sections are open. |
| `issues_section_source_sha` | FAIL naming each open section whose Source SHA is not 40 characters: no pickup claim can name it. |
| `issues_followup_queue` | The scheduled planner on this host. NA where its job is not installed, also after a pass by hand. FAIL when its last pass failed, left something out or is over an hour old, or a prompt waits past `hold_hours`. |

A tracker that cannot be read is named, and a row that would pass without it is UNKNOWN. A snapshot that cannot be written is the row `issues_followup_stock_flow_snapshot`.

GitHub reads per run: the open-issue listing, one GraphQL call per 10 theme trackers and per 50 parents, one per 50 merged follow-ups. REST calls: at most 10, for the section authors' permissions and the voided sections.

### `looked_after`

OPERATOR REQUEST 2026-12-23: a repository with no session of its own shows on the board of the repository that looks after it. Four rows per entry of `check_platform.responsible_for`, `<name>` being the repository's name. With no entry (and no `consumers` list) the section is one NA row and calls nothing.

| Row | Grades |
|---|---|
| `looked_after_main/<name>` | The newest decided run of each workflow file among the newest 100 finished runs of the default branch (pull request runs left out; a cancelled or skipped run decides nothing, so the previous one counts). FAIL names each red run and its link. UNMEASURED: no decided run. |
| `looked_after_prs/<name>` | The open pull requests and the oldest one's age. WARN names each one that conflicts, or whose exact head has been green for more than 4 h without a merge, and says when only the oldest 50 were read; it also names each green head whose checks were not all listed (over 100), so its green time is not known, and each pull request whose mergeability GitHub has not settled. Without a WARN, such a green head makes the row UNKNOWN; without one either, an unsettled mergeability makes it UNMEASURED. A head that is not green needs no full listing. |
| `looked_after_issues/<name>` | The open issues against the fleet goal: under 10 PASS, else FAIL. |
| `looked_after_version/<name>` | The hstack pin against the newest release, as `consumer_up_to_date`. UNMEASURED with the action to adopt hstack when the repository has no `.hstack.yaml`. |
| `fleet_looked_after` | Only where `check_platform.consumers` lists the fleet. PASS when each listed repository either had a Claude session in its checkout within 7 days (the newest `*.jsonl` modification time under `~/.claude/projects/`, never the content) or carries `looked_after_by` and that repository's own `responsible_for` names it back (read at `origin/main` of its local checkout). WARN names each repository nobody looks after and each pair of declarations that disagree. UNKNOWN when a declaration or a checkout cannot be read; UNMEASURED on a host with no `~/.claude/projects`. |

Three GitHub calls per repository on a cold cache (one GraphQL query, two REST reads), as the owner's account for another owner. A failed read is UNKNOWN, never green, and once the gh quota floor refuses a REST read the section sends no other REST read of that owner.

### `github`

What piles up on GitHub for this repository, how fast, and what to do about it (programme qtp-reference-2026-12, row n16). Each count carries its change over a day and a week. FAIL only past a limit GitHub publishes, its page in the evidence, and WARN from 80 % of it; a bound marked UNVALIDATED is a board choice and grades WARN at most. The limits on branches, disk size and directory width are maximums GitHub recommends, not enforced ones: past them git slows down, and the row's target says so. A listing that cannot be read is UNKNOWN naming the call, never zero. The section deletes nothing.

| Row | Grades |
|---|---|
| `github_branches` | The branches against the published 5,000, and the dead ones (WARN from `dead_branches_warn`): the tip is a closed PR's head, or a commit of the default branch. An open PR keeps its head and its base branch alive. |
| `github_artifacts` | The Actions artifacts and their stored size, scaled from the newest, the middle and the oldest page of 100, against `artifact_storage_mb`; an expired artifact stores nothing. A page kept from an earlier run joins the estimate only when it counted the same total as the first page, which every reading asks for again; else it is read again too. GitHub shares that storage between the account's repositories, and this row reads one. |
| `github_caches` | The Actions caches against the published 10 GB per repository. |
| `github_runs` | The runs of the 24 h to the last full hour, and the share that ended cancelled or skipped: WARN from 25 % (UNVALIDATED). A filtered count at GitHub's ceiling (2,500) is refused: UNKNOWN. |
| `github_comments` | WARN for an open issue or PR at 80 % of 2,500 comments, past which GitHub refuses the next one, and for `watched_thread` when its pace reaches that in under 30 days (UNVALIDATED). |
| `github_pr_noise` | The median bot comments (WARN from 5) and their size (WARN from 25 KB) per PR merged in 7 days, over at most 14 PRs a day (UNVALIDATED). UNKNOWN when one of them has over 100 comments, because the rest are not listed. NA when no PR was merged in 7 days: there is no median, and none is kept. |
| `github_repository_size` | The repository's size on GitHub's disk against the published 10 GB. |
| `github_largest_paths` | NA, informational: the 5 largest tracked files. |
| `github_directory_width` | The widest directory against the published 3,000 entries, and the change of that largest count. |
| `github_history` | Only when the kept readings cannot be read, locked within 60 s or written: UNKNOWN, naming the file. The other rows then have no change to show. |

The kept readings are `github-growth-history.json` in the board's state directory: at most one sample an hour per number, nine days. With no sample near a day or a week ago the row says so.

GitHub calls on a cold cache: 11 REST calls, and 3 GraphQL points plus 1 per 100 open PRs (at most 13; that listing costs nothing here when an earlier section of the run read it), under the section's own allowances. Artifacts, runs and PR comments are kept 6 h, the rest 1 h, so an hourly board spends about 64 REST calls and at most 56 points a day. Branches come from one `git ls-remote`, files from local git. A run after a failed page reads only the missing ones, and the first artifact page again; the run windows move with the hour, so in a later hour they are read again.

The knobs are a top-level block of `.hstack.yaml`, read from the checkout the board runs in; an unknown key or a malformed value makes the section one UNKNOWN row naming it:

```yaml
github_growth:
  enabled: true              # false: one NA row, nothing is read
  artifact_storage_mb: 500   # the account's artifact storage; 500 is the Free plan's
  dead_branches_warn: 500
  watched_thread: 1234       # optional: an issue or PR number whose comments are paced; absent: none
```

### `api_budget`

Programme qtp-reference-2026-12, row n15 (modules `api_ledger.py`, `api_spend.py`). Who spent the board's own GitHub call budget (next chapter) and which rows went without. It makes no GitHub call and has no knob of its own. It is collected after every other section, a declared one included.

| Row | Grades |
|---|---|
| `api_board_ceiling` | FAIL when a shared ceiling refused a read: the starved sections and rows with their grades, the spend against each ceiling, and the biggest spenders of the resource that ran out, the first being the section to look at first. WARN when only a scope's own allowance refused one, naming the scope and the resource. PASS otherwise, with the same spend. UNKNOWN when no ledger can be read, naming why; never a spend of zero. |

The evidence has one line per section. A starved row is one that quotes the refusal; a section whose refused read no row quotes is named too, because one of its rows may show less, or an older answer. The ledger is the run's own. A run in which no section sent or was refused a read (`--offline`, `--section api_budget` alone, or every answer from the cache) has not measured what a board costs, so it never stands for one, live or archived: the row reads the newest full online reading of the archive that did, and names it; one older than the `--kpi` answer accepts, or written before this row, is UNKNOWN. What the `gh` quota floor refuses is the `gh_rest_floor` row's.

### `retro`

Programme qtp-reference-2026-12, row a36 (module `retro_weekly.py`). Reads local files and git, never GitHub.

| Row | Grades |
|---|---|
| `retro_weekly` | FAIL when the last retrospective is older than `retro.weekly.window_days` plus one day (8 by default), or an applied finding is past its due day without a verdict (up to 15 named). PASS otherwise. UNMEASURED before the first retrospective, while the ledger is empty. UNKNOWN when an input cannot be read. NA without the `retro` template group. |

The last retrospective is the newest of two: the reports committed at the checkout's HEAD (`<retro.reports_dir>/<YYYY-MM-DD>*.md` whose first line opens `# Retrospective`; a draft nobody committed and a measurement note do not count), and this repository's newest completed weekly run on this host (`runs.jsonl` in `retro.weekly.out_dir`; another repository's run in that file does not count). A board on another host sees only the committed reports.

With no retrospective at all, the row is UNMEASURED while the findings ledger is empty, because nothing has stopped, and FAIL once it holds a finding. One completed weekly run or one committed report clears that FAIL.

An applied finding is due that same period after it was applied, and not before its metric's `by`; `verified` or back to `open` settles it.

## GitHub call budget

Every `gh` call of a board run goes through `api_budget.budgeted_runner`, which charges it BEFORE it is sent: 1,200 REST calls and 400 GraphQL points per run (`HSTACK_BOARD_CORE_CALLS`, `HSTACK_BOARD_GRAPHQL_POINTS`; a value that is not a positive integer raises). A call past a ceiling is not sent; the reading that needed it is UNKNOWN naming the ceiling, the spend and the scope. A cache hit never reaches the runner and spends nothing, and an owner's runner is admitted through `api_budget.admit`. `CallBudget.allowance(resource, points, scope)` gives one scope its own allowance, so it cannot starve the rest; GraphQL cost is `graphql_points`, rounded up (a query whose pagination cannot be proven is charged 1). The `--json` document carries the per-scope ledger, and the spend, refusals and starved rows of each section (`by_section`), under `github_calls.budget`; the account-wide per-caller view stays the `host_gh_callers` row.

`gh_immutable_cache` keeps answers that can never change (the job pages of a finished run attempt, and a merged PR's review record as of one `updatedAt`) in one directory per host (`HSTACK_GH_IMMUTABLE_CACHE`, else a `gh-immutable` folder in the host cache directory (`$XDG_CACHE_HOME`)), bounded at 4,096 entries per folder, shared by every reader and board run. An unreadable entry is named on stderr, removed and read as a miss, never returned as an answer.

## Archive and `--kpi`

Modules: `archive.py`, `kpi.py`, `kpi_config.py`.

The "kpi" answer is ONE deterministic read of the board's archive, never a live board (the reference-port
programme, row a30, ported from a consumer's reference implementation, whose operator asked that "kpi"
"just call a deterministic API" after a live board had run past 10 minutes).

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
  board without `--live`, archived. It defers with exit 75, naming why on stderr, when another tick holds its kernel
  lock (`kpi-archive.lock` in the archive directory), inside a declared `quiet_windows` window, when the board's
  GitHub account pin does not resolve, or when the token's REST (`core`) or GraphQL quota keeps less than
  `quota_floor_percent` of its hourly limit (`gh api rate_limit`, which costs no quota). A tick that ran must add
  exactly one completed, full, online, non-live archive; anything else exits 2 naming it. It logs one line with the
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
  is not shipped. A failed post is not recorded (the next tick retries it) and exits 1; an unreadable read exits 2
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
- Last, the same tick posts the projects over their share of a machine (module `machine_share_watch.py`). The share is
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
- The `archive` section's first row, `archive_full_board_ran` (module `weekly_freshness.py`): PASS while the newest
  completed full-board online archive of the measured repository is at most `weekly_max_age_days` old, FAIL past
  it, UNMEASURED with none; a future-dated or damaged archive is UNKNOWN. The current run is never counted.
- Its second row names what changed since the newest archived reading. It reads two files and no GitHub, and the
  archive's format is unchanged. Only sections both runs have are compared. It names the rows that are new (open
  now, not then), fixed (PASS now), no longer apply (NA now), gone (this run has no such row: not known to be
  fixed) and still open.

| Row | Grade |
|---|---|
| `archive_changes` | PASS when the comparison was made, whatever changed: each changed row has its own grade, and the proof lines name it. WARN when that reading is older than `weekly_max_age_days`, NA with no reading of this repository, UNKNOWN when the archive's index or that reading is damaged or future-dated, naming the file. |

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

At the defaults the rendered `config.json` carries no `kpi` key, so a render written before this knob is unchanged.

## Adding a section

A section that every board needs is added in hstack: one module in `scripts/check_platform/` exposing
`collect(ctx) -> list[Row]`, plus ONE line appended to `SECTIONS` in
`scripts/check_platform/sections.py`. Nothing else changes: `cli.py`,
`render.py`, `rows.py` and `context.py` never name a section.

Inside the module, build each row behind `guarded(...)`, reuse an existing
measurer, read every per-consumer value from `ctx.board` or `ctx.evidence`,
and add a fixture test (no network, no SSH, no real `gh`).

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
- A row id names one row of the whole board. Declared rows that repeat an id are replaced by one UNKNOWN row,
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
graded wall includes them (hstack#7354). Review and queue measurements still run. With the rule off, both rows report the rule as OFF and ignore stale window values. See [fast platform rule](fast-platform-rule.md).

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
