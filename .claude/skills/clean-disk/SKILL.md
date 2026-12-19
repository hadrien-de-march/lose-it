---
name: clean-disk
description: "Use when the host is low on disk, a build/CI job fails with ENOSPC, Docker misbehaves, or the user asks what is filling the disk. Measures and ranks consumers first, then reclaims in increasing order of risk without touching uncommitted work or production data."
---

# Clean Disk

A full disk on a shared agent host is a correctness problem, not a tidiness
one. Observed consequences on this fleet: a truncated Docker image layer that
left a backend unbootable, CI unable to complete a checkout, and agent sessions
spawning onto a filesystem with no room to write.

## The one rule

**Measure and name a consumer before deleting it.** Every incident here came
from deleting something recognised by shape rather than by identity. An
unrecognised large directory is far more likely to be data than garbage.

## Step 1 — Measure

When the repository carries `scripts/disk_sources.py` (the `deploy-evidence` template group), start from `python3 scripts/disk_sources.py census` and then `python3 scripts/disk_sources.py optimize` instead of ad hoc `du`: a bounded, low-priority census of every source in private bytes, reconciled to the volume, and the standard optimizations ranked by GiB per AI % (`.claude/commands/disk-sources.md`). It never deletes anything; the tiers below still do the reclaim. Without it, measure as follows.

macOS keeps user data on the DATA volume; `df -h /` reports the sealed system
volume and will mislead you:

```bash
df -h /System/Volumes/Data
ranked="$(mktemp)"
# Dot-directories INCLUDED and read errors NOT suppressed: a hidden `du` error
# means the ranked table can omit the actual consumer. Measure into a file
# because `| head` closes the pipe and masks the exit status.
du -sh -t 1G "$HOME"/.[!.]* "$HOME"/* > "$ranked"; du_rc=$?
# The sort is separated from the `head` for the same reason: in a pipeline only
# the LAST status survives, so a dead `sort` looked like a success and the
# reclaim proceeded from a partial ranking.
sorted="$(mktemp)"
sort -rh "$ranked" > "$sorted"; sort_rc=$?
head -20 "$sorted"
[ "$du_rc" -eq 0 ] || echo "du exited $du_rc — treat this table as INCOMPLETE"
[ "$sort_rc" -eq 0 ] || echo "sort exited $sort_rc — the ranking is INCOMPLETE; do not reclaim from it"
```

Drill into the top entries with the same idiom until each large consumer has a
name. Produce a ranked table before touching anything. A non-zero `du_rc` or
`sort_rc` means you have not measured the host: name the unreadable paths, do not
reclaim on a partial picture. Any pipeline you add here follows the same rule —
output to a file and check the status, or `set -o pipefail` first.

`scripts/check-disk-health.sh [path] [refuse_pct] [warn_pct]` gives a
machine-readable verdict — JSON on stdout, rc 0 healthy / 1 warn / 2 refuse /
3 error — and is what the daemons already gate on.

## Step 2 — Reclaim in tiers, stop when the target is met

Strictly increasing risk. Re-measure between tiers; stop as soon as there is
enough headroom.

**Tier 0 — regenerable scratch, every entry gated on age or liveness.**
Regenerable is not the same as unused. `pytest-of-*` under the system temp dir
**only when no pytest is running and only for entries older than the longest CI
job** (a live run owns its basetemp and deleting it fails that job mid-flight, so
`-mtime +1` alone is not enough). Probe first, and read `pgrep`'s three outcomes
apart — 0 match, 1 no match, anything else the probe ITSELF failed, which is not
evidence of an idle host and counts as LIVE. The block never spells the process
name whole (`[p]ytest`), so the probe cannot match its own shell or a twin
cleanup shell running the same lines:

```bash
pgrep -fl '[p]ytest'; pg_rc=$?
case "$pg_rc" in
  0) echo "a test run is LIVE — skip" ;;
  1) echo "no test run found — this entry may be considered" ;;
  *) echo "pgrep FAILED (rc=$pg_rc) — treat the test run as LIVE and skip" ;;
esac
```

Then runner `_diag` logs older than a week (`find <runners>/*/_diag -type f -mtime +7 -delete`);
rebuildable app caches under `~/Library/Caches/`, not while their tool runs.
Model weights are never Tier 0, wherever they live (see below).

**Tier 1 — the shipped collectors.** Whichever exist in `scripts/`:
`gc-stale-docker-stacks.sh`, `gc-stale-worktree-locks.sh`,
`gc-colima-usernet-orphan.sh`, `cleanup-ci-docker-state.sh`. Each is
self-limiting and safe to run with no arguments.

A CI stack leaked by a SIGKILLed job is RUNNING, which `gc-stale-docker-stacks.sh`
never touches; `gc-orphaned-ci-stacks.sh` reaps it once GitHub reports the
owning run `completed` (run-scoped names from `ci_stack_reaper` only; needs
`REPO` and `GH_TOKEN`; try `--dry-run` first).

`gc-stale-incidents.sh` is the exception: it takes one `<pool_dir>` per
invocation and exits `4` with a usage message when called bare. Discover pools
the way the own-PR daemons do — an allowlist, never an arbitrary glob — and run
it once per pool, reporting an empty discovery rather than counting it as a
completed sweep:

Aggregate every status: `done > "$pools"; rc=$?` keeps only the LAST one, so a
failed first root behind a successful second read as a complete sweep. One
failure anywhere fails the step, naming the root or pool.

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
  if ! scripts/gc-stale-incidents.sh "$pool"; then
    incidents_rc=1
    echo "gc-stale-incidents FAILED for pool $pool"
  fi
done < "$pools"
[ -s "$pools" ] || echo "no .incidents pools found — say so rather than reporting a sweep"
[ "$incidents_rc" -eq 0 ] || echo "Tier 1 incidents step INCOMPLETE — say so in the report"
```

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
  case "$name" in .gc-*) continue ;; esac    # the collector's private state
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

**Tier 2 — merged/closed-PR worktrees.** Usually the biggest single reclaim on
an agent host: fleets create a worktree per PR and never remove them.

The collectors ship in the hstack **`scripts`** template group while this skill
ships in the `claude` group, so a Claude-only sync installs the skill without
them. Check, like Tier 1 does, and report a skip rather than failing on a missing
file — on an agent host this is usually the largest reclaim available, so its
absence explains a target that was not met:

```bash
if [ -x scripts/gc-merged-pr-worktrees.sh ]; then
  scripts/gc-merged-pr-worktrees.sh            # dry run, reports only
  scripts/gc-merged-pr-worktrees.sh --apply
else
  echo "scripts/gc-merged-pr-worktrees.sh is not installed here ('scripts' template group) — skipping Tier 2 and saying so in the report"
fi
```

Dry run is the default by design. It keeps any worktree that is **locked**
(`git worktree lock`; an operator lock outranks every automatic verdict and the
reason is printed), that is dirty, that holds **git-ignored** content (a local
`.env` or scratch database is unrecoverable; `--reap-ignored` opts in), that is on
an open PR, on no PR, or detached, plus any whose status it could not read or
whose PR state it could not query.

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
`--force` — so git performs its own clean-worktree check immediately before its
own delete, and refuses a worktree that is locked, dirty or holding untracked
content. That check is an ordinary `git status` inside git and obeys
`status.showUntrackedFiles`, so the removal forces it to `all`; without that a
worktree configured with `no` has its untracked work deleted in silence. A
refusal is **reported**, never escalated into a manual delete, and whether the
checkout is really untouched is re-read afterwards rather than inferred from the
exit status — git unregisters a worktree even when deleting its files failed.
Those two steps are not atomic *inside git* either: a file created between them
is still deleted by git, and that residual window is stated openly rather than
claimed away (`docs/disk_hygiene.md`).

Three counts are always surfaced — reclaimed, `refused` (git declined and the
checkout was re-read afterwards and found unchanged) and `unverified` (the
outcome could not be confirmed either way) — naming each affected path and git's
reason, so a run that
reclaimed nothing is visibly different from one that had nothing to reclaim.
Undecidable, refused or unverified worktrees make the exit status `1` — an
incomplete sweep never looks like a clean one. Read the dry run.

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
not commits. The hazard is concurrency, and a liveness probe only answers for
the instant it ran — a job can start right after it. So safety comes from the
OPERATION, not the probe: plain `git gc` with git's default two-week prune
grace, never `--prune=now` (the form git documents as raising corruption risk
under a concurrent writer). The busy skip remains a scheduling courtesy, and a
probe that *errors* counts as busy, is reported, and exits `1`.

**Tier 3 — runner `_work` directories.** Large and regenerable, but only when
that runner is idle; wiping `_work` mid-job kills in-flight CI for every repo
sharing the host. Prefer hitting the target in Tiers 0–2.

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

## Never

- Delete anything not first measured and named.
- Delete model weights: the Hugging Face cache (`$HF_HOME`, `$HF_HUB_CACHE`)
  or any directory a model server loads from. List them with their size and
  ask the operator.
- Delete a worktree with uncommitted changes — a pool slot is reclaimable,
  unpushed work is not.
- Touch live databases, prod docker volumes, research datasets, `Dropbox/`,
  `Pictures/`, or anything not positively identified as regenerable.
- `rm -rf` a concatenated path without expanding, printing and confirming it.
- Disable or work around a safety hook to force a deletion through. A hook
  refusal is an answer, not an obstacle.

## Report

Free space before and after, reclaimed per tier, and what was deliberately left
alone and why. If the target was not reached, say so and name the largest
remaining consumer instead of escalating to riskier deletions.
