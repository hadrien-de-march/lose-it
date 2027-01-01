# On-demand Hetzner CI runners — operator guide

`scripts/hcloud_ci_scaler.py` (the opt-in `linux_runners` template group)
creates a throwaway Hetzner box for every queued job your fixed Linux pool
cannot already serve, and deletes it when its billed hour runs out or the queue
does. `<slug>` below is `repo.slug`, `<PREFIX>` is `repo.env_var_prefix`.

Companion pages: [linux-ci-runners.md](linux-ci-runners.md) (the fixed boxes and
their provisioning) and [ci-optimization.md](ci-optimization.md).

## Why

- **Labels are AND-matched and there is no fallback.** A job pinned to
  `[self-hosted, Linux, X64, <pool_label>]` QUEUES when every fixed box is busy
  or offline. A hosted runner is not an escape: hosted capacity is metered and
  can lapse with billing.
- **A small cloud box bills by the started hour.** The bursty half of CI load
  is cheap to rent for minutes and expensive to own for a month. The scaler
  rents the burst; the fixed boxes stay the floor and nothing here changes them.

## Configuration

Everything is the `linux_runners:` block of `.hstack.yaml`; `hstack sync`
renders it into `scripts/lib/hcloud_ci_scaler_config.json`, and every CLI flag
defaults to that file and overrides it.

| Key | Meaning |
| --- | --- |
| `provider` | `hetzner`, or `none` (the CLI logs and exits 0, touching nothing) |
| `location`, `server_type` | the placement the box is created in |
| `fallback_locations` | optional, none when absent: provider locations tried, in order, after `location` when it refuses a create (`resource_unavailable`). Rendered as `locations: [<location>, <fallbacks>...]`, the ladder `hcloud_ci_scaler_create.py` already walks for every kind, with the same server types. The scaler knows ONE hourly price per server type, whatever the location: where a type's rate differs between them, set its `price_table_eur_per_hour` entry to the highest rate on the ladder, or the spend ceiling understates the spend. A non-empty list, no location twice and not `location` itself, else the config load fails naming the key |
| `pool_label` | the demand label of the default (single) kind |
| `max_ephemeral` | hard cap on live throwaway boxes, shared by every kind. 0 pauses the scaler, whatever `min_warm`, `max_live` and `min_live_while_queued` declare: it buys no box, a busy box works on, an idle one is deleted at the end of its paid hour, and each tick logs `paused by max_ephemeral 0` with the boxes still alive. The `--max-ephemeral 0` flag does the same without a new render |
| `spend_ceiling_eur_per_day` | rendered as the per-hour ceiling `/ 24` |
| `price_table_eur_per_hour` | measured EUR/hour per server type; an UNPRICED type refuses to be created — there is no default price. The board row `cost_pool_price_table` fails when a type is priced below what the provider bills |
| `min_warm` | optional, default 0: idle boxes kept warm 24/7. Each tick computes ONE allocation (`hcloud_ci_scaler_warm.py`) from the same demand reading creates are sized from: an awaiting box at its billing edge that will take a queued job of its own kind always stays; every other idle box at its edge is kept up to the floor, except that a kept box is swapped for a new one when queued work no box covers cannot otherwise get a slot under the cap, and only as many times as the spend ceiling affords replacements (spend reserved per replacement, as creates reserve it). A box is never swapped without its replacement being created the same tick, and broken boxes are still reaped. Kept boxes are reused past their retain minute rather than expired, and the planner tops the pool up with nothing queued. Config load refuses a floor above `max_ephemeral`, on an unpriced `server_type`, or whose `min_warm x price x 24` exceeds `spend_ceiling_eur_per_day`; the scaler re-checks both bounds at run time against the dearest server type it may create (hstack#2870) With a floor set, every clean awaiting box is also PRE-REGISTERED (`hcloud_ci_scaler_prereg.py`): it is handed a single-job JIT config of its own kind with no job queued, so its runner already listens and a queued job starts without waiting for a tick; a registered box's runner is removed before the box is deleted, and GitHub's refusal for a runner that has just taken a job keeps the box. With the floor at 0, idle boxes are pre-registered too, inside their billed hour only (hstack#4715, see "Idle boxes listen for their member"). |
| `quota_blind_floor` | optional, default 50: with this many GitHub core calls or fewer left on the scaler's login, a tick declares itself BLIND without trying a listing (see [When the GitHub quota runs out](#when-the-github-quota-runs-out)). An integer >= 0 |
| `degraded_memory_floor_mib` | optional, default 3072 (MiB), 0 turns it off (hstack#4682): a reused box BETWEEN jobs (its phase is `awaiting-config` and it has no online or busy registration) whose `available_mib` reading is under this floor is deleted with the reason `degraded_memory` while queued jobs of its own kind wait, at most one box per waiting job, latest in its billing hour first (`hcloud_ci_scaler_recycle.py`). Its replacement is an ordinary create under the same count cap and spend ceiling. A box mid-job is never touched, and a box with no reading (created before the reading existed, or `-`) is kept and logged as `available_mib=unread` on its fleet line. An integer >= 0, else the config load fails naming the key |
| `unreadable_reap_ticks` | optional, default 5 (loseit-port f20a): a box whose handoff state cannot be read is skipped by every reader of the tick and its consecutive unreadable ticks are counted in `<tick lock>.unreadable.json`; the `unreachable` reap waits until the count reaches this knob; at it, an unregistered box past its grace is reaped by the never-registered rules, and a registered idle box is reaped `unreachable` even at its billing edge, where the warm floor could have kept it (an unregistered box inside its grace stays booting supply; a busy, ambiguous or held box is never reaped for it). A readable tick restarts the count; a box not read this tick keeps it, logged as retained; a dry run writes no count. The summary carries `unreadable_counts`, `unreadable_retained` and `unreadable_withheld`, every decision line of the rule verbatim in `decisions`, and a corrupt count file is a `handoff_failures` entry (exit 1) (`hcloud_ci_scaler_unreadable.py`). An integer >= 1, else the config load fails naming the key |
| `box_speed_gate` | optional, OFF when absent (loseit-port f20bc, hstack#5046): `floors` maps a server type to a probe score (units/s of the reference workload `sha256-modloop-v1`; the reference consumer measured 800 for a two-vCPU shared box); `max_rejections_per_kind_per_hour` (default 2) and `cool_off_minutes` (default 30) are optional integers >= 1. Each new box scores the probe before its runner starts; under its type's floor it holds `too-slow` and has taken no job, and the scaler deletes it as `slow_box` (while its kind is under the cap and the spend ceiling funds a replacement) or lets it serve. A box under half its floor is still deleted until its kind had twice the cap of rejections in the trailing hour, and a box that serves under its floor is not renewed at its billing edge although a job is queued (a kind with `min_warm` replaces its own, see below). After a rejection, that kind's creates try the ladder's other locations first for the cool-off. Every score is logged once as `box speed: verdict=... score=... floor=... server_type=... location=... kind=... box=...`; a box created before the gate was turned on has no probe and logs `verdict=unprobed score=-` once. A warm box of a per-kind `min_warm` floor that did not pass (it serves under its floor, or has no probe) is replaced: one more box is created beside it, after every queued slot and inside the same caps, and it is handed back at its next billing edge. Rejections, logged boxes and those that passed are kept in `<tick lock>.unreadable.json.slow-boxes.json`; a dry run writes nothing. Absent, nothing is rendered and every box boots the same user-data as before (`hcloud_ci_scaler_speed_gate.py`) |
| `quota_pace_minutes` | optional, default 5, 0 turns it off: the scaler slows its re-feed loop, then its passes, when the GitHub calls spent over the last that many minutes, kept up to the end of the hour, would pass the calls left (see [When the GitHub quota runs out](#when-the-github-quota-runs-out)). An integer >= 0 |
| `quota_refeed_calls_per_minute` | optional, default 40, 0 = no budget: the re-feed loop does not look for ready boxes while its own counted GitHub calls of the last 60 s reached this. An integer >= 0 |
| `quota_blind_fail_minutes` | optional, default 10: check-platform's `ci_pool_blind` row FAILs once the scaler has been blind for longer than this |
| `github_app` | optional `{app_id, installation_id, private_key_path, installations}` (`installations`: optional `{owner: installation id}` for pool members owned by another account, hstack#4366): the scaler makes its GitHub calls with an installation token of this GitHub App, on the installation's own quota (see [The scaler's own GitHub identity](#the-scalers-own-github-identity)). Absent: the login's token, as before |
| `profiles` | optional `[{name, image_selector, server_types}]`: box recipes a kind can name (see **Profiles** below). Every profile must be named by a kind, and every server type it lists must be priced |
| `kinds` | optional, ordered (creation priority) `{name, demand_label, extra_jit_labels, supply, free_first_grace_seconds, guest_wait_seconds, profile, min_warm, min_live_while_queued, max_live, spend_reserve_boxes, spend_reserve_while_queued, tier, next_jobs}`. `next_jobs` (default 0, at most 6, needs `pool`) is how many one-job configs a busy box of the kind holds for its next jobs: see "The next jobs wait on the box" below. `tier` is optional: where the kind's queued jobs rank in the universal pool's serve order, which goes by tier first (review > quality > control > tests), then member class, then age; one of `quality`, `control`, `tests` (anything else fails the config load, naming the kind). Absent, the canonical light kind is `control` and every other kind `tests`, so a pool with one kind orders as before; a `pool-review` job is `review` by its label alone. The light kind's tier is FIXED at `control`: it is part of that kind's canonical entry, so `tier: quality` or `tier: tests` on it fails the config load as any other drift from that entry does (`` `tier` is 'quality', not 'control' ``), and the scaler's own loader refuses it in a rendered file too and reads a light kind rendered without the key as `control`, never `tests` (hstack#5226). With `pool` set, the scaler creates in tier order: the count headroom, the spend and the warm top-up go to the `quality` kinds, then `control`, then `tests`, the declared order kept inside a tier, so with one free box slot a queued `quality` job gets it before an older test shard (hstack#5226); without `pool`, creation follows the declared order. The served ledger records each job's tier (hstack#4715 P1). `min_warm` is a per-kind warm floor, default 0 (throwaway only, plan decision D4 = A): with N above 0 the kind keeps at least N live boxes (`hcloud_ci_scaler_kind_floor.py`, D4 option B, DECIDED on hstack#4715 comment 7591899896). The reap admits an idle box of the kind at its billing edge into its next hour while fewer than N of its boxes would stay, charged against the spend ceiling and the box cap exactly like a continuation for queued work (a refused hour deletes the box), the boxes that passed `box_speed_gate` first; the creates top the kind up to N after every queued slot, within the shared headroom and its `max_live`; and a floor box with no served record listens in the pool's first member. The config load refuses a floor above the kind's `max_live` (else `max_ephemeral`), floors whose sum x the dearest price of each kind's server types x 24 exceeds `spend_ceiling_eur_per_day`, and any per-kind floor beside the global `min_warm`, whose top-up counts boxes of every kind; the scaler re-checks the caps and the hourly cost at run time. hstack keeps 2 warm `gate` boxes, EUR 0.024/h. `min_live_while_queued` is a different minimum: the live boxes a kind is brought up to WHILE it has waiting jobs, default 1 (its first box). `min_warm` keeps idle boxes alive with no job at all; `min_live_while_queued` buys and keeps nothing without a waiting job, and never asks for more boxes than there are waiting jobs (`hcloud_ci_scaler_first_box.py`). An integer from 1 to the kind's `max_live`, else `max_ephemeral` (anything else fails the config load, naming the kind, the key and the value). The missing boxes are bought ahead of the other kinds of the same tier, never ahead of a higher tier; of two kinds under their minimum the one with fewer live boxes goes first, then the one with the oldest waiting job. When the box count or the spend leaves a missing box no room, one box of the largest kind of its tier or below, idle at the end of its paid hour, is not renewed: never a busy box, never one inside its paid hour, never one its own kind's minimum needs. No cap moves, so a missing box the spend ceiling refuses waits, and no kind after it takes the money. The tick logs a `kind minimum` line naming the kind, its live boxes, its minimum and the boxes planned ahead, and a box given up says `NOT RENEWED` with the kind it makes room for. hstack sets 5 for `pool-cx23` (2026-12-23: 48 waiting jobs behind one box while every free place went to `shard`). `max_live` is optional, absent = no per-kind cap: an integer from 1 to `max_ephemeral` (anything else fails the config load, naming the kind, the key and the value). Once a kind has that many live boxes (booting, awaiting a config or running), the scaler creates none of it; the headroom it cannot take goes to the kinds after it in priority order, and the tick logs and records a `kind cap reached` (or `bites`) line naming the kind, its live boxes and its cap. Reusing a box does not change the count, and a kind already above its cap after a config change loses no box: it creates nothing until its boxes leave (hstack#4917; hstack itself caps `shard` at 14 of 16, so a merge gate of another kind always finds a box). `spend_reserve_boxes` is optional, absent = 0 = no reserve: an integer >= 0 whose cost at the kind's cheapest server type stays below `spend_ceiling_eur_per_day` / 24 (anything else fails the config load, naming the kind, the key and the value), and the reserves of all kinds together cost less than that ceiling too (a set that reaches it fails the config load, naming each kind and its cost). It is the spend twin of `max_live`: a NEW box of any other kind is refused once the projected hourly spend would pass the ceiling less `max(0, spend_reserve_boxes - live boxes of the kind) x its cheapest rung price`, and the tick logs a `spend reserve refuses` line naming the reserve in EUR, the reserving kind and its live boxes. The reserving kind itself spends up to the ceiling, less the other kinds' reserves. After a refusal only a kind still owed a reserve buys on, and the count headroom the refused kind leaves goes to it, so the reserving kind is served even when it comes later in priority order; a queued kind held back that way logs a `spend priority hold` line naming the kind, its waiting boxes and the refused kinds. The warm top-up buys new boxes and serves no queued job, so it respects every other kind's reserve, and after a queued kind is refused it buys only what the own reserve of a kind with `min_warm` still pays for, when that reserve always stands, and logs a `warm top-up held` line for the rest (hstack#5050); a running box's next billing hour and a reuse buy no box, so a reserve never cuts them (hstack#5045: a 43-shard batch spent the whole EUR 0.15/h ceiling and a light job waited 35 min). `spend_reserve_while_queued` is optional, absent = false: true keeps that reserve only while jobs of the kind wait, for at most the boxes they need, so with no job queued the other kinds may spend it all. Leave it false for a kind whose jobs arrive in the middle of another kind's batch: they need the money kept before they come. It is refused without a `spend_reserve_boxes` above 0 |

**Kinds.** One kind is one class of queued work and the box that serves it. A
consumer with one pool needs nothing: the default is one kind whose demand
label is `pool_label`. Several kinds share ONE count cap, spent in list order,
and must have disjoint label sets — the loader refuses a set where a box of one
kind would carry another kind's demand label, because GitHub would hand its
single job to the wrong work. `supply: throwaway` counts only scaler-minted
runners as that kind's supply (a fixed box that may also carry the label is
never subtracted from its deficit).

**No Mac carries a pool label** (operator decision 2026-11-29 ~18:00 Paris, DECIDED on
hstack#4715, comment 7259435607). The universal pool's `pool-*` labels (`pool-light`, `pool-cx23`, `pool-gate`,
`pool-guest`, `pool-review` and any later kind) are served by Linux boxes alone. `provision-runner-host.sh` refuses
a `pool-*` label on the macOS runner it registers, naming it, and the review-pool failover controller never moves
one onto the Mac fallbacks (its label stays a review label such as `fast-review`). A label removed through the
runner API comes back when the runner re-registers with it, so the refusal sits on the registration path.

**The light kind** (hstack#4715). Control and watchdog jobs (cancellers, purges, watchdogs) run for seconds and
need no Mac. In the universal pool they ask for `pool-light`, and each gets a whole throwaway box: cold-started,
reused inside the hour it already paid for, and under the same count cap and EUR/h ceiling as every other kind.
The entry is exactly:

```yaml
    - name: light
      demand_label: pool-light
      extra_jit_labels: []
      supply: throwaway
```

The loader refuses a kind named `light`, or one demanding `pool-light`, that differs from this entry in any field,
and it names each differing field. A fixed box never counts as the light kind's supply, and its box registers
exactly `self-hosted, Linux, X64, pool-light`. The label `pool-light` is reserved to that entry, compared
case-insensitively and checked first, whether `kinds` is declared or omitted (hstack#4921): the loader refuses it,
naming the setting and the label, in `pool_label` (the implicit `general` kind would count fixed boxes as its
supply), in another kind's `extra_jit_labels`, in a pool guest box's `labels` (a guest refuses work at 90 % disk,
so control jobs never go to guests) and in the pool's `dedicated_labels`. The entry is canonical and sets no
per-kind `min_warm` itself; the loader accepts a `min_warm` on it as on any kind (see `kinds` for the bounds).

**A deploy shard kind** (loseit-port f20bc). When a deploy's shard re-proof must not wait behind a scheduled run's
shard jobs (the reference consumer measured about 45 min on 2026-11-08), give those jobs their own demand label and
declare a kind for it BEFORE the shard kind, built from the same recipe so its walls stay comparable:

```yaml
    - name: deploy-shard
      demand_label: <shard label>-deploy
      extra_jit_labels: []
      supply: throwaway
      # profile: <the shard kind's profile, if it names one>
    - name: shard
      demand_label: <shard label>
      ...
```

The scaler then buys deploy boxes first under the same count cap and EUR/h ceiling, measures the deploy demand apart
from the scheduled shard demand, and keeps a deploy box past its billing edge only for deploy work. Only the
workflow side chooses the label: route the shard jobs of a deploy dispatch to it, and keep the scheduled run on the
shard label. Nothing changes until a kind is declared, and a declared kind with no job queued and no box of its own
changes no tick (an idle deploy box is still handed back at its billing edge). Kinds
stay isolated: a freed shard box never takes a deploy job (operator decision of 2026-11-28,
hstack#5288), where the reference consumer lets one register for it. Rejecting a slow box is the separate
`box_speed_gate` above.

**Profiles** (hstack#4121). A kind's box is built from the scaler's own recipe: the newest snapshot labelled
`<slug>-ci-golden=1`, created as `server_type`. A kind that names a `profile` is built from that profile
instead: the newest snapshot carrying its `image_selector` (one `key=value` label), created as its
`server_types` in order, in the scaler's location. The box carries the label `<slug>-ci-profile=<name>`. A box
counts as its kind's supply only when it was built from the recipe the kind names NOW, so moving a kind to
another profile never hands its work to a box that lacks the new recipe's tools. A profile whose snapshot
cannot be found fails its own kind's boxes for that tick; the other kinds are still created, and the tick
ends with that error. A render whose kinds name a profile is config version 2, which a scaler from before
profiles refuses instead of building that kind from its own snapshot; a render without one is unchanged.

## Lane routing: VPS first, the Mac as overflow

With `linux_runners.lane_routing` set, every tick also publishes one repository variable per lane. The variable
holds the JSON `runs-on` label list the lane should use right now. The scaler only reads what it already read
(runners, boxes, queued jobs); routing never creates a box.

```yaml
linux_runners:
  lane_routing:
    kill_switch_variable: DEMO_LANE_ROUTING_DISABLED   # set on the repo: every lane gets its Mac labels
    lanes:
      - name: quality
        variable: DEMO_RUNS_ON_QUALITY
        mac_labels: [self-hosted, macOS, ci]
        tiers:                                          # tried in order
          - {name: permanent, source: permanent, labels: [self-hosted, light-linux]}
          - {name: throwaway, source: throwaway, labels: [self-hosted, light-linux, ephemeral]}
```

Order per lane: an online, idle `permanent` runner carrying every label of the tier; then a `throwaway` box
(a server the scaler lists) whose runner is idle and whose `minute_of_billing_hour` is below
`billing_retain_minute`, i.e. inside the hour it already pays for; then the Mac labels.

**Slots, so a burst cannot pile onto one box.** `vars` resolve at queue time, so one "VPS is idle" flag would let
a burst of lanes queue onto a single 2-vCPU runner. Lanes are served in config order; each takes one idle runner
that no earlier lane and no already-queued job has taken. When the idle runners are used up, the remaining lanes
get their Mac labels. The first lane in the config therefore has the first claim. Only runners registered in the
repository the variables are written to count, and only its own queued jobs claim them: another pool member's idle
runner can never take this repository's lane (hstack#4689).

**Consumer pattern** (documented here, applied by each consumer to its own workflows):

```yaml
runs-on: ${{ fromJSON(vars.DEMO_RUNS_ON_QUALITY || '["self-hosted","macOS","ci"]') }}
```

An unset variable falls back to the Mac, so a lane works before the first tick and after a deletion. A variable
is at most one tick stale. Write the Mac labels in the fallback exactly as in `mac_labels`.

**Fail-safe.** An unreadable runner list, box list or queue, or unreadable repository variables, publishes the
Mac labels for every lane and logs `ROUTING FAIL-SAFE` (or `ROUTING ERROR`), naming the cause. It never spawns.
**Kill switch.** Any value of `kill_switch_variable` other than empty, `0`, `false`, `no` or `off` does the same.
**Writes.** A variable is written only when its value changed (one list call per tick, the writes only on change);
a failed write is logged as `ROUTING ERROR` naming the variable and repo, and never fails the tick. A dry run
writes nothing. The `gh` login on the scaler host needs permission to write repository variables.

## How one tick works

The systemd timer runs one tick every 60 seconds. A tick is stateless: every
decision derives from live listings, so two ticks converge.

1. **Lock.** A non-blocking `flock` held for the WHOLE tick, listings included
   (`~/.<slug>/`, override `<PREFIX>_HCLOUD_LOCK_FILE`). Every bound is computed
   from a listing read at the top of a tick, so two overlapping ticks would each
   provision up to the full headroom: the caps would double instead of compose.
   Under the lock the hourly ceiling is read again from the installed tick
   script, or from its settings (`hcloud_ci_scaler_ceiling_lock.py`): a tick
   started with another value, or one that cannot read it, exits 1 and says
   why, before it touches a box. The next tick uses the new value.
   A tick that finds the lock held does nothing and exits 0. `flock`, not a pid
   file, so a crashed tick cannot wedge the timer. `--dry-run` takes no lock.
2. **Token.** `HCLOUD_TOKEN`, else the file named by `<PREFIX>_HCLOUD_TOKEN_FILE`,
   which must be mode `0600`. A missing or wrong-mode file is a loud refusal
   naming the path and the `chmod`.
3. **Read** every server labelled `<slug>-ci-ephemeral`, every runner
   registered on the repo, and every queued job — from runs both `queued` AND
   `in_progress` (a run with one lane executing and another waiting is
   `in_progress`; reading queued runs alone misses most of the queue).
   An idle repository costs one run listing instead of five: after a full read
   that found no active run, the tick reads only the newest page of runs, and
   while that page is unchanged it reads no further. The record (`idle-*.json`
   in the state directory's `github-http-cache`) stands for under 5 minutes:
   the first tick from 5 minutes after the full read reads in full again. So a new run, or a re-run of a run on that
   page (the newest 100), is seen on the next tick as before; only a re-run of
   an older run can wait, until that tick. A missing or damaged record
   means a full read.
4. **Probe** every running box with a public IPv4 over SSH for its
   between-jobs phase (see [Box reuse](#box-reuse)). A failed probe is data,
   not an error: a booting box has no sshd yet.
5. **Reap** before creating, so the headroom is current:
   * `status=off` → finished (the box powered itself off: runner failure,
     failed wipe, or no next config within its wait limit). When a tick read
     the box's `exiting` phase, the delete line names the reason it gave
     (see *Exit reasons* under [Box reuse](#box-reuse)); otherwise it lists the three causes;
   * a readable `exiting` phase, with or without an idle registration, is kept
     (the box powers itself off once the scaler acknowledges its reason), and
     past `--grace-minutes` it is finished (its own power-off failed); a busy
     registration still keeps it. A held box (`held_runners`, whose member was
     skipped this tick) is judged by this rule too: the tick drops only its
     memory reading (`without_held_readings`), never its phase, and an
     `exiting` phase proves its runner loop has ended;
   * no ONLINE registration — the box's own phase decides:
     `awaiting-config` is kept until the retain minute (then billing-hour
     edge, even with demand queued); `cleanup-failed`, or `cleaning` past
     `--grace-minutes` → cleanup failed; `running` past the grace → never
     registered;
   * no ONLINE registration, no readable phase, after `--grace-minutes` →
     unreachable (the probe failed) or never registered (no IPv4);
   * registered, idle, at or past `--billing-retain-minute` of its billed hour →
     billing-hour edge — unless its OWN kind still has demand queued (reaping a
     box GitHub is about to assign buys a second hour to save the tail of the
     first). Another kind's demand never retains it.
   * a runner reported `busy` is NEVER reaped, even if its registration reads
     offline: that is a network blip, not a finished job.
6. **Measure**, per kind, over surviving boxes only:
   `deficit = queued − idle supply − booting boxes − awaiting boxes`.
   Subtracting booting boxes is what stops a one-job burst becoming
   `max_ephemeral` boxes over ten ticks.
   Idle and booting supply is matched per pool member (hstack#4689): GitHub
   hands a runner the jobs of the one repository it registered in, so an idle
   runner of member A never counts toward member B's job, a fixed runner listed
   by two members is one slot in each, and a booting box serves the member its
   listed registration is in (any member's while none is listed, none while it
   is held). The free-first grace holds a job only for a busy fixed runner of
   its own member. A job whose member was not read is matched to no runner, and
   the tick logs `job <name>: names no pool member`.
7. **Reuse** — hand each awaiting box of the kind one queued job's fresh
   single-job JIT config, most billed-hour time left first, before anything is
   bought. A box proven not to have received it is deleted and its job goes
   back into this tick's deficit. GitHub refuses to mint a name it still
   lists, so right after the reap, each awaiting box whose only registrations
   are OFFLINE leftovers of an earlier config has them released, through the
   reap's own release rule (a busy refusal, HTTP 422, is logged and the box
   reads busy; a passing failure of a box's first removal, for one box of the
   tick, is that box's failure: "Each box's failure is that box's" below names
   them; any other refusal fails the tick), and is reused in the same tick. A box whose leftover is not released (a held box, whose member was
   skipped this tick, or a refused release) is not counted as awaiting supply,
   so its kind's job buys a box instead of waiting for that box's billing edge
   (hstack#4688).
8. **Create**, one box per missing slot, bounded by the shared count cap and the
   spend ceiling, kinds in priority order. A kind with queued work and NO live
   box gets one box ahead of the other kinds of its tier (oldest waiting job
   first; a higher tier stays ahead), and when the caps leave that box no room,
   one box of the largest kind of its tier or below is not renewed at its
   billing edge. The light kind buys one box per 3 queued jobs, not one per
   job, unless a light job has waited 5 minutes. Each box gets ONE just-in-time
   single-job runner registration with `self-hosted, Linux, X64, <demand_label>`
   plus the kind's `extra_jit_labels` (default `ephemeral`), boots the newest
   snapshot labelled `<slug>-ci-golden=1`, and carries the server labels
   `<slug>-ci-ephemeral`, `<slug>-ci-created=<epoch>` and `<slug>-ci-kind`. Box
   names (`<slug>-eph-…`) are checked against live boxes and redrawn on a
   collision — the name is the only thing pairing a box with its registration.
   Placements follow the `--locations` × `--server-types` ladder: a single
   (location, type) pair is not a capacity plan when a type is out of stock.

The cloud-init (`scripts/lib/hcloud_ci_scaler_cloudinit.yaml.tmpl`) runs each
JIT job as `runner`, wipes the box between jobs, and powers it off when the
runner reports no job result, when the wipe fails, or when no next config
arrives. It enables the runner's native `ACTIONS_RUNNER_RETURN_JOB_RESULT_FOR_HOSTED`
mode on the native `bin/Runner.Listener` executable, whose exit code is then the
job's `TaskResult` + 100: 100 `Succeeded`, 101 `SucceededWithIssues`, 102
`Failed`, 103 `Canceled`, 104 `Skipped`, 105 `Abandoned`. Any of 100-104 is a
job that ran to a recorded result, red and cancelled jobs included: the box logs
`job result <name> (<rc>): reusing the box after cleanup`, wipes itself, and
takes its next config if the wipe passes, exactly as after a success. 105, an
ordinary process exit 0, the listener's own codes, an unsupported runner
version or any other code is a missing result and stops reuse (hstack#5276:
retiring a box after every red or cancelled job made the next job pay a fresh
billing hour, and all 18 self power-offs measured were 102 or 103). This follows the upstream
[runner result mode](https://github.com/actions/runner/blob/main/src/Runner.Listener/Runner.cs)
and [result encoding](https://github.com/actions/runner/blob/main/src/Runner.Common/Util/TaskResultUtil.cs).
The shell wrappers discard encoded job results, so the loop bypasses them.
Removal of the consumed JIT file is checked before another job can start.

## Box reuse

Hetzner bills a box per STARTED hour, so a three-minute job on a throwaway box
pays a whole hour. A box therefore serves many sequential jobs inside its
billed hour:

1. After each job with a recorded result (a red, cancelled or skipped one as
   much as a green one), the box kills every process of the `runner` user (and proves
   they are gone), removes every container and volume, prunes networks, and
   empties `_work` except the `_tool` / `_actions` caches. Each step's exit
   status is checked; any failure ends the box with the exit reason
   `cleanup-failed <step>` (see *Exit reasons* under [Box reuse](#box-reuse)).
2. It publishes `awaiting-config` and waits (one hour at most).
3. The scaler — which alone holds the GitHub token — mints a fresh SINGLE-job
   JIT config and pushes it over SSH. The box never holds a credential that can
   mint a registration, and only ever receives one config at a time.

**The channel, trusted both ways with nothing learned on first use.**

- The box accepts only the scaler's key, and only for a forced command
  (`restrict,command="/usr/local/bin/ci-ephemeral-handoff"`).
- That command can do a few things and no others. `state` prints `<phase> <epoch> <jobs>
  <available-mib>` (the box's `MemAvailable` in MiB; a box created before
  hstack#4682 prints the first three only). With no reading the fourth field is
  one token after `?` naming why: `?unreadable_meminfo`, `?no_MemAvailable`,
  `?awk_failed`, or the rejected value itself. The scaler names that token in
  the tick's failure summary and never retires a box on it. A box in the
  `exiting` phase adds its exit reason after the fourth field. `state` only
  reads. `ack-exit` drops the acknowledgement an exiting box holds its
  power-off for; it is refused (exit 4) unless the phase is `exiting`.
  `deliver <bytes>` accepts exactly that many bytes, and only while the box is
  awaiting with no config pending. `release` (hstack#4715) records the sha256
  of the config the box itself runs, and is refused (exit 4) otherwise;
  `release-cancel` withdraws it. While it is armed, `state` reports
  `releasing`, from the instant it was armed. `store` takes a config for the
  box's next job, and `tag` adds one checked release tag to its hstack mirror
  (see "The tag for machines that already run").

**Re-aiming an idle box at another pool member (hstack#4715).** A runner
registers in ONE member and is handed that member's jobs only. When a kind is
short of supply and an idle box of that kind listens for another member than
one of its queued jobs, the tick (`hcloud_ci_scaler_reaim.py`) arms `release`
on the box, then removes its registrations. Every unserved job counts here: the
limit of new boxes for a kind whose jobs share boxes (`light`) does not hold
back a box that is already paid for. The listener leaves with no job,
and because the release names that config, the box wipes and awaits a config
again instead of retiring; every other no-result exit still retires it. The box
counts as incoming capacity of no member until then (`releasing`, then
`cleaning`, both held through the grace), so no box is bought for the other
member's job. The re-feed window of the same tick hands it that job as soon as
it awaits a config, about 25 s after the release; if the window ends first, the
next tick's reuse does. A box that cannot
arm the release keeps its registration and is named in the tick's failures.
GitHub's refusal for a runner that has just taken a job keeps the box, and the
release is withdrawn. It reaches only boxes created from this cloud-init.

**Idle boxes listen for their member (hstack#4715).** Whatever `min_warm` is,
once a tick's creates are done, every idle box that is awaiting a config, clean,
of a configured kind, not under the memory floor and still before its retain
minute is handed a single-job JIT config with no job queued
(`hcloud_ci_scaler_listen.py`), so its runner listens and GitHub hands it the
next matching job with no tick in the path. A scaler serving one repository
registers it there. A pool registers it in the member whose job it last served,
read from the served ledger (`hcloud-ci-scaler.pool-served.json`, latest serve
under the box's name), through a mint AIMED at that member that claims no
queued job, so it is never recorded as a serve and never charged. A box with no
record, or whose last member is not read this tick, is not registered. A
refused aimed mint is logged and named in the tick's failures; nothing is
created. The registered box is supply for its own member only: a queued job of
another member re-aims it (above), never buys a box. Nothing is created, so it
costs EUR 0; with `min_warm` > 0 the warm floor's own pre-registration runs as
before.

**A box that turns ready after the tick read it is followed (hstack#5753).**
A tick reads every box once, near its start, so a box whose job ended seconds
later used to wait for the next tick (a consumer's retro, F42: ~80 % of the runner-hours
idle beside a queue were boxes up and waiting for their config). After the idle
boxes listen, still holding the tick lock, the tick re-probes the boxes it read
mid-job (`running` with a busy registration, or `cleaning`) every 5 s for
`--follow-seconds` (default 45, `0` turns it off), and hands each one that now
reads `awaiting-config` its config at once, exactly where the idle-box pass
would (`hcloud_ci_scaler_follow.py`). A box gets at most one config from this loop:
one handed a config, or whose delivery is uncertain, leaves the watch; a box the
tick already handed one, re-aimed or left awaiting is never watched. A box past
its retain minute or under the memory floor is left to the next tick. The loop
is off with `min_warm` > 0 and in a dry run. The tick summary lists the boxes it
served in `followed`.

**The next jobs wait on the box (`kinds[].next_jobs`).** A pass takes minutes on a loaded host, and a box used to
get one config per pass, after its job ended: measured 2026-12-24, 3.4 min (median) between two shards of 4.1 min,
beside 65 to 90 queued ones. A kind with `next_jobs: N` has up to N configs STORED on each busy box
(`hcloud_ci_scaler_next_jobs.py`), and the box starts the next one as soon as its job ended and its wipe passed.

- **Still one job per config, one job at a time.** The scaler mints each one; the box can mint none. They sit in a
  root-only directory in memory that a job cannot read. A failed wipe, an exit and a release drop them all.
- **GitHub sends no job to a stored config**: it assigns jobs to online runners only, and the runner connects when the
  box starts it. It is registered as `<box>-n<8 hex>`, because GitHub refuses two registrations under one name; that is
  the runner name its job shows. The scaler and the board read it as the box.
- **Which jobs.** After the creates, the queued jobs no box was found for: one config per busy box first, then a second
  one each. The re-feed loop does the same after each look that handed a config to a box (see below). The next pass
  counts each config a box says it holds, and can still start, as one claimed job, so it buys no box for it. A
  registration alone claims nothing: one that never landed or expired leaves its job in the demand.
- **Never into an unpaid hour.** A stored config expires at the box's retain minute. The box drops an expired one and
  awaits a config, and the tick decides on the next hour under the spend ceiling, as before.
- **Clean-up.** Each pass removes the registrations whose box is gone and those a readable box does not hold. GitHub
  drops an unused one by itself after a day. A removal GitHub refuses is in `handoff_failures` and fails the pass
  (exit 1); it is tried again at the next one.
- **Boxes created before this version** do not report what they hold, so they keep getting one config at a time. New
  boxes carry it in their cloud-init: no image rebuild is needed.
- **Memory floor.** `degraded_memory_floor_mib` is read when a box awaits a config, so a box with stored configs is
  judged at its retain minute at the latest.
- **How many.** Enough to last until the next pass: 2 for shards of minutes, up to 6 for jobs of seconds. A stored
  config serves ONE repository and can take any matching job there. If none is left when the box starts it, the
  box waits for a new one, or until a pass re-aims it. Re-aiming also drops its other stored configs: do not
  store more than a pass needs.
- To stop it, set `next_jobs: 0` and re-render: stored configs still run or expire within the hour. Do that an hour
  before going back to a scaler version without the key, which would not know the `-n` names.

The log says `next jobs: stored 9 config(s) on 7 box(es), for 41 queued job(s) with no box`; `--json` lists the boxes
under `stored`.

**The re-feed loop (qtp-reference-2026-12 row b30).** A job queued after the tick read the queue, or a box that
turned `awaiting-config` after its probe, waited for the next tick although the box was already paid for. In the
same post-create window (`--refeed-seconds`, default 45, `0` turns it off; the window is shared with
`--follow-seconds`, so the tick stays as long as the longer of the two, never the sum), the tick probes its
surviving boxes every 15 s and, only when one awaits a config at least a minute before its billing edge, reads
the queued jobs and the runners (two GitHub reads a pass, at most four a minute), runs its own allocation
(`plan.measure`, then `reuse_candidates`: kinds apart, the per-kind reusable limit, a still-listed previous
registration skips the box) and mints and delivers one single-job config per chosen box through the tick's own
delivery (`hcloud_ci_scaler_refeed.py`). Then it stores the configs of the jobs still with no box on the boxes at
work, those it just handed one included, by the rules of `next_jobs` above; a look that handed out nothing stores
nothing. Each stored config is one more GitHub call of that look, counted in `quota_refeed_calls_per_minute`. A box
on which a store failed gets no stored config until the next tick. The loop buys and deletes no box and raises no
cap: `max_ephemeral`, the
spend ceiling and every per-kind limit stay the tick's. A busy, cleaning or exiting box and a box near its billing
edge are never candidates. A failed read or feed
backs off exponentially (15 s x 2^failures, capped at 120 s), a delivery that provably did not land keeps the
box (the tick releases the unused registration), and an exhausted mint drops the box for the tick. The tick
summary lists the boxes it served in `refed` (they are also in `reused`: each took a queued job).
The two loops share ONE window: the follow loop runs a due re-feed pass between its own polls, so a box that stays
busy all window never starves the re-feed, and the window ends at once when no box is left to feed. Each box's retain deadline stays the one of the billing hour the tick read it in. A config that
provably did not land gives its queued job back at once, so another box can take it at the next pass. Its second
queue read keeps the tick's own: in a pool it is `PooledGithub.refresh_queued_jobs`, which keeps the tick's claims
and mint times (the served ledger and the charge record read them) and never offers a job a mint already took;
with no such read wired the loop stays off. A failed read is a handoff failure of the tick (its exit shows it),
and an unreadable probe is that box's failure, reported once per box per tick across both loops.

**A box is served as often as it comes back, for as long as there is work.** Most jobs end in under a minute, so a
box served early in the window used to stand idle until the next tick. A box handed a config, by the tick or by
either loop, is a candidate again once that config is proven spent: the box awaits a config, its own count of jobs
served moved since the hand-out, and its registration left GitHub's list. So a box is never handed a second config
while one is pending, and it awaits none before its stored ones are used up.
A box whose delivery is uncertain leaves the loop for the next tick. In a pool, and only when no loop goes on between
two ticks (`scaler_service.run_seconds: 0`, see below), the window also grows, slot by slot,
up to `--refeed-max-seconds` (default 180, `--refeed-seconds` or less = never) while the last queue read left jobs
a box of the loop could take: the rest of a tick serves no box, so 45 s of service left the pool idle most of the
time. Those jobs are handed out from that read for 120 s before the queue is read again, since a read of 14
members takes 20 to 40 s and no box is served meanwhile. An empty queue ends the window as before, with no further
read. The window never grows past the first retain deadline of a box this tick has not judged, so a tick always
judges a box before its paid hour ends (`hcloud_ci_scaler_refeed_window.py`).

**The loop goes on between two ticks (`hcloud_ci_scaler_feeder.py`).** From the end of its window to the next tick's
reading of the boxes, no box was served: a median of 44 s per tick on one busy pool, 38 % of the day. Now one process
runs tick after tick for `scaler_service.run_seconds` (default 900, `0` = one tick per process, as before), with the
pause the timer would have made between two ticks, and the last tick's loop goes on looking every 15 s meanwhile. It
stops once the next tick has listed the queue, and that tick lists the runners and reads the boxes only then, at least
10 s after the last hand-out. So the loop and a tick never decide at the same time. A scaler with no pool stops its
loop before that listing. Beside this loop the window of a tick keeps its `--refeed-seconds` and never grows: the loop
serves the boxes after it by the same rules, and only a tick buys a box or lets one listen in another repository. The
loop keeps every rule above, buys and deletes nothing, and asks the pace of GitHub's calls before each look (see [When
the GitHub quota runs out](#when-the-github-quota-runs-out)).

The process holds the tick lock from its first tick to its end; the lock file names its process, its parent and its
script, and a second scaler process ends at it. It ends after `run_seconds`, when a script of the scaler, its launchd
wrapper or its settings changed on disk, and after a tick or a loop that failed; the timer starts the next one. It
exits 1, naming the file, when it could not read one of those, or could not read or write its sign of life; a sign it
cannot read or write stops no loop, and a script it cannot read stops no first tick. After a failed loop it exits 1 too,
also when its last tick was blind (exit 3). A loop that does not stop within 180 s ends the process, which then holds the
lock until it is gone. A disk that hangs does not hold up its end either: a write of the sign, of what the loop minted
or of the lock's file gets 30 s, and one that is not over by then leaves the process with exit 1 and the lock until it is
gone. What the wrapper does before a tick (the login's token, the pool mirror's steps) happens once per process, so up to
`run_seconds` later than before. `--dry-run` and `--json` run one tick. The process writes the loop's sign of life to
`<state_dir>/hcloud-ci-scaler.feeder.json`, which check-platform's `ci_pool_feeder` row grades. A systemd timer needs
no change: a process's next tick starts 60 s after the last one started, or at once after a longer one; pass
`--run-seconds` in `<PREFIX>_HCLOUD_SCALER_ARGS` to change how long it runs.

**Each box's failure is that box's (hstack#5753).** Every JIT mint goes through
`hcloud_ci_scaler_box_jit.RetryingMints`: a passing failure (HTTP 500, 502, 503
or 504, a TLS handshake timeout or a failed TCP dial) is retried after 2 s, then 4 s, at most 3 failed attempts per runner name a tick
(an aimed mint is re-aimed before each retry, so it lands in the same member and
claims no job); a 409 or 422 for the name is not retried. Its last failure, a
failed or uncertain delivery, an unreadable probe, a release that could not
be armed and a passing failure of the removal of a box's first registration (for
one box of the tick) are each recorded against the box, one
`BOX FAILURE box=<name> stage=<mint|delivery|probe|release>: ...` line in the
log and in the summary's `box_failures`, and retried (by the follow loop, else
the next tick). They never stop the tick nor fail its exit. A failure common to
every box still does: a credential or quota refusal, an unreadable answer, a
second box whose registration GitHub could not remove in the same tick, or
4 failed mint attempts in one tick with none succeeding (`MintsFailingError`,
the API failing for every mint, so no retry storm runs on a sustained 5xx).

**Metrics (hstack#5753).** Every tick that ran appends one row to
`hcloud-ci-scaler.tick-metrics.jsonl` in the state dir, beside the served
ledger (`hcloud_ci_scaler_tick_metrics.py`): its outcome (`clean`,
`box_failures`, `fatal`, `blind`), its first fatal reason, how many box failures
and followed boxes it had, and its idle boxes at its reading by cause:
`waiting_for_config` (clean and awaiting a config), `no_job` (listening, no
queued job of its kind), `other` (listening beside a queued job of its kind,
or supplying nothing: a failed wipe, a held box not awaiting). check-platform's `ci_pool_idle_cause` row
reads it: idle runner-hours per hour by cause and fatal ticks per hour, over
the last hour and the last 24 hours. A tick that read its boxes also writes the
optional field `listing` (hstack#6293): the instant of the reading, the same
idle boxes by cause with their names (and the repository a listening one is
registered in), the queued job ids by kind, repository and run, and `fixed`: each permanent
runner online and idle beside a queued job it can take, with the longest-waiting one
(check-platform's `ci_fixed_runner_idle` row and its room notice read it). check-platform's
`ci_pool_idle_beside_queue` row and the retrospective sum each runner's own idle
time from it. The row stays version 1; a tick that could not read one queued
job's repository writes no `listing`.
- The scaler mints each box's ed25519 host key itself at create time. It pins
  the public half under the box name, then dials with
  `StrictHostKeyChecking=yes`. A JIT config is a bearer credential for a runner
  that receives CI secrets, so it is never pushed to whatever answers on an IP.

**Exit reasons.** The box journal is deleted with the box, so before a box
powers itself off it publishes why, as the phase `exiting <reason>`:
`runner-failed <rc>` (the runner reported no job result: 105 `Abandoned` or a
code outside 100-104, with no release armed for its config), `cleanup-failed
<step>` (the between-job wipe failed at that step), `no-config <seconds>` (no
next config within its wait limit), `disk-full <MiB>` (see *A full disk between
jobs*) or `fatal <what>` (a setup or bookkeeping
step failed). The box publishes that phase and removes its JIT config under
the handoff lock, so no delivery can land a config between the two. It then
holds the power-off until the scaler has stored the reason and called
`ack-exit`, for at most `CI_EPHEMERAL_EXIT_GRACE_SECONDS` (default 90 s: one
60 s tick plus margin). A box that cannot take the lock, publish the phase or
remove its JIT config powers off at once, so it never waits while holding the
credential. The scaler logs the reason and keeps it in
`<tick lock>.exit-reasons.json` until the box is no longer listed
(`hcloud_ci_scaler_exits.py`), so the later `finished` delete line names it,
and the summary carries it as `exit_reasons`. It acknowledges the exit only
once that file is written: a dry run, a failed write, or a caller with no
state file acknowledges nothing, and the box powers off at its grace. The
acknowledgements of one tick run at once, so one box timing out never delays
another's. One whose reply did not come back is a WARN in the tick log and in
`decisions`, not a handoff failure, and it says the receipt is unconfirmed: the
box may already be powering off, or may wait out its grace.
An `exiting` box is never handed a config, and a probe that fails once a box
has reported `exiting` is a WARN, not a handoff failure: the box is powering
off, and the next tick deletes it.

**A full disk between jobs.** The job-start hook refuses a job under
`linux_runners.disk_room.refuse_below_mib` ("Room before a job"). A refused job
is a failed job for the box, so without a check of its own the box would take
the next one and refuse it too. After each wipe the box therefore reads its
free disk under the same limit. Short of it, it runs `docker system prune -f`
(images without a name, build cache) and reads once more; still short, `docker
system prune -af`, which also removes the images its snapshot brought and the
next job pulls again. No job runs meanwhile. If that is not enough either, it
leaves with the reason `disk-full <MiB>`, and the tick replaces it like any box that left: only while jobs wait,
under the same caps. A disk that cannot be read never stops a job, and a limit
of 0 turns the check off. The tick's metrics row names the boxes that left so
(`disk_full`), and check-platform's `ci_pool_full_disk` warns.

**An image that is too full.** The same check runs before a box's FIRST job. A
box short of disk there takes no job and leaves with the reason
`disk-full <MiB> fresh`: only its image can be the cause. Each such box costs a
started hour, so once three of one kind, from one image, left so within an hour,
the scaler buys no more of that kind (`hcloud_ci_scaler_disk_stop.py`); its live
boxes go on, those of an older image too, and no cap changes. The stop ends by itself when the kind's newest
image is another one. To end it before that, run the command the tick's log and
the room notice print:

```bash
python3 <scripts>/hcloud_ci_scaler_disk_stop.py clear --state <tick lock>.disk-stop.json <kind>
```

`ci_pool_full_disk` fails, and one room notice goes out, only when jobs of a
stopped kind have waited for ten minutes. The image build refuses the cause: the
check box it boots from the new image must have the limit plus 3,072 MiB free
(check `disk_room_left`), else the image is never labelled.

**Delivery failures are loud, and the tick exits 1.**

- When the box PROVES the config did not land (it still awaits one, or its
  handoff refused the delivery with exit 4 `refused: phase is exiting`), the
  box is deleted (`delivery_failed`). Its job gets a new box in the same tick.
- When the config may have landed (a lost acknowledgement, an unreadable box,
  or a box that reads `exiting` after a delivery error that was not its own
  refusal),
  the box is KEPT and no replacement is bought. The next tick judges it by its
  registration and phase.
- A box that crosses the retain minute between the probe and its mint is
  reaped at the billing edge, and its job goes back to creates.

**Operator setup.** Box reuse needs the scaler's own key, mode `0600`, on the
control box:

```bash
ssh-keygen -t ed25519 -N '' -C hcloud-ci-scaler -f ~/.<slug>/hcloud-ci-scaler.ssh-key
```

You can move it with `<PREFIX>_HCLOUD_SSH_KEY_FILE`. Pinned host keys live in
`~/.<slug>/hcloud-ci-scaler.known_hosts` (`<PREFIX>_HCLOUD_KNOWN_HOSTS_FILE`).

The golden snapshot needs `sshd`, `docker` and `flock`. The box must be reachable
on port 22 from the control box. A box with no pinned key (created before reuse,
or by another scaler) is never reused: its probe fails by name and the usual
rules reap it.

## Free capacity first

A box bought for a job queued seconds ago usually steals a ten-second control
job a fixed box would have taken a minute later, and bills a whole hour for it
(donor audit: 11 of 13 jobs on bought boxes were under three minutes, and a
fixed box was free within 120 s of each). So a queued job is held back from a
create while it is younger than its kind's `free_first_grace_seconds` (120 for
the derived default kind, 0 in a declared kind) AND an online, busy, FIXED
runner can take it by labels — at most one held job per such runner. Past the
grace it gets a box exactly as before. A `throwaway` kind must keep the grace
at 0.

## A guest slot first

A pool job that asks for a permanent box's guest label (`linux_runners.pool`)
may be worth more on that box than on a bought one: a consumer's shard-wall
check counts only runs on the boxes its `wall_check.evidence_runner_prefix`
names. A box lends its guest only while all its dedicated listeners are idle,
though, so such a job can wait for hours. A kind with `guest_wait_seconds`
(hstack#3970) holds a create for that long, whatever runner is busy: the
guest dispatch runs earlier in each tick and takes the job the moment a box
idles. Past the wait the job gets a throwaway box like any other, inside the
same caps, and that run still counts for a deploy proof. A clean box already
awaiting its next config takes a waiting job at once: it is already paid.
Config load refuses a wait that no guest box could end.

**A disk ceiling (hstack#4121).** A box also refuses its guest slot while the filesystem of the guest's
home is 90 % used or more (`DISK_CEILING_PERCENT` in `ci_pool_guest.py`, the share rounded up). Above it a
guest competes with the owner for the last gigabytes, and the owner's own production image build already
refuses at 90 %. The box reports `disk_used_percent` and `disk_ceiling_percent` in its `status`, the scaler
admits no box over its ceiling, and the box refuses such a start itself under the same lock as its listener
check. A box whose program predates the ceiling reports no disk and is refused until it is reinstalled
(`install-ci-pool-guest.sh`), never read as free.

**The guest's own account, without docker (hstack#4121, operator 2026-11-11).** A guest job runs as
`ci-pool-guest`, never as `runner`, the dedicated listeners' user that owns the box owner's credentials. The
installer creates the account and refuses it in `docker`, `sudo`, `wheel`, `admin`, `root`, `adm` or `lxd`,
which are root on the box. A guest job that needs docker fails on a slot and belongs on a throwaway box. Each
guest job gets a fresh 0700 `HOME` inside the work directory it wipes, a private `/tmp`, and none of the last
job's runner logs, so one member's job leaves nothing the next one can read. A slot installed while the guest
ran as `runner` is removed and extracted again as the new account, never chowned.

**Several slots, and a pool-native box (hstack#4715, plan row P2).** A box may lend several slots at once:
`install-ci-pool-guest.sh --slots N` gives each its own unit, runner directory, staged credential and account
(slot 1 keeps the names above; slot k appends `-k`), so two members' concurrent jobs never share a uid.
`--cpu-per-slot` and `--memory-per-slot` size every slot. The box config names the same count (`slots: N` on
its `guest_boxes` entry, default 1); a box that reports another count is refused. A box with
`dedicated_runners: []` is pool-native: it runs no dedicated listener, gets no half-CPU cap from its owner,
and is refused if its probe ever reads a listener. Each tick hands such a box one job per free slot while a job
it can take waits. On a box a member owns, `--owner-account OWNER/NAME=ACCOUNT` records which repositories are
the owner's, but owner routing is OFF (hstack#4735, operator decision 2026-11-28: fail closed): the
repository a job's just-in-time config names is bytes the restricted ssh caller sends, so no job runs as the
owner's account until an owner-authorized approval of that exact config can be verified on the box. Every job
runs as the slot's guest account, and the start says so on stderr. The installer publishes the slot count, the
owner mapping and the unit properties last, under the guest's start lock, so a refused run changes none of them;
`--cpu-per-slot` and `--memory-per-slot` change only `CPUQuota` and `MemoryMax`.
A box installed without these flags answers exactly as before: one slot, one guest, one job per box.

**The review kind: a fixed box (hstack#4715, operator rulings of 2026-11-26).** A `guest_boxes` entry with
`role: review` is the pool's review box: pool-native, its guests labelled exactly `[self-hosted, pool-review]`,
`slots: N`. Agent Review jobs that ask for `pool-review` are served only there, one just-in-time runner per job,
started in a free slot as the account that holds the reviewer logins (`install-ci-pool-guest.sh
--review-account hstack-review`). No kind may carry `pool-review`, so the scaler never buys a throwaway box for a
review, and no other box may carry it, so the review box takes no other kind's work. The scaler hands the box's
guests only a job that asks for `pool-review` (`hcloud_ci_scaler_labels.can_take`), and refuses a settings file
whose kind carries it (hstack#5074). See
`docs/linux-ci-runners.md`, "Review box".

**Warm review slots.** A box's optional `warm_slots` (0 to `slots`; default every slot of a `role: review` box,
0 on a guest box, which may not set more) is how many of its free slots keep a registered, idle just-in-time
runner listening, so GitHub hands a queued review straight to it instead of waiting for the tick that sees the
job (hstack's review box measured a 44-119 s pick-up, median 79 s, on 2026-12-06). Each tick probes such a box,
demand or not: the reap keeps up to `warm_slots` idle online guests, the free slots left after the queued jobs
are served each get a runner minted with no job claimed, in the member of the box's latest served job (else the
pool's first member), and, on a box its probe read full, a queued job no idle guest of its own member can
still take deletes one idle guest so the next tick starts it; a box whose last free slot this tick's own starts took
was not read full, and loses none. A refused aimed mint, a refused start (its cleanup too), an unreadable served
ledger (no runner is started from it) or a delete refused for any cause but a busy runner, the reap's included, fails
the exit; the tick still serves the other boxes. An idle runner holds a slot, so the box never holds more idle
runners than free slots. No box is created; the published guest record leaves a warm box out (its master copy keeps it).
`hcloud_ci_scaler_pool_guest_warm.py`. Set `warm_slots: 0` to go back to the per-job mint.

## Honest spend

`--max-hourly-eur` is checked against EUR **billed in the trailing 60
minutes**: every billing-hour START of every live box AND of every box deleted
recently (read from the billing ledger), plus a fresh hour for the box about to
be created. A box deleted after three minutes still counts its hour. Every
delete is journaled in the ledger BEFORE it happens
(`<PREFIX>_HCLOUD_BILLING_LEDGER`); a malformed ledger row refuses the tick.

A box that is already gone when its delete is asked, as after a deletion by
hand, counts as deleted: one line says so and the tick goes on. Only the
provider's "Server not found" for that very server id counts; any other failed
delete still ends the tick.

## Before the first real tick

### 1. The golden snapshot

Build it from a box with a GitHub Actions runner unpacked at
`/opt/actions-runner`, owned by a `runner` user, and **unregistered**: stop and
disable its runner service and delete `.runner` and `.credentials*` before the
snapshot. A snapshot that still carries them boots clones that all try to be
the same registered runner.

```bash
hcloud server create-image --type snapshot \
  --description "<slug>-ci-golden-$(date -u +%Y-%m-%d)" \
  --label <slug>-ci-golden=1 <source-box>
```

The newest image carrying the label wins once the provider reads it `available`
(one still being created is passed over), so rebuild and re-label whenever the
runner version or the preinstalled tooling changes. Restart the source box's
runner afterwards.

Root's password is expired in the golden image. A box created from it with no
user data accepts the SSH key but runs no command (`Password change required
but no TTY available`, 2026-11-26). To work on a source box, create it with a
cloud-config whose only item lifts the expiry, and put the expiry back with
`chage -d 0 root` just before the shutdown, so the new snapshot keeps the
state of the image it came from:

```yaml
#cloud-config
runcmd:
  - chage -d <today, YYYY-MM-DD> root
```

A profile's snapshot is built the same way and labelled with the profile's `image_selector` instead
(for example `--label <slug>-ci-docker=1`). Check one box booted from it before the first kind names the
profile: its first job is the first test of its tools.

**A kind that serves guest-labelled demand needs the provisioned Python
toolcache in the image.** That is a kind whose `demand_label` a guest job also
asks for, such as `pool-guest-cx23`. Those jobs run the same guest steps as a
fixed guest box. A guest step that takes its interpreter from a provisioned
toolcache refuses to install one. hstack's do: they read it through the
repository variable `<PREFIX>_PYTHON_CACHE_ROOT`, set to the runner's
`/opt/actions-runner/_work/_tool`. The image must carry what
`provision-linux-ci-runner.d/30-toolcache.sh` gives a fixed box:
- the root-owned `linux_runners.provisioning.python_toolcache` tree;
- its ld.so entry;
- the `_work/_tool/Python/<version>/x64` link and `x64.complete` marker, owned by `runner`.

The box wipe keeps `_tool` between jobs. An image without it fails every such
job in its first step: 8 of 8 on 2026-11-06, hstack#4000.

To build one:
1. Start the source box from the current golden image.
2. Run that stage's `TOOLCACHE_INSTALL` script as root, with the version, release, slug, runner user and
   `/opt/actions-runner`.
3. Check a box booted from the new snapshot before moving the label: the marker,
   and a scrubbed-environment `python3` and `venv` as `runner`.

### A verified hstack mirror (hstack#4711; not live yet)

A consumer's `managed-drift-guard` renders the exact hstack tag its PR pins. On the Mac it reads the
runner host's trusted checkout. A fresh pool box has none, and hstack is private, so the guard failed
there (2026-11-26, a same-version re-render: `failed to clone trusted <owner>/hstack exact tag v0.15.12`).
`scripts/hstack_pool_mirror.py` puts a verified copy of hstack's published tags in the image instead of
a credential. The guard already reads it through `HSTACK_TRUSTED_SOURCE`.

1. On the scaler host, from its trusted checkout (the one release tags are fetched into):
   `python3 scripts/hstack_pool_mirror.py build --source <trusted checkout> --out <dir>`.
   It writes `hstack-tags.bundle` and `hstack-tags.manifest.json`: each tag's object and commit as that
   checkout knows them.
2. Copy both files to the snapshot's source box, with `scripts/hstack_pool_mirror.py` and the two modules
   it imports beside it, `hstack_pool_mirror_fs.py` and `hstack_pool_mirror_trust.py`. `install` reads the
   runner's `.env` and refuses a missing one. A golden image whose runner was never configured has none
   (2026-11-26), so first create an empty one owned by `runner`:
   `install -o runner -g runner -m 0644 /dev/null /opt/actions-runner/.env`. Then run as root:
   `python3 scripts/hstack_pool_mirror.py install --bundle-dir <dir> --dest /opt/hstack-mirror --runner-env /opt/actions-runner/.env`.
   It refuses unless the bundle's digest, refs and commits are the manifest's and `git fsck` passes. It then
   installs a root-owned checkout with no remote, adds both `/opt/hstack-mirror` and `/opt/hstack-mirror/.git`
   to `safe.directory` in `/etc/gitconfig`, and sets `HSTACK_TRUSTED_SOURCE=/opt/hstack-mirror` in the
   runner's `.env`. Both entries are needed: git 2.43 checks the `.git` path when `runner` fetches from the
   mirror, and an install that wrote only the first left the drift guard failing with `fatal: detected
   dubious ownership in repository at '/opt/hstack-mirror/.git'` (2026-11-27, hstack#4711 row 3). A
   reinstall over a config that holds only the first entry adds the second.
   Root never follows a path the runner account could plant (hstack#5054): it works in a private
   directory under the mirror's parent (refused unless only root can write it and every directory above
   it, each checked before anything is created beneath it), opens the bundle and the manifest with no
   link followed in their paths, reads the bundle once into that directory, never past the manifest's
   byte count, and gives git only that copy, sets every mode explicitly, rewrites the `.env` through
   descriptors that follow no link in its path (the new file is written in a private directory under
   the mirror's parent and renamed in, so the runner's directory must be on the same filesystem),
   checks the `.env` and the git config before the first change (the git config must be a regular
   file, never a link, owned by root and closed to group and other writes, in a directory only root can
   write; hstack#5073), takes the mirror's install lock, replaces a previous mirror with one atomic
   `renameat2(RENAME_EXCHANGE)`, so the mirror path is never missing, and only then adds the missing
   `safe.directory` entries, so git trusts the mirror just published and never the one it replaced. If
   a write fails, or git cannot even start, a second exchange puts the previous mirror back
   (hstack#5071, hstack#5072). An entry written before the failed one stays in the config: it names the
   same mirror path, under a parent only root can write, and the next install adds only the entry still
   missing. If that restore fails too, the error names the private work directory
   that still holds the previous mirror, which is kept: move it back by hand, or remove it. The
   install lock (`.<mirror name>.install.lock` beside the mirror, an `flock` held from the build to the
   final verify) refuses a second install of the same mirror at once, naming the lock file, so
   two installs never roll back or delete each other's mirror (hstack#5073). The lock is mode 0600
   whatever the umask, and a `--runner-env` that resolves to the lock, into the mirror or into a work
   directory is refused before any change.
3. Check a box booted from the new snapshot before moving the label:
   `python3 scripts/hstack_pool_mirror.py verify --dest /opt/hstack-mirror --require-tag v<newest release>`.
   It also runs `git fsck --strict` on the mirror and refuses any output it prints, on either stream, so
   a malformed ref that `for-each-ref` skips or a missing object is refused. It refuses a system git config
   lacking either `safe.directory` entry, naming the entry and the file (`/etc/gitconfig`; `--git-config`
   names another). Then, as root on the same box, run the drift guard's own read of the mirror as
   `runner` (what `materialize_local_source` in `check_managed_drift.sh` runs). It must pass before the
   label moves, because it is the one check that reads the mirror as the account the jobs run as:

   ```bash
   if (
     commit=$(git -C /opt/hstack-mirror rev-parse --verify "refs/tags/v<newest release>^{commit}") || exit
     probe=$(runuser -u runner -- mktemp -d) || exit
     if runuser -u runner -- git init --quiet "$probe" &&
        runuser -u runner -- git -C "$probe" fetch --depth=1 /opt/hstack-mirror "$commit"; then rc=0; else rc=$?; fi
     rm -rf "$probe" || { echo "probe cleanup failed: cannot remove $probe" >&2; [ "$rc" -ne 0 ] || rc=1; }
     exit "$rc"
   ); then echo "probe passed"; else echo "probe failed: $?"; fi
   ```

   The subshell returns the probe's status: the fetch's, or 1 when only the cleanup failed. Its `exit` ends
   only the subshell, and the `if` inside it runs the cleanup whatever the fetch returns. A bare `( ... )`
   whose status is not 0 still ends an enclosing shell that runs under `set -e`, before that status can be
   read. The outer `if ( ... ); then ...; else ...; fi` keeps that shell running and prints the status.

   On 2026-11-27 this fetch failed with `fatal: detected dubious ownership` on an image that `verify` had
   passed, before `install` wrote the `.git` entry and `verify` checked for it.

A tag released after the snapshot is not in the mirror of a machine built from it. The guard then fails loudly,
naming the tag (`lacks exact tag v<X>`), and the mirror has no remote to fetch it from. Rebuild the snapshot at each
release; with `linux_runners.pool_mirror.enabled` on, running machines get the tag as below. Refresh the
permanent review box's copy from the same stage (`install-review-box.sh mirror`,
`docs/linux-ci-runners.md`, "The trusted hstack source"; hstack#5473). No credential reaches the box: the bundle is source code only.

**The tag for machines that already run (`scripts/hstack_pool_mirror_fleet.py`).** A machine keeps taking jobs for up to
its paid hour, or longer, after a new image came into use, and it keeps the mirror of its own image: on 2026-12-27 a
drift guard failed for v0.15.105 twelve minutes after the image with that tag came into use, on a machine made before
it. So once an image is in use, its tag is sent to the machines of an older image, and only to them. When a machine is
replaced does not change.

- **When.** `launch` runs once per scaler process, before its first tick, and after an image build that ended well. It
  starts `run` in a session of its own, unless the record says that nothing is left to do: no tick waits for a transfer.
- **What is sent.** A git bundle of the new tag without what the machine's own tag holds: 1.5 MB for one release, 7.2 MB
  for four, never the 106 MB of every tag. More than 16 MiB is not sent.
- **What the machine checks.** The `tag` verb of its handoff command takes `<bytes> <object> <commit> <tag>`, where the
  object and commit come from the manifest the image in use was built with. It wants the exact byte count, git's own
  bundle check, that object and that commit, and every object the tag needs, all in a folder beside the mirror. Then the
  objects are renamed into the mirror, and the one ref is written last: a job that reads the mirror meanwhile sees no tag
  or the whole one, and a refused transfer leaves the mirror as it was. The verb gives the handoff lock back before the
  transfer, so a probe or a delivery never waits for it; a second transfer at the same time is refused.
  `hstack_pool_mirror.py verify` checks an image: it refuses a mirror that got a tag this way, which its stamp lacks.
- **What it may cost.** Four sends at a time, 120 s each, three per machine and tag, 30 s apart. No send starts after
  15 min, and what is left of a run 3 min later is ended with its calls. A machine made before this verb existed, one
  whose image names no release, and one more than 16 MiB behind are left alone at once. Each failure is one line with the
  machine and the reason in `~/.<slug>/hstack-fleet-mirror.log`; the machine works on as before.
- **What a release can ask.** `~/.<slug>/hstack-fleet-mirror.json` says which older machine has which tag; one that is
  gone leaves it at the next listing. `python3 scripts/hstack_pool_mirror_fleet.py check --tag v<X>` lists the machines
  anew, changes nothing, and exits 0 when each older one has the tag, 1 when one lacks it (named, with the reason), 2
  when it cannot tell. With `--wait-seconds <n>` it asks again every 15 s, also while that image is still being built,
  and exits 3 when the time is over, naming what is missing, so that the caller goes on. A last provider read may add
  60 s.

**Staging each release (`linux_runners.pool_mirror`, off by default).** Step 1 runs by itself once the knob
is on:

```yaml
linux_runners:
  scaler_service: {enabled: true, gh_login: <login>}  # required: the stage step runs in this tick
  pool_mirror:
    enabled: false   # the default; true stages the newest release tag for the next pool snapshot
```

Off, nothing renders differently: no `pool_mirror` key in `scripts/lib/hcloud_ci_scaler_config.json`, none in
the board's config, no stage step in `scripts/hcloud-ci-scaler-tick.sh`. Run by hand,
`python3 scripts/hstack_pool_mirror_stage.py tick` then logs one line saying the knob is off, and writes nothing.

On, the launchd scaler tick runs `hstack_pool_mirror_stage.py tick` before each scaler tick. It finds the
trusted checkout the way `release-tag.sh --push` delivers tags to it (`HSTACK_TRUSTED_SOURCE`, else
`$HSTACK_MANAGED_ROOT/repos/hstack`, else `~/.hstack/repos/hstack`; `--source` overrides) and reads its newest
`v*` tag. When no stage carries that tag, it runs step 1 into `~/.<slug>/hstack-pool-mirror/<tag>.partial`,
checks that the manifest's newest tag and commit are the checkout's, and renames the directory to `<tag>`. A
tag already staged is checked and never rebuilt. Each tick rewrites the stamp `~/.<slug>/hstack-pool-mirror.json`:
`newest_tag` and `newest_commit` (the checkout's), `staged` (the tag, and the directory step 2 copies from),
and `image` (the tag the pool image carries, `null` until recorded). Stages other than the newest and the
image's are removed. A failed stage is logged with the object it names, and the scaler tick runs anyway.
Hardening (hstack#5077): an existing stage is approved only when its bundle has the size and sha256 its
manifest records; a refused attempt at the newest tag is written into the stamp's `failed_attempt` (tag, UTC
time, error) before the refusal, keeping the last good `staged` and `image`; a malformed `image` record
refuses the tick before it rewrites the stamp or prunes a stage; a second writer is refused at once, naming
`~/.<slug>/hstack-pool-mirror.lock`; and each git call (60 s) and the builder (600 s) has a timeout, named
in the refusal, with no retry. Each runs in its own session, and a timeout kills its whole process group, so
no child keeps writing into a `.partial` stage. A filesystem error mid-build or mid-check is recorded as a
failed attempt too. A stamp with no `image` key means the pool image's tag is unknown: the tick prunes no
stage and keeps the key absent, and `ci_pool_mirror_tag` FAILs saying so (hstack#5079).

After a snapshot built from `staged.dir` is live (steps 2 and 3, then the label: the operator's step), record
it with `python3 scripts/hstack_pool_mirror_stage.py record-image --tag v<X> --snapshot <id>`. check-platform's
`ci_pool_mirror_tag` row FAILs while `image.tag` is not `newest_tag`, naming both.

**Building the image on the scaler host (`linux_runners.pool_mirror.build_image`, off by default).** Steps 2
and 3 and the label were run by hand at each release until the operator ruled, on 2026-11-27, that the scaler
host automates them (hstack#4711 row 5). `scripts/hstack_pool_mirror_image.py build --tag v<X>` is that
step, in three PRs: the first shipped the command and the knob, the second wires it into the scaler tick after
a new stage and grades it on the board (below, "When the tick runs it"), the last turns the knob on for the live
scaler.

```yaml
linux_runners:
  pool_mirror:
    enabled: true        # required: the builder consumes the stage the tick writes
    build_image: false   # the default; true lets the scaler host build, check and label the pool image
    keep_snapshots: 3    # the default; the pool mirror snapshots a successful build keeps (an integer >= 1)
    warm_script: scripts/<name>.sh  # default: none; fills the jobs' caches in the image ("Warm caches" below)
```

Off, the command refuses, naming the knob, and the render is the one `enabled` alone gives. On, `build` does
what the row-3 build did, in the same order, from the scaler's own rendered config and credentials:

1. It checks the tag's stage (`~/.<slug>/hstack-pool-mirror/<tag>/`, or `--stage-dir`) against its manifest.
2. It creates a source box from the current golden snapshot (the newest carrying `<slug>-ci-golden=1`), on
   the scaler's first location and server type, with the scaler's `HetznerCli` and token (`hcloud` reads the
   token from its environment; it is never on a command line or in a log). The box gets a host key the scaler
   mints and pins under the box's name before the create (`SshBoxChannel.prepare`), and a cloud-config of
   three things: that host key, the scaler's public key in `/etc/ssh/<slug>-pool-image-build-authorized-keys`
   for a full root shell (an sshd drop-in reads it; the scaler's own boxes trust the key only for the forced
   handoff command), and `chage -d <today> root`, because the golden image's root password is expired and
   PAM otherwise refuses every ssh command. No JIT config: the box registers no runner.
3. Over ssh as root: the installer and its two modules, the bundle and the manifest are copied under `/root`;
   an empty `/opt/actions-runner/.env` owned by `runner` is created when there is none; Ubuntu's security updates are
   installed and its update timers masked (below); `install` (the mirror,
   the pinned `gh`, then the browser libraries below) and `verify --require-tag v<X>` run, then `warm_script` when one
   is set ("Warm caches" below). Then the cleanup: any `actions.runner*` unit disabled, `.runner` and
   `.credentials*` removed, the work directory and the two SSH files removed, `chage -d 0 root`, and the box's
   own identity removed: its SSH host keys (`/etc/ssh/ssh_host_*`), the cloud-init cache of its user data
   (`/var/lib/cloud/instance` and everything under `/var/lib/cloud/instances/`, which hold the host private
   key and the builder's key) and cloud-init's two logs, each file overwritten (`shred -u`) before it goes, as
   a block-level snapshot would otherwise copy its bytes. Each of those is proven, every listing's own exit
   status counting, before the box is shut down and snapshotted, unlabelled, as
   `<slug>-ci-golden-<date>-hstack-mirror-v<X>`. The snapshot carries no host key, as a stock Ubuntu cloud
   image carries none: a box booted from it is a new cloud-init instance, whose per-instance `ssh` module
   writes the host key its own cloud-config carries (the scaler's boxes and the check box both pass one) or
   generates one, before sshd starts.
4. A check box boots from the new snapshot, with the same cloud-config, and runs every check of
   `scripts/hstack_pool_mirror_image_checks.py`: `verify --require-tag`, both `safe.directory` entries,
   `HSTACK_TRUSTED_SOURCE` in the `.env`, no `.runner` or `.credentials*`, no runner unit, the toolcache
   marker, `import venv` as `runner` through the toolcache and the system interpreter, the drift guard's
   own fetch replayed as `runner` (the check that failed the first row-3 build after `verify` had passed),
   `browser_renders` and `update_timers_off` (below), and
   `host_key_not_the_build_box`: the box has a host key, none is the source box's, and the source box's key is
   in no file under `/etc/ssh` or `/var/lib/cloud`. Every status is captured before anything is cleaned up; a
   check whose ssh call returned no status (a timeout) is recorded under its name, and the others still run.
5. Only when every check exits 0: `hcloud image add-label <id> <slug>-ci-golden=1`, then
   `hstack_pool_mirror_stage.py record-image`. The scaler boots from the newest labelled snapshot; the previous
   one keeps its label as the rollback (`hcloud image remove-label <new id> <slug>-ci-golden`).
6. Then the pruner (`scripts/hstack_pool_mirror_image_prune.py`, `keep_snapshots`, default 3). The v0.15.41 build
   failed with `image limit exceeded` on 2026-12-08: the project held 30 snapshots, 21 of them superseded pool
   images, one per release, and nothing deleted them (the operator ruled that day: delete them and keep the
   newest 3 automatically). After a LABELLED build the builder deletes the pool mirror snapshots of this slug
   beyond the newest `keep_snapshots`. A snapshot is the builder's only when its description is exactly
   `<slug>-ci-golden-<date>-hstack-mirror-v<X>` AND it carries the pool's golden label, never by description
   alone. Kept: the newest `keep_snapshots` of them, the one just built, the newest snapshot of all that
   carries the golden label (what the scaler boots), and any snapshot a server of the project runs from. Base
   goldens and other repositories' goldens are never touched. The unlabelled snapshot of a FAILED build is also
   deleted by the next success, but only when this builder's own record names it (`snapshot` of a failed record,
   carried in `leftover_snapshots` across further failures). Each deletion is journaled as
   `pruned: [{id, description, created, reason, status}]` in `~/.<slug>/hstack-pool-mirror-image.json` and in the
   log; a deletion or a listing that fails is journaled and logged, never fails the build, and leaves a recorded
   leftover named for the next build.
   `python3 scripts/hstack_pool_mirror_image_prune.py [--dry-run]` runs the same step by hand on the scaler host:
   the dry run prints what would be deleted and deletes nothing. A run that is not dry holds the build lock
   (`hstack-pool-mirror-build.lock`; it is refused while a build holds it) and appends its deletions to the build
   record's `pruned`, with the leftovers still to delete, or, with no build record, to
   `~/.<slug>/hstack-pool-mirror-image-prune.json`.

**Security updates.** Ubuntu installs its security updates by itself, within the hour that follows a boot. On a pool
box that is during the jobs: measured on 2026-12-24, 23 minutes for some 208 packages, and the memory left between
two jobs fell from 3279-3383 to 2958 MiB, then came back. The scaler deletes a box whose memory stays low, and it
deleted 13 healthy ones that morning. So the image carries the updates, and its boxes install none.
`scripts/hstack_pool_mirror_image_updates.py` holds the step and its check. The step, before `install`, masks
`apt-daily.timer` and `apt-daily-upgrade.timer`, waits for a run that has already started, refreshes the lists and
runs `unattended-upgrade`, Ubuntu's own tool; the build's log says how many updates were pending and names what still
is. It has its own bound of 25 min, for the first build, which installs months of updates. The check
`update_timers_off` refuses an image on which one of the two timers can still start, and names it. A box is
therefore as current as its image: the pool image is rebuilt at every hstack release, and a pool that is not rebuilt
gets no security update. Only the pool image is concerned: permanent servers keep Ubuntu's own updates.

**Room before a job.** A box of the pool has no root janitor, and nothing is installed on it after it boots. So the
image carries the job-start hook and its clean-up, in `/usr/local/lib/ci-disk-room`, and the runner's `.env` names
the hook. `scripts/hstack_pool_mirror_image_room.py` holds the install, the last part of the `install` step, and the
check `disk_room_hook`, which runs the hook on the check box and refuses an image whose hook cannot judge its disk. A
runner takes one hook: an image whose `.env` already names another one is refused, unless
`linux_runners.disk_room.next_hook` names it. That file must be on the image, readable by the job's account and
not a link to this hook, or the check refuses the image: each job would be refused. What the hook does and its settings: "Room before a job" in
`docs/linux-ci-runners.md`.

**Warm caches.** A CI job can keep a virtualenv or a checker's cache under the runner's home for the next job of its
box, and the first job of each new box still builds them all. In hstack's own `quality` job that was 10 of 90 jobs on
2026-12-27, at 155 s in the median instead of 93. `warm_script` names a script of the mirrored tag that fills those
stores. `scripts/hstack_pool_mirror_image_warm.py` runs it on the source box after `verify`: it checks the tag out
from the mirror at the path where a job of the scaler's `repo` finds its workspace, because a store may be keyed on
that path, and starts the script there as `runner`, in a transient systemd unit with `HOME`, `GITHUB_WORKSPACE`,
`RUNNER_WORKSPACE` and `RUNNER_TOOL_CACHE` set as in a job. The unit ends after 10 min at most, with every process
the script left behind, and the checkout is removed. A warm-up only saves time, so it never fails a build: its exit
status is `warm_caches` in the build's record, and a failure is a `WARNING` line with its whole output in the build's
log. The script comes from hstack's tag, so the setting serves a pool that runs hstack's own jobs. hstack's script also
puts a Node 20 and a Node 24 build into the runner's tool cache, where `actions/setup-node` finds them (`ci_node.version`), for the repositories of the
pool with a frontend, and one uv beside it, with which the `quality` job of the other repositories builds its virtualenv
(`scripts/ci-uv-toolcache.sh`; a box without it uses pip). A script should empty its stores first: each image is built
from the previous one. Without the setting the builder runs nothing, and the rendered configuration does not change; the
file `hstack_pool_mirror_image_warm.py` is rendered in any case, because the builder imports it.

**Browser libraries.** A job has no root, so it can download a headless Chromium but not the shared libraries
it links: on 2026-12-23, 13 were missing and Playwright's browser did not start. The image carries them.
`scripts/hstack_pool_mirror_image_browser.py` holds the package list and its two commands. The install, in the
`install` step just before the room files, refreshes the apt lists, installs the packages, removes the downloaded archives
and asks dpkg that each package is installed; on an image that has them all it does nothing. The check
`browser_renders` downloads a pinned `chrome-headless-shell` on the check box, compares its sha256 before
unpacking it, starts it as `runner` and compares the page it rendered; when it does not start, the refusal
names the missing libraries. The browser itself is not in the image: each repository brings its own. The
packages add 199 MB to the image, most of it the LLVM that Ubuntu's `libgbm1` depends on. To add a library,
add its package to `BROWSER_PACKAGES`; the next build installs it.

Both boxes are deleted whatever happens, by the server id their create returned, and their pinned host keys
forgotten. Each box name ends in the build's random run id, also in the box's `<slug>-pool-mirror-run` label,
so two builds started in the same second never share a name; a box whose create failed is looked up under
that label and deleted by id when the provider lists it after all. It is listed up to 6 times, 10 s apart,
since the provider may still be creating it; a lookup that fails, or a box still not listed after the last one,
is recorded as `box <name> may still exist: ...`, never read as an absent box. A failure before the label (the
stage, a box, the snapshot, any check) leaves the new snapshot unlabelled for a look and the label where it is.
A failure after it, `record-image` (a launch error, or a stage whose manifest changed since the build checked
it) or a box that was not deleted, leaves the new snapshot LABELLED, so the scaler boots from it; if it must
not, run this on the scaler host, from any directory, with the scaler's token in `HCLOUD_TOKEN`, after
replacing `SNAPSHOT_ID` with the new snapshot the record names and `SLUG` with the pool's slug:

```bash
hcloud image remove-label SNAPSHOT_ID SLUG-ci-golden
```

Every failure names its step and the object (the box, the snapshot, the check), and is
written to `~/.<slug>/hstack-pool-mirror-image.json` with every captured status: the tag, the run id, the
golden snapshot it started from, the new snapshot, each box's server id, each check's exit status (or why its
ssh call returned none), the outcome, the failed step and any cleanup that did not happen. `record-image`
gets the build's `--stage-dir` and `--expected-manifest-sha256`, so the stamp names the manifest the build
checked and uploaded, and a stage swapped since is refused. The pruning of snapshots older than the label's previous holder is not built yet.

**When the tick runs it.** With `build_image` on, `scripts/hcloud-ci-scaler-tick.sh` runs
`python3 scripts/hstack_pool_mirror_build.py launch` right after the stage step; off, that step is not rendered
and the tick is byte for byte the one `enabled` alone gives. `launch` reads the stamp and the build record. It
starts a build when the stamp's `staged` tag is not the tag its `image` carries, no build holds
`~/.<slug>/hstack-pool-mirror-build.lock`, and the record names no attempt at that tag yet. Otherwise it logs one
line saying why nothing starts (nothing staged, the image already carries the tag, the image's tag unknown, the
build already ran, the lock held). The build runs as `hstack_pool_mirror_build.py run --tag <staged>` in its own
session, so the tick goes on to the scaler without waiting, and launchd does not end it with the tick. `run` takes
the lock (a second run is refused at once, never queued), writes the record with outcome `running`, and runs
`build` with a hard timeout of 45 min. Past it, the builder's process group gets SIGINT, so its `finally` still
deletes both boxes, then SIGKILL 5 min later. When the builder could not write its own record (the timeout, or a
refusal before its build started), `run` writes it as failed, with step `timeout` or `builder` and the error.
After a build that ended well, `run` starts the send of the tag to the machines that already run.

- **Where it logs.** The launch's one line goes to the scaler tick's launchd log
  (`hstack-pool-mirror-build: ...`; a failed launch adds `the hstack pool image build launch failed`, and the
  scaler tick runs anyway). The build's own lines, the builder's included, are appended to
  `~/.<slug>/hstack-pool-mirror-build.log`, one line per outcome (`built the pool image for v<X>`, or
  `REFUSED:` with the step and the error).
- **One automatic attempt per tag.** A failed, timed-out or interrupted build is not retried by the tick. Fix
  what the record names, then rerun it by hand from the linux-runners scripts directory on the scaler host:
  `python3 hstack_pool_mirror_image.py build --tag v<X>`.
- **On the board.** With the knob on, the board config also carries `pool_mirror_image_record`, and
  `ci_pool_mirror_tag` reads it while the pool image does not carry the newest tag and the record is about that
  tag. A `failed` record grades FAIL. The value names the step and the error, and the action is to fix them and
  rerun the build command above. A `running` record grades WARN until 50 min after its start (the timeout plus the
  grace), and FAIL past that, because the build was killed or the host restarted.

### 2. The Hetzner token

Console → your project → **Security** → **API tokens**, permission **Read &
Write** (creating and deleting servers both need write). Store it in the env
file the installer writes (below), or in a `0600` file named by
`<PREFIX>_HCLOUD_TOKEN_FILE`.

### 3. Project limits

A Hetzner project has a **server limit** (10 by default) and a **Primary IP
limit**. The fixed fleet already uses part of both. Boxes are created
`--without-ipv6` (GitHub is IPv4-only), costing one Primary IP each. Ask
Hetzner to raise the limits, or keep `max_ephemeral` below the free headroom;
a limit refusal shows up as an exhausted ladder naming every rung tried.

## Installing the timer

Run it on ONE Linux control box that is not itself carrying the pool's CI
workload — the scaler must not compete for the capacity it adds, and two
timers would each serve the same queue and double-create.

```bash
sudo bash scripts/install-hcloud-ci-scaler-systemd.sh install
sudo bash scripts/install-hcloud-ci-scaler-systemd.sh status
sudo bash scripts/install-hcloud-ci-scaler-systemd.sh uninstall
```

It writes `<slug>-hcloud-ci-scaler.service` (one tick) and its `.timer`, plus
a template `/etc/<slug>/hcloud-ci-scaler.env` at mode `0600` that it NEVER
overwrites. Fill in `GH_TOKEN` (Actions read + runner administration) and
`HCLOUD_TOKEN` (or `<PREFIX>_HCLOUD_TOKEN_FILE`); extra flags go in
`<PREFIX>_HCLOUD_SCALER_ARGS`.

## Persistent timer on macOS

Enable `linux_runners.scaler_service` before rendering the `linux-runners` group:

```yaml
scaler_service:
  enabled: true
  gh_login: your-github-account
  interval_seconds: 60
  run_seconds: 900  # optional; 0 = one tick per start, and no box is fed between two ticks
```

Install from a stable checkout or rendered directory that will survive the session:

```bash
export <PREFIX>_HCLOUD_TOKEN_FILE=/absolute/path/to/provider-token
bash scripts/install-hcloud-ci-scaler-launchd.sh install
bash scripts/install-hcloud-ci-scaler-launchd.sh status
```

The installer records the current `PATH` and the token file's path, never its
contents, in the user's LaunchAgent. It refuses an absent or unreadable token
reference. Every start resolves the configured GitHub account independently of
ambient tokens and runs the sibling scaler, which ticks for `run_seconds` (default 900)
with `interval_seconds` (minimum 10; default 60) between two ticks. launchd never runs two at once: it
starts one at load, then the next `interval_seconds` after the last one ended. The log
is `~/Library/Logs/<slug>-hcloud-ci-scaler-launchd.log`.

### The review loop

With a `role: review` box in `linux_runners.pool.guest_boxes`, install the review loop beside the tick:

```bash
bash scripts/install-hcloud-ci-scaler-launchd.sh install review-loop
bash scripts/install-hcloud-ci-scaler-launchd.sh status review-loop
```

A full pass serves every kind of job and box, so passes can be minutes apart, and a queued review with no warm
runner of its own repository waits for the next one. The loop is one process that launchd keeps running. Every
15 seconds it reads the queued jobs of the members' pull request runs and starts a runner for each review that has
none. It serves review boxes only and never calls the cloud provider, so it buys and deletes no machine. Full passes
still serve reviews: `uninstall review-loop` costs speed and nothing else.

To save GitHub calls, the loop reads one list per member, the 100 newest pull request runs, and stops reading a run
once its review has started, until the run is re-run. It never sees two kinds of review, and only a full pass serves
them: one started by hand (`workflow_dispatch`), and one in a run older than those 100.

The two share a lock and a claims file in the scaler's state directory (`scripts/hcloud_ci_scaler_review_lane.py`), so
a review never gets two runners. The runner a claim started keeps its slot for the 120 s of the claim: a full box
gives it to no other member, even when the pass does not see the review. The loop reads GitHub inside its own process:
those calls do not go through the `gh` quota shim, so it reads the quota from GitHub's answers, stops at
`linux_runners.quota_blind_floor` and logs its charged calls every hour. The log is
`~/Library/Logs/<slug>-hcloud-ci-review-loop-launchd.log`.

The tick starts through `/usr/sbin/taskpolicy -a`, with the priority of a foreground
app: at load 250, 0.3 s of CPU takes 8 to 11 s in an ordinary launchd job and 0.3 s
in this one. `scripts/launchd_foreground.py` holds the rule for which services may
have it; it must sit beside the installer, which refuses without it. Set
`scaler_service.foreground: false` and install again for the plain command.

The box cap and hourly share of `spend_ceiling_eur_per_day` remain the scaler's
rendered defaults. An explicit positive `max_hourly_eur` in the service block
passes that CLI override; omit it to preserve the configured daily share.
`uninstall` removes the timer but leaves existing boxes for a later scaler tick
to reap. Keep a timer running whenever automatic proof production needs boxes.

## The scaler's own GitHub identity

By default every `gh api` call of a tick is made with the token of the login
the tick was started with (`scaler_service.gh_login`), and charged to that
login's hourly quota of 5,000 core calls. The login's agent sessions, merge
gates and janitors spend the same bucket. Measured 2026-11-10 on one login
with three scalers: the scalers alone spent about 3,400 calls an hour, and the
bucket was empty about twenty minutes before each reset.

A GitHub App installation has a quota of its own. With `github_app`
configured, the scaler's calls are made as the App and leave the login's
bucket:

```yaml
linux_runners:
  github_app:
    app_id: 123456                 # the App's numeric id
    installation_id: 7654321       # its installation on the account that owns the repositories
    private_key_path: ~/.hstack/github-app/ci-orchestrator.private-key.pem
```

**What the App needs.** Repository permissions: Actions read, Administration
read and write (runner registration and removal), Variables read and write,
Metadata read. It is installed on the account that owns the repositories the
scaler serves, limited to those repositories. One installation is one quota,
whatever the number of repositories.

**One installation per owner (hstack#4366).** A GitHub App installation belongs
to ONE account, so one `installation_id` cannot mint a token for a pool member
owned by another account or organisation. `installation_id` stays the
installation on the account that owns the scaler's own repository
(`repo.github`); every other owner of a `pool.members` entry needs its own, in
the optional `installations` map:

```yaml
linux_runners:
  github_app:
    app_id: 123456
    installation_id: 7654321           # on the owner of this repository
    private_key_path: ~/.hstack/github-app/ci-orchestrator.private-key.pem
    installations:
      Example-Org: 98765432            # the App installed on Example-Org, with access to the member
```

Each installation has its own token and cache file
(`hcloud-ci-scaler.app-token.<installation id>.json`, mode 0600), minted about
once an hour, and its own quota. A call about a repository of that owner is made
with that owner's token; every other call keeps the tick's token. An entry for
the scaler's own repository's owner is refused at `hstack sync` (that owner's
installation is `installation_id`).

**A member whose owner has no installation is skipped by name, never silently
and never at the cost of the tick.** Every tick logs

    hcloud-ci-scaler: WARN pool member Example-Org/app SKIPPED this tick: <reason>; its queued jobs get no box

for each such member (no `installations` entry for its owner, its installation
token refused or unreachable, or the App identity itself unavailable this tick),
and serves the other members unchanged. Its jobs stay queued until the entry is
added and a new snapshot is installed. Without `github_app` nothing is skipped:
the login's token serves every member, as before. The quota line and the BLIND
state of a tick stay those of the main installation.

**Where the key lives.** On the machine that runs the scaler, outside every
checkout, readable by its user only (`chmod 600`). Only its PATH is
configured: `hstack sync` refuses a path that is not absolute or `~/`-relative,
and refuses one inside the repository. The key is never read by the scaler's
Python: `openssl` is given the path to sign with.

**What a tick does** (`hcloud_ci_scaler_app_token.py`), before its first
GitHub call:

1. It reads `<state_dir>/hcloud-ci-scaler.app-token.json` (mode 0600). A token
   of this App and installation with more than ten minutes left is used as is.
2. Otherwise it signs a nine-minute JWT with the key (RS256), POSTs it to
   `/app/installations/<id>/access_tokens`, and caches the answer. GitHub
   issues an installation token for one hour, so this happens about once an
   hour, not once a tick.
3. It puts the token in `GH_TOKEN` for the tick and logs
   `GitHub identity: App <id>, installation <id> (token valid N more min)`.
   Neither the JWT nor the token is ever logged.

The quota the tick reads first, and the BLIND state below, are then the
installation's.

**When the App token cannot be had** (the key is unreadable, `openssl` is
missing, GitHub refuses or cannot be reached), the tick logs
`WARN GitHub App identity unavailable (<reason>); this tick's GitHub calls are
made with the login's token and are charged to its quota`, and runs on the
login's token it was started with. `scaler_service.gh_login` therefore stays
required. A scaler that stopped there would leave queued jobs without a box
for a reason that has nothing to do with capacity.

**To check it is in use:** the `GitHub identity:` line of a tick, and the
quota line under it, whose count is the installation's and no longer moves
with the login's other tools. **To rotate the key:** generate a new one in the
App's settings, replace the file, delete the old key there; the cached token
keeps working until it expires.

## When the GitHub quota runs out

Every `gh api` call of a tick is charged to ONE login's hourly quota (5,000
core calls), and that login is shared with every daemon, janitor and agent
session it runs. When the quota is spent, GitHub refuses the tick's first
listing. A tick used to die there (`FATAL ApiCallError: ... API rate limit
exceeded`). Measured 2026-11-10 on one pool scaler: 114 dead ticks between
01:00 and 11:00 Paris, 16 of them in a row, and one more at 10:38:40Z with 25
shard jobs queued (`gh api rate_limit` read `used=5000 remaining=0` at
10:44Z). A dead tick minted nothing, handed no idle box back and recorded
nothing. It is now a stated state (hstack#4123).

**The quota is read first.** Each tick opens with one line, `quota: <n> core
call(s) remaining, resets HH:MM:SSZ`. The figure is the last one GitHub's own
answers gave the scaler's login in the hour still running, and the line ends
with its age: `(GitHub's own answer, 43 s ago)`. With no such answer, or with
`quota_pace_minutes: 0`, it is `GET /rate_limit`, which GitHub does not charge
to the quota but which can be wrong: on 2026-12-25 it said 3,535 while every
call of the same login was refused. If that read fails, the tick logs `quota
UNKNOWN` and carries on.

**The scaler slows down before the quota runs out.** Each answer says how many
calls are left and when GitHub refills them. The calls spent over the last
`quota_pace_minutes`, by every program that shares the login, are kept up to the
end of the hour and compared with the calls left above `quota_blind_floor`,
less 100 for one more pass:

| Forecast against calls left | What slows |
| --- | --- |
| up to 0.9 | nothing |
| over 0.9 | the re-feed loop looks every 30 s |
| over 0.95 | the re-feed loop looks every 60 s |
| over 1.0 | and the next pass starts 60 s after this one ended |
| over 1.1 | and the next pass starts 120 s after this one ended |

- A pass always lists, mints and creates. Once only 100 calls for each pass that
  still fits in the hour are left, the re-feed loop does not look at all.
- A pause never goes past the end of the hour.
- With no figure from the last `quota_pace_minutes`, nothing is slowed, and the
  `tick done` line says `calls left unknown`.
- `quota_refeed_calls_per_minute` bounds the re-feed loop at any time: it does not
  look while its own calls of the last 60 s reached that number.
- The readings and the pause wait for the next pass in
  `~/.<slug>/hcloud-ci-scaler.pace.json`. Deleting it is safe.
- The other programs that share the login do not slow down with it. If they spend
  the whole quota, the tick is BLIND as described here.

**A tick is BLIND** when that reading is at or under `quota_blind_floor` (it
then tries no listing at all), or when GitHub refuses one of its calls for
quota (the primary `API rate limit exceeded` or the `secondary rate limit`).
Any other failure is unchanged: `FATAL`, exit 1. A blind tick:

- writes `~/.<slug>/hcloud-ci-scaler.blind.json`, then logs `BLIND since
  HH:MM:SSZ, quota resets HH:MM:SSZ: <reason>`;
- mints nothing, and deletes nothing on GitHub's word: no registration is
  removed, and no box is deleted because GitHub did not list or confirm
  something. Only the TIME of the last good listing is kept, never the
  listing: an old listing is no evidence for a delete;
- with `lane_routing`, publishes the same fail-safe as an unreadable listing
  (every lane's Mac labels), as far as the quota still allows the write;
- makes ONE exception, which keeps the spend ceiling true. The provider and
  SSH still answer, so a throwaway box that ITSELF reports `awaiting-config`
  and is at its billing edge is deleted at the provider and journaled as
  usual. The edge is the reap's own rule, with its reap minute and the warm
  floor. A box that is running a job, unreachable, powered off, wedged in its
  cleanup or without a readable phase is left alone until GitHub answers;
- exits `3`, after the state is written.

The first tick whose listings answer logs `no longer BLIND`, clears
`blind_since` and keeps the 24-hour history.

| Key of the state file | Meaning |
| --- | --- |
| `blind`, `blind_since` | whether the last tick was blind, and since when (kept from one blind tick to the next) |
| `last_blind_tick`, `reason` | the newest blind tick, and why it was blind |
| `quota_remaining`, `quota_resets_at` | the quota reading of the tick that wrote the file; `null` when that read failed |
| `blind_ticks_24h`, `blind_ticks_24h_count` | the instant of every blind tick of the trailing 24 hours, at most 2,880 |
| `last_good_listing`, `last_good_listing_age_seconds` | the last tick whose listings answered, and its age when the file was written |
| `fail_after_minutes` | `quota_blind_fail_minutes`, carried for the board |
| `updated` | when the file was written |

**On the board.** `scripts/check-platform` grades the state file as
`ci_pool_blind`: FAIL when blind for longer than `quota_blind_fail_minutes`,
WARN when blind for less or when a tick was blind within the last hour
(`docs/check_platform.md`).

## Reading a tick

```bash
python3 scripts/hcloud_ci_scaler.py --dry-run   # every create/delete it WOULD make; no JIT minted
python3 scripts/hcloud_ci_scaler.py --json      # one machine-readable tick summary
journalctl -u <slug>-hcloud-ci-scaler.service -f
```

The last line ends with the GitHub listing pages read since the tick before, the
re-feed loop's included, and how many answered 304: an unchanged page spends
none of the login's hourly quota. `--json` carries both under `listing_cost`
(`answered`, `not_modified`).

Every log line names the server, runner or job it is about, and each probed
box's phase and jobs served. Exit codes: `0` a clean tick (including "lock
held", and a tick whose only failures were one box's own, its `BOX FAILURE`
lines), `1` a refusal, an API failure common to every box, or a state-file
failure (the reason is on stderr), `2` a usage error, `3` a BLIND tick: the GitHub quota is spent
(see [When the GitHub quota runs out](#when-the-github-quota-runs-out)).

## Flags

| Flag | Default |
| --- | --- |
| `--max-ephemeral` | `max_ephemeral` |
| `--max-hourly-eur` | `spend_ceiling_eur_per_day / 24` |
| `--ceiling-source` | the installed tick script passes itself, unless `--max-hourly-eur` is given to it by hand; without both flags the `--settings` file is read again under the lock |
| `--grace-minutes` | 10 |
| `--billing-retain-minute` | 55 |
| `--follow-seconds` | 45 (0 = no follow loop; hstack#5753) |
| `--refeed-max-seconds` | 180 (the re-feed window's longest, while queued jobs a present box could take are left; with `--run-seconds` above 0 it never grows) |
| `--run-seconds` | `scaler_service.run_seconds`, else 900 (one process ticks that long; 0 = one tick) |
| `--locations`, `--server-types` | the configured placement |
| `--price TYPE=EUR` | `price_table_eur_per_hour`; repeatable |
| `--settings` | `scripts/lib/hcloud_ci_scaler_config.json` |
| `--ssh-binary`, `--ssh-keygen-binary` | `ssh`, `ssh-keygen` |
| `--dry-run`, `--json` | off |

Every bound is validated at parse time: a price or ceiling that is negative,
zero or infinite is rejected naming the flag — a ceiling that accepts `-1` is
not a ceiling.

## Failure modes

| Symptom | Cause | What to do |
| --- | --- | --- |
| lock held, tick exits 0 | the previous tick is still working | nothing; a holder pid that never changes is a wedged process, not a wedged lock |
| `the spend ceiling changed before this tick held its lock`, exit 1 | the installed ceiling moved while the tick was starting | nothing: the next tick uses the declared value |
| `WARN ... conditional cache ...; reading ... in full instead` | a saved listing page was damaged | nothing: the page is read in full, and the saved copy is replaced |
| `BLIND since ...`, exit 3 | the scaler's GitHub login is out of quota | nothing on the scaler, which resumes at the reset; find what spends the login's quota (`gh api rate_limit`), see [When the GitHub quota runs out](#when-the-github-quota-runs-out) |
| `no provider token` | token unset and the token file absent | step 2 above |
| token file mode refused | the file is readable by others | `chmod 600` it |
| no golden snapshot | the image is missing or unlabelled | step 1 above |
| every rung fails `resource_unavailable` | a real stock-out | widen `--locations` / `--server-types`; the queue waits, nothing is lost |
| every rung fails `limit_exceeded` | a project limit | step 3 above |
| `hcloud server describe <id>: expected server ... nothing is deleted` | the box the scaler listed is gone or was renamed, and the id now answers for another box | nothing to repair: the next tick lists the fleet again and decides on what it finds. If it repeats, compare `hcloud server describe <id>` with the scaler's last listing |
| refusing to delete an unlabelled server | something handed the scaler a server it does not own | investigate BEFORE relaxing anything: this guard stands between the scaler and every other server in the project |
| boxes created but never register | stale snapshot, or no runner at `/opt/actions-runner` | `--grace-minutes` reaps them; rebuild the snapshot |
| orphan runner registrations reported | a JIT config was minted whose create then failed, or the box was deleted before its runner came online | the tick deregisters an OFFLINE, idle one once its mint stamp is strictly past `grace_minutes` plus one tick gap (`hcloud_ci_scaler_orphan_gc.py`, loseit-port d3); one still reported is online or busy, inside or at the end of that grace, unstamped, or past the 20-a-tick bound (the next batch starts after the last one the previous batch attempted, `<tick lock>.orphan-gc.json`), and its `orphan GC: keeping` line and the summary's `orphan_registrations_kept` say which (every GC decision line is also in `decisions`; a cursor file that cannot be read or written is a `handoff_failures` entry, exit 1, and never stops the tick). `orphan GC FAILED` (exit 1): the delete is unconfirmed (refused, or applied with its answer lost); read the logged error, and the next listing shows whether it is gone. Leave an online, busy or in-grace registration alone: the scaler keeps it on purpose. Delete one by hand (`gh api -X DELETE /repos/<owner>/<repo>/actions/runners/<id>`) only after confirming yourself that it is offline, idle and that its box is gone for good |
| a job waits while idle throwaway boxes exist | labels do not match | compare the job's `runs-on` with the kind's JIT label set |
| `no scaler SSH key` | the reuse key is missing | create it (see [Box reuse](#box-reuse)) |
| boxes reaped as `unreachable` | port 22 blocked, sshd missing from the snapshot, or a host key the scaler did not pin | open port 22 from the control box; rebuild the snapshot with `sshd` |
| `DELIVERY FAILED` / `DELIVERY UNCERTAIN` (a `BOX FAILURE ... stage=delivery` line, exit 0) | the handoff refused or lost the config | read the named cause; a proven failure already replaced the box |
| `BOX FAILURE box=<name> stage=mint` | that box's JIT mint failed three times with a passing failure (HTTP 500, 502, 503 or 504, a TLS handshake timeout or a failed TCP dial), or once with a 409/422 for its name | nothing to do for one: the follow loop or the next tick retries it; the same box every tick means a leftover registration of its name (the tick releases it) |
| `BOX FAILURE box=<name> stage=release: GitHub could not remove its registration just then` | the removal of that box's first registration got HTTP 500, 502, 503 or 504, a TLS handshake timeout or a failed TCP dial (a busy refusal, HTTP 422, is a plain log line; any other refusal, and any refusal once one of the box's registrations was removed, is a `FATAL handoff failure`) | nothing to do for one: the box is kept and the next tick removes it; a second box in the same tick is a `FATAL handoff failure` |
| `FATAL MintsFailingError` | every JIT mint of the tick failed | GitHub's runner API is down for this login: check githubstatus.com; the next tick tries again |
| boxes reaped as `cleanup_failed` | the between-job wipe failed or wedged | read the box log before the reap (`/var/log/cloud-init-output.log`); it names what survived |
| boxes reaped as `finished` early | the box ended its own loop | the delete line names its exit reason (`runner-failed <rc>`, `cleanup-failed <step>`, `no-config <seconds>`, `fatal <what>`); a line that lists the three causes instead means no tick read the box's `exiting` phase within its exit grace |

## Blast radius

The scaler deletes only a server labelled `<slug>-ci-ephemeral`, and re-checks
that label at the one call site that destroys a machine even though its
inventory read is already a label selector. It deletes by the server id its
listing gave, never by name (hstack#4908): `hcloud server describe <id>` must
answer the same id, name and creation instant first, else nothing is deleted
and the tick fails naming both boxes (a name can pass to another box, and
`hcloud` looks an id it no longer knows up as a name). It never touches the fixed boxes,
never deregisters a runner it did not create (it removes only an OFFLINE,
idle registration of its own minted name whose box is gone and whose mint
stamp is past the grace; every other orphan is REPORTED and kept), and never changes a workflow's routing. Uninstalling the timer does
not delete running boxes:
`hcloud server list --selector <slug>-ci-ephemeral=1`.
