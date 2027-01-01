# Platform cost: `hstack platform-cost`

> **Operator entry point:** `/check-platform-cost` (`.claude/commands/check-platform-cost.md`)
> and the `check-platform-cost` skill run this command, read its report and put every
> WARN recommendation to the operator. See "Operator surfaces" below.

`hstack platform-cost` measures what the platform costs: cloud boxes, CI minutes, runner
utilisation, throwaway spend and AI usage. It reports them as cost lines and as KPI rows
that `scripts/kpi_evolution.py` can track over time.

## The one rule

**The tool recommends; the operator deletes.** `platform-cost` is read-only by
construction. Deleting a box, resizing a pool or changing a knob is a recommendation that
names the command for the operator to run. The tool never runs it.

## Operator surfaces

| Surface | What it does |
|---|---|
| `.claude/skills/check-platform-cost/SKILL.md` | Triggers on "check platform cost", "what does CI cost", "what does AI cost", "can I close a box/server", "is on-demand cheaper", "would GitHub Actions be cheaper". Measures, reads the report, asks. |
| `.claude/commands/check-platform-cost.md` | `/check-platform-cost [--days N] [--sources ...]`: the same flow as a slash command. |
| CLAUDE.md managed block | A "Triggered procedures" row pointing at the command. |

The skill puts every `WARN` `recommend/<rule>/<subject>` row (box rules:
`recommend/<rule>/<fp>/<name>`) to the operator with `AskUserQuestion`, batched, each
option carrying the measured saving, what it changes for running jobs and the row's
falsifier. The wording is factual ("min_warm was set to 2 in #N"), never a claim that
someone signed off: some fleet merge gates refuse unsigned sign-off prose. Each answer is
recorded as a `DECIDED:` comment where a PR or issue exists. Nothing in the skill or the
command deletes, resizes or retunes anything.

## Command

```bash
hstack platform-cost                      # Markdown report on stdout
hstack platform-cost --days 14 --sources cloud,ci
hstack platform-cost --json report.json   # also write the report as JSON
hstack platform-cost --snapshot           # append the rows to the snapshot store
hstack platform-cost --evolution          # KPI evolution over stored snapshots (collects nothing)
hstack platform-cost --offline FIXTURE_DIR
```

| Flag | Meaning |
|---|---|
| `--days N` | Window in days, ending now. Default: `platform_cost.window_days`. |
| `--sources a,b` | A subset of `cloud`, `ci`, `util`, `ai`. Default: all. |
| `--api-budget N` | gh API calls one run may spend per account. Default: `platform_cost.api_budget_per_account`. |
| `--calls-per-hour N` | Spread the gh API calls: at most N an hour per account. Default: as fast as they answer. |
| `--json PATH` | Also write the report as JSON (`hstack-platform-cost-report/1`). |
| `--markdown [PATH]` | Write the Markdown report to PATH. Default: stdout. |
| `--snapshot` | Append this run to `<snapshot_dir>/snapshots.json`. |
| `--evolution` | Print the KPI evolution table over the stored snapshots. Without `--snapshot` nothing is collected and no call is made. |
| `--offline FIXTURE_DIR` | Replay `FIXTURE_DIR/recording.json` instead of calling anything. |
| `--config PATH` | The `.hstack.yaml` to read. Default: the one found from the current directory. |

| Exit code | Meaning |
|---|---|
| 0 | Report produced. |
| 1 | The measurement is incomplete. A collector errored (its `collector/<source>` row is `FAIL`), or a gh account a collector needed could not be used (its `gh/<account>/headroom` row is `UNMEASURED`). The report is still produced, and each one is named on stderr with its reason. |
| 2 | Bad arguments, config or data: an unknown key, a malformed price table, user map, snapshot store or recording, or an `--offline` recording that lacks a call made before any collector ran. |
| 75 | A gh account's rate-limit headroom is below `budget + reserve`. Nothing was collected. |

## Configuration: the `platform_cost:` block

Every key is optional. An absent block means every default. A present block refuses
unknown keys at every level, so a typo fails at `hstack sync` instead of silently taking a
default.

A present block (even `platform_cost: {}`) also makes `hstack sync` write this document, the
`/check-platform-cost` command and its skill, whether or not the `claude` and `docs` template
groups are on. A consumer that takes those groups already has the three files and gets the
same bytes. To keep one of them out, name it in `sync_exclude`.

```yaml
platform_cost:
  display_tz: Europe/Paris          # IANA zone instants are RENDERED in; storage is UTC
  window_days: 7                    # measurement window (--days)
  api_budget_per_account: 1500      # gh calls one run may spend per account (--api-budget)
  api_reserve: 1000                 # headroom kept for the merge gates
  repos: []                         # owner/name; empty = discover per owner in the user map
  box_roles: []                     # - {match: "build-*", role: build, note: "..."}
  ai_subscriptions: []              # - {provider: claude, plan: "...", monthly_amount: 0, currency: USD}
  ai_worktree_pools: [~/ClaudeWorktrees, ~/CodexWorktrees]   # <pool>/<Repo>/<slot> layouts
  ssh: {enabled: false, user: root, connect_timeout_s: 8, runner_dir_glob: "/opt/actions-runner*"}
  snapshot_dir: ~/.hstack/platform-cost
  stale_price_days: 120
  cloud_projects: []                # - {provider: hetzner, token_file: ~/.other-consumer/hcloud-token}
  mac_required_jobs: []             # - "main-ci.yml/pytest (mac*"  (or "owner/repo/<workflow>/<job>")
  idle_days: 3                      # a CI box with no job for this long is a WARN idle row
  weekly_snapshot: {enabled: false, weekday: sun, hour: 4, publish: issue, daily_ci_calls: 0}   # opt-in timer; see "Weekly snapshot"
  throwaway_scaler_logs: []         # - {slug: other-consumer, path: ~/.other-consumer/scaler.log}
  # pool_guest_record: ~/.hstack/hcloud-ci-scaler.pool-guest-record.json   # default: the pool scaler's own state path
  mac_wall_max_probes: 20           # cancelled Mac jobs read per repository for the mac-wall row
  permanent_labels: []              # - {repo: owner/name, label: release-key, why: "only this box may hold the key"}
```

| Key | Default | Meaning |
|---|---|---|
| `display_tz` | `Europe/Paris` | The IANA zone every instant is shown in. Instants are stored in UTC with their zone. |
| `window_days` | `7` | Days of history one run measures. |
| `api_budget_per_account` | `1500` | gh API calls one run may make per account. The next call is refused and the collector reports what it could not measure. |
| `api_reserve` | `1000` | Calls kept free for the merge gates, which share the same rate limit. |
| `repos` | `[]` | `owner/name` repositories to measure. Empty means discover them for every owner in `scripts/_daemon_gh_user_map.json`. A listed repository whose owner the map does not name is refused. |
| `box_roles` | `[]` | `{match, role, note}`: `match` is a glob over box names; `role` is one of `ci`, `build`, `prod`, `data`, `db`, `executor`, `other`; `note` is free text. A role is never inferred from a box's name or server type. |
| `ai_subscriptions` | `[]` | `{provider, plan, monthly_amount, currency}`: `provider` is one of `claude`, `codex`, `grok`; `currency` is an ISO-4217 code. |
| `self_hosted_hardware` | undeclared | `{name, monthly_amount, currency, note}`: monthly hardware costs not in cloud bills, such as Macs. Names are unique and amounts non-negative. An explicit `[]` declares no additional hardware cost; absence leaves the self-hosted comparison without a ceiling. |
| `ai_worktree_pools` | `[~/ClaudeWorktrees, ~/CodexWorktrees]` | Worktree pools laid out `<pool>/<Repo>/<slot>` (the defaults are `scripts/worktree-claim.sh`'s Claude pool and the codex daemon's pool). Absolute or `~/`-rooted. Used only for an AI session whose checkout no longer exists: it is attributed to `<Repo>`. |
| `ssh.enabled` | `false` | Turns on the read-only ssh probe. While off, every ssh call is refused. |
| `ssh.user` | `root` | The login the probe uses. |
| `ssh.connect_timeout_s` | `8` | Seconds ssh waits for a connection. |
| `ssh.runner_dir_glob` | `/opt/actions-runner*` | An absolute glob over the runner directories of a CI box, which the probe lists. |
| `snapshot_dir` | `~/.hstack/platform-cost` | Absolute or `~/`-rooted. `--snapshot` appends `snapshots.json` there. The CI jobs a report read are kept in `ci-jobs/` there (see "Sampling"). |
| `stale_price_days` | `120` | A price table whose oldest `as_of` is older than this is a WARN row. |
| `cloud_projects` | `[]` | `{provider, token_file}`: extra cloud projects to measure beside this repository's own `linux_runners` one, such as another consumer's, for a fleet-wide run. `provider` is `hetzner`; `token_file` is absolute or `~/`-rooted and must be mode 0600. Projects are counted once per token fingerprint. |
| `mac_required_jobs` | `[]` | Globs over `<workflow file>/<job name>` (fleet-wide) or `<owner>/<repo>/<workflow file>/<job name>` (one repository), naming the jobs that need a Mac. A matrix job's ` (<values>)` suffix matches too. Every other job that ran on a Mac is portable in the hosted scenarios. |
| `mac_wall_max_probes` | `20` | The most cancelled Mac jobs whose annotations one repository's `ci/mac-wall` row reads, longest first, one gh call each (charged to `api_budget_per_account`). Candidates over it are not read, and with no hit found the row is `UNMEASURED` naming how many: a shorter job can have a shorter `timeout-minutes`, so the ones read do not clear the rest. An integer of 1 or more. Before the job samples are sized, the reads of every repository together hold back at most a third of the calls left. |
| `throwaway_scaler_logs` | `[]` | `{slug, path}`: the tick log of the CI scaler of consumer `slug`, when that scaler does not write to its installer's default file (`~/Library/Logs/<slug>-hcloud-ci-scaler-launchd.log`), for instance one started by its own launchd job or wrapper loop. `path` is absolute or `~/`-rooted; a slug may be named once. The file is read by the same parser. A named slug gets its spend row even with no box of it live, since a scaler can spend all week and have none up when the snapshot runs. An entry never makes an absent file a measurement: the spend row stays `UNMEASURED` and names the configured path. |
| `permanent_labels` | `[]` | `{repo, label, why}`: a runner label of `repo` whose jobs belong on a permanent box, for instance the only box that may hold a credential; `why` is one line. Its `ci/label/.../capacity` row is then `PASS` with that reason where it would be `WARN`. An unmeasured row, or one measured over too short a span, stays as it is, and the break-even rule still keeps the box. A label may be named once per repository. |
| `pool_guest_record` | unset | The universal pool scaler's guest record, absolute or `~/`-rooted. Unset: `hcloud-ci-scaler.pool-guest-record.json` in `~/.<repo.slug>` when this repository declares `linux_runners.pool`, else in `~/.hstack`, the state directory of hstack's own scaler. The served ledger is read beside it. |
| `weekly_snapshot` | `{enabled: false, weekday: sun, hour: 4, publish: issue, daily_ci_calls: 0}` | The opt-in weekly `--snapshot` timer and its rolling issue; `hour` is host local time. `daily_ci_calls` above 0 adds a CI read on the other nights. Enable it on the fleet-cost owner only. See "Weekly snapshot" below. |

### The `cloud` source

The cloud collector measures this repository's own `linux_runners` project, plus each
`cloud_projects` entry. The own project's token follows the CI scaler's contract:
`HCLOUD_TOKEN` in the environment, else the file named by `<PREFIX>_HCLOUD_TOKEN_FILE`,
else `~/.<slug>/hcloud-ci-scaler.token`. Every token file must be mode 0600. No
`linux_runners` block, or `provider: none`, with no `cloud_projects`, is an NA
`cloud/provider` row.

- **Deduplication.** Each token is reduced to a fingerprint, a sha256 prefix. The token
  itself is never printed. A project named twice is measured once. Two different tokens
  of one project list the same provider resource ids, so the second is dropped with a
  `duplicate` row.
- **Inventory and prices.** The collector reads servers, primary IPs, volumes, images,
  load balancers and floating IPs with `hcloud <resource> list -o json`. It reads prices
  live from `GET /v1/pricing`, which gives net and gross amounts and the VAT rate.
- **Cost lines.** Each line is gross and monthly, with `group` `<role>/<consumer>`. These
  items get lines:
  - permanent servers, plus the backup surcharge when backups are on;
  - primary IPv4 addresses (IPv6 is free);
  - volumes and snapshots, per GB-month;
  - load balancers and floating IPs.
- **Scaler boxes.** They get no monthly line: they never reach their monthly cap. The util
  collector measures their spend from the scaler's billing ledger.
- **Roles.** A box's role comes from evidence, never from its name or shape. The order is:
  1. the scaler label `<slug>-ci-ephemeral` gives `ci-throwaway`;
  2. a `box_roles` glob;
  3. a runner registration named `<box>` or `<box>-<suffix>` gives `ci`. The longest box
     name across every measured project wins;
  4. otherwise `unknown`.
- **Consumers.** A box's consumer is the scaler slug, else the matching `box_roles` entry's
  `note`, else the repositories its runners are registered in.
- **Partial measurements.** Every `UNMEASURED` cloud row is also one of the collector's
  errors. Examples: a token-less project, a failed listing, an unpriced key, or an
  unreadable repository. In that case `collector/cloud` is `FAIL`, each reason is printed
  on stderr, and the run exits 1.
- **GitHub only when needed.** With no project declared, the collector never touches
  GitHub: no owner map, no token and no rate-limit read.

## Read-only guarantee

Every external call goes through a runner that checks it against a positive allowlist
**before** any process starts. A refused call raises an error naming it; it is never
executed. The allowlist (`hstack.platform_cost.readonly`, pinned by a test):

- `gh api <endpoint>` with only header, `--jq`, `--cache` and `--include` flags. GET is
  gh's default, and every flag that turns it into a write (`-X`, `-f`, `-F`, `--field`,
  `--raw-field`, `--input`) is refused. `graphql` is refused, and so is `--paginate`,
  because every page must be one counted call.
- `gh repo list <owner>`, and `gh auth token --user <account>` (a local credential read).
- `hcloud <resource> list|describe`, and `hcloud <resource> metrics`: a time-series read that takes only
  `--type`, `--start`, `--end` and the output flag (`hstack compute-pool fleet status` reads CPU with it).
- over ssh: `cat`, `ls`, `stat`, `docker ps`, `systemctl show`. Every token must avoid
  shell metacharacters, because the remote side runs the command through a shell.
- HTTP `GET` on an `https` URL.

## gh accounts and the API budget

Repositories can live under several owners, each readable only by its own gh account.
The owner -> account map is the fleet's `scripts/_daemon_gh_user_map.json`. Each account's
token comes from `gh auth token --user <account>` and is pinned per call in `GH_TOKEN`.
Nothing runs `gh auth switch`.

Before the first gh call, the run reads `gh api rate_limit` for each account. It refuses
to start, with exit 75, when `remaining < budget + reserve`. It then caps its own calls
at the budget per account, counts every call (gh, hcloud, ssh, HTTP) and prints the spend
at the end. An account whose token or rate limit cannot be read is reported `UNMEASURED`,
is not used, is named on stderr, and makes the run exit 1: the measurement is partial. A collector that would need many calls (CI jobs, for example) samples them, with a
stated fraction and error bar, instead of enumerating everything.

A live run asks a gh call again when it failed without an answer from GitHub: a 5xx, a
response cut short (`unexpected end of JSON input`) or a dropped connection. It retries at
most twice, after 1 s and then 3 s, and charges each retry to the account's budget like
the first attempt. A 4xx (403, 404, a rate limit) is an answer and is never retried, and
neither is a call that hit the 60 s timeout.

A call that failed transiently can end four ways: it recovered, it got an answer (a 403
on the retry), it was still failing after the last retry, or the budget had no call left
for a retry. Every one of them keeps the error of every attempt:

- A failure's row names them after its own error:
  `exited 1: <last error> [3 attempts (2 retries), each a transient failure: attempt 1: <error>; attempt 2: <error>]`,
  or `[got this answer on attempt 2 after 1 transient failure(s): attempt 1: <error>]`.
- Each such call prints one line on stderr when it is done, with the account, the
  command, every attempt's error and the outcome:
  `hstack platform-cost: gh transient failure (as <account>): <command> succeeded [succeeded on attempt 2 after 1 transient failure(s): attempt 1: unexpected end of JSON input]`.
- The spend line counts the retries on their own as `gh-retry:<account> N`. Those calls
  are already inside `gh:<account>`; the extra entry shows that a run recovered.

`--offline` never retries, because a recording holds one result per command.

## Price data

Packaged at `hstack/resources/platform_cost/prices.json` (`hstack-platform-cost-prices/1`).
Each table holds entries `{sku, unit, amount, currency, source_url, as_of}`, with optional
`status` (`active` or `postponed`), `amount_max`, `note`, `os`, `arch` and `cores`.
`currency` is `null` when the amount is a quantity, such as included minutes, rather than
money.

- **Tables:** `github_hosted_runners`, `github_included_minutes`, `github_self_hosted_fee`
  (the announced, postponed and not cancelled per-minute fee on self-hosted runners),
  `third_party_linux_runners`, `ai_model_tokens` (API list prices per model and kind of
  token, `<model>/<kind>` per `1M tokens`, and `<provider>/web_search` per `1k requests`) and
  `ai_provider_reported_cost` (the unit of a cost the provider reports itself, such as xAI's
  ticks) and `exchange_rates` (reference rates, SKU `<BASE>/<QUOTE>` per `1 <BASE>`: the ECB
  euro reference rate for `EUR/USD`). A rate is used in either direction and never chained
  through a third currency. Like any price it is flagged by `prices/exchange_rates/fresh`
  once its `as_of` is older than `stale_price_days`.
- **Cloud prices are not in this file.** They are read live from the provider API.
- **Price-change dates are.** `price_changes` lists `{provider, effective, applies_to,
  direction, note, source_url, as_of}`; `direction` is a declared `rise`, `cut` or `mixed`,
  never read from the note. A permanent server created before its provider's latest
  change may still pay the older price, which the live API no longer reports. It is
  listed in a `cloud/project/<fp>/pricing/legacy-risk` row. The list gets a
  `prices/<provider>_price_changes/fresh` row under the same staleness rule.
- **Missing prices:** an item with no price is reported `UNMEASURED`, naming the missing
  SKU. It is never priced at a default.
- **Staleness:** `as_of` is the date the entry was last checked against `source_url`. Each
  table gets a `prices/<table>/fresh` row. It is `WARN` when an entry's `as_of` is older
  than `stale_price_days`. To clear it, re-check the entry at its source and update
  `as_of`, in an hstack PR.

## Rows

Statuses are those of the KPI contract: `FAIL`, `UNKNOWN`, `WARN`, `UNMEASURED`, `PASS`,
`NA`. `PASS` and `NA` count as cleared.

| Row id | Status |
|---|---|
| `collector/<source>` | `UNMEASURED` while no collector is registered; `PASS` once it ran; `FAIL` when it errored. |
| `prices/<table>/fresh` | `PASS`, or `WARN` naming every stale SKU. |
| `gh/<account>/headroom` | `PASS` with the reading, or `UNMEASURED` naming why there is none (no token, unreadable rate limit). |
| `cloud/provider` | `NA`: no cloud project is declared. |
| `cloud/token/<source>` | `UNMEASURED`: a declared project has no usable token, and the row names why. |
| `cloud/registrations/<owner>` | `PASS`, or `UNMEASURED` naming each repository whose runner registrations could not be read. |
| `cloud/registrations/ambiguous` | `WARN`: a runner registration matches a box name that exists in more than one measured project, so it is assigned to no box. |
| `cloud/project/<fp>/inventory` | `PASS` with the counts and gross and net totals, or `UNMEASURED` when the listing or the price read failed. |
| `cloud/project/<fp>/priced` | `PASS`, or `UNMEASURED` naming every price key `/v1/pricing` lacks. |
| `cloud/project/<fp>/sources` | `PASS`, naming every source that points at the project. |
| `cloud/project/<fp>/duplicate` | `PASS`: a second token for an already-measured project, not counted again. |
| `cloud/project/<fp>/unknown-roles` | `WARN` listing the permanent boxes of unknown role; `PASS` when there are none. |
| `cloud/project/<fp>/pricing/legacy-risk` | `WARN` listing permanent servers that predate the latest price change, with fact `upper_bound` 1 when every change after each one's creation is a declared `rise` (today's price then bounds its bill from above); `PASS`; `UNMEASURED` with no change dates. |
| `cloud/project/<fp>/throwaway/<slug>` | `PASS`: the scaler boxes live at the run, with their hourly price. |
| `cloud/box/<fp>/<name>/role` | Permanent boxes. `PASS` naming the role and its evidence; `WARN` when unknown. |
| `cloud/box/<fp>/<name>/registered-but-offline` | Permanent boxes with a registration. `WARN` when a registration is offline on a box older than 24 hours. The API has no offline-since time, so the duration comes from the listener's `_diag` log. |
| `prices/<provider>_price_changes/fresh` | `PASS`, `WARN` on a stale entry, or `UNMEASURED` when the provider lists no change. |
| `ci/discovery/<owner>` | `PASS` with the repositories scanned and the account used. `WARN` when discovery reached its 100-repository limit. `UNMEASURED` when the listing failed. |
| `ci/minutes/<owner>/<repo>` | `PASS` with billed and raw minutes per class, the 95% error bar and the sample, with how many of its runs an earlier report read. A sample that the budget shrank is named with the calls spent before it and kept back, and is no `WARN`: the error bar holds what it does not know. `WARN` when the total leaves runs out: a sampled run was unreadable, or a stratum went unsampled. `UNMEASURED` when the runs could not be listed or no sampled run could be read. |
| `ci/minutes/fleet` | Fleet totals, the Mac share and the sample. `NA` when no repository ran CI. |
| `ci/rounding-waste/<owner>/<repo>`, `ci/rounding-waste/fleet` | Above billed/raw 1.25 the detail names the share carried by sub-minute jobs and the rounded minutes per 7 days on GitHub-hosted runners. `PASS` while the price data marks GitHub's self-hosted fee `postponed` and every rounded minute on GitHub-hosted runners belongs to a public repository or to an owner whose CI minutes were read in full (no coverage gap) and whose included plan minutes cover its whole current GitHub-hosted use, all of it Linux x64 (operator ruling 2026-11-02, hstack#3833, amended 2026-11-03: green while free): the detail keeps billed/raw, the rounded minutes per 7 days and what they would cost per month if the fee resumed. `WARN` when the fee is in force (`active`) or some rounded minutes ran on billed GitHub-hosted minutes; an owner whose plan is not read gets no credit, so its GitHub-hosted rounding is billed. `UNMEASURED` when the fee entry is missing, unpriced or has another status: it is never assumed postponed. `NA` without minutes. Facts: `ratio`, `rounded_week`, `rounded_hosted_week`, `rounded_hosted_free_week`, `fee_state`, `fee_if_resumed_monthly`, `fee_currency`, and `waiver` when the postponement made it `PASS`. |
| `ci/runner-class/<owner>/<repo>` | `PASS` stating how each class was decided, and naming each Linux runner on no known permanent box (`linux-unplaced`: priced as Linux). `WARN` naming the unclassified runners (OS unknown: priced nowhere). |
| `ci/mac-required/<owner>/<repo>` | Mac-required and portable Mac minutes, with the basis. `NA` without Mac minutes. `UNMEASURED` when the `mac_only` mechanism could not be read. |
| `ci/mac-required/fleet` | `WARN` when there are Mac minutes but nothing declares a Mac-required job. |
| `ci/agent-review/fleet` | Agent Review minutes and their share. `NA` when none was sampled. |
| `ci/included-minutes/<owner>` | `PASS` with the plan's included minutes. `UNMEASURED` when the plan is unreadable or unpriced. |
| `ci/github-hosted/current` | The current GitHub-hosted use. `UNMEASURED` for an image with no SKU. `NA` when there is none. |
| `ci/hosted/<scenario>` | `PASS` with the net and gross amounts, and what the 95% sampling error of the minutes costs at the same prices (fact `sampling_error_monthly`). `UNMEASURED` naming a missing SKU. |
| `ci/mac-wall/<owner>/<repo>` | Repositories with sampled Mac jobs. `WARN` naming the workflows whose Mac jobs were stopped at their maximum execution time with nothing failed; `PASS` when none was; `UNMEASURED` when no hit was found and a candidate was not read: an annotation read failed, or the repository has more candidates than `mac_wall_max_probes` (the row names the count; raise the key). |
| `util/fleet` | `PASS` naming the CI boxes measured and the evidence used. `NA` with no cloud project. `UNMEASURED` when a project or a registration scan could not be read. |
| `cloud/box/<fp>/<name>/utilisation` | Permanent `ci` boxes. The busy share of the box (any listener) and of each listener, with its unit state. `PARTIAL` in the detail when the logs cover less than the window. `UNMEASURED` naming why. Its facts state the measured span and the window in days (`span_days`, `window_days`). On a box that lent universal-pool guest slots the share is `at most`: the time a guest held a slot, its wait for a job included (fact `busy_share_upper_bound`). |
| `cloud/box/<fp>/<name>/idle` | `WARN` when the box ran no job for `idle_days` and no other role is declared, with the saving per month. `UNKNOWN` when the evidence cannot decide (a sample, logs that begin inside the threshold, or a pool guest slot held with no job served to it). |
| `ci/pool/<owner>/<repo>/concurrency` | Busy listeners and busy boxes per minute (p50, p90, p99, max) and the mean per hour of the day. `UNMEASURED` without the ssh probe. |
| `ci/label/<owner>/<repo>/<label>/capacity` | `WARN` when the label is carried only by permanent boxes and its p99 concurrency reaches their running listeners. `PASS` when `permanent_labels` keeps it there on purpose, when it is also served elsewhere or when it stays below over the whole window; `UNKNOWN` when it stays below on a shorter span. |
| `cloud/throwaway/<slug>/spend` | Read from the scaler's log and its rotated files (`<log>.<stamp>.gz`) back to one day before the window. A box whose server type none of them states is not priced: the row is `UNMEASURED` and names it. Boxes per day, box-hours, billed hours, the amount, cap hits, never-registered boxes and failed creates (provider-ladder refusals, a proven creation-path JIT failure, or a name minted and then reported with no box behind it, or never named again although two ticks finish within the next hour: no box existed, named, not billed). `PARTIAL` in the detail when the log begins inside the window. Fact `monthly_upper`: the same rate with every box that ended at an unconfirmed time billed until two more ticks finished without naming it, or to the span's end (an end is confirmed by a ledger row, a `deleting server` line that no later tick contradicts by naming the box, or the reuse path's `NOT reusing box … deleting it at the billing edge`; a `FATAL handoff failure`/`FATAL usage archive` line, printed after the tick, re-reports and is no sighting), absent when the log stopped before the window's end. `UNMEASURED` without a log or a price. |
| `cloud/warm-pool/<slug>` | `WARN` when the warm floor was idle more than 70% of the scaler's ticks over the whole window, with both monthly costs. `UNKNOWN` when the ticks cover less than the window. |
| `ai/<provider>/usage` | `PASS` with the files read, the tokens per kind and the API-equivalent. `FAIL` naming the records that could not be read (the totals are incomplete). `NA` when the provider's home directory is absent. `UNMEASURED` when it exists but holds no usage records at all (the row says what was looked for). |
| `ai/<provider>/model/<model>/priced` | `PASS`, or `UNMEASURED` naming the SKUs the price data lacks (their tokens are left out of every total). |
| `ai/<provider>/subscription-utilisation` | Monthly API-equivalent ÷ monthly subscription. `PASS` at 1× or more, `WARN` below (the plan costs more than the same usage at list prices). A plan declared in another currency than the API-equivalent (USD) is compared in the plan's currency at the `exchange_rates` reference rate, and the row names the rate, its source and its `as_of` (a reference rate, not the rate an invoice applied). `UNMEASURED` with no `ai_subscriptions` entry, with a currency pair the price data lists no rate for (the row names the pair; never guessed, never chained through a third currency), with plans that cost nothing, or when a ratio below 1 rests on a lower bound (unpriced models, or a price tier the reader cannot see). |
| `ai/codex/rate-limit` | The latest plan-utilisation readings. `WARN` at 80% used or more. `UNMEASURED` when none was recorded in the window. |
| `ai/ci-agent-review/api-equivalent` | The monthly API-equivalent of the `ci-agent-review` role. Moving Agent Review to GitHub-hosted runners would make it real API spend. `UNMEASURED` (a lower bound) when part of it is unpriced. |
| `recommend/<rule>/<subject>` | One per recommendation (see "Recommendations and the report"). `WARN`: act on it; `PASS`: measured, nothing to change; `UNKNOWN`/`UNMEASURED`: the evidence cannot decide. |
| `ai/attribution` | The share of tokens attributed by each method (runner, git, worktree pool, none). `WARN` naming any runner or git metadata that exists but could not be read. |

## CI minutes (`ci`)

What the CI fleet runs, per repository and runner class, and what it would cost on
GitHub-hosted or third-party runners. Every figure is per 7 days, with a monthly value of
x30/7.

**What it reads.** The repositories come from `platform_cost.repos`, or from
`gh repo list <owner> --no-archived` for every owner in the user map, each read with that
owner's gh account. Every run created in the window is listed, 100 per call, without the
`created` filter, because GitHub caps a filtered listing at 1,000 runs. For each repository
with runs, the collector also reads the runner registrations
(`GET /repos/{o}/{r}/actions/runners`) and the `mac_only` mechanism described below.

**Sampling.** Jobs cost one call per run (`/actions/runs/{id}/jobs?filter=all`, so re-run
attempts count). They are read for a stratified sample:

- Each workflow is a stratum.
- The longest 10% of runs of the heaviest workflows are taken whole. These are the fewest
  workflows that hold half of the repository's run wall time.
- The other strata share a sample of 10% of their runs, with at least 3 runs per stratum.
  The share is Neyman-allocated on run wall time, which the listing gives for every run
  before any job is read. A CI workflow whose runs vary gets most of the share; a watchdog
  whose runs all take seconds gets the minimum. Within a stratum the runs are drawn at random.
- When the plan does not fit the calls left in the account's budget, the shared sample
  shrinks first. Next, the take-all strata fold back into their workflows. Last, each
  stratum gets one run, the heaviest first, and the calls left over buy more runs.
- Small repositories get their full plan first (max-min fair shares).
- A run whose jobs cannot be read drops out of the sample; it is never read as zero.

The totals are scaled up per stratum. The error bar is a 95% interval, built from Student's
t at the Welch-Satterthwaite degrees of freedom. A stratum's variance never drops below
`mean^2 / n`, so a small sample of alike runs never claims an exact total. The selection is
seeded by the repository and the window end, so an `--offline` replay reads the same runs.
The error goes on into the hosted scenarios, and `recommend/hosted` counts it on both sides: when
it leaves open which side is cheaper, that row is `UNKNOWN`.

**A run is read once.** A live report keeps the jobs it read in `<snapshot_dir>/ci-jobs/`, one
file per repository, readable by the operator alone. The next report takes them from there at
no call while GitHub lists the run with the same `updated_at` (a re-run changes it), and spends
its budget on runs it has not seen. So a report made every day or two completes a sample that
no single budget covers, and its error bar shrinks. Each run has one fixed
place in a random order, and a sample is always the first runs of that order. A kept run does
not enter the sample out of turn, which would favour the older runs. Such a report never folds the
long runs back: what it can pay is a part of the complete sample. Runs created more than 14
days ago leave the files. Deleting the folder is safe: the next report reads the runs again.

**Minutes.** A job's raw minutes are its wall time on the runner. Its billed minutes are
that time rounded UP to a whole minute (GitHub's rule). A job that no runner picked up is
counted as `never-assigned`, with no minutes.

**Runner classes.** The OS comes from the runner registration in the job's own repository
first, then from the job's labels. Registrations are never merged across repositories: a
runner name is unique only inside the repository that registers it. A job sent to a Mac by a custom label alone (`[self-hosted, light]`) names no OS:
only the registration knows.

| Class | Rule |
|---|---|
| `github-hosted` | Runner group `GitHub Actions`, or a runner named `GitHub Actions <n>`. The OS and arch come from the image label (`ubuntu-*`, `*-arm`, `macos-*`, `windows-*`). |
| `linux-throwaway` | A runner named `<slug>-eph-*`, the hcloud CI scaler's naming rule (a test pins the two together). |
| `linux-permanent` | A self-hosted Linux runner that is not a throwaway. |
| `mac-self-hosted` | A self-hosted macOS runner. |
| `linux-unplaced` | A self-hosted runner whose OS is stated Linux (registration first, then the job's labels, then another job of the same runner id) on none of the permanent boxes the cloud inventory lists: a box deleted since the job ran, or a Linux machine on another host. Named in the `ci/runner-class` row. A hosted price depends on the OS, not on the machine, so its minutes are priced as Linux in every hosted scenario. Never decided from the runner's name. |
| `self-hosted-unclassified` | A self-hosted runner whose OS no source states (or states as neither Linux nor macOS): no registration, no OS label on the job, and no other sampled job of the same runner id states one. Its minutes are counted, and named in a WARN row, but they are left out of the hosted scenarios. |

**The OS of a self-hosted runner.** Three sources, in this order, and never the runner's name:

1. its registration in the job's own repository (`GET /repos/{o}/{r}/actions/runners`);
2. the job's own labels (what `runs-on` asked for: `Linux`, `macOS`, `Windows`);
3. the labels of another sampled job of the same `runner_id` in the same repository. A runner
   id is one registration, and a registration's OS is fixed when the runner is configured, so
   a runner that served `[self-hosted, Linux, X64]` jobs is the same Linux machine when it
   serves a `[self-hosted, review]` job. A runner id whose jobs state two OSes states none.

A runner whose registration was deleted and whose sampled jobs all asked for custom labels
only stays `self-hosted-unclassified`: nothing states its OS. It leaves the window by itself
once its last job is older than the window.

**Permanent boxes.** Without a list of permanent boxes, a self-hosted Linux runner is
`linux-permanent` by elimination. That rule cannot tell a cloud box from a Linux VM on
another host. When the `cloud` source runs in the same run (it runs before `ci`) and reads
EVERY declared project, it hands the `ci` collector the names of its permanent boxes (every
box the CI scaler did not label as its throwaway). A runner is on a box when it is named
`<box>` or `<box>-<suffix>`. With that set, a Linux runner on none of those boxes becomes
`linux-unplaced`, named. Without it (the `ci` source alone, or a cloud project that
could not be read) the elimination rule stays, and `ci/runner-class/...` says `fallback`.

**Mac lanes at their wall.** A sampled Mac job that GitHub cancelled at its maximum execution
time (its check-run annotation says `exceeded the maximum execution time of 45m0s`), in a
run where no job failed, is a wall hit: the lane is out of time, not failing. Each candidate
costs one `gh api repos/{o}/{r}/check-runs/{job}/annotations` read, at most 20 per
repository. A cancel without that annotation (a superseded push, a manual cancel) is not a
hit.

**Mac-required minutes.** A self-hosted Mac job is Mac-required in either case:

- a `mac_required_jobs` glob matches it;
- its repository has `tests/mac_only_tests.txt` (the `mac_only` selection mechanism), and
  its workflow job runs `pytest -m mac_only`.

Every other Mac minute is portable, provided its workflow could be read. A Mac job that no
glob marks required is UNKNOWN, neither required nor portable, in two cases: the `mac_only`
mechanism could not be read at all, or the job's workflow file is not readable on the
default branch. The repository's `ci/mac-required` row and `ci/mac-required/fleet` are then
`UNMEASURED`. Declaring the job in `mac_required_jobs` decides it.

**Hosted scenarios** (from `prices.json`, on the billed minutes):

| Scenario | Pricing |
|---|---|
| `b1-like-for-like` | Mac on hosted macOS; Linux on Linux 2-core x64. |
| `b2-mac-required-on-macos` | Mac-required on macOS; everything else on Linux 2-core x64. |
| `b3-portable-mac-on-arm64` | As b2, with the portable Mac minutes on Linux 2-core arm64. |
| `third-party-cheapest` | As b2, with the non-Mac minutes at the cheapest active third-party list price. |
| `self-hosted-fee` | The postponed, not cancelled, per-minute fee on every self-hosted minute. |

Some rules apply to every scenario:

- Public repositories are free, and their lines say so.
- Minutes already on GitHub-hosted runners stay at their current price
  (`ci/github-hosted/current`).
- Each owner's included plan minutes are credited against private Linux x64 minutes only,
  so no macOS multiplier is ever assumed. The allowance is spent once: on the current
  GitHub-hosted use first (`ci/github-hosted/current` is a net charge), and only what is
  left on a scenario. Each credit is its own cost line with a negative monthly amount, so a
  group's lines sum to its net figure.
- b2, b3 and the third-party scenario need the Mac-required share. When any Mac minute is
  unknown (see above), those three scenarios are `UNMEASURED`, naming the repository and
  the cause.
- An `UNMEASURED` group emits no cost line, so a group's lines are never a partial sum. That
  includes the current GitHub-hosted use: with one image unpriced, it has no line.
- A priced scenario says what it leaves out, and is then `WARN`: the minutes on unclassified
  runners (every scenario but the fee), and a current GitHub-hosted use that is not fully
  priced.
- An owner whose plan could not be read is named as uncredited; its figures are gross.
- An owner whose plan the token cannot read gets no credit, and its row says why.
- A missing SKU makes its scenario `UNMEASURED`, naming the SKU.
- Agent Review minutes are flagged: on hosted runners they would also need AI API keys.
  That cost belongs to the `ai` source, so it is not priced here.

**Partial coverage.** A fleet-wide row (`ci/minutes/fleet`, `ci/rounding-waste/fleet`,
`ci/mac-required/fleet`, `ci/agent-review/fleet`, `ci/github-hosted/current`,
`ci/hosted/<scenario>`) never passes for a fleet it only partly measured. When an owner's
repositories or a repository's runs could not be listed, or a sample could not be read, the
row is at least `WARN` and ends with `PARTIAL: not covered: ...`, naming each gap and its
cause. When nothing at all was measured, the row is `UNMEASURED`. It is never "idle" and
never $0.

**Cost-line groups.**

| Group | Lines |
|---|---|
| `ci-minutes` | The measured billed and raw minutes per repository and class, at unit price 0. Self-hosted minutes carry no GitHub charge; the box cost is the cloud source's. |
| `ci-github-hosted-current` | Minutes already on GitHub-hosted runners, at their price. |
| `ci-<scenario>` | One line per repository and SKU in each scenario. |

## Utilisation and throwaway spend (`util`)

How busy each permanent CI box is, which runner labels bind them, and what the scaler's
throwaway boxes and warm floor cost. It measures the boxes the cloud source classifies as
`ci` (a runner registration, or a `box_roles` entry), in every declared project.

- **Evidence, in this order.**
  1. **The ssh probe** (`ssh.enabled: true`). It reads each runner directory's own files
     with `ls`, `cat` and `systemctl show` only: `.runner` (which registration listens
     there), `.service` and the unit's `ActiveState`, and the `_diag/Runner_*.log` files
     that can hold a job since the window opened. Every job leaves a start and an end line
     there, so the box's busy share is the union of its listeners' jobs, and a listener
     that was stopped by hand shows its last log line. The `Worker_*.log` files are not
     read: they hold each job's steps, and the two listener lines already give its span.
     A universal-pool guest slot (`/opt/actions-runner-pool-guest[-k]`, or on a review box
     `/opt/actions-runner-pool-guest-owner[-k]`) is read apart: its
     one-job runner lives in the unit `ci-pool-guest[-k]` and its logs are wiped before every
     job, so its history is the pool scaler's guest record (`pool_guest_record`). It counts
     the time a slot was held, an upper bound of busy time. A guest is no permanent listener:
     it makes no concurrency or capacity row. With the record unreadable, or not listing a
     runner found in a slot, the box is `UNMEASURED` with that reason.
  2. **The CI job sample**, with the probe off. When the `ci` source runs before `util`
     in the same run, each listener's busy share is estimated from its sampled jobs, with
     a 95% margin. A sample holds no concurrency and cannot prove a box idle, so those
     rows say so instead of guessing.
  3. **Neither.** The rows are `UNMEASURED` and name how to measure them.
- **What is not known is never a conclusion.** A box's janitor deletes old `_diag` logs, so
  a listener's log may begin inside the window. Every share, profile and p99 is taken over
  the span the logs cover and is marked `PARTIAL` when that is shorter than the window;
  time no log covers is never counted as idle. A box is measured whole or not at all: a
  registered listener the probe does not find, a read that fails, or a log with no line in
  the window makes its rows `UNMEASURED`. On a shorter span, "idle", "one listener could
  go" and "lower the warm floor" are `UNKNOWN`.
- **Idle boxes.** A `ci` box that ran no job for `idle_days` and has no other declared
  role is a `WARN`, with what deleting it saves per month (its server, backups and
  primary IPv4). The tool recommends; it never deletes.
- **Label capacity.** A runner label means something only inside the repository that
  registers it. A label carried only by listeners on permanent boxes, whose p99
  concurrency reaches the number of those listeners still running, is a `WARN`: those
  boxes cannot be replaced by on-demand ones without a boot wait for that label's jobs.
  The labels GitHub sets on every self-hosted runner get no row.
- **Throwaway spend.** Read from the scaler's log and billing ledger on this host, at the
  paths its installer uses for the slug (`~/Library/Logs/<slug>-hcloud-ci-scaler-launchd.log`,
  `~/.<slug>/hcloud-ci-scaler.billing.jsonl`). A scaler started another way writes its log
  elsewhere: a `throwaway_scaler_logs` entry names the file for its slug (the ledger stays
  at its default path). A box is billed per started hour, so the
  figure counts billing-hour starts inside the window, never wall hours. The ledger keeps
  about two hours, so it corrects the log's times and cannot replace it. The money is the
  server's hourly gross price from the project's live price sheet. A scaler that runs on
  another host leaves nothing here: its row is `UNMEASURED`, naming the path it looked at
  (the configured one, when an entry names it). So does a log with no line
  inside the window. A log that begins inside the window, or stops before its end, is
  measured over the span it covers and marked `PARTIAL`.
- **Warm pool.** For this repository's `linux_runners.min_warm`, the share of scaler ticks
  the floor sat idle, and the two bounds of its monthly cost: boxes retained all month (at
  the monthly cap) and boxes replaced every hour (uncapped hourly price). The turnover is
  not measured here; the measured spend is the `cloud/throwaway/<slug>/spend` row.
- **Errors.** A measurement that was attempted and failed (an unreadable project, a
  refused ssh probe, a missing scaler log, an unpriced server type) is `UNMEASURED` and a
  collector error, so the run exits 1. One the run was never set up to take (the probe is
  off) is reported without being an error.

| Group | Lines |
|---|---|
| `ci-throwaway/<slug>` | `cloud/throwaway/<slug>/servers/<type>@<location>`: billed hours at the hourly gross price; the monthly amount scales the covered span to 30 days. |
## AI usage (`--sources ai`)

The `ai` collector reads local files only. It makes no network call and spends no API
budget. It reads each agent CLI's own records under the home directory:

| Provider | Records | What is read |
|---|---|---|
| `claude` | `~/.claude/projects/<encoded cwd>/**/*.jsonl` | `assistant` records: `message.model`, `message.usage`, `cwd`, `entrypoint`, `timestamp`, `message.id`, `requestId`. Streamed copies of one response (same `message.id` and `requestId`) are merged field by field, keeping the maximum, because the early copies carry partial counts. Subagent transcripts count toward their parent session's cwd. |
| `codex` | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `session_meta` (cwd, source, model), `turn_context` (model), `token_count` (CUMULATIVE `info.total_token_usage`, the request's own `info.last_token_usage`, and `rate_limits`). Each event's increase over the previous one is ONE request, attributed to the model then in force; over a whole rollout the increases add up to its last total. A request whose input is over 272,000 tokens is grouped under `<model>+prompt=over-272k`, which the table lists at the long-context prices. A repeated total counts once. A request whose counts cannot be established (the total went down, or `last_token_usage` disagrees with the increase) is grouped under `<model>+tier=unseen`, priced at the base rate, and its session is named. |
| `grok` | `~/.grok/sessions/<cwd>/<session>/usage.json` | Per-turn token counts per model and the provider-reported `costUsdTicks` (the billed amount), plus `summary.json`'s cwd and session kind. |

Only files modified since the window start are opened, and only records whose timestamp is in
the window count. A provider whose home directory is absent is `NA`. A last line without its
newline is a record still being written: it is counted as a note. A complete line, or a Grok
`usage.json`, that does not parse is a corrupt record, and so is usage that cannot be dated (a
Claude record without a timestamp, a Grok turn without `endedAt`) or priced by model. It turns the provider's `usage` row
`FAIL` naming the file and line, and the collector reports it (exit 1). Streamed Claude copies
that disagree on the model or on a pricing modifier are a malformed transcript (the collector
errors). A non-standard modifier seen on any copy is kept. On the 2026-10-12
operator host, a 7-day run read about 21,700 files (4 GB) in about 30 seconds.

**Privacy.** The readers keep token counts, model ids, timestamps, ids and the session's cwd.
No prompt, response, tool input or tool output reaches the report, a snapshot or a log. A
test pins the fields a reader can return and checks that planted text never comes out.

**Attribution.** A session's cwd is mapped to a repository and a role from the filesystem,
most authoritative first. Nothing names a user, host or repository.

1. An ancestor holding a GitHub Actions runner's `.runner` file: role `ci-agent-review`, and the
   repository is that file's `gitHubUrl`.
2. The nearest git checkout: the `origin` remote's `owner/name`. A linked worktree is resolved
   through its common directory.
3. A gone checkout under an `ai_worktree_pools` pool: `<Repo>`, matched by name to an
   `owner/name` another session resolved.
4. Otherwise `unattributed`.

Metadata that is absent (a checkout or a runner that is gone) moves on to the next method. Metadata
that exists but cannot be read (permissions, encoding, a corrupt `.runner`) is named with its
cause, and the `ai/attribution` row turns `WARN`.

The role of a session outside a runner is `daemon` when it ran non-interactively (`claude -p`
or the Agent SDK, `codex exec`, headless Grok) or under a `*-pr-daemon` state directory.
Every other session is `interactive`.

**Pricing.** Each `provider x model x repo x role` group is priced at API list prices from
`ai_model_tokens`. A provider-reported cost is used when the CLI recorded one (Grok). The
result is the **API-equivalent**: what the same tokens would cost on the provider's API. It is
not an invoice. A model, a kind of token or a pricing modifier (`speed=fast`, US-only
`inference_geo`, a non-standard `service_tier`) missing from the table is `UNMEASURED` and
named. It is never priced at a default rate. A model priced by prompt length (Claude Haiku 5.5:
higher prices for a request whose prompt, cache reads and cache writes included, is over 100,000
tokens) is priced per request: the Claude reader sees each request's own counts, so a request
over the threshold is grouped under `<model>+prompt=over-100k`, which the table lists with the
higher prices. Codex is priced the same way (hstack#4329): each `token_count` increase is one
request, and one over 272,000 input tokens is grouped under `<model>+prompt=over-272k` with the
long-context prices. A model with no such entry is priced at the base rate and says so. A Codex
session whose requests cannot be read per request is named in `ai/ci-agent-review/api-equivalent`
with its request count and dollars at the base rate, and leaves the row `UNMEASURED`; with none, the
Codex figure is a measurement, not a floor. One reader still cannot see a per-request price tier:
a Grok turn sums its model calls. So its list-priced figures are **lower bounds**, and every
row that uses one says so ("at least", "a lower bound: ..."). A lower bound at 1× or more
proves a plan is worth its price. Below 1× it proves nothing, so `subscription-utilisation`
is then `UNMEASURED` and makes no recommendation.

**Cost lines.** Each priced group is one line, `ai/<provider>/<model>/<role>/<repo>`. Its
`quantity` is the window's API-equivalent and its `monthly_amount` is that amount × 30 /
days. Each `ai_subscriptions` entry is one more line, `ai/subscription/<n>-<provider>-<plan>`.

## Recommendations and the report

The rules read measured rows and cost lines only. A row carries its figures as named
`facts` (in the JSON report and the snapshot: `busy_share`, `monthly`, `hourly`,
`min_warm`, `idle_share`...), so no rule parses prose; an absent fact is unknown, never
zero. Each recommendation cites the row ids it rests on and says what would prove it wrong.
It never acts: a deletion or a knob change names the command for the operator.

| Rule | Reads | Says |
|---|---|---|
| `idle-box` | `cloud/box/<fp>/<name>/idle` | `WARN`: delete the box, with its monthly saving, after repointing its runner registrations and every reference `git grep -n -w <box>` finds in the consumer repositories. `UNKNOWN` when idleness is not established. |
| `warm-pool` | `cloud/warm-pool/<slug>` and the MEASURED `cloud/throwaway/<slug>/spend` | `WARN`: lower `min_warm` to the mean busy part of the floor, rounded up. The saving is at most the slug's measured spend; with no measured spend it is `not measured` (the two monthly bounds of the warm-pool row are never used as a saving). |
| `mac-wall` | `ci/mac-wall/<owner>/<repo>` | `WARN`: shard the named workflows onto Linux boxes. |
| `break-even` | `cloud/box/<fp>/<name>/utilisation`, `ci/label/.../capacity` | Busy hours x the hourly price of the server type and its billed primary IP (a lower bound: no boot wait or hour rounding) vs the monthly price, which holds both too. A box serving a label that only permanent boxes carry at its p99 stays permanent, however busy it is (scale-up latency is not measured), and so does a box whose guests served a pool tier of which no throwaway box served a job in the window. A box serving a label whose capacity row is `UNMEASURED` or `UNKNOWN` is `UNKNOWN`, never "delete it": that label's p99 was never counted. A busy share measured over less than the window (the listener logs begin inside it) is still used: the row says `PARTIAL` with the span in days, and its falsifier names the days no log covers. A share that is an upper bound (pool guest slots) can show on-demand cheaper, never permanent: `UNKNOWN` then, unless the box stays for what only permanent boxes serve. `UNKNOWN` when that span is under one day, or when an input is missing: the row names which one (the busy share, the hourly price of the server type and primary IP, or the monthly price of the box). |
| `hosted` | the `ci-<scenario>` lines, self-hosted cloud and declared hardware costs, and `ci-agent-review` AI lines | Compare floors and ceilings in the self-hosted currency using sourced exchange rates. Unread plan allowances and the sampling error of the minutes lower a scenario's floor, and the error raises its ceiling; unclassified minutes, coverage gaps or unpriced review costs leave its ceiling open. PASS requires every hosted floor at or above the self-hosted CEILING: the floor plus each partial throwaway spend's `monthly_upper` above its `monthly`. A legacy-risk WARN with `upper_bound` 1 is not a ceiling gap; a partial spend with no `monthly_upper` is; WARN requires a hosted ceiling below the self-hosted floor. Otherwise UNKNOWN. Undeclared hardware names `self_hosted_hardware` and a break-even threshold. Old reports without bound facts require remeasurement. |
| `rounding-waste` | `ci/rounding-waste/fleet` | `PASS` "No action while the self-hosted fee is postponed" when the row carries the `postponed-fee` waiver (wrong if GitHub resumes the fee or the rounded minutes run on GitHub-hosted runners beyond the included plan minutes); `WARN`: merge seconds-long control jobs when the row is `WARN`; `UNMEASURED` when the row is. |
| `self-hosted-fee` | `ci/hosted/self-hosted-fee` | `PASS`: the exposure if GitHub's postponed fee resumes. |
| `ai-subscription` | `ai/<provider>/subscription-utilisation` | The row's verdict, as a recommendation. |

Order: actionable first, then undecided, then nothing-to-do; inside a status, in the rule
order above. The Markdown report has the sections of the 2026-10-12 manual assessment:
1. cost by group (spend, hosted what-ifs and AI API-equivalents kept apart); 2. can I close
boxes; 3. is on-demand better; 4. hosted vs self-hosted; 5. AI; 6. recommendations; then
"Not measured", every UNMEASURED row with its reason; then every row and cost line.

## Snapshots and evolution

`<snapshot_dir>/snapshots.json` is a JSON list in the input format of
`scripts/kpi_evolution.py`: `[{"at": ..., "rows": [{"id", "status", "scope", ...}]}]`. Each
snapshot also carries the run's cost `lines`, its `api_calls_by_account` and the
`hstack_version`. Before a snapshot is written, the whole list is checked with
kpi_evolution's own parser. Appends hold a file lock and replace the file atomically.
`--evolution` prints kpi_evolution's table over the store: per instant, the counts by
status, then the rows cleared, gone, new and still open.

### Weekly snapshot (`hstack platform-cost-weekly`)

Opt-in, on ONE consumer: the one declared as the fleet-cost owner. Everywhere else the knob
stays at its default, `enabled: false`, and `install` refuses.

```yaml
platform_cost:
  weekly_snapshot: {enabled: true, weekday: sun, hour: 4}   # host local time
```

- `hstack platform-cost-weekly install` writes and loads a launchd agent on macOS
  (`~/Library/LaunchAgents/com.hstack.platform-cost-weekly.<slug>.plist`, a
  `StartCalendarInterval` job, not KeepAlive) or a systemd user timer on Linux
  (`~/.config/systemd/user/…{service,timer}`, `Persistent=true`). `render` prints what
  `install` would write; `uninstall` removes it.
- The unit's environment is explicit: `HOME`, a `PATH` holding `gh` and `hcloud`,
  `PYTHONPATH` for a source-tree hstack, and every `<PREFIX>_HCLOUD_TOKEN_FILE` set at
  install time. That is a token *file path*; no token is ever written into a unit.
- The default slot (Sunday 04:00) is off-peak on purpose. One full live run spends about
  1,480 of an account's 1,500 hourly gh calls, so a second run in the same hour is refused
  with exit 75.
- `run` (what the timer executes) runs `hstack platform-cost --snapshot` as a child,
  writing `latest-report.{md,json}` beside `snapshots.json`. When the new snapshot's
  WARN/FAIL rows differ from the ones the issue last SUCCESSFULLY published (recorded in
  `weekly-issue-state.json` beside the store, written only after the issue write succeeds,
  so a failed write is retried the next week), it files or refreshes ONE rolling issue, `platform-cost: weekly findings` (label `platform-cost`),
  in `repo.github`. The issue lists the WARN `recommend/*` rows first, so an interactive
  `/check-platform-cost` can put them to the operator, then the other WARN/FAIL rows. A
  stable week leaves the issue alone. The gh token is the repo owner's account from
  `scripts/_daemon_gh_user_map.json`; nothing runs `gh auth switch`.
- A headroom refusal (exit 75) is retried the SAME night (hstack#3384):
  - `run` waits until the latest reset the refusal names, plus 2 min. It waits hourly
    when no future reset is named, and never more than an hour plus the margin.
  - It makes at most 6 attempts.
  - Each refusal is commented on the open rolling issue: the attempt, its time and the
    refusal line, so a missed week is visible there.
  - On 2026-10-18 the run was refused 13 minutes before its window reset, and the timer
    then waited a week.
- Exit codes of `run`: the child's own (0; 1 incomplete, and the issue is still refreshed;
  2; 75 after all 6 attempts were refused, and nothing is filed, so the next week retries),
  and 3 when the issue could not be written. The rolling-issue writes live in
  `hstack.platform_cost_weekly`, outside the read-only `hstack.platform_cost` package.

### Nightly CI read (`daily_ci_calls`)

The CI rows are estimates from a sample of runs, and a week of a busy fleet wants more job reads
than one report may make: 9,283 on 27 December 2026, of which a report with 1,500 calls paid 452
after its listings. The jobs a report reads are kept (see "Sampling"), so reads on the other
nights complete the sample that the weekly report then finds.

```yaml
platform_cost:
  weekly_snapshot: {enabled: true, weekday: sun, hour: 4, daily_ci_calls: 3000}
```

- The timer then runs `run --nightly` every night at `hour`. **Run `hstack platform-cost-weekly install`
  again after setting it or removing it:** the installed unit decides which nights run and whether they
  are nightly runs. Until then a weekly unit makes its weekly report and nothing more. A nightly unit
  whose setting was removed makes the report when it is due; on the other nights it reads and publishes
  nothing, names the command to run and exits 2.
- On `weekday` it makes the full report as before. A host that slept through its weekday, or was
  refused on it, reports on the next night: the report is due until one was made since that weekday.
- On every other night it runs
  `hstack platform-cost --sources ci --api-budget <daily_ci_calls> --calls-per-hour 1000`. The pace leaves
  the login's hourly allowance to the sessions and jobs of the host: 3000 calls take up to three hours.
  That appends no snapshot and writes no issue and no page; its report is `latest-ci-read.md`
  beside `snapshots.json`.
- The number is gh calls per account. A night starts only with `daily_ci_calls` plus `api_reserve`
  calls left in the hour, and a refusal is retried the same night like the weekly one, in the timer
  log only. A seventh of the week's runs leaves the window each day, so a number that pays the
  listings and a seventh of the wanted reads keeps a complete sample complete.

### Weekly board page destination

`platform_cost.weekly_snapshot.publish` accepts `issue` (default) or `page`.
With `page`, every completed weekly measurement, including unchanged findings and clean
weeks, publishes `boards/platform-cost.md` on the repository's `boards` branch.
The publisher uses the repository owner's pinned GitHub account, which needs contents
write access. Every commit carries `[skip ci]`; the helper creates an orphan branch on
first publication and never writes `main`. An existing page is overwritten only when its
first line is this board's header; any other page is refused and left as it is.

Page mode makes no issue lookup, creation, reopening or comment call. Headroom refusals
remain in the timer log; they do not refresh the page's successful-publication timestamp.
The local issue deduplication state remains exclusive to issue mode. A failed page write
exits 3 and is retried by the next weekly run. The default issue behavior is unchanged.

With the setting on, check-platform's owner cost scope grades `cost_weekly_page` from
the page header (seven days plus one day of grace). Missing or unreadable pages are UNKNOWN
and name the board; there is no fallback to an issue or `weekly-issue-state.json`.
After syncing, opt in and verify the first page before closing the old board issue.

## Offline replay

`--offline FIXTURE_DIR` reads `FIXTURE_DIR/recording.json`
(`hstack-platform-cost-recording/1`). It holds `recorded_at`, which freezes the clock, a
`gh_user_map`, the recorded `commands` (exact argv, an optional `account`, return code,
stdout, stderr) and `http` responses (exact URL). An optional `FIXTURE_DIR/home/` stands
in for the operator's home directory. An optional `env` object stands in for the process
environment, which a replay never reads. It holds placeholders such as `HCLOUD_TOKEN`. A command entry that names an `account` matches
only calls made as that account, recognised by the placeholder token the recording's own
`gh auth token --user <account>` entry printed. Nothing else in the environment, and no
header, is matched, so no real token is ever recorded. A call the recording lacks is a loud error, never an empty answer and never an
account "without a token": inside a collector the collector errors (exit 1); before any
collector ran (the token or rate-limit read) the run stops with exit 2. The
read-only checks still run in front of the replay.

## Adding a cloud provider

1. Add `src/hstack/platform_cost/cloud_<provider>.py` exposing the two phases of
   `cloud.PROVIDERS` (`read`: list the project and its live prices; `finish`: classify
   roles and emit cost lines and rows), and register it in `PROVIDERS`. An unknown provider
   is already an `UNMEASURED` row naming the known ones, never a silent skip.
2. Allow its read verbs, and only those, in `src/hstack/platform_cost/readonly.py`; the
   read-only test drives every runner through that allowlist.
3. Add the provider name to `CLOUD_PROVIDERS` in `src/hstack/platform_cost/config.py` (config
   validation refuses any other value in `platform_cost.cloud_projects`), and read its token through
   `cloud_tokens.py` (a mode-0600 file, fingerprinted, never printed).
4. Prices come live from the provider API or from `prices.json` with `source_url` and
   `as_of`: never a default. Record an offline fixture under `tests/fixtures/platform_cost/`
   and document the new rows in the table above.

### Verified legacy Hetzner server prices

Set `platform_cost.hetzner_usage_csv: ~/.hstack/platform-cost/hetzner-usage.csv` to use a private
**Download as CSV** export from Hetzner's invoice detailed-usage page. Keep the invoice outside the
repository. The collector accepts net EUR monthly server rows only when server ID, name and type
match live inventory, the completed billing period starts after the latest declared price change,
and its end is no older than `stale_price_days`. It uses the newest unique eligible period.
The project's live API VAT rate converts the invoice net price to the report's gross monthly rate;
backup surcharges use that same server rate. This is a monthly forecast, not an invoice total.

Stale, future, partial, non-EUR or mismatched rows retain API pricing and the legacy-risk warning.
Missing/malformed configured files or ambiguous latest monthly rows fail the collector visibly.
Refresh the export monthly. Without this opt-in, API pricing and legacy warnings behave as before.

### Historical runner OS evidence

A deleted runner registration may leave historical jobs with only routing labels such as
`self-hosted, review`. Names do not prove an OS. When an archived job and its immutable
workflow establish it, `platform_cost.historical_runner_os` can preserve that evidence:

```yaml
historical_runner_os:
  - repo: owner/project
    runner_id: 123
    os: linux
    evidence: https://github.com/owner/project/actions/runs/456/job/789
    note: Workflow <full commit SHA> exposes runner.os; archived step environment states Linux.
```

The default is empty. `os` accepts `linux`, `macos` or `windows`; the positive numeric
runner ID is scoped to the exact repository, never a runner name. The citation must
name an Actions job in that repository; duplicate identities are refused. Before adding
an entry, inspect that job's metadata to corroborate its runner ID, then the archived
log and exact workflow revision to establish its OS. The collector validates the schema
and displays the configured citation and explanation; it does **not** automatically
verify arbitrary expressions or the linked log. This is an explicit evidence declaration,
not inference from a hostname. A missing declaration keeps the runner unclassified.
Contradictory sampled OS labels or a current registration refuse CI measurement rather
than silently choosing a source. Declaring an OS does not establish architecture, a
permanent box identity, or whether a job needs macOS.

### Universal-pool guest runners

A guest runner of the universal pool, `<box>-pool-guest-<id>`, is ephemeral: it leaves no
registration, and its jobs ask for labels that name no OS (`[self-hosted, pool-review]`,
`pool-light`). Its OS is the last source, after the historical evidence (hstack#5672): the
scaler's own guest record (`platform_cost.pool_guest_record`, by default the scaler's state path), must list
the runner, and `linux_runners.pool.guest_boxes` must declare its box (the boxes the scaler
reaches over ssh, all Linux). A run with the settings of a project that declares no guest box
takes the record alone: only the pool's own settings declare its boxes, and its scaler starts
guests on no other box. When the record cannot be read, the pool config alone vouches
for a declared box and the basis says the record was not read. A guest a readable record does
not list, or a box missing from a config that declares others, stays unclassified with that
reason. The runner name alone never decides.
