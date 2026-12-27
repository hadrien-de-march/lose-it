---
description: "Diagnose what is filling the host and reclaim it safely, worst-offender first, never touching uncommitted work or production data."
aliases: ["disk-clean", "free-disk"]
argument-hint: "[--apply] [--target-gb N]"
---

# Clean Disk — measure first, then reclaim worst-offender first

A full disk on this fleet is not a tidiness problem. It has repeatedly broken
real things: a truncated Docker image layer that stopped a backend booting, CI
jobs that could not complete a checkout, and agent sessions spawning onto a
filesystem with no room.

**This command is DIAGNOSTIC FIRST.** Never start deleting. Measure, report the
ranked offenders, then reclaim in increasing order of risk and stop as soon as
the target is met.

## Agent rule: below 20 GiB free, free disk FIRST

Below 20 GiB free on the dev host, an agent does not report the risk and wait: it reclaims first (Tier 2 below: read the dry run, then `--apply` the merged-worktree collector) and reports afterwards. Reporting and waiting halted whole research lanes twice in one evening. The exclusions are not negotiable: never reap a worktree that is claimed in any worktree root, git-locked, dirty, held by a live process or marked with a keep-marker, and verify a CLOSED PR head on GitHub before treating it as reclaimable. Never delete research inputs, exports or datasets to make room.

## Arguments

- no arguments: measure and report only — **delete nothing**
- `--apply`: perform the reclaim tiers below
- `--target-gb N`: stop once N GB is free (default: 60)

## Step 1 — Measure, always

When the repository carries `scripts/disk_sources.py` (the `deploy-evidence` template group), start from `python3 scripts/disk_sources.py census` and then `python3 scripts/disk_sources.py optimize` instead of ad hoc `du`: a bounded, low-priority census of every source in private bytes, reconciled to the volume, and the standard optimizations ranked by GiB per AI % (`.claude/commands/disk-sources.md`). It never deletes anything; the tiers below still do the reclaim. Without it, measure as follows.

```bash
df -h /System/Volumes/Data          # macOS: the DATA volume, not /
ranked="$(mktemp)"
# Dot-directories are INCLUDED (~/.cache, ~/.docker and friends are routinely
# the top consumer) and read failures are NOT suppressed: a hidden `du` error
# means the ranked table can silently omit the actual consumer.
du -sh -t 1G "$HOME"/.[!.]* "$HOME"/* > "$ranked"; du_rc=$?
# Every stage lands in a file and every status is read. `sort … | head` reports
# `head`'s success, so a `sort` that died on a broken table looked fine and the
# reclaim then proceeded from a partial ranking.
sorted="$(mktemp)"
sort -rh "$ranked" > "$sorted"; sort_rc=$?
head -20 "$sorted"
[ "$du_rc" -eq 0 ] || echo "du exited $du_rc — treat this table as INCOMPLETE"
[ "$sort_rc" -eq 0 ] || echo "sort exited $sort_rc — the ranking is INCOMPLETE; do not reclaim from it"
```

`du` is measured into a file first because `| head` closes the pipe and would
mask its exit status, and the sort is separated from the `head` for the same
reason: in a pipeline only the LAST command's status survives. If either status
is non-zero, name the unreadable paths in your report before deleting anything —
an incomplete measurement is not a licence to start reclaiming. Apply the same
rule to any pipeline you add here: put the measuring command's output in a file
and check its status, or set `set -o pipefail` first.

Then drill into the top entries with the same `du -sh -t 1G <dir>/*` idiom
until you can name the actual consumer. Report a ranked table before touching
anything. If a single directory dominates and it is **not** in the safe list
below, say so and stop — an unrecognised 200 GB directory is far more likely to
be someone's data than garbage.

`scripts/check-disk-health.sh` gives a machine-readable verdict
(`{path, used_pct, used_gb, avail_gb}`; rc 0 healthy / 1 warn / 2 refuse).

## Step 2 — Reclaim in tiers, stopping at `--target-gb`

Strictly increasing risk. Re-check free space after each tier.

### Tier 0 — regenerable cache, each entry gated on age or liveness

Regenerable is not the same as unused. Every entry here carries a precondition,
because each of these directories is *live* for some process right now:

- Test scratch: `pytest-of-*` under the system temp dir — **only entries older
  than the longest CI job, and only when no pytest is running.** A live run
  owns its basetemp; deleting it fails that job mid-flight. `pgrep` has THREE
  outcomes and they must not be collapsed: 0 = a match, 1 = no match, anything
  else = the probe itself failed (unreadable process table, `pgrep` missing).
  A failed probe is not evidence of an idle host, so it counts as LIVE. The
  block never spells the process name whole (`[p]ytest`, `'py''test-of-*'`),
  so the probe cannot match its own shell or a twin cleanup shell running it:
  ```bash
  pgrep -fl '[p]ytest'; pg_rc=$?
  case "$pg_rc" in
    0) echo "a test run is LIVE — skip this entry entirely" ;;
    1) echo "no test run found — this entry may be considered" ;;
    *) echo "pgrep FAILED (rc=$pg_rc) — treat the test run as LIVE and skip" ;;
  esac
  find "${TMPDIR:-/tmp}" -maxdepth 1 -name 'py''test-of-*' -mtime +1
  ```
- Runner diagnostic logs older than 7 days:
  `find <runner>/*/_diag -type f -mtime +7 -delete`
- Application caches under `~/Library/Caches/` for tools that rebuild them —
  and not while that tool is running. Model weights are never in this tier,
  wherever they live (see "Model weights are not a cache").

### Tier 1 — the collectors this repo already ships

Run whichever exist; each is independently safe and self-limiting:

```bash
scripts/gc-stale-docker-stacks.sh
scripts/gc-stale-worktree-locks.sh
scripts/gc-colima-usernet-orphan.sh
scripts/cleanup-ci-docker-state.sh
```

`gc-stale-docker-stacks.sh` never touches a RUNNING container, so a CI stack
leaked by a SIGKILLed job (running and healthy forever) is not its to reap.
That is `scripts/gc-orphaned-ci-stacks.sh`: it claims only run-scoped project
names (`.hstack.yaml` `ci_stack_reaper`) and reaps one only once GitHub reports
the owning run `completed`. It needs `REPO=<owner/name>` and `GH_TOKEN`; start
with `--dry-run`.

`gc-stale-incidents.sh` is the one that is **not** argument-free: it takes one
`<pool_dir>` per invocation and exits `4` with a usage message if called
without it, so it needs the same allowlist-based pool discovery the own-PR
daemons use — only `<root>/<repo>/.incidents` under the two worktree roots,
never an arbitrary glob of user directories:

Every status is aggregated, because `done > "$pools"; rc=$?` keeps only the
**last** command's status: a first root that failed followed by a second that
succeeded reported success, and one pool failing mid-loop vanished behind the
next. Any single failure makes the whole step report failure, and names which
root or pool it was:

```bash
pools="$(mktemp)"; incidents_rc=0
for root in "$HOME/ClaudeWorktrees" "$HOME/CodexWorktrees"; do
  [ -d "$root" ] || continue
  if ! find "$root" -mindepth 2 -maxdepth 2 -type d -name '.incidents' >> "$pools"; then
    incidents_rc=1
    echo "pool discovery FAILED under $root — this sweep did NOT see every pool"
  fi
done
while IFS= read -r pool; do
  [ -n "$pool" ] || continue
  if ! scripts/gc-stale-incidents.sh "$pool"; then   # add --dry-run first if unsure
    incidents_rc=1
    echo "gc-stale-incidents FAILED for pool $pool"
  fi
done < "$pools"
[ -s "$pools" ] || echo "no .incidents pools found — report that, do not count it as a sweep"
[ "$incidents_rc" -eq 0 ] || echo "Tier 1 incidents step INCOMPLETE — say so in the report"
```

Report "no pools found" rather than treating it as a completed sweep: on an
agent host these archives have reached hundreds of GB, so an empty discovery is
more often a wrong root than an empty pool.

**When every incident snapshot is younger than the TTL: archive, do not delete.**
`gc-stale-incidents.sh` removes by age (`--ttl-days`, default 10) and then by a
size cap, so a host can run short while it reclaims nothing: measured
2026-10-23, one pool held 25 GB of snapshots from the previous three days and
the TTL pass freed 0 bytes. The snapshots are the forensic copy of a wedged
worktree, so do not shorten the TTL to force a delete. Compress them instead,
one snapshot at a time, and remove a source only after its archive has been
read back:

```bash
set -o pipefail
pool="<pool_dir>"    # one .incidents pool from the discovery above
dest="$HOME/Archives/$(basename "$(dirname "$pool")")-incidents"
mkdir -p "$dest"; archive_rc=0
for dir in "$pool"/*/; do
  name="$(basename "$dir")"
  case "$name" in .gc-*|preserved) continue ;; esac    # the collector's state; preserves (below)
  out="$dest/$name.tar.zst"
  if [ -e "$out" ]; then echo "SKIP $name: $out already exists"; continue; fi
  if ! tar -C "$pool" -cf - "$name" | zstd -q -T0 -12 -o "$out.part"; then
    echo "FAIL compress $name: source kept"; rm -f "$out.part"; archive_rc=1; continue
  fi
  if ! want="$(find "$pool/$name" | wc -l)"; then
    echo "FAIL list $pool/$name: source kept"; rm -f "$out.part"; archive_rc=1; continue
  fi
  # A matching count is not proof on its own: a truncated archive can list every
  # header and still fail, so the read-back pipeline status is checked too.
  if ! got="$(zstd -dc "$out.part" | tar -tf - | wc -l)"; then
    echo "FAIL read-back $out.part: source kept"; rm -f "$out.part"; archive_rc=1; continue
  fi
  if [ "$want" -ne "$got" ]; then
    echo "FAIL verify $name: $want entries on disk, $got in the archive; source kept"
    rm -f "$out.part"; archive_rc=1; continue
  fi
  mv "$out.part" "$out" || { echo "FAIL rename $out.part: source kept"; archive_rc=1; continue; }
  rm -rf "${pool:?}/$name" || { echo "FAIL remove $pool/$name"; archive_rc=1; }
done
[ "$archive_rc" -eq 0 ] || echo "incident archive INCOMPLETE: name every FAIL line in the report"
```

One snapshot at a time keeps the extra disk the step needs to one archive, and
a snapshot whose compress or read-back fails stays where it was. Measured
ratio: a 0.85–1.1 GB snapshot became a 257–273 MB archive, roughly 4×, so the
step returns about three quarters of the pool. The archives stay on the same
disk; moving them off the host is the operator's call. Without `zstd`, report
the step as skipped rather than deleting the snapshots.

An archive inside a Dropbox-synced folder frees nothing on its own: it still
takes its full local size until Dropbox has uploaded it **and** the folder is
made online-only on that host. Measured 2026-10-23: 7.9 GB of retired-box
archives under `~/Dropbox` stayed local until the operator made the folder
online-only by hand. Prefer a destination outside Dropbox for local reclaim.
If it must go to Dropbox, wait for the upload, make the folder online-only
(Finder, right-click, Make online-only; legacy Dropbox sync has no CLI for
it), re-measure, and count it as reclaimed only once the re-measure shows it.

Making a folder online-only does not free the disk at once either. Legacy
Dropbox moves the evicted bytes into `~/Dropbox/.dropbox.cache/old_files` and
purges them only after about three days. Measured 2026-10-23: `old_files` held
100 GB, and free space went from 29 GB to 128 GB only once it was cleared.
Verify the data is stored online BEFORE clearing `old_files`, never after, and
clear it only with the operator's OK because it is under `Dropbox/`. The hstack
repository ships a scripted Make online-only and that server-side check in
`scripts/macos/dropbox-online-only/` (see its README).

### Automatic relief: the self-heal steps and the fast-fall watchdog

The hourly reclaim tick of a repository that declares `host_disk:` also looks at its leaked scratch in
`/private/tmp` and at its shared checkout's `.git` (`docs/disk_hygiene.md`, "The self-heal"). Read
`~/.<prefix>/host-disk/reclaim.log` before cleaning by hand: it names each folder and temporary file those steps
removed, or would remove until `host_disk.self_heal.apply` is true, with its size.

A repository that declares `host_disk:` and installed its launchd agents samples the free space every minute
(`docs/disk_hygiene.md`, "The fast-fall watchdog"). Read `~/.<prefix>/host-disk/fast-fall.out` before cleaning by hand: it holds each fast fall
and each relief command, with the free space before and after. It only names the commands until
`host_disk.fast_fall.apply` is true.

### Salvage stores: compress, then expire only what is redundant (hstack#6066)

A pool's `.incidents/preserved/` holds worktree-claim's preserves (hstack#3341), and the salvage root
(`host_disk.salvage_retention.root`, default `~/.hstack/worktree-salvage`) the opt-in SALVAGE-REMOVE salvages
(hstack#4655). Either can be the ONLY copy of uncommitted work, so `gc-stale-incidents.sh` never touches
`preserved/` (#6068), and the archive loop above skips it. They are aged instead by
`scripts/salvage_retention.py`, which the hourly reclaim tick (`host-disk-reclaim-tick.sh`) runs on EVERY tick,
whatever the free space, over this repo's pool `.incidents` and the salvage root, with `--apply` only on a real
run (its summary keys: `retention_step`, `retention`):

| Kind | Where | Record read | Payload it may compress |
|---|---|---|---|
| salvage | `<salvage root>/<date>/<tree>/` | `manifest.json` (head, branch, patch bytes, untracked count) | `diff.patch`, `staged.patch`, `untracked.tar`, `untracked.lst`, `ignored.lst` |
| preserved | `<pool>/.incidents/preserved/<slot>-<stamp>/` | `PRESERVED.txt` (repo, branch, head, files saved) | `tracked.patch`, `staged.patch` |
| mirror | `<pool>/.incidents/<slot>-<stamp>-<pid>-<n>/` | `.git.incident-snapshot` | none: reported only, left to `gc-stale-incidents.sh` |

1. **Age** is the newest top-level file's mtime (the step's own note and temps excluded); a `.<name>-keep` file
   keeps the entry whole.
2. **Compress** an entry idle 24 h whose payload files hold at least 50 MiB: each payload file of 1 MiB or more is
   gzip'd in place, losslessly (decompressed again, same sha256), never while `lsof` shows a holder of THAT file,
   never over an existing `.gz`, never a file that shares blocks with an APFS clone. The entry's
   `SALVAGE-RETENTION.json` records each file, its sha256 and a `restore` line (`gunzip -k --` naming exactly those
   files, never `*.gz`): run it before the entry's own restore steps, which name the uncompressed files.
3. **Expire** an entry idle 7 days only when it is provably redundant: no uncommitted payload (no patch bytes, no
   saved file), AND its head is an ancestor of its repo's `origin/main` or the head of a MERGED or CLOSED PR (one
   `gh pr list --head <branch>` per repo and branch; an OPEN PR on that head keeps it), AND no process holds any of
   its files, AND its private size could be measured, AND it holds no directory. A salvage entry is judged in the
   tick's own checkout (`--repo-root`), so another repository's salvage under a shared root is unprovable and kept.
4. **Kept and named:** an unreadable or incomplete record, one that names no owner or another repository, one that
   records an empty patch where the patch file holds bytes, a head unknown to its repo, a PR that cannot be looked up, or a
   `SALVAGE-FAILED` record keeps the entry (`kept_unprovable`, `kept`), never removes it.
5. **Removal** renames the entry into its store's one trash (`<salvage root>/.salvage-retention-trash/`,
   `<pool>/.incidents/preserved/.salvage-retention-trash/`), then removes it there; a killed run's leftover is
   emptied by the next `--apply` once its pid is dead. A symlink at the trash path is refused, named.
6. **Bounded and single-flight:** `max_seconds` (300, or `<PREFIX>_RETENTION_MAX_SECONDS`); a run stopped
   short reads `"complete":false` and the rest waits for the next tick. One `--apply` at a time (a `flock` on
   `.salvage-retention.lock` beside the salvage root): a second exits 75, `retention_step` `already-running`.
7. **A failed look fails the tick:** a store or entry that cannot be listed, an `lsof` that cannot answer, a failed
   compress or removal exits 3, named under `problems`, and the tick exits 5. A size that could not be measured
   is never counted as reclaimed.

The folder and the limits are settings; these are the defaults:

```yaml
host_disk:
  salvage_retention:
    root: ~/.hstack/worktree-salvage   # both the salvage-remove step and this one use it
    compress_after_hours: 24           # 24 or more
    expire_after_days: 7               # 7 or more
    max_seconds: 300
```

`<PREFIX>_WORKTREE_SALVAGE_ROOT`, then `HSTACK_WORKTREE_SALVAGE_ROOT`, replace the root for one run. A changed root
moves nothing: what stands under the old one stays there and is no longer aged. `gc_worktree_salvage_remove.sh` run by
hand reads only `HSTACK_WORKTREE_SALVAGE_ROOT`.

To see what the step would do now (changes nothing), and to watch the stores' growth on the platform board, declare
`<pool>/.incidents` and the salvage root as growers in the host's disk-runway growers file:

```bash
python3 scripts/salvage_retention.py --repo-root "$PWD" \
    --incidents-pool "<pool>/.incidents" --salvage-root "${HSTACK_WORKTREE_SALVAGE_ROOT:-$HOME/.hstack/worktree-salvage}"
```

### Tier 2 — worktrees whose PR is already merged or closed

Usually the largest single reclaim on an agent host, because fleets create one
worktree per PR and never remove them.

The collectors ship in the **`scripts`** template group, and this command ships
in the `claude` group — a Claude-only sync installs `/clean-disk` without them.
So check before running, exactly as Tier 1 does, instead of failing on a missing
file:

```bash
if [ -x scripts/gc-merged-pr-worktrees.sh ]; then
  scripts/gc-merged-pr-worktrees.sh              # DRY RUN — report only
  scripts/gc-merged-pr-worktrees.sh --apply      # after reading the dry run
else
  echo "scripts/gc-merged-pr-worktrees.sh is not installed here (it ships in the hstack 'scripts' template group) — skipping Tier 2 and saying so in the report"
fi
```

Report the skip rather than swallowing it: on an agent host this is usually the
largest reclaim available, so its absence explains a target that was not met.

It refuses to touch a worktree that is **locked** (`git worktree lock` — an
operator lock outranks every automatic verdict, and the reason is printed), that
is dirty, that holds **git-ignored** content (a local `.env` or scratch database
is unrecoverable; opt in with `--reap-ignored` after reading the dry run), that
is on an open PR, on no PR at all, or detached; whose status it could not read;
or whose PR state it could not query.

**Under load** (measured 2026-12-07 at load ~48: 25 of 115 trees decided in
1500 s): the PR verdict comes first and the slow process probe (`lsof +D`) runs
only on a tree the verdict would remove; a sweep capped with `--deadline-epoch`
starts where the previous capped one stopped (offset in the repository's common
git directory, `GC_WORKTREE_ROTATION_FILE` overrides it), so every tree is
decided over successive runs. Under `--free-after-merge-hours` (the hourly
reclaim, at least 1 h), a live recorded claim pid no longer keeps a tree whose
PR finished past the grace: the release is logged (`RELEASE-CLAIM`) and counted
(`claims_released`), and the session can claim again. A tracked change, a live
process in the tree and an unmerged PR still keep it.

**Keep markers.** A `.<name>-keep` file at a worktree root (`.hstack-keep`, or
the consumer's own spelling) keeps that worktree: with `until=<ISO instant with
a zone>` until that instant, with `pr=<n>` until that PR is merged or closed.
An EMPTY marker, with neither line, expires 14 days after it was last written
(operator ruling 2026-11-17; `--keep-marker-expire-days N` changes the age), and
its worktree then faces every other test above like any other. To keep a
worktree longer, write `until=` or `pr=` into its marker. The `--json` report
names each outcome: `kept_marker_paths`, and for each expired marker exactly one
of `marker_expired_reaped_paths`, `marker_expired_kept_paths` (with what kept
the tree), `marker_expired_unverified_paths` or
`marker_expired_unresolved_paths` (gone or failed).

**A `git` wrapper that writes to stderr hides every worktree.** The collector
reads any stderr from `git status` as a status it could not trust, and keeps
the worktree as `status-unreadable`. Measured 2026-10-23: a safety-hook `git`
wrapper on PATH warned on every call that a peer repo path (`<PREFIX>_REPO`)
did not exist, every worktree in a 127 GB pool came back `status-unreadable`,
and the dry run reclaimed nothing. Read the `KEEP` reasons before concluding
there is nothing to reclaim. When they are all `status-unreadable` with the
same wrapper warning, fix the cause: unset the `<PREFIX>_REPO` that points at
a missing directory and rerun. If the cause cannot be fixed in time, the
read-only dry run may be rerun with the `.safety-hooks` entries removed from
PATH. Say so in the report, and never run `--apply` that way.

**The collector deletes nothing itself.** A worktree is reclaimed by
*unregistering* it — `git worktree remove`, one path at a time, never with
`--force` — so git runs its own clean-worktree check immediately before its own
delete. git therefore refuses a worktree that is locked, that has modified
tracked files or that holds untracked content; that refusal is **reported**,
never escalated into a manual delete.

That check is an ordinary `git status` inside git, so it obeys
`status.showUntrackedFiles` — the removal forces it to `all`, without which a
worktree whose config sets `no` has its untracked work deleted in silence
(measured against git 2.50.1). And a non-zero exit is not taken as git's word
that nothing happened: git unregisters a worktree even when deleting its files
failed, so the checkout is re-read after a failure and only an outcome
*observed* to be unchanged is reported as untouched.

That check and that delete are two steps *inside git*, not one atomic act: a
file created between them is still deleted by git. That residual window is not
closed here and is not claimed to be — no check-then-delete is atomic, and a
`git worktree move` quarantine was evaluated and rejected (it applies no
cleanliness check, so a later refusal would leave a dirty worktree *relocated*
instead of untouched). See `docs/disk_hygiene.md` for the full argument.

Three counts are always on both surfaces — reclaimed, `refused` (git declined
and the checkout was re-read afterwards and found unchanged, or the removal was
not attempted because its registration could not be read) and `unverified`
(the outcome could not be confirmed either way — a success whose unregistration
could not be verified, or a failure that had already unregistered or already
deleted part of the checkout — so it is neither counted as reclaimed nor
described as left in place) — with each affected path and git's own reason, so a
run that reclaimed nothing looks different from one that had nothing to reclaim.
Any worktree it could not decide or reclaim makes the exit status `1`.

One hung read does not hold the sweep: each read runs for at most
`worktrees.gc_read_limit_seconds` (default 120), then is killed with its
children, and the worktree it was for is left in place and counted in
`not_judged`. A cut list of the worktrees to examine stops the sweep
(exit 3). A high
`not_judged` means the host is overloaded: rerun later, never remove by hand.

### Tier 2b — bloated CI checkout `.git`

`actions/checkout` fetches on every job and each fetch can leave a NEW pack;
on a Mac host the janitor tick repacks them hourly, elsewhere nothing does. The working tree stays small
while `.git` grows without bound — measured: **84 packs / 16.47 GiB** in a
checkout whose healthy clone is 1.3 GB.

```bash
if [ -x scripts/gc-bloated-ci-checkouts.sh ]; then
  scripts/gc-bloated-ci-checkouts.sh              # DRY RUN
  scripts/gc-bloated-ci-checkouts.sh --apply
else
  echo "scripts/gc-bloated-ci-checkouts.sh is not installed here ('scripts' template group) — skipping Tier 2b and saying so in the report"
fi
```

`git gc` repacks and never drops reachable history, so a wrong call costs CPU,
not commits. The hazard is concurrency with a live job, and a liveness probe
only answers for the instant it ran — a worker can start right after it. So the
collector does **not** rely on the probe for safety: it runs plain `git gc`,
keeping git's default two-week prune grace, which is the form that stays safe
while another process writes. `--prune=now` is the form git documents as
raising the corruption risk under a concurrent writer, and it is not used. A
runner with a live `Runner.Worker` is still skipped as a scheduling courtesy,
and a liveness probe that *errors* is treated as busy, reported, and makes the
exit status `1`.

### Tier 3 — CI runner `_work` directories

Large and regenerable, but **only when that runner is idle**. Wiping `_work`
under a runner mid-job kills in-flight CI for everyone sharing the host. Check
the runner is not busy first, and prefer letting Tier 0–2 hit the target.

## Model weights are not a cache

A directory named `cache` can still be the only local copy of something
expensive. The Hugging Face home — `$HF_HOME`, default `~/.cache/huggingface`,
with its hub at `$HF_HUB_CACHE`, default `$HF_HOME/hub` — holds the weights that
local model servers load, plus the Hub access token. An `hllm` host serves every
configured model from that hub. Deleting it takes every served model offline at
once, and restoring them means re-downloading tens of GB onto a disk that is, by
definition, already short of room. The same applies to any directory an `hllm`
config, or any other model server, loads weights from.

- **Never delete them, in any tier, with or without `--apply`.** They are not
  Tier 0 "rebuildable application caches", whatever their path says.
- **Measure them and list them in the report** with their size and, where you
  can tell, which models they hold. On a host that runs `hllm`,
  `hllm model list` shows which configured models have their weights present.
- **If the target cannot be met without them, stop and ask the operator.** Only
  the operator removes model weights, and then one named model or revision at
  a time, never the whole cache.

Locate them before measuring, so a relocated cache is not mistaken for
unidentified data:

```bash
hf_home="${HF_HOME:-$HOME/.cache/huggingface}"
hf_hub="${HF_HUB_CACHE:-$hf_home/hub}"
for dir in "$hf_home" "$hf_hub"; do
  [ -d "$dir" ] && du -sh "$dir"
done
```

## Absolute prohibitions

- **Never delete anything you have not first measured and named.** "It looked
  like a cache" is not a reason.
- **Never delete model weights**: the Hugging Face cache (`$HF_HOME`,
  `$HF_HUB_CACHE`) or any directory a model server loads from. List them with
  their size and ask the operator; see "Model weights are not a cache".
- **Never delete a worktree with uncommitted changes.** A pool slot is
  reclaimable; unpushed work is not. This has already cost real work on this
  fleet.
- **Never touch production data**: live databases, prod docker volumes,
  research datasets, `Dropbox/`, `Pictures/`, or any directory you cannot
  positively identify as regenerable.
- **Never delete a CLI build by hand** (`~/.local/share/hstack/cli/<build>`): the shim
  `~/.local/bin/hstack` and the room-service LaunchAgent plists name them, and removing one
  broke every `hstack` call on 2026-12-10 (and a gate on 2026-12-07). The only supported way is
  `hstack cli prune --dry-run`, then `hstack cli prune`: it refuses any build a shim, a plist or
  a running process names, and removes only unreferenced builds older than 24 h.
- **Never `rm -rf` a path you built by string concatenation.** Expand it, print
  it, confirm it exists and is what you meant, then delete.
- Do not disable or bypass the safety hooks to force a deletion through. If a
  hook refuses a path, that refusal is the answer.

## Report

Finish with: free space before and after, what was reclaimed per tier, and what
was deliberately left alone with the reason. If the target was not met, say so
plainly and name the biggest remaining consumer rather than escalating to
riskier deletions.
